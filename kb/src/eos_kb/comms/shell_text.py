"""Split a logged shell command into simple commands, so the post check can treat `kb comms` arguments as data.

Only a plain list of simple commands is split: words, quotes, `;`, `&&`, `||`, `|`, newlines and
redirects. Anything that can run code the split cannot see (command or process substitution,
backticks, subshells, groups, heredocs, `$` inside double quotes) returns None, and the caller
keeps its stricter check on the whole command.
"""

from __future__ import annotations

import json
import re
import shlex

# Codex logs every command as `/bin/zsh -lc '<script>'`: the script is what runs.
_WRAPPED = re.compile(r"^\s*(?:\S*/)?(?:ba|z|da)?sh\s+-l?c\s+(.+)$", re.DOTALL)
# Commands that can neither reach the network nor run another command from their arguments.
_DATA_COMMANDS = frozenset({"echo", "head", "tail", "jq", "wc", "uniq", "grep", "true"})
_SEPARATORS = ";&|\n"
_ASSIGN_WORD = re.compile(r"^([A-Za-z_]\w*)(?:\+?=(.*))?$", re.DOTALL)
_ASSIGN_STRICT = re.compile(r"^([A-Za-z_]\w*)\+?=(.*)$", re.DOTALL)
# Variables that change which program a later word runs, or load code into it.
_RISKY_VARIABLES = re.compile(r"^(?:PATH|IFS|ENV|BASH_ENV|SHELLOPTS|BASHOPTS|PS4|PROMPT_COMMAND|CDPATH|"
                              r"LD_\w*|DYLD_\w*|PYTHON\w*|EOS_KB_PYTHON|EOS_KB_HOME|EOS_ROOT|HOME|XDG_\w*)$")
# The only variables data_view lets a command set. Any other (HOME, XDG_*, PATH, ...) can change what a
# later `kb` or data command reads or runs, so the command goes to the full scan instead.
_ALLOWED_VARIABLES = frozenset({"EOS_COMMS_PROFILE", "EOS_PROFILE", "TZ", "LC_ALL", "LANG", "NO_COLOR"})
_VALUE_OPTIONS = ("--profile", "--args-json")
_UNSAFE = "`(){}"


def unwrap(command: str) -> str:
    """The script inside up to three `sh -c '...'` style wrappers.

    Only a wrapper that is the whole command is unwrapped: in `bash -c 'x'; curl ...` the curl runs
    too, so that command is returned as written.
    """
    for _ in range(3):
        match = _WRAPPED.match(command)
        if not match:
            break
        try:
            parts = shlex.split(match.group(1))
        except ValueError:
            break
        if len(parts) != 1:
            break
        command = parts[0]
    return command


def _segments(text: str) -> list[str] | None:
    """The simple commands of `text`, or None when it holds anything but plain words and separators."""
    segments: list[str] = []
    current: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        char = text[i]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif quote == '"':
            if char in "$`":
                return None
            if char == "\\" and i + 1 < len(text):
                current.append(char)
                i += 1
                char = text[i]
            elif char == '"':
                quote = ""
        elif char == "\\" and i + 1 < len(text):
            current.append(char)
            i += 1
            char = text[i]
        elif char == "$" and text[i + 1:i + 2] in ("'", '"'):
            return None  # `$'...'` and `$"..."` quote differently from plain quotes
        elif char == "#" and (not current or current[-1].isspace()):
            return None  # a comment: the shell ignores quotes inside it, the split would not
        elif char in "'\"":
            quote = char
        elif char in _UNSAFE or text.startswith("$(", i) or text.startswith("<<", i):
            return None
        elif char == "&" and (current[-1:] in (["<"], [">"]) or text[i + 1:i + 2] == ">"):
            pass  # `2>&1`, `&>`: a redirect, not a separator
        elif char in _SEPARATORS:
            segments.append("".join(current))
            current = []
            i += 1
            continue
        current.append(char)
        i += 1
    if quote:
        return None
    segments.append("".join(current))
    return [s.strip() for s in segments if s.strip()]


def _command_words(segment: str) -> list[str] | None:
    try:
        return shlex.split(segment)
    except ValueError:
        return None


def _assignment_ok(word: str, allow_only: bool = False) -> bool:
    """A plain `NAME=value`: no substitution in the value and no variable that redirects later commands.

    With `allow_only`, the name must also be one of `_ALLOWED_VARIABLES`.
    """
    match = _ASSIGN_STRICT.match(word)
    if not match or _RISKY_VARIABLES.match(match.group(1)):
        return False
    if allow_only and match.group(1) not in _ALLOWED_VARIABLES:
        return False
    return "$(" not in match.group(2) and "`" not in match.group(2)


def _strip_assignments(words: list[str], allow_only: bool = False) -> list[str] | None:
    """The words with leading `NAME=value` words removed; None when one of them is not safe."""
    i = 0
    while i < len(words) and _ASSIGN_STRICT.match(words[i]):
        if not _assignment_ok(words[i], allow_only):
            return None
        i += 1
    return words[i:]


def _export_only(words: list[str], allow_only: bool = False) -> bool:
    """`export NAME[=value] ...` with every value free of substitutions: it only sets variables."""
    if words[0] != "export" or len(words) < 2:
        return False
    for word in words[1:]:
        match = _ASSIGN_WORD.match(word)
        if not match or _RISKY_VARIABLES.match(match.group(1)):
            return False
        if allow_only and match.group(1) not in _ALLOWED_VARIABLES:
            return False
        if match.group(2) is not None and ("$(" in match.group(2) or "`" in match.group(2)):
            return False
    return True


