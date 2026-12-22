"""Plain-language summary of a pending call, worked out from the call itself.

The approval page shows this above the exact call. Nothing here decides
anything, and nothing the agent says about the call is used. When the call is
not a single command the guard knows, the summary says so instead of guessing.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass, field

from guard_approval import canonical_input
from guard_aws import GLOBAL_BOOL_FLAGS, GLOBAL_VALUE_FLAGS, MISSING, parse_aws
from guard_code import split_heredocs
from guard_config import GuardConfig
from guard_shell import (ARGO_APP_WRITE, ARGO_OTHER_WRITE, ARGO_VALUE_FLAGS, ASSIGN_RE, CLOUD_TOOL_RE, CODE_FLAGS,
                         DEFAULT_CODE_FLAGS, HELM_VALUE_FLAGS, HELM_WRITE, INTERPRETER_RE, KUBECTL_ROLLOUT_READ,
                         KUBECTL_VALUE_FLAGS, KUBECTL_WRITE, OBFUSCATION_RE, PYTHON_RE, SHELLS, SQL_FILE_FLAGS,
                         SQL_WRITE, TF_STATE_WRITE, TF_WRITE, UNRESOLVED_PROFILE_RE, VALUE_FLAGS, WRITE_WORD_RE,
                         _flag_value, _parse_heredoc_delim, _positionals, segments, tokenize)

SHELL_TOOLS = {"Bash", "bash", "shell", "exec_command", "local_shell"}
# Input fields that hold the program or query of a call, and how to colour them.
CODE_KEYS = {"command": "sh", "cmd": "sh", "cli_command": "sh", "code": "py", "script": "py", "query": "sql", "sql": "sql"}
OUTPUT_FILTERS = {"jq", "head", "tail", "grep", "wc", "sort"}
UNKNOWN = "The guard can't tell what this does."
FILE_NOT_SIGNED = "The file's contents are not shown here and are not part of what you approve."
# Characters that draw nothing or change how the text around them is drawn.
HIDDEN_CATEGORIES = {"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"}
BLANK_LETTERS = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0}


@dataclass
class Summary:
    title: str
    what: str
    certain: bool = True
    facts: list = field(default_factory=list)  # (label, value)
    marks: list = field(default_factory=list)  # regexes for the text that matters
    warnings: list = field(default_factory=list)


def is_hidden(ch: str) -> bool:
    if ch in "\n\t" or " " <= ch <= "~":
        return False
    code, category = ord(ch), unicodedata.category(ch)
    return (category in HIDDEN_CATEGORIES or category == "Zs" or code in BLANK_LETTERS
            or 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF)


def call_parts(entry: dict) -> tuple:
    """(field name, its text, every other argument) of the signed call."""
    tool_input = canonical_input(entry.get("tool_name", ""), entry.get("tool_input"))
    if isinstance(tool_input, dict):
        for key in CODE_KEYS:
            if isinstance(tool_input.get(key), str):
                return key, tool_input[key], {k: v for k, v in tool_input.items() if k != key}
    return "", "", tool_input


def summarize(entry: dict, cfg: GuardConfig) -> Summary:
    key, text, rest = call_parts(entry)
    tool = entry.get("tool_name", "")
    whole = text + "\n" + json.dumps(rest, ensure_ascii=False)
    if tool in SHELL_TOOLS:
        try:
            out = _command(text, cfg) if text else Summary("Command", UNKNOWN, False)
        except (ValueError, IndexError):  # unbalanced quotes and similar
            out = Summary("Shell command", UNKNOWN, False)
    else:
        server, _, name = tool[5:].partition("__") if tool.startswith("mcp__") else ("", "", tool)
        what = f"Calls a tool on the {server} server." if server else "Calls a tool."
        if key in ("query", "sql"):
            what += " The SQL can change data." if SQL_WRITE.search(text) else " It runs a query."
        out = Summary(name or tool, what)
        if isinstance(rest, dict):
            out.facts = [(_label(k), str(v)) for k, v in rest.items() if isinstance(v, (str, int, float))]
    if not out.certain:
        mentions = _mentions(whole, cfg)
        if mentions:
            out.facts.insert(0, ("Mentions", ", ".join(mentions)))
        if text.count("\n"):
            out.facts.append(("Length", f"{len(text.splitlines())} lines"))
    if isinstance(rest, dict) and tool in SHELL_TOOLS:
        if rest.get("run_in_background"):
            out.facts.append(("Runs in", "Background"))
        if rest.get("dangerouslyDisableSandbox"):
            out.warnings.append("Runs outside the sandbox.")
        extra = sorted(set(rest) - {"run_in_background", "dangerouslyDisableSandbox"})
        if extra:
            out.facts.append(("Also set", ", ".join(extra)))
    hidden = sum(is_hidden(ch) for ch in whole)
    if hidden:
        out.warnings.append(f"Has {hidden} hidden or unusual character{'s' if hidden > 1 else ''}, shown as U+ codes.")
    out.marks += _common_marks(cfg)
    return out


def _label(name: str) -> str:
    text = name.strip("-").replace("-", " ").replace("_", " ")
    return text[:1].upper() + text[1:]


def _names(cfg: GuardConfig) -> list:
    return sorted({*cfg.admin_aws_profiles, *cfg.prod_markers, *cfg.prod_kube_contexts} - {""}, key=len, reverse=True)


def _mentions(text: str, cfg: GuardConfig) -> list:
    lowered = text.lower()
    found = [name for name in _names(cfg) if name.lower() in lowered]
    return list(dict.fromkeys(found + CLOUD_TOOL_RE.findall(text)))[:6]


def _common_marks(cfg: GuardConfig) -> list:
    marks = [re.compile(f"(?:{WRITE_WORD_RE.pattern})[\\w-]*"), OBFUSCATION_RE, UNRESOLVED_PROFILE_RE]
    names = "|".join(re.escape(name) for name in _names(cfg))
    if names:
        marks.append(re.compile(f"(?:--?[a-z-]*(?:profile|context)[= ]+)?(?:{names})", re.I))
    return marks


# ---- shell commands ------------------------------------------------------------
def _command(text: str, cfg: GuardConfig) -> Summary:
    shell, bodies = split_heredocs(text, _parse_heredoc_delim)
    if re.search(r"\$\(|`|[<>]\(", shell):
        return Summary("Shell command", f"{UNKNOWN} It builds part of the command while it runs.", False)
    parts = segments(tokenize(shell.replace("\\\n", " ")), bodies)
    main, also = list(parts), []
    while len(main) > 1 and main[0].argv[:1] == ["cd"]:
        also.append(" ".join(main.pop(0).argv))
    while len(main) > 1 and main[-1].piped and main[-1].argv[:1] and main[-1].argv[0] in OUTPUT_FILTERS:
        also.append(" ".join(main.pop().argv))
    if len(main) != 1:
        programs = [os.path.basename(_strip_env(p.argv)[1][0]) for p in parts if _strip_env(p.argv)[1]]
        return Summary("Several commands", f"{UNKNOWN} It runs {len(parts)} commands, so read them all.", False,
                       [("Programs", ", ".join(dict.fromkeys(programs)))])
    env, argv = _strip_env(main[0].argv)
    if not argv:
        return Summary("Shell command", UNKNOWN, False)
    out = _program(os.path.basename(argv[0]), argv, env, main[0], cfg)
    if env:
        out.facts.append(("Environment", " ".join(f"{k}={v}" for k, v in env.items())))
    files = [target for part in parts for target, _ in part.outputs if target != "/dev/null"]
    if files:
        out.facts.append(("Writes file", ", ".join(files)))
    if also:
        out.facts.append(("Also runs", "; ".join(also)))
    return out


def _strip_env(argv: list) -> tuple:
    env, i = {}, 0
    while i < len(argv) and ASSIGN_RE.match(argv[i]):
        name, value = ASSIGN_RE.match(argv[i]).groups()
        env[name] = value
        i += 1
    return env, argv[i:]


def _program(prog: str, argv: list, env: dict, part, cfg: GuardConfig) -> Summary:
    args = argv[1:]
    if prog == "aws":
        return _aws(args, env, cfg)
    if prog == "kubectl":
        return _kubectl(args)
    if prog in ("terraform", "tofu"):
        pos = _positionals(args, set())
        writes = pos[:1] and (pos[0] in TF_WRITE or (pos[0] == "state" and pos[1:2] and pos[1] in TF_STATE_WRITE))
        return _tool(prog, pos, 2 if pos[:1] == ["state"] else 1, args, set(), writes, "Changes infrastructure")
    if prog == "helm":
        pos = _positionals(args, HELM_VALUE_FLAGS)
        return _tool(prog, pos, 1, args, HELM_VALUE_FLAGS, pos[:1] and pos[0] in HELM_WRITE, "Changes a Helm release")
    if prog == "argocd":
        pos = _positionals(args, ARGO_VALUE_FLAGS)
        writes = pos[1:2] and pos[1] in (ARGO_APP_WRITE if pos[0] == "app" else ARGO_OTHER_WRITE)
        return _tool(prog, pos, 2, args, ARGO_VALUE_FLAGS, writes, "Changes Argo CD")
    if prog.startswith("psql") or prog.startswith("clickhouse"):
        return _sql(prog, args, part)
    if INTERPRETER_RE.match(prog) or prog in SHELLS:
        return _script(prog, args, part)
    if "/" in argv[0]:
        return Summary(prog, f"Runs a program file. {FILE_NOT_SIGNED}", False,
                       [("File", argv[0]), *([("Arguments", " ".join(args))] if args else [])])
    return Summary(prog, UNKNOWN, False)


def _aws(args: list, env: dict, cfg: GuardConfig) -> Summary:
    call = parse_aws(args)
    what = {"write": "Writes to AWS", "read": "Reads from AWS", "mint": "Creates AWS credentials",
            "mint_always": "Creates AWS credentials", "local": "Runs a local AWS CLI command"}.get(call.kind)
    if what is None:
        return Summary("aws", f"{UNKNOWN} It is an AWS command with {call.desc}.", False)
    profile = env.get("AWS_PROFILE") if call.profile is MISSING else call.profile
    if not isinstance(profile, str) or not profile:
        what += ". The command does not name a profile."
    elif "$" in profile:
        what += " with a profile the guard can't resolve."
    else:
        what += f" using {profile}, {'an admin' if cfg.profile_is_admin(profile) else 'a read-only'} profile."
    params, shared, words, i = [], [], [], 0
    while i < len(args):
        flag, eq, value = args[i].partition("=")
        i += 1
        if not flag.startswith("--"):
            words.append(args[i - 1])
            continue
        values = [value] if eq else []
        single = flag in GLOBAL_VALUE_FLAGS
        if not eq and flag not in GLOBAL_BOOL_FLAGS:
            while i < len(args) and not args[i].startswith("--") and not (single and values):
                values.append(args[i])
                i += 1
        if flag in ("--profile", "--output", "--query", "--color", "--no-cli-pager"):
            continue
        target = shared if single or flag in GLOBAL_BOOL_FLAGS else params
        target.append((_label(flag), " ".join(values) or "yes"))
    if words[2:]:
        params.insert(0, ("Target", " ".join(words[2:])))
    title = " ".join(words[:2]) or "aws"
    mark = re.compile(r"\s+".join(re.escape(w) for w in words[:2])) if words else None
    return Summary(title, what, True, params + shared, [mark] if mark else [])


def _options(args: list, shown: set) -> list:
    """Every option as written, except the ones already shown on their own."""
    out, skip = [], False
    for i, arg in enumerate(args):
        if skip:
            skip = False
        elif arg.split("=", 1)[0] in shown:
            skip = "=" not in arg
        elif arg.startswith("-") and arg != "--":
            out.append(arg)
    return [("Options", " ".join(out))] if out else []


def _kubectl(args: list) -> Summary:
    inside = args[args.index("--") + 1:] if "--" in args else []
    args = args[:args.index("--")] if "--" in args else args
    pos = _positionals(args, KUBECTL_VALUE_FLAGS)
    if not pos:
        return Summary("kubectl", UNKNOWN, False)
    depth = 2 if pos[0] in ("rollout", "set", "config") else 1
    context, namespace = _flag_value(args, {"--context"})[1], _flag_value(args, {"-n", "--namespace"})[1]
    writes = pos[0] in KUBECTL_WRITE and not (pos[0] == "rollout" and pos[1:2] and pos[1] in KUBECTL_ROLLOUT_READ)
    where = f"the {context} cluster" if context else "the current cluster, which the command does not name"
    facts = [("Target", " ".join(pos[depth:]))] if pos[depth:] else []
    for label, value in (("File", _flag_value(args, {"-f", "--filename"})[1]), ("Namespace", namespace),
                         ("Context", context), ("Runs inside", " ".join(inside))):
        if value:
            facts.append((label, value))
    facts += _options(args, {"-f", "--filename", "-n", "--namespace", "--context"})
    title = "kubectl " + " ".join(pos[:depth])
    return Summary(title, f"{'Can change' if writes else 'Reads from'} {where}.", True, facts,
                   [re.compile(r"\s+".join(re.escape(w) for w in pos[:depth]))])


def _tool(prog: str, pos: list, depth: int, args: list, value_flags: set, writes, change: str) -> Summary:
    if not pos or not writes:
        return Summary(" ".join([prog, *pos[:depth]]), UNKNOWN, False)
    facts = [("Target", " ".join(pos[depth:]))] if pos[depth:] else []
    for flag in sorted(value_flags):
        value = _flag_value(args, {flag})[1]
        if value and "token" not in flag:
            facts.append((_label(flag) if flag != "-n" else "Namespace", value))
    return Summary(" ".join([prog, *pos[:depth]]), f"{change} with {prog} {' '.join(pos[:depth])}.", True,
                   facts + _options(args, value_flags))


def _sql(prog: str, args: list, part) -> Summary:
    text = " ".join(args) + " " + (part.stdin_text or "")
    file = _flag_value(args, SQL_FILE_FLAGS)[1] or part.stdin_file
    facts = [(label, value) for label, value in (
        ("Host", _flag_value(args, {"-h", "--host"})[1]), ("Database", _flag_value(args, {"-d", "--database", "--dbname"})[1]),
        ("SQL file", file)) if value]
    if file:
        return Summary(prog, f"Runs a SQL file. {FILE_NOT_SIGNED}", False, facts)
    if SQL_WRITE.search(text):
        return Summary(prog, "Runs SQL that can change data.", True, facts, [SQL_WRITE])
    return Summary(prog, "Runs SQL.", True, facts)


def _script(prog: str, args: list, part) -> Summary:
    lang = "python" if PYTHON_RE.match(prog) else prog
    title = f"{'Shell' if prog in SHELLS else lang[:1].upper() + lang[1:]} script"
    code_flags = CODE_FLAGS.get(lang, DEFAULT_CODE_FLAGS)
    inline = part.stdin_text is not None or any(a in code_flags or re.match(r"^-[a-zA-Z]*c$", a) for a in args)
    if inline:
        return Summary(title, f"{UNKNOWN} Read the code below.", False)
    if part.stdin_file:
        return Summary(title, f"Runs a file. {FILE_NOT_SIGNED}", False, [("File", part.stdin_file)])
    if "-m" in args[:-1]:
        return Summary(title, f"{UNKNOWN} It runs a module.", False, [("Module", args[args.index("-m") + 1])])
    pos = _positionals(args, VALUE_FLAGS.get(lang, set()))
    if not pos:
        return Summary(title, UNKNOWN, False)
    facts = [("File", pos[0])]
    after = args[args.index(pos[0]) + 1:]
    if after:
        facts.append(("Arguments", " ".join(after)))
    return Summary(title, f"Runs a file. {FILE_NOT_SIGNED}", False, facts)
