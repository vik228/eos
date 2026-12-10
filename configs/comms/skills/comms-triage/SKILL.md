---
name: comms-triage
description: Put untriaged threads into the asks or waiting lane with stakes, blocked and author rank. Never posts anywhere.
---

# comms-triage

Job: give every untriaged thread a lane and a rank input. Slice 1 has two lanes: `asks` and `waiting`. The decisions lane comes later; do not use it.

## Posting rule
You never post anywhere. Never reply, react, approve or merge for the user.

## Tools
Use the comms_* MCP tools. If they are not in your tool list, search for them once with ToolSearch: it waits for servers that are still connecting. If they are still missing, use `kb comms <verb> --json` with the arguments as one single-quoted JSON object (`--args-json '{...}'`). Never open the SQLite file.


## Files
Message text leaves you only through the comms tools, after their filter. Never write message text, digests or notes to a file, and never use the shell or a script to process message text. The only file you may write is the handoff file in your run directory. The runner checks this after the run: a file written anywhere else marks the run `violated`.

## Inputs
`comms_threads` with untriaged true. The run context may carry Jev lane hints per thread. Use them only as hints. You decide.

## Steps
For each untriaged thread, call `comms_triage_put` with:
- lane: `asks` when someone is waiting on the user, `waiting` when the user asked someone else. For a thread that needs nothing, pass `lane` as null explicitly (state becomes `info`, triaged). Leaving `lane` out means "do not change the lane", which is not what you want here.
- stakes_level (low, medium, high) and stakes_reason: one line covering two things, how hard it is to undo and how much breaks if it is wrong. A trivial config change can still be high stakes.
- blocked: true when someone is blocked on the user (asks) or the user is blocked (waiting).
- author_rank: a small integer for the author's role and weight, higher means more important. Use 0 when unknown.
- urgent: true only when someone is blocked now, or stakes are high and the thread is moving.

## Limits
Use stored thread text only. No external research here, and no guesses. If a thread is unclear, pick the lane with the lower cost of being wrong and say so in the stakes reason.
