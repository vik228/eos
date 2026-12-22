"""Shell command analysis for the prod write guard.

`ShellAnalyzer.analyze` returns None when a command line is safe and a reason
string when it needs approval. It understands command separators, command
substitution, env assignments, prefix wrappers (env, sudo, xargs, timeout) and
reads local script files, so a profile or write hidden behind a variable or a
script is still found.
"""
from __future__ import annotations

import ast
import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional
from urllib.parse import unquote_plus, urlsplit

from guard_aws import parse_aws
from guard_code import HEREDOC_TOKEN_RE, python_views, split_heredocs
from guard_config import GuardConfig

PUNCT = "();<>|&\n"
ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
VAR_RE = re.compile(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$")
SHELL_KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "}", "time"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
INTERPRETER_RE = re.compile(
    r"^(python[0-9.]*|pypy[0-9.]*|node|nodejs|ruby|perl|php|deno|bun|tsx|ts-node|osascript|Rscript)$")
SIMPLE_PREFIXES = {"command", "builtin", "exec", "nohup", "time", "nice", "ionice", "stdbuf",
                   "caffeinate", "unbuffer", "chronic", "setsid"}
PREFIX_VALUE_FLAGS = {"nice": {"-n"}, "exec": {"-a"}, "ionice": {"-c", "-n"}, "stdbuf": {"-i", "-o", "-e"}}
RUNNERS = {"make", "gmake", "just", "npm", "npx", "yarn", "pnpm", "uv", "uvx", "poetry", "pipx",
           "task", "invoke", "rake", "bundle", "pdm", "hatch", "tox", "nox", "parallel"}
RUNNER_FILES = {
    "make": ("GNUmakefile", "makefile", "Makefile"), "gmake": ("GNUmakefile", "makefile", "Makefile"),
    "just": ("justfile", "Justfile", ".justfile"), "npm": ("package.json",), "yarn": ("package.json",),
    "pnpm": ("package.json",), "task": ("Taskfile.yml", "Taskfile.yaml"), "rake": ("Rakefile",),
    "invoke": ("tasks.py",), "nox": ("noxfile.py",), "tox": ("tox.ini",),
}
RUN_SUBCOMMAND_RUNNERS = {"uv", "poetry", "pdm", "hatch", "pipx", "bundle"}
PYTHON_RE = re.compile(r"^(python|pypy)[0-9.]*$")
# Interpreter options that take the next argument as their value, or as code.
# The same letter differs by language: python -I and -E are plain switches.
VALUE_FLAGS = {"python": {"-W", "-X", "--check-hash-based-pycs"}, "perl": {"-I"}, "ruby": {"-I", "-r"},
               "node": {"-r", "--require", "--import", "--loader"}, "php": {"-c", "-d"}}
CODE_FLAGS = {"python": {"-c"}, "perl": {"-e", "-E"}, "ruby": {"-e"}, "php": {"-r"}}
DEFAULT_CODE_FLAGS = {"-c", "-e", "-E", "--eval", "-p", "--print"}
# Commands that treat stdin and file arguments as text and pass some of it on.
TEXT_FILTERS = {"cat", "tee", "head", "tail", "grep", "egrep", "fgrep", "rg", "sort", "uniq", "cut", "nl", "wc"}
DATA_READERS = TEXT_FILTERS | {"echo", "printf"}
VAR_PART_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
GUARDED_WORDS = re.compile(r"\b(aws|kubectl|terraform|tofu|terragrunt|helm|argocd|psql|clickhouse)\b")

KUBECTL_WRITE = {"apply", "create", "delete", "replace", "patch", "edit", "scale", "set", "label",
                 "annotate", "taint", "drain", "cordon", "uncordon", "exec", "cp", "port-forward",
                 "run", "expose", "autoscale", "debug", "attach", "rollout"}
KUBECTL_ROLLOUT_READ = {"status", "history"}
KUBECTL_VALUE_FLAGS = {"-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user", "-s",
                       "--server", "--token", "--as", "--as-group", "--request-timeout", "-l",
                       "--selector", "-o", "--output", "-f", "--filename", "-c", "--container"}
TF_WRITE = {"apply", "destroy", "import", "taint", "untaint", "force-unlock"}
TF_STATE_WRITE = {"rm", "mv", "push", "replace-provider"}
HELM_WRITE = {"install", "upgrade", "uninstall", "delete", "rollback"}
HELM_VALUE_FLAGS = {"--kube-context", "-n", "--namespace", "--kubeconfig", "--kube-token", "--kube-apiserver"}
ARGO_APP_WRITE = {"sync", "delete", "set", "rollback", "terminate-op", "patch", "create", "edit", "actions"}
ARGO_OTHER_WRITE = {"add", "rm", "delete", "create", "set", "update"}
ARGO_VALUE_FLAGS = {"--server", "--auth-token", "--config", "--grpc-web-root-path", "--port-forward-namespace"}
SQL_WRITE = re.compile(
    r"\b(insert|alter|create|drop|truncate|rename|optimize|grant|revoke|kill|delete|update|"
    r"exchange|attach|detach|system\s+(?!tables|columns|parts))\b", re.I)
SQL_FILE_FLAGS = {"-f", "--file", "--queries-file"}

CLOUD_TOOL_RE = re.compile(
    r"\b(aws|boto3|botocore|call_boto3|kubectl|terraform|tofu|helm|argocd|gcloud|gsutil|az)\b")
WRITE_WORD_RE = re.compile(
    r"(\b(delete|put|create|update|terminate|remove|modify|attach|detach|reboot|stop|start|run|"
    r"invoke|restore|replace|apply|destroy|uninstall|upgrade|install|rollback|patch|scale|drain|"
    r"cordon|execute|send|publish|copy|upload|deregister|register|revoke|authorize|import|reset|"
    r"disable|enable)[-_][a-z0-9])"
    r"|(\b(Delete|Put|Create|Update|Terminate|Remove|Modify|Attach|Detach|Reboot|Stop|Start|Run|"
    r"Invoke|Restore|Replace|Execute|Send|Publish|Copy|Upload|Deregister|Register|Revoke|"
    r"Authorize|Import|Reset|Disable|Enable)[A-Z])"
    r"|(\bs3\s+(rm|mv|rb|mb|cp|sync)\b)"
    r"|(\bkubectl\s+(apply|create|delete|replace|patch|edit|scale|set|exec|drain|rollout)\b)"
    r"|(\b(terraform|tofu)\s+(apply|destroy|import)\b)"
    r"|(\bhelm\s+(install|upgrade|uninstall|delete|rollback)\b)"
    r"|(\.(delete|put|upload|create|update)\w*\()")
# Code that hides what it calls. Static scanning cannot see through these, so
# together with any cloud or prod marker they need approval. This is an
# accident guard, not a defence against an agent that wants to hide.
OBFUSCATION_RE = re.compile(
    r"__import__|\bimportlib\b|\bexec\s*\(|\beval\s*\(|\bcompile\s*\(|\bbase64\b|\b[ab]64decode\b"
    r"|\bcodecs\b|\bbytes\.fromhex\b|\bmarshal\b|\bpickle\b|\batob\s*\(|\bnew\s+Function\b|\bFunction\s*\("
    r"|\bgetattr\s*\([^)]*?(\+|\bjoin\b|%|\bformat\b|\bchr\s*\(|\bf[\"']|\[)"
    r"|\brequire\s*\([^)]*\+|\bsend\s*\(\s*\(?[^)]*\+")
CLOUD_MARKER_RE = re.compile(
    r"\b(aws|amazonaws|boto3?|botocore|kubectl|kubernetes|kubeconfig|terraform|tofu|helm|argocd|gcloud|gsutil"
    r"|bigquery|azure|psql|clickhouse|credentials|region_name|profile_name|endpoint_url|Bucket)\b"
    r"|['\"](s3|ec2|sts|iam|rds|lambda|dynamodb|kms|ssm|secretsmanager|eks|ecs|cloudformation|route53|sqs|sns"
    r"|organizations|logs)['\"]|\b(client|resource|Session)\s*\(|\barn:aws|\bAWS_[A-Z_]+", re.I)
UNRESOLVED_PROFILE_RE = re.compile(r"--profile[=\s]+[\"']?\$|profile_name\s*=\s*(?![\"'\s])")
MAX_SCRIPT_BYTES = 1_000_000
UNKNOWN_TEXT = "\0unknown"  # output the guard cannot work out; compared by identity


@dataclass
class Segment:
    """One simple command, with where its stdin comes from and its stdout goes."""
    argv: list
    stdin_file: Optional[str] = None
    stdin_text: Optional[str] = None  # heredoc, here-string or piped text
    heredoc: bool = False
    piped: bool = False               # stdin is the previous segment
    outputs: list = field(default_factory=list)  # (path, append)


class HumanOnlyInvocation(Exception):
    """An actual invocation that agents must never execute."""


class InteractiveShellDenied(Exception):
    """A bare shell would permit later unhooked terminal input."""


@dataclass
class ShellContext:
    cwd: Path
    env: Mapping[str, str]
    home: Path
    kube_context: Callable[[], Optional[str]] = lambda: None
    max_depth: int = 4
    tty: bool = False
    _kube_cache: dict = field(default_factory=dict)

    def current_kube_context(self) -> Optional[str]:
        if "value" not in self._kube_cache:
            self._kube_cache["value"] = self.kube_context()
        return self._kube_cache["value"]


def mention_scan(text: str, cfg: GuardConfig) -> Optional[str]:
    """Strict scan used for opaque wrappers and script files."""
    return profile_scan(text, cfg) or cloud_write_scan(text, cfg)


def profile_scan(text: str, cfg: GuardConfig) -> Optional[str]:
    """Admin profiles, profile variables and production markers."""
    for profile in sorted(cfg.admin_aws_profiles):
        if re.search(r"(?<![\w-])" + re.escape(profile) + r"(?![\w-])", text):
            return f"mentions the admin AWS profile {profile}"
    if re.search(r"\bAWS_(DEFAULT_)?PROFILE\b", text):
        return "sets or reads AWS_PROFILE"
    if UNRESOLVED_PROFILE_RE.search(text):
        return "selects an AWS profile from a variable"
    if cfg.has_prod_marker(text):
        return "mentions a configured production marker"
    return None


def cloud_write_scan(text: str, cfg: GuardConfig) -> Optional[str]:
    """A cloud tool together with a write-style word."""
    cloud = CLOUD_TOOL_RE.search(text)
    if cloud and cfg.strict:
        return f"mentions {cloud.group(1)} while the guard config is unavailable"
    if cloud:
        write = WRITE_WORD_RE.search(text)
        if write:
            return f"mentions {cloud.group(1)} with a write-style operation ({write.group(0).strip()})"
    return None


def obfuscation_reason(code: str, context: str, cfg: GuardConfig) -> Optional[str]:
    """Obfuscation primitive in the code plus a cloud or prod marker anywhere."""
    primitive = OBFUSCATION_RE.search(code)
    if not primitive:
        return None
    text = f"{code}\n{context}"
    marker = CLOUD_MARKER_RE.search(text)
    label = marker.group(0) if marker else None
    if label is None:
        label = next((p for p in sorted(cfg.admin_aws_profiles)
                      if re.search(r"(?<![\w-])" + re.escape(p) + r"(?![\w-])", text)), None)
    if label is None and cfg.has_prod_marker(text):
        label = "a production marker"
    if label is None and cfg.strict:
        label = "unknown markers while the guard config is unavailable"
    if label is None:
        return None
    return (f"hides what it calls ({primitive.group(0).strip()}) near a cloud or prod marker "
            f"({label}); static checks cannot see through this")


def tokenize(text: str) -> list:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=PUNCT)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return list(lexer)


