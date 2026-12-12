---
name: comms-triage
description: Put untriaged threads into the asks, decisions or waiting lane with stakes, blocked and author rank, and record a guess for decisions items. Never posts anywhere.
---

# comms-triage

Job: give every untriaged thread a lane and a rank input. There are three lanes, each ranked on its own: `asks`, `decisions` and `waiting`.

## Posting rule
You never post anywhere. Never reply, react, approve or merge for the user.

## Tools
Use the comms_* MCP tools. If they are not in your tool list, search for them once with ToolSearch: it waits for servers that are still connecting. If they are still missing, use `kb comms <verb> --json` with the arguments as one single-quoted JSON object (`--args-json '{...}'`). Never open the SQLite file.


## Thread ids
A thread id is `<conversation_id>:<root_ts>` (root ts = the thread parent's ts, never a reply's). Never invent or reformat one: use the id the tools return.

## Files
Message text leaves you only through the comms tools, after their filter. Never write message text, digests or notes to a file, and never use the shell or a script to process message text. The only file you may write is the handoff file in your run directory. The runner checks this after the run: a file written anywhere else marks the run `violated`.

## Inputs
`comms_threads` with untriaged true. The run context may carry Jev lane hints per thread. Use them only as hints. You decide. `comms_case_search` for the case library (past decisions).

## Steps
For each untriaged thread, call `comms_triage_put` with:
- lane: `asks` when someone is waiting on the user; `waiting` when the user asked someone else, or handed the thread over and that person picked it up (set `owner`), or made their own commitment (set `waiting_trigger`, the event that makes it the user's turn); `decisions` when the thread is a discussion that conflicts with a recorded decision or has no decision recorded at all (see below). For a thread that needs nothing, pass `lane` as null explicitly (state becomes `info`, triaged). An ask addressed to someone else also gets lane null. Leaving `lane` out means "do not change the lane", which is not what you want here.
- Never use lane `asks` for a thread that is `waiting_on_other`.
- stakes_level (low, medium, high) and stakes_reason: one line covering two things, how hard it is to undo and how much breaks if it is wrong. A trivial config change can still be high stakes.
- blocked: true when someone is blocked on the user (asks) or the user is blocked (waiting).
- author_rank: a small integer for the author's role and weight, higher means more important. Use 0 when unknown.
- urgent: true only when someone is blocked now, or stakes are high and the thread is moving.

## Decisions lane
A thread goes in `decisions` when people are discussing a choice that the user's recorded decisions already cover (and the discussion conflicts with them) or that has no recorded decision at all. Rank in this lane is by stakes, so set `stakes_level` and `stakes_reason` with care.
1. Search the case library with `comms_case_search` (people, keywords, the topic words).
2. Compare only with the LATEST sub-decision of the matching case: the rows `comms_case_search` returns as latest. Never compare with an earlier row, and never with a superseded one.
3. Call `comms_triage_put` with `lane: decisions` and `conflicts_with`: the latest sub-decision id as `<case_id>#<n>` (for example `release-freeze#3`), or the literal `none` when no case covers the topic. The tool refuses a superseded id and names the latest one; retry with that.
4. An unconfirmed case is context only. It can be the `conflicts_with` target, but say so in the stakes reason.
5. A thread in an area the user delegated still enters this lane when stakes are high. Keep the owner in `owner` so the card names them. When stakes are not high, a delegated area does not need the user.
6. Low-ranked items are still triaged normally. Do not skip or down-rank a thread to keep the lane short: a sample of low-ranked items goes to the user's sitting, and that sampling is done by code, not by you.

## Guess
For every thread you put in `decisions`, when at least one case backs it, call `comms_guess_put` with `thread_id`, `predicted_call` (one line: what the user would probably say), `backing_cases` (existing case ids from the search) and `confidence` (0 to 1). Skip the guess when no case backs it. The guess is a prediction, not a decision, and it never goes into a draft or a post. Backing cases that are unconfirmed are allowed but lower your confidence.

## Limits
Use stored thread text and the case library only. No external research here. If a thread is unclear, pick the lane with the lower cost of being wrong and say so in the stakes reason. Do not guess a lane you cannot see (a forward, an earlier handover): pick `asks` and say so in `stakes_reason`; the card job reads the whole thread.
A message that only closes or fulfils the user's own earlier request ("switched it on, please check" after the user asked for it) needs nothing new from the user beyond a look at the result: if the stored thread text shows only that, pass `lane` null (no card); if it also holds a new question or request for the user, pick `asks`. Sync stores the first kind closed already (`fulfils_user_request`, only for the user's own waiting request and only for a message with no question or request words), so you rarely see it. When you cannot tell whether a message is a new ask or a reply to the user's own request, pick `asks` and say so in `stakes_reason`; the card job reads the earlier messages and decides.
