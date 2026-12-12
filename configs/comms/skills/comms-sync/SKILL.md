---
name: comms-sync
description: Read new messages from the watched conversations, filter sensitive parts, and save threads and cursors through the comms tools. Never posts anywhere.
---

# comms-sync

Job: copy new messages from the user's sources into the local store, filtered.

## Posting rule
You never post anywhere. No messages, no reactions, no replies. Never reply, react, approve or merge for the user.

## Tools
Use the comms_* MCP tools. If they are not in your tool list, search for them once with ToolSearch: it waits for servers that are still connecting. If they are still missing, use `kb comms <verb> --json` with the arguments as one single-quoted JSON object (`--args-json '{...}'`). Never open the SQLite file.

## Required tools
The run context lists `required_tools`. If one is not in your tool list, search for it once with ToolSearch. If it is still missing, the source is not connected: stop. Save nothing, move no cursor, post nothing, and say "source unavailable" in your reply. The runner records the run as `source_unavailable`, uses no cap for it and retries at the next slot.

## Permalinks
Build a permalink from the source's `workspace_url` in the run context: `<workspace_url>/archives/<conversation id>/p<message ts without the dot>`. For a reply inside a thread, add `?thread_ts=<root ts>&cid=<conversation id>`. Example: ts `1796917468.668409` in `C0TEST0101` gives `<workspace_url>/archives/C0TEST0101/p1796917468668409`. If the source has no `workspace_url`, leave the permalink out.

## Thread ids
The tool builds the thread id from the conversation id and the root ts: `<conversation_id>:<root_ts>`. The root ts is the thread parent's ts, never a reply's ts. Pass `conversation_id`, `root_ts` and `permalink`; never invent or reformat an id. Use the id the tools return, everywhere.

## Files
Message text leaves you only through the comms tools, after their filter. Never write message text, digests or notes to a file, and never use the shell or a script to process message text. The only file you may write is the handoff file in your run directory. The runner checks this after the run: a file written anywhere else marks the run `violated`.

## Inputs
The run context gives the profile, the watch list, whether filtered DMs are on, the self channel id, the never_store categories, the run id (`comms_run_id`) and each conversation's cursor (`comms_conversations`). Each watch entry has an `id` and, for people, a `name`. The id is the conversation id: read it directly by id. Never search for a conversation by name.

## What to read
- Only conversations in the watch list, plus DMs when direct messages are `filtered`.
- Never read the messages of the self channel. It only holds the agent's own posts and notes. You may still call `comms_conversation_upsert` for it so its id is recorded (it is stored as excluded).
- Email sources in `trigger_only` mode only point to the real item. Save a pointer thread to the real item, not the email body.

## Steps
1. Call `comms_conversations`. For each allowed conversation, call `comms_conversation_upsert` with the watch entry's id and `kind` (one of `channel`, `private_channel`, `dm`, `group_dm`; Slack `im` is `dm`, `mpim` is `group_dm`; other values are refused). Also upsert the self channel's conversation row once, so its id is known; then skip it. Always upsert a conversation before saving any of its threads.
2. Read messages after its cursor. A conversation with no cursor yet reads only the last `first_read_days` days from the run context; older history is never part of a sync. Read in small pages (a small `limit`, then the next page). If a result is too large, read a smaller page; never save it to a file. If a watched conversation cannot be read (not found, not a member, read failed), call `comms_sync_skip` with the run id, its id and a short technical reason such as `channel_not_found`, `not_a_member` or `read_failed`, then move on.
3. Read the context before you judge a message. For a DM message, first read the earlier messages of that DM, the last `sync_limits.dm_context_messages` of them (run context; 0 means none), so you know what the user asked before. For a channel reply, read its whole thread. If the message closes or fulfils the USER's own earlier request (for example the user asked a colleague to enable a feature and the colleague answers "switched it on, please check"), it is not an ask: save it with `fulfils_user_request` set to the ts or permalink of the user's own earlier message that you read, and it is stored closed with no card. A closing "please check" or "can you check?" is still this case. Only the sync and light_check agent passes it, and only for a reply on a thread the user is waiting on (their own request, state waiting_on_other, no commitment or waiting trigger, no open card) whose text has no question mark and none of the words you, your, please, kindly, pls, need, approve, review, sign, fill, send, update, share, confirm, merge, reply, let me know (a closing "please check" or "can you check" is fine). The message you point to must be in the same conversation and not newer than the saved message; the tool refuses otherwise. If the message has any other question or request, do NOT pass `fulfils_user_request`: save it as an ask. When unsure, save it as an ask; a missed ask costs more than an extra card. Never use it to close a thread the user committed to (a waiting trigger) or a thread that already has a card; a carded ask is closed only by `comms_resolve`.
   Then split each message into parts.
   - Never save a thread of a channel that is not in the watch list. A forward from such a channel is not saved as a thread; only the card job reads it (see comms-card). Tag each part with one never_store category, or `unsure` when you cannot tell where to cut. Leave a part untagged when it is fine to store.
   - Availability facts ("X is away tomorrow") are `leave`.
   - Opinions about a named person's performance are `performance_of_person`.
   - Example: "I am on leave tomorrow, family function. Please look at PR 42, the migration order looks wrong." becomes part 1 `leave`, part 2 `family`, part 3 untagged: "Please look at PR 42, the migration order looks wrong."