def _extract_paren_sub(text: str, start: int) -> tuple[str, int]:
    """Return (inner_text, next_index) for $(...), <(...), >(...), stopping at matching ')'.

    Respects nested parens, single/double quotes, backslash escapes, and comments so
    quoted parentheses or comments do not prematurely close or open parens. If unclosed,
    returns through EOF so analysis remains fail-closed.
    """
    depth = 1
    j = start
    n = len(text)
    in_single = False
    in_double = False
    at_word_start = True
    while j < n and depth:
        ch = text[j]
        if in_single:
            if ch == "'":
                in_single = False
            j += 1
            continue
        if in_double:
            if ch == "\\" and j + 1 < n:
                j += 2
                continue
            if ch == "$" and j + 1 < n and text[j + 1] == "(":
                _, j = _extract_paren_sub(text, j + 2)
                continue
            if ch == '"':
                in_double = False
            j += 1
            continue
        if ch == "\\" and j + 1 < n:
            j += 2
            at_word_start = False
            continue
        if ch == "'":
            in_single = True
            at_word_start = False
        elif ch == '"':
            in_double = True
            at_word_start = False
        elif ch == "#" and at_word_start:
            nl = text.find("\n", j)
            if nl == -1:
                break
            j = nl
            at_word_start = True
            continue
        elif ch == "(":
            depth += 1
            at_word_start = True
        elif ch == ")":
            depth -= 1
            at_word_start = False
            if depth == 0:
                return text[start:j], j + 1
        else:
            at_word_start = ch in " \t\r\n;&|()<>"
        j += 1
    return text[start:], n


