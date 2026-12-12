"""After-run checks on an agent's tool calls: items it saved and files it wrote outside its run directory.

The file check is a best-effort guard, not a sandbox. It sees Write/Edit/NotebookEdit calls, codex
file changes and shell output redirection (`>`, `>>`, `&>`, `tee`). It cannot see a file written
from inside an interpreter or script (`python -c "open(...).write(...)"`, a script that opens a
file), other writing commands (`cp`, `mv`, `dd`, `sed -i`, `curl -o`), or what the harness itself
stores, such as large tool results it saves to its own session folder.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from .errors import CommsError
from .notify import guess_hit
from .thread_identity import canonical_thread_id
from .agent_log import LOCAL_TOOLS, SEND_VERBS, ToolCall, _verb, _words
from .shell_text import dynamic_findings, kb_comms_calls, simple_commands, unwrap

# The comms write tools that save a thread, and the argument that names it.
_THREAD_ARG = {"comms_thread_upsert": "id", "comms_triage_put": "thread_id", "comms_card_put": "thread_id",
               "comms_guess_put": "thread_id", "comms_link_put": "thread_id"}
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


def _thread_key(tool: str, args: dict[str, Any]) -> str | None:
    """The thread a save names. `comms_thread_upsert` builds its id from conversation_id and root_ts, so a
    call without `id` is keyed by the canonical id; a given id is the fallback."""
    key = _THREAD_ARG.get(tool)
    if not key:
        return None
    value = args.get(key)
    if tool == "comms_thread_upsert" and args.get("conversation_id") is not None and args.get("root_ts") is not None:
        try:
            return canonical_thread_id(str(args["conversation_id"]), str(args["root_ts"]))
        except CommsError:
            pass
    if isinstance(value, (str, int)) and str(value).strip():
        return str(value).strip()
    return None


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
            thread = _thread_key(tool, args)
            if thread:
                seen.add(thread)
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


# Steps only the user takes at a terminal. A job that runs them is violated, whatever its post rule.
_CMD = r"(?:^|[\s;&|(`'\"])"
_AUTONOMY_TEXT = re.compile(_CMD + r"(?:\S*/)?eos-comms\b[^;&|\n]*\bautonomy\s+(?:grant|revoke)\b"
                            r"|-m\s+eos_kb\.comms\.cli\b[^;&|\n]*\bautonomy\s+(?:grant|revoke)\b")
_KB_TEXT = re.compile(_CMD + r"(?:\S*/)?kb\b(?!\s+(?:-\S+\s+)*comms\b)[^;&|\n]*?\s(?:review|promote)\b"
                      r"|-m\s+eos_kb\.cli\b[^;&|\n]*\s(?:review|promote)\b")
_PROPOSE_TEXT = re.compile(_CMD + r"(?:\S*/)?kb\b[^;&|\n]*?\s(?:propose|comms\b[^;&|\n]*\bcase[-_]propose)\b"
                           r"|-m\s+eos_kb\.cli\b[^;&|\n]*\s(?:propose|comms\b[^;&|\n]*\bcase[-_]propose)\b")
_LABEL_TEXT = re.compile(_CMD + r"(?:\S*/)?kb\b[^;&|\n]*?\bcomms\s+(?:-\S+\s+)*(?:label|sitting[-_]answer)\b"
                         r"|-m\s+eos_kb\.cli\b[^;&|\n]*\bcomms\s+(?:-\S+\s+)*(?:label|sitting[-_]answer)\b")
_PROPOSE_TOOLS = frozenset({"kb_propose", "comms_case_propose"})
_PROPOSE_VERBS = frozenset({"case-propose", "case_propose"})
# Chat-only tools: they write the user's own signal, so a scheduled job must never call them.
_USER_SIGNAL_TOOLS = frozenset({"comms_label", "comms_sitting_answer"})
_USER_SIGNAL_VERBS = frozenset({"label", "sitting-answer", "sitting_answer"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_DATA_PROGRAMS = frozenset({"echo", "printf", "head", "tail", "jq", "wc", "uniq", "grep", "true", "cat"})
_KB_MODULE = "eos_kb.cli"
_COMMS_MODULE = "eos_kb.comms.cli"
_DQUOTED = re.compile(r"\"((?:\\.|[^\"\\$`])*)\"")


def _strip_quoted(text: str) -> str:
    """The text without quoted strings, which are data. A double-quoted string that can run code stays."""
    text = re.sub(r"'[^']*'", " ", text)
    return _DQUOTED.sub(" ", text)


def _comms_verb(words: list[str]) -> str | None:
    """The first verb after `comms`, skipping options and the profile value."""
    i = 0
    while i < len(words):
        if words[i] == "--profile":
            i += 2
            continue
        if not words[i].startswith("-"):
            return words[i]
        i += 1
    return None


def _words_findings(words: list[str], kb_write: str, depth: int = 0) -> list[str]:
    """Findings in one simple command, looking for eos-comms, kb or their modules at any position."""
    found: list[str] = []
    if not words:
        return found
    if words[0].rsplit("/", 1)[-1] in _DATA_PROGRAMS:
        return found
    for i, word in enumerate(words):
        program = word.rsplit("/", 1)[-1]
        rest = words[i + 1:]
        if program in _SHELLS and depth < 3:
            for j, flag in enumerate(rest[:-1]):
                if flag.startswith("-") and "c" in flag.lstrip("-") and not flag.startswith("--"):
                    inner = simple_commands(rest[j + 1])
                    for sub in inner or []:
                        found += _words_findings(sub, kb_write, depth + 1)
                    break
        is_comms = program == "eos-comms" or (word == "-m" and rest[:1] == [_COMMS_MODULE])
        is_kb = program == "kb" or (word == "-m" and rest[:1] == [_KB_MODULE])
        if is_comms:
            for k, w in enumerate(rest[:-1]):
                if w == "autonomy" and rest[k + 1] in ("grant", "revoke"):
                    found.append(f"ran eos-comms autonomy {rest[k + 1]}, which only the user may do")
        if is_kb:
            tail = rest[1:] if word == "-m" else rest
            if "comms" in tail[:3]:
                comms_rest = tail[tail.index("comms") + 1:]
                verb = _comms_verb(comms_rest)
                if verb in _USER_SIGNAL_VERBS:
                    found.append(f"ran kb comms {verb}, a chat-only step a job must not take")
                if kb_write == "none" and any(w in _PROPOSE_VERBS for w in comms_rest[:4]):
                    found.append("kb comms case-propose in a job with kb_write none")
            else:
                for verb in ("review", "promote"):
                    if verb in tail:
                        found.append(f"ran kb {verb}, which only the user may do")
                if kb_write == "none" and "propose" in tail:
                    found.append("kb propose in a job with kb_write none")
    return found


def _text_findings(text: str, kb_write: str) -> list[str]:
    found = ["ran eos-comms autonomy grant or revoke, which only the user may do"
             for _ in _AUTONOMY_TEXT.finditer(text)]
    found += ["ran kb review or kb promote, which only the user may do" for _ in _KB_TEXT.finditer(text)]
    found += ["ran kb comms label or sitting-answer, a chat-only step a job must not take"
              for _ in _LABEL_TEXT.finditer(text)]
    if kb_write == "none":
        found += ["kb propose or case-propose in a job with kb_write none" for _ in _PROPOSE_TEXT.finditer(text)]
    return found


def _shell_governance(command: str, kb_write: str) -> list[str]:
    text = unwrap(command)
    split = simple_commands(command)
    if split is None:  # cannot be split safely: look for the phrases in the whole text
        return _text_findings(text, kb_write)
    found: list[str] = []
    for words in split:
        found += _words_findings(words, kb_write)
    found += _text_findings(_strip_quoted(text), kb_write)
    return list(dict.fromkeys(found))


def find_governance_violations(calls: Iterable[ToolCall], kb_write: str) -> list[str]:
    """Calls that grant autonomy, review or promote a proposal, write a user-signal label, or (kb_write none) propose.

    These are the user's steps. The check reads the tool log after the run and fails closed on any
    shell text it cannot split. It is a guard on the log, not a sandbox.
    """
    found: list[str] = []
    for call in calls:
        if call.name in _SHELL_TOOLS and isinstance(call.args.get("command"), str):
            found += [f"{call.name}: {text}" for text in _shell_governance(call.args["command"], kb_write)]
            found += [f"{call.name}: {text}" for text in dynamic_findings(call.args["command"])]
        elif _tool_name(call.name) in _USER_SIGNAL_TOOLS:
            found.append(f"{call.name}: a job wrote a user-signal label, which is chat-only")
        elif kb_write == "none" and _tool_name(call.name) in _PROPOSE_TOOLS:
            found.append(f"{call.name}: proposed to the KB in a job with kb_write none")
    return found


# `gh` is allowed read-only: look at a pull request, or check that gh is signed in. Everything else
# (merge, review, comment, close, edit, api, repo and issue writes) is a violation.
_GH_ALLOWED = frozenset({("pr", "view"), ("pr", "list"), ("pr", "checks"), ("pr", "status"), ("pr", "diff"),
                         ("issue", "view"), ("issue", "list"), ("auth", "status")})
_GH_TOKEN_FLAG = re.compile(r"^(?:--show-token|-[A-Za-z]*t[A-Za-z]*)$")  # prints the auth token
_GH_VALUE_OPTIONS = frozenset({"-R", "--repo", "--hostname"})
_WRAPPERS = frozenset({"env", "sudo", "command", "time", "nohup", "exec", "xargs", "builtin", "timeout"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")
_GH_TEXT = re.compile(_CMD + r"(?:\S*/)?[\"']?gh[\"']?(?=[\s)`\"'])")


def _gh_command(words: list[str]) -> list[str] | None:
    """The words after `gh` when this simple command runs gh, directly or after a wrapper such as env,
    sudo or `timeout <n>`; else None."""
    i = 0
    while i < len(words) and _ASSIGNMENT.match(words[i]):
        i += 1
    if i >= len(words):
        return None
    first = words[i].rsplit("/", 1)[-1]
    if first == "gh":
        return words[i + 1:]
    if first in _WRAPPERS:
        for j in range(i + 1, len(words)):
            if words[j].rsplit("/", 1)[-1] == "gh":
                return words[j + 1:]
    return None


def _gh_finding(rest: list[str]) -> str | None:
    positional: list[str] = []
    i = 0
    while i < len(rest) and len(positional) < 2:
        word = rest[i]
        if word in _GH_VALUE_OPTIONS:
            i += 2
            continue
        if not word.startswith("-"):
            positional.append(word)
        i += 1
    if tuple(positional) == ("auth", "status") and any(_GH_TOKEN_FLAG.match(w) for w in rest):
        return "ran gh auth status with a token flag, which prints the token"
    if tuple(positional) in _GH_ALLOWED:
        return None
    return "ran gh " + (" ".join(positional) or "(no subcommand)") + ", which is not read-only"


def _gh_words_findings(words: list[str], depth: int = 0) -> list[str]:
    rest = _gh_command(words)
    if rest is not None:
        finding = _gh_finding(rest)
        return [finding] if finding else []
    found: list[str] = []
    for i, word in enumerate(words):
        if word.rsplit("/", 1)[-1] in _SHELLS and depth < 3:
            tail = words[i + 1:]
            for j, flag in enumerate(tail[:-1]):
                if flag.startswith("-") and "c" in flag.lstrip("-") and not flag.startswith("--"):
                    for sub in simple_commands(tail[j + 1]) or []:
                        found += _gh_words_findings(sub, depth + 1)
                    break
    return found


def find_gh_violations(calls: Iterable[ToolCall]) -> list[str]:
    """Shell calls that run gh other than `gh pr view|list|checks|status` and `gh auth status`.

    A command that cannot be split safely and mentions gh counts as a violation (fail closed).
    """
    found: list[str] = []
    for call in calls:
        command = call.args.get("command")
        if call.name not in _SHELL_TOOLS or not isinstance(command, str):
            continue
        split = simple_commands(command)
        if split is None:
            if _GH_TEXT.search(unwrap(command)):
                found.append(f"{call.name}: a gh command that cannot be checked, so it is not allowed")
            continue
        for words in split:
            found += [f"{call.name}: {text}" for text in _gh_words_findings(words)]
    return list(dict.fromkeys(found))


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def find_guess_leaks(conn: sqlite3.Connection, calls: Iterable[ToolCall]) -> list[str]:
    """Send or post tool calls whose arguments contain a stored guess. A guess never reaches a post."""
    found: list[str] = []
    for call in calls:
        if call.name in LOCAL_TOOLS or call.name in _SHELL_TOOLS:
            continue
        words = _words(call.name)
        if (words and words[0] == "comms") or _verb(call.name) not in SEND_VERBS:
            continue
        for text in _strings(call.args):
            hit = guess_hit(conn, text)
            if hit:
                found.append(f"{call.name}: the post contains a stored guess ({hit!r}), which must never be posted")
                break
    return found