4. A message that is a reply also sent to the channel is saved with its `thread_ts` as `root_ts` and a permalink with `?thread_ts=`, never its own ts. For a forward, note the original's permalink in the stored parts.
   Call `comms_thread_upsert` with conversation_id, root_ts, permalink, the tagged parts, state, author, title, last_activity_at. The title is a short neutral work summary with no sensitive content (no leave, pay, health, family, performance or finance details); a title that hits the filter is dropped. Pass parts only. Never pass raw text to any tool or write it anywhere else.
5. Guess scoring. When a message in a thread is the user's own reply (author is the user), call `comms_threads` for that thread id and look at its `guesses`. For each guess with `unscored: true`, compare the reply with `predicted_call`. Call `comms_guess_score` with `guess_id`, `real_call` (one short neutral line of what the user decided) and `verdict`: `match` or `contradict` only when the reply clearly matches or contradicts the predicted call, otherwise `unclear` (it goes to the user's sitting). Skip guesses that already have a score. Never mention a guess in any post, reply or note; scoring is the only use. Sync is where the user's replies are first seen, so scoring lives here.
6. Re-read open threads. For every item in `open_threads_to_reread` (run context; at most `reread_limits.max_threads`, quiet for no more than `reread_limits.max_age_days` days), read the whole thread, root and all replies (`slack_read_thread` or the source's thread tool), never search results. Then call `comms_thread_upsert` with the item's `conversation_id`, `root_ts` and `permalink`, `reply_by`, `reply_text`, the fields below when they apply, a short human `title`, and `last_activity_at` of the latest relevant reply. `reply_by` is `asker`, `user` or `other`. A reply that adds nothing new needs no call. Rules:
   - The asker confirming it is fixed or done closes the thread.
   - The user's reply that answers it closes it or marks it answered.
   - Pass `handed_over_to` when the user handed the thread to someone anywhere in it and it was not handed back. It moves to waiting with that person as owner.
   - The user's own open promise ("I will approve the sets"): pass `commitment`, `waiting_trigger` (what makes it the user's turn) and `owner`.
   - A short "checking", "looking", "will do" or "tomorrow" keeps it waiting.
   - On a thread the user started (their own ask, waiting on someone), a reply from the other person saying it is done, enabled, switched on, turned on, deployed, added or granted, or asking the user to check it, closes it. Pass `reply_by` `other` with the reply text. If that reply also asks something new, it stays open.
   - Never pass a state that reopens a closed thread without a newer message.
7. Right after each conversation, call `comms_cursor_put` once with its newest cursor, even when nothing was new (pass the same cursor). Do not wait until the end. The runner counts a watched conversation as read only when its cursor was saved in this run; any other one makes the run `partial`.

## Thread states
- `open_ask`: someone waits on the user.
- `waiting_on_other`: the user asked someone else, or handed it to a named person.
- `answered`, `info`, `closed` as they apply. The reply rule in step 6 decides the state of a thread you re-read.

## Limits
Finish within the run timeout. If a conversation fails, record it with `comms_sync_skip` and move on; the saved cursors keep progress. Report the number of threads touched.
