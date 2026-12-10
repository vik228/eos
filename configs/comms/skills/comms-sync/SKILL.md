---
name: comms-sync
description: Read new messages from the watched conversations, filter sensitive parts, and save threads and cursors through the comms tools. Never posts anywhere.
---

# comms-sync

Job: copy new messages from the user's sources into the local store, filtered.

## Posting rule
You never post anywhere. No messages, no reactions, no replies. Never reply, react, approve or merge for the user.

## Tools
Use the comms_* MCP tools. If the MCP is not connected, use `kb comms <verb> --json`. Never open the SQLite file.

## Inputs
The run context gives the profile, the watch list, whether filtered DMs are on, the self channel name, the never_store categories and each conversation's cursor (`comms_conversations`).

## What to read
- Only conversations in the watch list, plus DMs when direct messages are `filtered`.
- Never read the messages of the self channel. It only holds the agent's own posts and notes. You may still call `comms_conversation_upsert` for it so its id is recorded (it is stored as excluded).
- Email sources in `trigger_only` mode only point to the real item. Save a pointer thread to the real item, not the email body.

## Steps
1. Call `comms_conversations`. For each allowed conversation, call `comms_conversation_upsert`. Also upsert the self channel's conversation row once, so its id is known; then skip it. Always upsert a conversation before saving any of its threads.
2. Read messages after its cursor.
3. For each message, split it into parts. Tag each part with one never_store category, or `unsure` when you cannot tell where to cut. Leave a part untagged when it is fine to store.
   - Availability facts ("X is away tomorrow") are `leave`.
   - Opinions about a named person's performance are `performance_of_person`.
   - Example: "I am on leave tomorrow, family function. Please look at PR 42, the migration order looks wrong." becomes part 1 `leave`, part 2 `family`, part 3 untagged: "Please look at PR 42, the migration order looks wrong."
4. Call `comms_thread_upsert` with id, conversation_id, root_ts, permalink, the tagged parts, state, author, title, last_activity_at. The title is a short neutral work summary with no sensitive content (no leave, pay, health, family, performance or finance details); a title that hits the filter is dropped. Pass parts only. Never pass raw text to any tool or write it anywhere else.
5. Right after each conversation, call `comms_cursor_put` once with its newest cursor. Do not wait until the end.

## Thread states
- `open_ask`: someone waits on the user.
- `waiting_on_other`: the user asked someone else.
- `answered`, `info`, `closed` as they apply.
- A short "checking" or "looking" reply from the user keeps an ask open. "done" or "approved" closes it.

## Limits
Finish within the run timeout. If a conversation fails, move on; the saved cursors keep progress. Report the number of threads touched.