def data_view(command: str) -> str | None:
    """The command with every `kb comms` argument removed, when every simple command in it is harmless.

    The arguments of `kb comms` go to the local comms store, so a permalink in them is data, not a
    network write. The view keeps every other command whole. None means the command is not a plain
    list of `kb comms` and data commands, and the caller must check the original text.
    """
    segments = _segments(unwrap(command))
    if not segments:
        return None
    kept: list[str] = []
    for segment in segments:
        words = _command_words(segment)
        if not words:
            return None
        if _export_only(words, allow_only=True):
            continue  # sets allowed variables only; a later command is still checked on its own
        stripped = _strip_assignments(words, allow_only=True)
        if stripped is None:
            return None
        if not stripped:
            continue  # `NAME=value` alone
        words = stripped
        program = words[0].rsplit("/", 1)[-1]
        if words[0] == "kb" and words[1:2] == ["comms"]:  # the kb on PATH, never a path to some kb
            kept.append("kb comms")
        elif program in _DATA_COMMANDS:
            kept.append(segment)
        else:
            return None
    return "\n".join(kept)


def simple_commands(command: str) -> list[list[str]] | None:
    """The words of each simple command in a plain command list, or None when it cannot be split safely."""
    segments = _segments(unwrap(command))
    if segments is None:
        return None
    result: list[list[str]] = []
    for segment in segments:
        words = _command_words(segment)
        if words is None:
            return None
        result.append(words)
    return result


def _verb_and_args(words: list[str]) -> tuple[str | None, str | None]:
    verb = raw = None
    i = 2
    while i < len(words):
        word = words[i]
        if word in _VALUE_OPTIONS:
            if word == "--args-json" and i + 1 < len(words):
                raw = words[i + 1]
            i += 2
            continue
        if word.startswith("--args-json="):
            raw = word.split("=", 1)[1]
        elif not word.startswith("-") and verb is None:
            verb = word
        i += 1
    return verb, raw


def kb_comms_calls(command: str) -> list[tuple[str, dict]]:
    """`(verb, args)` for each `kb comms <verb> --args-json '<object>'` in a plain command list."""
    found: list[tuple[str, dict]] = []
    for segment in _segments(unwrap(command)) or []:
        words = _command_words(segment) or []
        if not words or words[0] != "kb" or words[1:2] != ["comms"]:
            continue
        verb, raw = _verb_and_args(words)
        try:
            data = json.loads(raw) if raw is not None else None
        except ValueError:
            data = None
        if verb and isinstance(data, dict):
            found.append((verb, data))
    return found


# Programs a command may be run through without changing what it is.
_PASS_THROUGH = frozenset({"env", "command", "builtin", "exec", "nohup", "time", "sudo"})
_DYNAMIC_HEAD = re.compile(r"(?:^|[;&|(\n])\s*(?:[A-Za-z_]\w*=\S*\s+)*[\"']?(?:\$\(|`|\$\{?[A-Za-z_])")
_EVAL_TEXT = re.compile(r"(?:^|[\s;&|(`'\"])eval(?=[\s'\"]|$)")
_SHELL_DYNAMIC = re.compile(r"(?:^|[\s;&|(`'\"])(?:\S*/)?(?:ba|z|da)?sh\s+(?:-\S+\s+)*-\w*c\s+[\"']?(?:\$\(|`|\$\{?[A-Za-z_])")
_EVAL_MESSAGE = "ran eval, which hides the command it runs"
_DYNAMIC_MESSAGE = "ran a program or script chosen at run time by a substitution or variable"


def _head_findings(words: list[str], depth: int) -> list[str]:
    stripped = _strip_assignments(words)
    if stripped is None:
        return [_DYNAMIC_MESSAGE]
    words = stripped
    while words and words[0].rsplit("/", 1)[-1] in _PASS_THROUGH:
        words = words[1:]
        while words and (words[0].startswith("-") or _ASSIGN_STRICT.match(words[0])):
            words = words[1:]
    if not words:
        return []
    head = words[0]
    if head == "export" and any(_RISKY_VARIABLES.match(w.split("=", 1)[0]) for w in words[1:]):
        return [_DYNAMIC_MESSAGE]
    if head.startswith(("$", "`")):
        return [_DYNAMIC_MESSAGE]
    found: list[str] = []
    if head.rsplit("/", 1)[-1] == "eval":
        found.append(_EVAL_MESSAGE)
    if head.rsplit("/", 1)[-1] in ("sh", "bash", "zsh", "dash") and depth < 3:
        for j, flag in enumerate(words[1:-1], start=1):
            if flag.startswith("-") and not flag.startswith("--") and "c" in flag:
                found += dynamic_findings(words[j + 1], depth + 1)
                break
    return found


def dynamic_findings(command: str, depth: int = 0) -> list[str]:
    """Why a shell command hides what it runs: `eval`, a program picked by `$(...)`, backticks or a
    variable (`$(command -v gh) pr merge`), or a `sh -c` script built that way.

    A command that splits into plain words is judged word by word. One that cannot be split is judged
    on its text, failing closed on a command position that starts with a substitution.
    """
    text = unwrap(command)
    split = simple_commands(text)
    if split is not None:
        found: list[str] = []
        for words in split:
            found += _head_findings(words, depth)
        return list(dict.fromkeys(found))
    found = []
    if _EVAL_TEXT.search(text):
        found.append(_EVAL_MESSAGE)
    if _DYNAMIC_HEAD.search(text) or _SHELL_DYNAMIC.search(text):
        found.append(_DYNAMIC_MESSAGE)
    return found
