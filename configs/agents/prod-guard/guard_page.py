"""HTML for the phone approval page (stdlib only, no external assets).

Every piece of text from a request goes through `show`, which escapes HTML and
turns invisible and direction-changing characters into visible U+ codes. Code
is only coloured, never rewritten or reordered: folded lines are in the page
and open with a tap, and the exact signed call is always there as ASCII JSON.
"""
from __future__ import annotations

import html
import json
import re
import time
from typing import Optional

from guard_approval import canonical_input, clean_source, short_id
from guard_config import GuardConfig
from guard_summary import CODE_KEYS, call_parts, is_hidden, summarize

FOLD_ABOVE = 12  # shorter calls are shown whole
CARD_FACTS = 3
CARD_VALUE_CHARS = 60

CSS = """
:root{color-scheme:light dark;--bg:#f2f2f7;--card:#fff;--ink:#000;--mid:#6c6c70;--line:#e5e5ea;--hot:#c93400;--hotbg:#fff0e0;--btn:#000;--btnink:#fff;--good:#248a3d}
@media(prefers-color-scheme:dark){:root{--bg:#000;--card:#1c1c1e;--ink:#fff;--mid:#98989f;--line:#38383a;--hot:#ff9f0a;--hotbg:#3a2600;--btn:#fff;--btnink:#000;--good:#30d158}}
*{box-sizing:border-box;min-width:0;-webkit-tap-highlight-color:transparent}
[hidden]{display:none!important}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:400 17px/1.4 -apple-system,BlinkMacSystemFont,"SF Pro Text",Roboto,system-ui,sans-serif;letter-spacing:-.022em;-webkit-font-smoothing:antialiased;-webkit-text-size-adjust:100%}
main{min-height:100%;max-width:480px;margin:auto;display:flex;flex-direction:column;gap:16px;padding:16px 16px 0}
button{font:inherit;letter-spacing:inherit;color:inherit;cursor:pointer}
button:focus-visible,summary:focus-visible{outline:3px solid #0a84ff;outline-offset:2px}
.m,.ln{font-family:ui-monospace,"SF Mono",SFMono-Regular,"Roboto Mono",Menlo,monospace;letter-spacing:0}
.pass{color:#fff;border-radius:22px;padding:18px 20px 20px;background:linear-gradient(160deg,#48484d,#1f1f22 70%);box-shadow:0 12px 28px -12px rgb(0 0 0/.45),inset 0 1px 0 rgb(255 255 255/.16)}
.top{display:flex;justify-content:space-between;gap:12px;font-size:15px;font-weight:600;overflow-wrap:anywhere}
.top small{display:block;font-size:13px;font-weight:400;color:rgb(255 255 255/.72)}
.top time{font-size:20px;font-variant-numeric:tabular-nums}.top .r{text-align:right;flex:none}.low time{color:#ffb340}
.pass h1{font-size:28px;line-height:1.15;font-weight:700;letter-spacing:-.024em;margin:40px 0 0;overflow-wrap:anywhere}
.f{display:flex;flex-wrap:wrap;gap:14px 26px;margin-top:22px}
.f div>span{display:block;font-size:13px;color:rgb(255 255 255/.72)}.f b{font-size:17px;font-weight:600;overflow-wrap:anywhere}
.old{filter:saturate(0);opacity:.55;box-shadow:none}
.warn{display:flex;gap:12px;padding:0 6px;font-size:15px;color:var(--mid);overflow-wrap:anywhere}
.warn svg{flex:none;width:22px;height:22px;color:var(--hot);margin-top:-1px}.warn b{color:var(--ink);font-weight:600}
.warn p{margin:0 0 4px}.warn .x{color:var(--hot);font-weight:600}
.card{background:var(--card);border-radius:22px;overflow:hidden}
.stack{display:flex;flex-direction:column;gap:16px}
.code{padding:16px 0}
.ln{display:grid;grid-template-columns:44px 1fr;font-size:13px;line-height:1.75}
.ln::before{content:attr(data-n);color:var(--mid);opacity:.7;text-align:right;padding-right:12px;user-select:none;-webkit-user-select:none}
.ln code{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere;padding-right:18px;tab-size:4;direction:ltr;unicode-bidi:bidi-override}
.solo .ln{grid-template-columns:1fr;font-size:15px}.solo .ln::before{content:none}.solo .ln code{padding:0 20px}
.k,.c{color:var(--mid)}
mark{background:var(--hotbg);color:var(--hot);border-radius:5px;padding:2px 0;-webkit-box-decoration-break:clone;box-decoration-break:clone}
mark span{color:inherit}
.inv{background:var(--hot);color:var(--card)!important;border-radius:5px;padding:1px 5px;font-size:11px;margin:0 2px}
summary{list-style:none;cursor:pointer}summary::-webkit-details-marker{display:none}
.fold>summary{min-height:44px;display:flex;align-items:center;color:var(--mid);font-size:13px;padding-left:44px}
.fold[open]>summary{display:none}
.row{display:flex;align-items:center;justify-content:space-between;width:100%;min-height:54px;border:0;border-top:1px solid var(--line);background:none;padding:0 20px;font-size:17px;text-align:left}
.more>summary{display:flex;align-items:center;justify-content:space-between;min-height:54px;padding:0 20px}
.chev{width:8px;height:8px;border:solid var(--mid);border-width:0 2px 2px 0;transform:rotate(45deg);margin-top:-4px}
.more[open]>summary .chev{transform:rotate(-135deg);margin-top:4px}
dl{margin:0 20px;font-size:15px}dl div{padding:11px 0;border-top:1px solid var(--line)}
dt{font-size:13px;color:var(--mid)}dd{margin:1px 0 0;overflow-wrap:anywhere}
dd pre{margin:6px 0;white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;line-height:1.6;color:var(--mid)}
footer{position:sticky;bottom:0;margin:auto -16px 0;padding:22px 16px calc(20px + env(safe-area-inset-bottom,0px));background:linear-gradient(transparent,var(--bg) 22px)}
#go,.main{width:100%;height:58px;border:0;border-radius:29px;background:var(--btn);color:var(--btnink);font-size:18px;font-weight:600}
button:disabled{opacity:.5}
#status{margin:0 0 12px;text-align:center;font-size:15px;font-weight:600;overflow-wrap:anywhere}#status:empty{display:none}#status.bad{color:var(--hot)}
.end{text-align:center;padding:44px 20px 60px}.end svg{width:76px;height:76px;display:block;margin:0 auto 20px;color:var(--mid)}.good svg{color:var(--good)}
.end h2{font-size:28px;font-weight:700;letter-spacing:-.024em;line-height:1.15;margin:0 0 8px}.end p{margin:0 auto;max-width:19em;color:var(--mid)}
"""