def _extract_backtick_sub(text: str, start: int) -> tuple[str, int]:
    """Return (inner_text, next_index) up to the matching unescaped backtick."""
    j = start
    n = len(text)
    while j < n:
        ch = text[j]
        if ch == "\\" and j + 1 < n:
            j += 2
            continue
        if ch == "`":
            return text[start:j], j + 1
        j += 1
    return text[start:], n


def _parse_heredoc_delim(text: str, start: int) -> Optional[tuple[str, bool, bool, int]]:
    """Parse <<[-]DELIM starting after '<<'. Returns (delim, strip_tabs, is_quoted, next_idx)."""
    n = len(text)
    j = start
    strip_tabs = False
    if j < n and text[j] == "-":
        strip_tabs = True
        j += 1
    while j < n and text[j] in " \t":
        j += 1
    chars: list[str] = []
    is_quoted = False
    while j < n and text[j] not in " \t\r\n;|&()<>":
        ch = text[j]
        if ch == "'" :
            is_quoted = True
            j += 1
            while j < n and text[j] != "'":
                chars.append(text[j])
                j += 1
            if j < n:
                j += 1
            continue
        if ch == '"':
            is_quoted = True
            j += 1
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n and text[j + 1] in ('"', "\\", "$", "`", "\n"):
                    j += 1
                chars.append(text[j])
                j += 1
            if j < n:
                j += 1
            continue
        if ch == "\\" and j + 1 < n:
            is_quoted = True
            chars.append(text[j + 1])
            j += 2
            continue
        chars.append(ch)
        j += 1
    if not chars:
        return None
    return "".join(chars), strip_tabs, is_quoted, j


def _scan_unquoted_heredoc_subs(body: str) -> list[str]:
    """Scan $(...) and `...` in an unquoted heredoc body (quotes stay literal there)."""
    found: list[str] = []
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and body[i + 1] == "(":
            inner, i = _extract_paren_sub(body, i + 2)
            if inner.strip():
                found.append(inner)
            continue
        if ch == "`":
            inner, i = _extract_backtick_sub(body, i + 1)
            if inner.strip():
                found.append(inner)
            continue
        i += 1
    return found


