"""After-run checks on an agent's tool calls: items it saved and files it wrote outside its run directory.

The file check is a best-effort guard, not a sandbox. It sees Write/Edit/NotebookEdit calls, codex
file changes and shell output redirection (`>`, `>>`, `&>`, `tee`). It cannot see a file written
from inside an interpreter or script (`python -c "open(...).write(...)"`, a script that opens a
file), other writing commands (`cp`, `mv`, `dd`, `sed -i`, `curl -o`), or what the harness itself
stores, such as large tool results it saves to its own session folder.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from .agent_log import ToolCall
from .shell_text import kb_comms_calls, unwrap

# The comms write tools that save a thread, and the argument that names it.
_THREAD_ARG = {"comms_thread_upsert": "id", "comms_triage_put": "thread_id", "comms_card_put": "thread_id",
               "comms_guess_put": "thread_id"}
_FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
_SHELL_TOOLS = ("Bash", "command_execution")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(?:\n|$)", re.DOTALL)
_QUOTED = re.compile(r"'([^']*)'|\"((?:\\.|[^\"\\])*)\"")
_TESTS = re.compile(r"\[\[.*?\]\]|\$?\(\(.*?\)\)", re.DOTALL)  # `>` there compares, it does not write
_REDIRECT = re.compile(r"(&>>?|\d*>&|\d*>>?|>\|)\s*([^\s;&|<>()]+)")
_DESCRIPTOR = re.compile(r"^(?:\d+|-)$")  # after `>&`: `2>&1`, `>&-` name a descriptor, not a file
_TEE = re.compile(r"(?:^|[\s;&|(])tee((?:\s+-\S+)*)\s+([^\s;&|<>()]+)")
_SLOT = re.compile(r"\x00(\d+)\x00")


def _tool_name(name: str) -> str:
    return name.split("__")[-1]


def items_touched(calls: Iterable[ToolCall]) -> int:
    """Distinct threads the agent saved through a comms write tool or `kb comms` command that did not fail."""
    seen: set[str] = set()
    for call in calls:
        if call.failed:
            continue
        saves = [(_tool_name(call.name), call.args)]
        if call.name in _SHELL_TOOLS and isinstance(call.args.get("command"), str):
            saves = [("comms_" + verb.replace("-", "_"), args) for verb, args in kb_comms_calls(call.args["command"])]
        for tool, args in saves:
            key = _THREAD_ARG.get(tool)
            value = args.get(key) if key else None
            if key and isinstance(value, (str, int)) and str(value).strip():
                seen.add(str(value).strip())
    return len(seen)


def _inside(path: str, run_dir: Path) -> bool:
    if path in ("/dev/null", "/dev/stdout", "/dev/stderr") or path.startswith("&"):
        return True
    candidate = Path(path)
    if not candidate.is_absolute():
        return False  # relative to the agent's cwd, which is never the run directory
    try:
        return candidate.resolve().is_relative_to(run_dir.resolve())
    except (OSError, RuntimeError):
        return False


def _shell_targets(command: str) -> list[str]:
    text = _HEREDOC.sub("\n", unwrap(command) + "\n")
    quoted: list[str] = []

    def slot(match: re.Match[str]) -> str:
        quoted.append(match.group(1) if match.group(1) is not None else match.group(2))
        return f"\x00{len(quoted) - 1}\x00"
    text = _TESTS.sub(" ", _QUOTED.sub(slot, text))
    raw = [m.group(2) for m in _REDIRECT.finditer(text)
           if not (m.group(1).endswith(">&") and _DESCRIPTOR.match(m.group(2)))]
    raw += [m.group(2) for m in _TEE.finditer(text)]
    return [_SLOT.sub(lambda m: quoted[int(m.group(1))], target) for target in raw]


def find_file_writes(calls: Iterable[ToolCall], run_dir: Path | None) -> list[str]:
    """Describe every file write outside the run directory. With no run directory, every write counts."""
    found: list[str] = []
    for call in calls:
        if call.name in _FILE_TOOLS:
            paths = [str(call.args.get("file_path") or call.args.get("notebook_path") or "")]
        elif call.name == "file_change":
            paths = [str(p) for p in call.args.get("paths") or []]
        elif call.name in _SHELL_TOOLS and isinstance(call.args.get("command"), str):
            paths = _shell_targets(call.args["command"])
        else:
            continue
        for path in paths:
            if run_dir is None or not _inside(path, run_dir):
                found.append(f"{call.name}: wrote {path or 'a file'} outside its run directory")
    return found