ICONS = {
    "warn": '<path d="M12 3.8L2.6 20h18.8zM12 10v4.4M12 17.2v.05"/>',
    "good": '<circle cx="12" cy="12" r="10"/><path d="M7.5 12.5l3 3 6-6.5"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><path d="M12 6.5V12l3.5 2"/>',
    "dash": '<circle cx="12" cy="12" r="10"/><path d="M8 12h8"/>',
}
SYNTAX = {
    "sh": re.compile(r"(?P<s>'[^']*'|\"[^\"]*\")|(?P<k>(?:(?<=\s)|^)--?[A-Za-z][\w-]*|&&|\|\||<<|\\$)"),
    "py": re.compile(r"(?P<s>\"[^\"]*\"|'[^']*')|(?P<c>#.*)|(?P<k>\b(?:import|from|def|class|for|in|if|elif|else|return|"
                     r"yield|with|as|try|except|while|const|let|await)\b)"),
    "sql": re.compile(r"(?P<s>'[^']*')|(?P<c>--.*)|(?P<k>\b(?:select|from|where|and|or|join|on|into|values|set|limit)\b)", re.I),
    "json": re.compile(r"(?P<k>\"[^\"]*\"(?=\s*:))|(?P<s>\"[^\"]*\")"),
}
HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1")
HEREDOC_LANGS = ((re.compile(r"\b(?:python|pypy|node|ruby|perl)"), "py"), (re.compile(r"\b(?:psql|clickhouse)"), "sql"))


