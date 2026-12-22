"""What part of a command line is code, and what is only data.

Two jobs for the shell analyzer:

- `split_heredocs` takes heredoc bodies out of a command, so a body is judged by
  what consumes it and is never tokenized as if it were shell.
- `python_views` returns the text of a Python program that the word checks should
  read. In a program that cannot start a process, reach the network or run
  built code, a comment or a string constant is data, so its words do not count.
  Anything that is not clearly such a program is returned unchanged.
"""
from __future__ import annotations

import ast
import io
import re
import tokenize as py_tokenize
import warnings
from typing import Callable, Optional

HEREDOC_TOKEN = "__EOS_GUARD_HEREDOC_%d__"
HEREDOC_TOKEN_RE = re.compile(r"^__EOS_GUARD_HEREDOC_(\d+)__$")

# Names that let a program act on its strings: processes, network, dynamic code.
ACTING_RE = re.compile(
    r"\b(\w*subprocess\w*|system|p?open[234]|[pP]open\w*|exec\w*|spawn\w*|posix_spawn\w*|pty|runpy|run_path|run_module"
    r"|eval|__import__|importlib|imp|ctypes|cffi|pexpect|paramiko|fabric|plumbum|invoke|sh|requests|httpx|aiohttp"
    r"|urllib\w*|http|socket\w*|asyncio|websockets?|grpc|smtplib|ftplib|telnetlib|builtins|__builtins__|__dict__"
    r"|globals|locals|vars|attrgetter|methodcaller|pickle|marshal|codecs|import_module)\b"
    # getattr with a fixed name is a plain attribute read; that name is checked by the list above.
    r"|\bgetattr\b(?!\s*\([^()]*,\s*[\"']\w+[\"']\s*[,)])")
# Modules that cannot act on a string by themselves. Any other import may be a
# local helper that does, so profile and prod markers in strings still count.
INERT_MODULES = {
    "__future__", "abc", "argparse", "ast", "base64", "bisect", "calendar", "collections", "contextlib", "copy", "csv",
    "dataclasses", "datetime", "decimal", "difflib", "enum", "fnmatch", "fractions", "functools", "glob", "gzip",
    "hashlib", "heapq", "html", "io", "itertools", "json", "math", "operator", "os", "pathlib", "pprint", "random", "re",
    "shutil", "statistics", "string", "struct", "sys", "tempfile", "textwrap", "time", "tokenize", "tomllib", "typing",
    "unicodedata", "uuid", "zipfile", "zlib",
}


def split_heredocs(text: str, parse_delim: Callable) -> tuple:
    """Return (text without bodies, [body, ...]).

    `<<EOF` becomes `<< TOKEN`, where TOKEN names the body. An unterminated
    heredoc is left in place, so the text after it is still read as shell.
    """
    out, bodies, pending = [], [], []
    i, n, quote, word_start = 0, len(text), "", True
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                out.append(text[i:i + 2])
                i += 2
                continue
            if ch == quote:
                quote = ""
            out.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i, word_start = i + 2, False
            continue
        if ch in "'\"":
            quote, word_start = ch, False
        elif ch == "#" and word_start:
            end = text.find("\n", i)
            end = n if end == -1 else end
            out.append(text[i:end])
            i = end
            continue
        elif text.startswith("((", i):
            end = text.find("))", i)
            if end != -1 and "\n" not in text[i:end]:  # arithmetic: << is a shift
                out.append(text[i:end + 2])
                i, word_start = end + 2, False
                continue
        elif text.startswith("<<<", i):
            out.append("<<<")
            i, word_start = i + 3, True
            continue
        elif text.startswith("<<", i):
            parsed = parse_delim(text, i + 2)
            if parsed is not None:
                delim, strip_tabs, _quoted, after = parsed
                pending.append((len(out), text[i:after], delim, strip_tabs))
                out.append(text[i:after])
                i, word_start = after, False
                continue
        elif ch == "\n" and pending:
            out.append(ch)
            i += 1
            for slot, _original, delim, strip_tabs in pending:
                body, after = _read_body(text, i, delim, strip_tabs)
                if body is None:
                    break
                out[slot] = f"<< {HEREDOC_TOKEN % len(bodies)} "
                bodies.append(body)
                i = after
            pending, word_start = [], True
            continue
        word_start = ch in " \t\r\n;&|()<>"
        out.append(ch)
        i += 1
    return "".join(out), bodies


def _read_body(text: str, start: int, delim: str, strip_tabs: bool) -> tuple:
    lines, i = [], start
    while i < len(text):
        end = text.find("\n", i)
        line, after = (text[i:], len(text)) if end == -1 else (text[i:end], end + 1)
        shown = line.lstrip("\t") if strip_tabs else line
        if shown.rstrip("\r") == delim:
            return "".join(lines), after
        lines.append(shown + "\n")
        i = after
    return None, start


def python_views(code: str) -> tuple:
    """Return (words, names): the text for word checks and for profile and prod marker checks."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # the scanned program's own warnings are not ours to print
        return _python_views(code)


def _python_views(code: str) -> tuple:
    masked = _mask_python(code)
    if masked is None or ACTING_RE.search(masked):
        return code, code
    modules = set()
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            modules |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add("." if node.level else (node.module or "").split(".")[0])
    return masked, masked if modules <= INERT_MODULES else code


def _mask_python(code: str) -> Optional[str]:
    """Blank comments and string contents. None when the text is not valid Python."""
    try:
        ast.parse(code)
        tokens = list(py_tokenize.generate_tokens(io.StringIO(code).readline))
    except (SyntaxError, ValueError, RecursionError, MemoryError, py_tokenize.TokenError):
        return None
    lines = [line + "\n" for line in code.split("\n")]  # the tokenizer counts only \n as a line end
    for token in reversed(tokens):
        if token.type == py_tokenize.COMMENT:
            new = "#"
        elif token.type == py_tokenize.STRING:
            prefix = re.match(r"[A-Za-z]*", token.string).group(0)
            if "f" in prefix.lower():
                continue  # holds code
            try:
                value = ast.literal_eval(token.string)
            except (SyntaxError, ValueError):
                return None
            value = value.decode("latin-1") if isinstance(value, bytes) else value
            if re.fullmatch(r"[\w.]+", value):
                continue  # a bare name can be looked up and called
            new = prefix + '""'
        else:
            continue
        (row, col), (end_row, end_col) = token.start, token.end
        if end_row > len(lines):
            return None
        lines[row - 1:end_row] = [lines[row - 1][:col] + new + lines[end_row - 1][end_col:]]
    return "".join(lines)