def substitutions(text: str) -> list:
    """Inner text of $(...), <(...), >(...) and backtick substitutions.

    Skips single-quoted strings, shell '#' comments, and quoted heredoc bodies,
    while preserving substitutions inside double quotes and unquoted heredoc bodies.
    """
    found: list[str] = []
    pending_heredocs: list[tuple[str, bool, bool]] = []
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    at_word_start = True
    while i < n:
        ch = text[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "$" and i + 1 < n and text[i + 1] == "(":
                inner, i = _extract_paren_sub(text, i + 2)
                if inner.strip():
                    found.append(inner)
                continue
            if ch == "`":
                inner, i = _extract_backtick_sub(text, i + 1)
                if inner.strip():
                    found.append(inner)
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            at_word_start = False
            continue
        if ch == "'":
            in_single = True
            at_word_start = False
            i += 1
            continue
        if ch == '"':
            in_double = True
            at_word_start = False
            i += 1
            continue
        if ch == "#" and at_word_start:
            nl = text.find("\n", i)
            if nl == -1:
                break
            i = nl
            continue
        if ch == "<" and i + 1 < n and text[i + 1] == "<":
            if i + 2 < n and text[i + 2] == "<":
                i += 3
                at_word_start = True
                continue
            parsed = _parse_heredoc_delim(text, i + 2)
            if parsed is not None:
                delim, strip_tabs, is_quoted, i = parsed
                pending_heredocs.append((delim, strip_tabs, is_quoted))
                at_word_start = True
                continue
            i += 2
            at_word_start = True
            continue
        if ch == "\n":
            i += 1
            at_word_start = True
            if pending_heredocs:
                for delim, strip_tabs, is_quoted in pending_heredocs:
                    body_chunks: list[str] = []
                    while i < n:
                        nl = text.find("\n", i)
                        if nl == -1:
                            line = text[i:]
                            next_i = n
                        else:
                            line = text[i:nl]
                            next_i = nl + 1
                        cmp_line = line.rstrip("\r")
                        if strip_tabs:
                            cmp_line = cmp_line.lstrip("\t")
                        i = next_i
                        if cmp_line == delim:
                            break
                        body_chunks.append(line + ("\n" if nl != -1 else ""))
                    if not is_quoted and body_chunks:
                        found.extend(_scan_unquoted_heredoc_subs("".join(body_chunks)))
                pending_heredocs.clear()
            continue
        if ch in "$<>" and i + 1 < n and text[i + 1] == "(":
            inner, i = _extract_paren_sub(text, i + 2)
            if inner.strip():
                found.append(inner)
            at_word_start = False
            continue
        if ch == "`":
            inner, i = _extract_backtick_sub(text, i + 1)
            if inner.strip():
                found.append(inner)
            at_word_start = False
            continue
        at_word_start = ch in " \t\r;&|()<>"
        i += 1
    return found


def _is_punct(token: str) -> bool:
    return bool(token) and all(c in PUNCT for c in token)


def _is_redirect(token: str) -> bool:
    return set(token) <= set("<>&") and ("<" in token or ">" in token)


def segments(tokens: list, bodies: Optional[list] = None) -> list:
    """Split tokens into simple commands. `bodies` holds the heredocs that were taken out."""
    out, bodies = [], bodies or []
    current, piped = Segment([]), False
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if _is_punct(token) and _is_redirect(token):
            target = tokens[i + 1] if i + 1 < len(tokens) else None
            heredoc = HEREDOC_TOKEN_RE.match(target or "")
            if token == "<<" and heredoc and int(heredoc.group(1)) < len(bodies):
                current.stdin_text, current.heredoc = bodies[int(heredoc.group(1))], True
            elif token == "<<<" and target:
                current.stdin_text = target
            elif token == "<" and target:
                current.stdin_file = target
            elif ">" in token and target and not token.endswith(">&"):
                current.outputs.append((target, ">>" in token))
            if current.argv and current.argv[-1].isdigit():
                current.argv.pop()
            i += 2
            continue
        if _is_punct(token):
            if current.argv or current.stdin_text is not None:
                current.piped, piped = piped, False
                out.append(current)
            if "|" in token and "||" not in token:
                piped = True
            elif token.strip("()\n"):
                piped = False
            current = Segment([])
            i += 1
            continue
        current.argv.append(token)
        i += 1
    if current.argv or current.stdin_text is not None:
        current.piped = piped
        out.append(current)
    return out


def _flag_value(args: list, names: set) -> tuple:
    """Return (present, value) for the last occurrence of any flag in names."""
    present, value = False, None
    for i, arg in enumerate(args):
        if arg in names:
            present, value = True, args[i + 1] if i + 1 < len(args) else None
        elif "=" in arg and arg.split("=", 1)[0] in names:
            present, value = True, arg.split("=", 1)[1]
    return present, value


def _positionals(args: list, value_flags: set) -> list:
    out, skip = [], False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg in value_flags:
            skip = True
            continue
        if arg.startswith("-"):
            continue
        out.append(arg)
    return out


class ShellAnalyzer:
    def __init__(self, cfg: GuardConfig, ctx: ShellContext, depth: int = 0,
                 variables: Optional[dict] = None, root_text: str = "",
                 active_scripts: Optional[frozenset] = None):
        self.cfg, self.ctx, self.depth = cfg, ctx, depth
        self.vars = dict(variables or {})
        self.root_text = root_text
        self.active_scripts = active_scripts if active_scripts is not None else frozenset()
        self.cwds = [ctx.cwd]     # where relative paths may resolve, most likely first
        self.created = {}         # files this command writes: path -> text, None if unknown
        self.current = Segment([])
        self.stdin_known = False
        self.stdin_used = False
        self.output_runs = False  # a later stage runs what an earlier one prints

    def child(self, variables: dict, active_scripts: Optional[frozenset] = None) -> "ShellAnalyzer":
        child = ShellAnalyzer(
            self.cfg,
            self.ctx,
            self.depth + 1,
            variables,
            self.root_text,
            self.active_scripts if active_scripts is None else active_scripts,
        )
        child.cwds, child.created, child.output_runs = list(self.cwds), self.created, self.output_runs
        return child

    # ---- entry -------------------------------------------------------------
    def analyze(self, text: str) -> Optional[str]:
        if self.depth > self.ctx.max_depth:
            return "command nesting is too deep to analyze"
        text = text.replace("\\\n", " ")
        if not self.root_text:
            self.root_text = text
        for inner in substitutions(text):
            reason = self.child(self.vars).analyze(inner)
            if reason:
                return reason
        # Expansions in unquoted heredoc bodies were analyzed above. The bodies
        # themselves are judged by the command that reads them.
        text, bodies = split_heredocs(text, _parse_heredoc_delim)
        try:
            tokens = tokenize(text)
        except ValueError:
            whole = "\n".join([text] + bodies)
            if GUARDED_WORDS.search(whole) or mention_scan(whole, self.cfg):
                return "could not parse a command that mentions a guarded tool or profile"
            return None
        parts = segments(tokens, bodies)
        self.output_runs = self.output_runs or any(self.runs_stdin(p) for p in parts if p.piped)
        previous = None
        for part in parts:
            known = True
            if part.piped and part.stdin_file is None and part.stdin_text is None and previous is not None:
                part.stdin_text, known = previous, previous is not UNKNOWN_TEXT
            reason = self.run_segment(part, known)
            if reason:
                return reason
            previous = self.output_text(part, known)
            self.note_outputs(part, previous)
        return None

    # ---- data flow between segments ----------------------------------------
    def run_segment(self, part: Segment, known: bool) -> Optional[str]:
        self.current, self.stdin_known, self.stdin_used = part, known, False
        reason = self.segment(list(part.argv), part.stdin_file)
        if reason or not part.heredoc or self.stdin_used:
            return reason
        if self.program(part.argv) in DATA_READERS:
            return None
        # An unknown consumer may run the body (ssh, docker exec): read it as shell.
        return self.child(self.vars).analyze(part.stdin_text)

    @staticmethod
    def program(argv: list) -> str:
        """The program of a simple command, past assignments, keywords and plain prefixes."""
        for i, arg in enumerate(argv):
            word = os.path.basename(arg)
            if not (ASSIGN_RE.match(arg) or word in SHELL_KEYWORDS | SIMPLE_PREFIXES | {"sudo", "env", "doas"}
                    or (i and arg.startswith("-"))):
                return word
        return ""

    @staticmethod
    def runs_stdin(part: Segment) -> bool:
        words = {os.path.basename(a) for a in part.argv}
        return any(w in SHELLS or INTERPRETER_RE.match(w) or w in {"xargs", "eval", "source", "parallel"}
                   for w in words)

    def output_text(self, part: Segment, known: bool) -> str:
        """Text a segment writes to stdout, or UNKNOWN_TEXT."""
        prog = self.program(part.argv)
        args = [a for a in part.argv[1:] if not a.startswith("-")]
        if prog in ("echo", "printf"):
            text = " ".join(args)
            return UNKNOWN_TEXT if "$" in text else text.replace("\\n", "\n")
        if prog not in TEXT_FILTERS or prog != os.path.basename(part.argv[0]):
            return UNKNOWN_TEXT
        found = []
        if part.stdin_text is not None:
            if not known:
                return UNKNOWN_TEXT
            found.append(part.stdin_text)
        files = ([part.stdin_file] if part.stdin_file else []) + ([] if prog == "tee" else args)
        for name in files:
            content = self.read_file(name, self.vars)[1]
            if content is not None:
                found.append(content)
            elif prog == "cat":
                return UNKNOWN_TEXT
        return "\n".join(found) if found else UNKNOWN_TEXT

    def note_outputs(self, part: Segment, text: str) -> None:
        """Remember files this command writes, so running one scans what was written."""
        content = None if text is UNKNOWN_TEXT else text
        outputs = list(part.outputs)
        if self.program(part.argv) == "tee":
            appends = any(a in ("-a", "--append") for a in part.argv)
            names = part.argv[[os.path.basename(a) for a in part.argv].index("tee") + 1:]
            outputs += [(a, appends) for a in names if not a.startswith("-")]
        for name, append in outputs:
            paths = self.paths(name, self.vars)
            if not paths:
                continue
            new = content
            if append:
                before = self.read_file(name, self.vars)[1]
                exists = str(paths[0]) in self.created or paths[0].exists()
                new = None if content is None or (exists and before is None) else (before or "") + content
            self.created[str(paths[0])] = new
        if part.argv[:1] == ["cd"] and len(part.argv) > 1:
            target = self.paths(part.argv[-1], self.vars)
            if target:
                self.cwds = ([target[0]] + [c for c in self.cwds if c != target[0]])[:8]

    def unknown_code_reason(self) -> Optional[str]:
        """Code this command runs but the guard cannot read: judge the whole command text."""
        reason = mention_scan(self.root_text, self.cfg) or obfuscation_reason(self.root_text, "", self.cfg)
        return f"runs code the guard cannot read, and the command {reason}" if reason else None

    def stdin_code(self, lang: str, env: dict, assigns: dict) -> Optional[str]:
        """The program itself comes from stdin."""
        self.stdin_used = True
        text = self.current.stdin_text
        if not self.stdin_known:
            return self.unknown_code_reason()
        if lang == "shell":
            reason = self.child(env).analyze(text) or self.code_reason(text, lang)
        else:
            reason = self.profile_reason([], assigns, env) or self.code_reason(text, lang)
        return f"code on stdin: {reason}" if reason else None

    def code_reason(self, code: str, lang: str) -> Optional[str]:
        """Word checks for the text of a program."""
        words, names = python_views(code) if lang == "python" and not self.output_runs else (code, code)
        reason = self.http_sql(names)
        if not reason and CLOUD_TOOL_RE.search(names):
            reason = profile_scan(names, self.cfg) or cloud_write_scan(words, self.cfg)
        return reason or obfuscation_reason(words, f"{code}\n{self.root_text}", self.cfg)

    # ---- helpers -----------------------------------------------------------
    def resolve(self, value: Optional[str], env: dict) -> Optional[str]:
        """Resolve a literal or $VAR value. None means unresolvable."""
        if value is None:
            return None
        for _ in range(3):
            match = VAR_RE.match(value)
            if not match:
                break
            name = match.group(1)
            value = env.get(name, self.ctx.env.get(name))
            if value is None:
                return None
        if "$" in value or "`" in value:
            return None
        return value

    def effective_profile(self, raw: object, env: dict) -> Optional[str]:
        if isinstance(raw, str):
            return self.resolve(raw, env)
        for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
            if name in env:
                return self.resolve(env[name], env)
            if self.ctx.env.get(name):
                return self.ctx.env[name]
        return "default"

    def profile_reason(self, argv: list, assigns: dict, env: dict) -> Optional[str]:
        """Admin or unresolvable profile selected for a non-aws command."""
        candidates = [assigns[k] for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE") if k in assigns]
        present, value = _flag_value(argv, {"--profile"})
        if present:
            candidates.append(value)
        for raw in candidates:
            profile = self.resolve(raw, env)
            if profile is None or self.cfg.strict or profile in self.cfg.admin_aws_profiles:
                return f"selects {'an unresolvable' if profile is None else 'the admin'} AWS profile"
        return None

    def trusted_readonly(self, raw: str) -> bool:
        path = Path(raw)
        if not path.is_absolute():
            return False
        try:
            resolved = path.resolve(strict=True)
            if str(resolved) not in self.cfg.readonly_commands or not resolved.is_file():
                return False
            return all(not os.access(p, os.W_OK) for p in (resolved, *resolved.parents))
        except OSError:
            return False

    def wrapper_reason(self, assigns: dict, argv: list) -> Optional[str]:
        text = " ".join([f"{k}={v}" for k, v in assigns.items()] + argv + [self.root_text])
        if argv and (INTERPRETER_RE.match(os.path.basename(argv[0])) or os.path.basename(argv[0]) in SHELLS) and obfuscation_reason(self.root_text, "", self.cfg):
            return obfuscation_reason(self.root_text, "", self.cfg)
        if not CLOUD_TOOL_RE.search(" ".join(argv)) and not OBFUSCATION_RE.search(" ".join(argv)):
            return None
        reason = mention_scan(text, self.cfg) or obfuscation_reason(text, "", self.cfg)
        return f"wrapper command {reason}" if reason else None

    def paths(self, raw: Optional[str], env: dict) -> list:
        """Places a path may point to: the tracked directory first, then the others."""
        if not raw:
            return []

        def value(match):
            name = match.group(1) or match.group(2)
            found = env.get(name, self.ctx.env.get(name))
            return match.group(0) if found is None else found
        for _ in range(3):
            raw = VAR_PART_RE.sub(value, raw)
        if "$" in raw or "`" in raw:
            return []
        path = Path(os.path.expanduser(raw))
        bases = [Path("/")] if path.is_absolute() else self.cwds
        return [Path(os.path.normpath(base / path)) for base in bases]

    def read_file(self, raw: Optional[str], env: dict) -> tuple:
        """Return (path, text). Text is None when the file is missing, unreadable or unknown."""
        candidates = self.paths(raw, env)
        for path in candidates:
            if str(path) in self.created:
                return path, self.created[str(path)]
            try:
                if not path.is_file():
                    continue
                if path.stat().st_size > MAX_SCRIPT_BYTES:
                    return path, None
                data = path.read_bytes()
            except OSError:
                return path, None
            return path, None if b"\0" in data[:8192] else data.decode("utf-8", errors="replace")
        return (candidates[0] if candidates else None), None

    # ---- segments ----------------------------------------------------------
    def segment(self, argv: list, stdin_file: Optional[str]) -> Optional[str]:
        argv = [a for a in argv if a != "$"]
        while argv and argv[0] in SHELL_KEYWORDS:
            argv = argv[1:]
        assigns = {}
        while argv and ASSIGN_RE.match(argv[0]):
            key, value = ASSIGN_RE.match(argv[0]).groups()
            assigns[key] = value
            argv = argv[1:]
        if argv and os.path.basename(argv[0]) in ("export", "declare", "typeset", "local", "readonly"):
            for arg in argv[1:]:
                match = ASSIGN_RE.match(arg)
                if match:
                    assigns[match.group(1)] = match.group(2)
            argv = []
        if argv and os.path.basename(argv[0]) == "unset":
            for name in argv[1:]:
                self.vars.pop(name, None)
            return None
        if not argv:
            self.vars.update(assigns)
            return self.profile_reason([], assigns, self.vars)
        env = {**self.vars, **assigns}
        return self.command(argv, env, assigns, stdin_file, wrapped=False)

    def command(self, argv: list, env: dict, assigns: dict, stdin_file: Optional[str],
                wrapped: bool) -> Optional[str]:
        if not argv:
            return None
        prog = os.path.basename(argv[0])
        args = argv[1:]
        if prog in {'prod-write-approve', 'eos-prod-guard-approve',
                    'eos-prod-guard-install', 'eos-prod-guard-server'}:
            raise HumanOnlyInvocation(prog)
        shell_command = any(a.startswith('-') and not a.startswith('--') and 'c' in a[1:] for a in args)
        shell_script = bool(_positionals(args, {'--rcfile', '--init-file'}))
        interactive_shell = prog in SHELLS and not shell_command and not shell_script and not stdin_file
        if interactive_shell and self.ctx.tty:
            raise InteractiveShellDenied('bare interactive shell with tty')
        query_flags = ({'-c', '-f', '--command', '--file'} if prog == 'psql' else
                       {'-e', '--execute'} if prog == 'mysql' else
                       {'-q', '--query', '--queries-file'} if prog in {'clickhouse', 'clickhouse-client'} else
                       {'-c', '-e', '--eval', '-m'})
        one_shot = any(a in query_flags or any(
            a.startswith(flag + '=') if flag.startswith('--') else
            a.startswith(flag) and len(a) > len(flag)
            for flag in query_flags) for a in args)
        ssh_positionals = _positionals(args, {'-b', '-c', '-D', '-E', '-e', '-F', '-I', '-i', '-J', '-L', '-l', '-m', '-O', '-o', '-p', '-Q', '-R', '-S', '-W', '-w'})
        interactive = (interactive_shell or (prog == 'ssh' and len(ssh_positionals) <= 1)
                       or (INTERPRETER_RE.match(prog) and ('-i' in args or (not one_shot and not shell_script)))
                       or (prog in {'psql', 'mysql', 'clickhouse', 'clickhouse-client'} and not one_shot and not stdin_file))
        if interactive and self.cfg.has_prod_marker(' '.join(argv + list(env.values()))):
            return 'interactive session on production permits later unhooked input'
        if self.trusted_readonly(argv[0]):
            return None
        if INTERPRETER_RE.match(prog) and args and self.trusted_readonly(args[0]):
            return None

        if prog == "env":
            return self.env_wrapper(args, env, assigns, stdin_file)
        if prog in ("sudo", "doas"):
            rest = self.skip_flags(args, {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"})
            inner = {}
            while rest and ASSIGN_RE.match(rest[0]):
                key, value = ASSIGN_RE.match(rest[0]).groups()
                inner[key] = value
                rest = rest[1:]
            return self.command(rest, {**env, **inner}, {**assigns, **inner}, stdin_file, wrapped=True)
        if prog in SIMPLE_PREFIXES:
            rest = self.skip_flags(args, PREFIX_VALUE_FLAGS.get(prog, set()))
            return self.command(rest, env, assigns, stdin_file, wrapped)
        if prog == "timeout":
            rest = self.skip_flags(args, {"-s", "--signal", "-k", "--kill-after"})
            return self.command(rest[1:], env, assigns, stdin_file, wrapped)
        if prog == "xargs":
            rest = self.skip_flags(args, {"-I", "-n", "-P", "-L", "-d", "-s", "-E", "-a"})
            return self.command(rest, env, assigns, None, wrapped=True) if rest else None
        if prog == "watch":
            rest = self.skip_flags(args, {"-n", "--interval"})
            return self.child(env).analyze(" ".join(rest)) or self.wrapper_reason(assigns, argv)
        if prog == "eval":
            return self.child(env).analyze(" ".join(args)) or self.wrapper_reason(assigns, argv)

        if prog in {"gcloud", "gsutil", "az", "aws-mcp"}:
            return f"{prog} invocation requires approval"
        if prog == "aws":
            return self.aws(args, env)
        if INTERPRETER_RE.match(prog) and args[:2] == ["-m", "awscli"]:
            return self.aws(args[2:], env)
        reason = self.profile_reason([], {k: env[k] for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE") if k in env}, env)
        if reason:
            return reason
        if prog in ("curl", "wget", "http", "https"):
            return self.http_sql(" ".join(args))
        if prog == "kubectl":
            return self.kubectl(args, env, assigns)
        if prog in ("terraform", "tofu", "terragrunt"):
            return self.terraform(prog, args)
        if prog == "helm":
            pos = _positionals(args, HELM_VALUE_FLAGS)
            return f"helm {pos[0]} changes a release" if pos and pos[0] in HELM_WRITE else None
        if prog == "argocd":
            return self.argocd(args)
        if prog in ("psql", "clickhouse", "clickhouse-client"):
            return self.sql(prog, args, env, assigns)
        if prog in SHELLS:
            return self.shell(args, env, assigns, stdin_file, argv)
        if prog in ("source", "."):
            return self.script(args[0] if args else None, env, assigns, argv, "shell")
        if INTERPRETER_RE.match(prog):
            return self.interpreter(args, env, assigns, stdin_file, argv)
        if prog in RUNNERS:
            return self.runner(prog, args, env, assigns, argv)
        if "/" in argv[0]:
            return self.script(argv[0], env, assigns, argv, None)
        found = shutil.which(argv[0], path=self.ctx.env.get("PATH"))
        if found and self.is_user_script(Path(found)):
            return self.script(found, env, assigns, argv, None)
        if wrapped:
            reason = self.wrapper_reason(assigns, argv)
            if reason:
                return reason
        return self.profile_reason(argv, assigns, env)

    @staticmethod
    def skip_flags(args: list, value_flags: set) -> list:
        i = 0
        while i < len(args) and args[i].startswith("-") and args[i] != "-":
            if args[i] == "--":
                return args[i + 1:]
            i += 2 if args[i] in value_flags else 1
        return args[i:]

    def is_user_script(self, path: Path) -> bool:
        try:
            resolved = path.resolve()
            if self.ctx.home not in resolved.parents:
                return False
            with open(resolved, "rb") as handle:
                return handle.read(2) == b"#!"
        except OSError:
            return False

    def env_wrapper(self, args: list, env: dict, assigns: dict, stdin_file) -> Optional[str]:
        env, assigns = dict(env), dict(assigns)
        i = 0
        while i < len(args):
            arg = args[i]
            if arg in ("-u", "--unset", "-C", "--chdir"):
                i += 2
                continue
            if arg in ("-S", "--split-string") and i + 1 < len(args):
                return self.child(env).analyze(" ".join(args[i + 1:])) or self.wrapper_reason(assigns, args)
            if arg.startswith("-"):
                i += 1
                continue
            match = ASSIGN_RE.match(arg)
            if match:
                env[match.group(1)] = assigns[match.group(1)] = match.group(2)
                i += 1
                continue
            break
        rest = args[i:]
        if not rest:
            return self.profile_reason([], assigns, env)
        return self.command(rest, env, assigns, stdin_file, wrapped=True)

    # ---- tools -------------------------------------------------------------
    def aws(self, args: list, env: dict) -> Optional[str]:
        call = parse_aws(args)
        if call.kind == "local":
            return None
        if call.kind == "mint_always":
            return f"aws {call.desc} mints credentials for a role named in the command"
        profile = self.effective_profile(call.profile, env)
        label = "an unresolvable profile variable" if profile is None else f"profile {profile}"
        if call.kind == "mint":
            if self.cfg.profile_is_admin(profile):
                return f"aws {call.desc} mints credentials for admin or unlisted {label}"
            return None
        if call.kind == "read":
            if self.cfg.profile_is_admin(profile):
                return f"aws {call.desc} uses admin or unlisted {label}"
            return None
        if call.kind == "unknown":
            return f"aws command could not be classified ({call.desc}); treated as a write"
        return f"aws {call.desc} is a write operation ({label})"

    def kubectl(self, args: list, env: dict, assigns: dict) -> Optional[str]:
        pos = _positionals(args, KUBECTL_VALUE_FLAGS)
        if not pos or pos[0] == "config" or pos[0] not in KUBECTL_WRITE:
            return None
        if pos[0] == "rollout" and len(pos) > 1 and pos[1] in KUBECTL_ROLLOUT_READ:
            return None
        if self.kube_is_prod(args, env, assigns):
            return f"kubectl {pos[0]} on a production or unknown cluster"
        return None

    def kube_is_prod(self, args: list, env: dict, assigns: dict) -> bool:
        if self.cfg.strict or self.cfg.has_prod_marker(" ".join(args)):
            return True
        has_context, context = _flag_value(args, {"--context"})
        if has_context:
            return self.cfg.kube_context_is_prod(self.resolve(context, env))
        has_kubeconfig, _ = _flag_value(args, {"--kubeconfig"})
        if has_kubeconfig or "KUBECONFIG" in assigns or "KUBECONFIG" in self.vars:
            return True
        return self.cfg.kube_context_is_prod(self.ctx.current_kube_context())

    def terraform(self, prog: str, args: list) -> Optional[str]:
        pos = [a for a in args if not a.startswith("-")]
        if not pos:
            return None
        verb, sub = pos[0], pos[1] if len(pos) > 1 else None
        if verb in TF_WRITE or (verb == "state" and sub in TF_STATE_WRITE) or (
                verb == "workspace" and sub == "delete"):
            return f"{prog} {verb} changes infrastructure state"
        return None

    def argocd(self, args: list) -> Optional[str]:
        pos = _positionals(args, ARGO_VALUE_FLAGS)
        if len(pos) >= 2 and ((pos[0] == "app" and pos[1] in ARGO_APP_WRITE) or (
                pos[0] in ("cluster", "proj", "repo", "account") and pos[1] in ARGO_OTHER_WRITE)):
            return f"argocd {pos[0]} {pos[1]} changes a deployment"
        return None

    def literal_http_read(self, code: str) -> bool:
        """Recognize only standalone requests calls with entirely literal inputs."""
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False
        calls = []
        for node in tree.body:
            if isinstance(node, ast.Import) and all(a.name == "requests" and not a.asname for a in node.names):
                continue
            if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
                return False
            call = node.value
            if not (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "requests" and call.func.attr in {"get", "post"}):
                return False
            try:
                values = [ast.literal_eval(a) for a in call.args]
                values += [ast.literal_eval(k.value) for k in call.keywords]
            except (ValueError, TypeError):
                return False
            text = " ".join(str(v) for v in values)
            if not re.search(r"\bSELECT\b", unquote_plus(text), re.I) or self.http_sql(text):
                return False
            calls.append(call)
        return bool(calls)

    def http_sql(self, text: str) -> Optional[str]:
        """Classify literal SQL over HTTP without contacting an endpoint."""
        decoded = unquote_plus(text)
        urls = re.findall(r"https?://[^\s\"'<>]+", decoded)
        known_port = False
        for url in urls:
            try:
                known_port |= urlsplit(url).port in (8123, 8443)
            except ValueError:
                pass
        prod = self.cfg.strict or self.cfg.has_prod_marker(text)
        if not urls or not (known_port or prod):
            return None
        if SQL_WRITE.search(decoded):
            return "HTTP SQL write or DDL against a protected endpoint"
        # Dynamic, file-backed and otherwise opaque payloads fail closed in prod.
        if prod and ("$" in text or "@" in text or not re.search(r"\bSELECT\b", decoded, re.I)):
            return "unclassified HTTP SQL payload against production"
        return None

    def sql(self, prog: str, args: list, env: dict, assigns: dict) -> Optional[str]:
        text = " ".join(args + [f"{k}={v}" for k, v in assigns.items()])
        for i, arg in enumerate(args):
            if arg in SQL_FILE_FLAGS and i + 1 < len(args):
                _, content = self.read_file(args[i + 1], env)
                text += "\n" + (content or "UPDATE unreadable-file")
        prod = self.cfg.strict or self.cfg.has_prod_marker(text) or any(
            self.cfg.has_prod_marker(str(v)) for v in env.values())
        if prod and SQL_WRITE.search(text):
            return f"{prog} write or DDL against production"
        return None

    # ---- opaque programs ---------------------------------------------------
    def shell(self, args, env, assigns, stdin_file, argv) -> Optional[str]:
        i = 0
        while i < len(args):
            arg = args[i]
            if arg == "-c" or (arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]):
                inline = args[i + 1] if i + 1 < len(args) else ""
                return (self.child(env).analyze(inline)
                        or self.wrapper_reason(assigns, argv))
            if arg in ("-o", "+o", "--rcfile", "--init-file"):
                i += 2
                continue
            if arg == "-s":
                break
            if arg.startswith(("-", "+")):
                i += 1
                continue
            return self.script(arg, env, assigns, argv, "shell")
        if stdin_file:
            return self.script(stdin_file, env, assigns, argv, "shell")
        if self.current.stdin_text is not None:
            return self.stdin_code("shell", env, assigns)
        return self.wrapper_reason(assigns, argv)

    def interpreter(self, args, env, assigns, stdin_file, argv) -> Optional[str]:
        """Find the program an interpreter runs: inline code, a file, or stdin."""
        prog = next((os.path.basename(a) for a in argv if INTERPRETER_RE.match(os.path.basename(a))), "")
        lang = "python" if PYTHON_RE.match(prog) else re.sub(r"js$|[0-9.]+$", "", prog)
        code_flags = CODE_FLAGS.get(lang, DEFAULT_CODE_FLAGS)
        value_flags = VALUE_FLAGS.get(lang, {"-r", "--require", "-I"})
        i = 0
        while i < len(args):
            arg = args[i]
            if arg in ("-", "/dev/stdin"):
                break
            if arg == "--":
                if i + 1 < len(args):
                    return self.interpreter_file(args[i + 1], env, assigns, argv, lang)
                break
            if not arg.startswith("-"):
                return self.interpreter_file(arg, env, assigns, argv, lang)
            following = args[i + 1] if i + 1 < len(args) else ""
            if arg.startswith("--"):
                name, _, value = arg.partition("=")
                if name in code_flags:
                    return self.inline_code(value or following, assigns, argv)
                i += 2 if name in value_flags and not value else 1
                continue
            step = 1
            for at in range(1, len(arg)):  # a cluster of short options, such as -Ic or -ne
                flag, rest = "-" + arg[at], arg[at + 1:]
                if flag in code_flags:
                    return self.inline_code(rest or following, assigns, argv)
                if flag == "-m" and lang == "python":
                    self.stdin_used = True
                    return self.wrapper_reason(assigns, argv)
                if flag in value_flags:
                    step = 1 if rest else 2
                    break
            i += step
        if stdin_file:
            return self.interpreter_file(stdin_file, env, assigns, argv, lang)
        if self.current.stdin_text is not None:
            return self.stdin_code(lang, env, assigns)
        return self.wrapper_reason(assigns, argv)

    def interpreter_file(self, raw, env, assigns, argv, lang) -> Optional[str]:
        self.stdin_used = True  # stdin is input for the program, not the program
        return self.script(raw, env, assigns, argv, lang)

    def inline_code(self, code, assigns, argv) -> Optional[str]:
        self.stdin_used = True
        context = " ".join([f"{k}={v}" for k, v in assigns.items()] + [self.root_text])
        http_reason = self.http_sql(code)
        if http_reason:
            return http_reason
        if self.literal_http_read(code):
            return None
        reason = mention_scan(code, self.cfg) or obfuscation_reason(code, context, self.cfg)
        return f"inline script {reason}" if reason else self.wrapper_reason(assigns, argv)

    def runner(self, prog, args, env, assigns, argv) -> Optional[str]:
        reason = self.wrapper_reason(assigns, argv)
        if reason:
            return reason
        if prog in RUN_SUBCOMMAND_RUNNERS and args[:1] in (["run"], ["exec"]):
            rest = self.skip_flags(args[1:], {"--with", "--python", "-p"})
            if rest and rest[0].endswith(".py"):
                return self.interpreter_file(rest[0], env, assigns, argv, "python")
            return self.command(rest, env, assigns, None, wrapped=True)
        files = list(RUNNER_FILES.get(prog, ()))
        if prog in ("make", "gmake"):
            has_dir, directory = _flag_value(args, {"-C", "--directory"})
            has_file, makefile = _flag_value(args, {"-f", "--file", "--makefile"})
            base = directory if has_dir and directory else "."
            files = [makefile] if has_file and makefile else [os.path.join(base, f) for f in files]
        for name in files:
            path, content = self.read_file(name, env)
            if content is not None:
                reason = mention_scan(content, self.cfg)
                if reason:
                    return f"{prog} file {path.name} {reason}"
        return None

    def script(self, raw, env, assigns, argv, kind) -> Optional[str]:
        path, content = self.read_file(raw, env)
        if content is None:
            # A missing file may be one this command writes first in a way we cannot follow.
            writes = bool(self.created) or "<<" in self.root_text
            missing = path is None or str(path) in self.created or not path.exists()
            return self.wrapper_reason(assigns, argv) or (self.unknown_code_reason() if writes and missing else None)
        if path is not None and self.trusted_readonly(str(path)):
            return None
        resolved = None
        if path is not None:
            try:
                resolved = path.resolve()
            except OSError:
                resolved = path
        if resolved is not None and resolved in self.active_scripts:
            return self.profile_reason(argv, assigns, env)
        next_scripts = self.active_scripts | ({resolved} if resolved is not None else set())
        if kind == "shell" or (kind is None and self.looks_like_shell(path, content)):
            reason = self.child(env, active_scripts=next_scripts).analyze(content)
            if reason:
                return f"script {path.name}: {reason}"
        first = content.split("\n", 1)[0]
        python = kind == "python" or (kind is None and (path.suffix == ".py" or re.match(r"#!.*\bpython", first)))
        reason = self.code_reason(content, "python" if python else "other")
        return f"script {path.name} {reason}" if reason else None

    @staticmethod
    def looks_like_shell(path: Path, content: str) -> bool:
        if path.suffix in (".sh", ".bash", ".zsh"):
            return True
        first = content.split("\n", 1)[0]
        if first.startswith("#!"):
            return bool(re.search(r"\b(ba|z|da|k)?sh\b", first))
        return path.suffix == ""