def icon(name: str) -> str:
    return ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
            f'stroke-linejoin="round" aria-hidden="true">{ICONS[name]}</svg>')


def show(text: object) -> str:
    """Escape for HTML, with invisible and direction-changing characters made visible."""
    return "".join(f'<span class="inv">U+{ord(ch):04X}</span>' if is_hidden(ch) else html.escape(ch) for ch in str(text))


def page(title: str, body: str) -> bytes:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1,viewport-fit=cover"><title>{html.escape(title)}</title>'
            f"<style>{CSS}</style></head><body><main>{body}</main></body></html>").encode("utf-8", "backslashreplace")


def end_state(kind: str, title: str, text: str, attrs: str = "") -> str:
    return (f'<div class="end {"good" if kind == "good" else ""}" {attrs}>{icon(kind)}<h2>{html.escape(title)}</h2>'
            f'<p id="endtext">{html.escape(text)}</p></div>')


# ---- the call --------------------------------------------------------------------
def paint(line: str, lang: str, marks: list) -> tuple:
    """(html, flagged). Colours one line; every character stays, in order."""
    style, hot = [""] * len(line), [False] * len(line)
    for match in SYNTAX[lang].finditer(line):
        style[match.start():match.end()] = [match.lastgroup] * (match.end() - match.start())
    for mark in marks:
        for match in mark.finditer(line):
            hot[match.start():match.end()] = [True] * (match.end() - match.start())
    out, i = [], 0
    while i < len(line):
        j = i
        while j < len(line) and hot[j] == hot[i]:
            j += 1
        spans, k = [], i
        while k < j:
            n = k
            while n < j and style[n] == style[k]:
                n += 1
            text = show(line[k:n])
            spans.append(f'<span class="{style[k]}">{text}</span>' if style[k] else text)
            k = n
        out.append(f"<mark>{''.join(spans)}</mark>" if hot[i] else "".join(spans))
        i = j
    return "".join(out), any(hot) or any(map(is_hidden, line))


def line_langs(lines: list, lang: str) -> list:
    """The language of each line, so a heredoc body is coloured as its own language."""
    if lang != "sh":
        return [lang] * len(lines)
    out, inner, delim = [], "sh", None
    for line in lines:
        if delim is not None and line.strip() == delim:
            delim = None
        out.append("sh" if delim is None else inner)
        start = HEREDOC_RE.search(line) if delim is None else None
        if start:
            delim = start.group(2)
            inner = next((name for pattern, name in HEREDOC_LANGS if pattern.search(line)), "sh")
    return out


def code_card(text: str, lang: str, marks: list) -> str:
    lines = text.split("\n")
    painted = [paint(line, name, marks) for line, name in zip(lines, line_langs(lines, lang))]
    rows = [f'<div class="ln" data-n="{i}"><code>{body or " "}</code></div>' for i, (body, _) in enumerate(painted, 1)]
    keep = [True] * len(lines)
    if len(lines) > FOLD_ABOVE:
        flagged = [i for i, (_, hot) in enumerate(painted) if hot]
        shown = {0, *flagged} if flagged else set(range(FOLD_ABOVE - 2))
        keep = [i in shown for i in range(len(lines))]
    out, folded, i = [], False, 0
    while i < len(rows):
        j = i
        while j < len(rows) and not keep[j]:
            j += 1
        if j - i > 1:
            out.append(f'<details class="fold"><summary>{j - i} hidden lines</summary>{"".join(rows[i:j])}</details>')
            folded, i = True, j
        else:
            out.append(rows[i])
            i += 1
    button = (f'<button class="row" id="all"><span>Show all {len(lines)} lines</span><span class="chev"></span></button>'
              if folded else "")
    return f'<div class="card"><div class="code{" solo" if len(lines) == 1 else ""}">{"".join(out)}</div>{button}</div>'


