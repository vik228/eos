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
