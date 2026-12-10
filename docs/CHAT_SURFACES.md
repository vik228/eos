# EOS Rules on Chat Surfaces

Coding agents read EOS rules from files that `install-agent-instructions`
symlinks into place. Chat surfaces (Claude chat, ChatGPT, Gemini app) keep
their settings in the cloud, so EOS reaches them in three layers.

| Layer | What it is | Where it lives | Reaches |
|---|---|---|---|
| Push core | Rules that hold without tools, plus a bootstrap line | The surface's saved instructions | Every platform and plan |
| Pull | Full current rules and chat skills | KB MCP tools `eos_rules` and `eos_skill` | Surfaces with the KB connector |
| Native skills | Chat edition of each skill in `chat/skills.txt` | The surface's skill library | Plans that support skills |

## Sources and render

- Core rules are the lines above the `chat-core-end` marker in
  `configs/agents/fragments/critical-rules.md`. Lines below it need tools and
  ship only through `eos_rules`.
- `configs/agents/chat/bootstrap.md` is the line that tells a chat to call
  `eos_rules` first.
- `configs/agents/chat/overlays/<skill>.json` replaces whole rule lines for the
  chat edition. Render fails if a `match` no longer finds exactly one line.
- `scripts/render-agent-instructions` also runs `scripts/render-chat-targets`,
  which writes `configs/agents/chat/generated/`. `--check` fails on drift.

## Staleness

Each generated file carries a sha of its own content (`eos-core-sha`,
`eos-rules-sha`, `eos-sha`). `eos_rules` reports the current shas.

- The core is checked at the start of every chat. On a mismatch the chat says
  the saved instructions are stale and follows `eos_rules`.
- A skill is checked when it loads. On a mismatch the chat says the copy is
  stale, calls `eos_skill`, and follows the current text for that chat.

## Setup per surface

After each render that changes `generated/`, update the surfaces whose sha
changed. The chat will also tell you.

- Claude chat: save `CORE.md` as memory preferences (ask Claude to replace the
  EOS core block), and upload `skills/<name>/SKILL.md` as a skill.
- ChatGPT: paste `CORE.md` into Personalization > Custom instructions. On
  Business, Enterprise or Edu, upload each skill under Plugins > Skills. On
  Plus, skills come through `eos_skill`.
- Gemini app: add each `gemini/part-N.txt` as its own entry in Instructions for Gemini (one long entry is refused). On a personal
  account, create each skill from its file on the web app or the Mac app.
  Work Google accounts cannot add custom MCP apps, so they get the core only.

Connect the KB MCP endpoint that matches the account: `/mcp/work` for work
accounts, `/mcp/personal` for personal ones. KB writes from a chat happen only
when the user asks for them.