def exact_call(entry: dict) -> str:
    """The signed call as ASCII JSON: nothing in it can be invisible or reordered."""
    call = {"tool_name": entry["tool_name"], "tool_input": canonical_input(entry["tool_name"], entry.get("tool_input"))}
    return json.dumps(call, indent=2, sort_keys=True, ensure_ascii=True)


def _facts(facts: list) -> str:
    return "".join(f"<div><dt>{show(label)}</dt><dd>{value}</dd></div>" for label, value in facts)


def pass_card(entry: dict, summary, left: Optional[int]) -> tuple:
    """(html, facts that did not fit on the card)."""
    source = clean_source(entry.get("source"))
    card = [f for f in summary.facts if len(f[1]) <= CARD_VALUE_CHARS][:CARD_FACTS]
    rest = [f for f in summary.facts if f not in card]
    clock = "" if left is None else (f'<div class="r"><time id="left" data-left="{left}">{left // 60}:{left % 60:02d}'
                                     f"</time><small>left</small></div>")
    boxes = "".join(f"<div><span>{show(label)}</span><b>{show(value)}</b></div>" for label, value in card)
    return (f'<section class="pass{" old" if left is None else ""}" id="pass"><div class="top"><div>'
            f'{show(source.get("project", "Unknown project"))}<small>{show(source.get("agent", "Unknown agent"))}</small></div>'
            f'{clock}</div><h1>{show(summary.title)}</h1>{f"""<div class="f">{boxes}</div>""" if boxes else ""}</section>', rest)


def request_page(entry: dict, status: str, cfg: GuardConfig, ceremony: str) -> bytes:
    """The page for a request the server can still read: waiting, approved or expired."""
    summary = summarize(entry, cfg)
    left = max(0, int(entry["expires_at"] - time.time()))
    card, more = pass_card(entry, summary, None if status == "expired" else left)
    request = f'<span class="m">{short_id(entry["action_id"])}</span>'
    if status == "expired":
        return page("Request expired", card + end_state(
            "clock", "Request expired", "It did not run. Send it again to get a new request with a fresh timer.")
            + '<footer><p id="status" role="status"></p><button id="again" class="main">Send again</button></footer>'
            + '<script src="/static/approve.js"></script>')
    approved = end_state("good", "Approved", "Handing it to the agent...", f'id="approved"{"" if status == "approved" else " hidden"}')
    if status == "approved":
        return page("Approved", card + approved + f'<div class="card"><dl>{_facts([("Request", request)])}</dl></div>'
                    + '<script src="/static/approve.js"></script>')
    key, text, rest = call_parts(entry)
    cards = code_card(text, CODE_KEYS[key], summary.marks) if key else ""
    if rest not in ({}, None):
        cards += code_card(json.dumps(rest, indent=2, ensure_ascii=False, sort_keys=True), "json", summary.marks)
    source = clean_source(entry.get("source"))
    sender = " in ".join(show(source[k]) for k in ("agent", "project") if k in source) or "Unknown"
    if source.get("session"):
        sender += f", session {show(source['session'])}"
    details = [(label, show(value)) for label, value in more]
    if source.get("note"):
        details.append(("Agent's description, not verified", show(source["note"])))
    details += [("Sent by, not verified", sender), ("Tool", show(entry["tool_name"])), ("Request", request),
                ("Exact signed call", f'<pre class="m">{html.escape(exact_call(entry))}</pre>')]
    what = f"<b>{show(summary.what)}</b>" if not summary.certain else show(summary.what)
    warnings = "".join(f'<p class="x">{show(text)}</p>' for text in summary.warnings)
    body = f"""{card}<div id="why" class="warn">{icon("warn")}<div><p>{what}</p>
{warnings}<p>Flagged by the hook: {show(entry.get("reason", ""))}</p></div></div>
<div id="call" class="stack">{cards}</div>
<details class="card more"><summary>Details<span class="chev"></span></summary><dl>{_facts(details)}</dl></details>
{approved}<footer id="dock"><p id="status" role="status"></p>{ceremony}</footer>
<script src="/static/approve.js"></script>"""
    return page("Approve prod write", body)
