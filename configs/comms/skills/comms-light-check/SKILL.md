---
name: comms-light-check
description: Quick check of direct mentions and DMs for anything urgent, and post one short urgent message to the self channel only when needed.
---

# comms-light-check

Job: find direct mentions and DMs that need the user now.

## Posting rule
You may post at most one short urgent message, and only to the self channel named in the run context. Never post anywhere else. Never reply, react, approve or merge for the user.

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
The run context gives the profile, the self channel, the never_store categories and the watch list. Read only direct mentions of the user and DMs (when DMs are `filtered`). Skip the self channel.

## Steps
1. Read recent mentions and DMs. Then read each thread you will save as a whole thread (root and all replies) with `slack_read_thread`, never through search results, so an earlier handover by the user is not lost. Split each into parts and tag sensitive parts with a never_store category or `unsure`. Availability facts are `leave`. Opinions about a named person's performance are `performance_of_person`.
2. Before you judge a DM message, read the earlier messages of that DM (the last `sync_limits.dm_context_messages` in the run context; 0 means none). Before you judge a channel reply, you have already read its whole thread (step 1). If the message closes or fulfils the USER's own earlier request (colleague answers "switched it on, please check" to the user's "please enable X"), it is not an ask and not urgent: pass `fulfils_user_request` with the ts or permalink of the user's own earlier message you read; the thread is stored closed. Only the sync and light_check agent passes it, and only for a reply on a thread the user is waiting on (their own request, state waiting_on_other, no commitment or waiting trigger, no open card) whose text has no question mark and none of the words you, your, please, kindly, pls, need, approve, review, sign, fill, send, update, share, confirm, merge, reply, let me know (a closing "please check" or "can you check" is fine). The message you point to must be in the same conversation and not newer than the saved message; the tool refuses otherwise. Anything else, or when unsure, is an ask: a missed ask costs more than an extra card. Never save a thread of a channel outside the watch list.
   For each conversation, call `comms_conversation_upsert` first (`kind` is one of `channel`, `private_channel`, `dm`, `group_dm`; Slack `im` is `dm`, `mpim` is `group_dm`), then save every thread you read that has new information, urgent or not, including a closing reply ("fixed, thanks"), with `comms_thread_upsert` (parts only, never raw text) and `reply_by` (`asker`, `user` or `other`), `reply_text` for the latest reply, and a short human `title`. Pass `handed_over_to` when the user handed the thread to someone earlier in it and it was not handed back. Pass `commitment`, `waiting_trigger` and `owner` for the user's own open promise. A message that is a reply also sent to the channel uses its `thread_ts` as `root_ts` with a `?thread_ts=` permalink. For a forward, note the original's permalink in the stored parts. For a thread in `open_threads_to_reread` use its id, `conversation_id` and `root_ts`; do not create a second thread for it. Never save an older state over a newer one, and never pass a state that reopens a closed thread without a newer message. Save the cursor with `comms_cursor_put` after each conversation.
3. Judge urgency. A thread is urgent when someone is blocked on the user now, or stakes are high and the thread is moving. Set it with `comms_triage_put` with thread_id, urgent true and a stakes reason. Do not pass lane: leaving it out keeps the thread open for the triage job.
4. After flagging, call `comms_urgent_preview` (or use `urgent_to_announce` from the run context). It lists only urgent threads not yet announced. Post only those, one short message each, to the self channel. Then call `comms_notification_record` with kind `urgent`, the thread ids you posted, the self channel and the posted text. Then stop. If the preview is empty, post nothing.

## Limits
Keep it quick and cheap. No research, no cards, no guesses. Not urgent means no post at all; the next batch covers it.
