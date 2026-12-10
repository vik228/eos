---
name: comms-light-check
description: Quick check of direct mentions and DMs for anything urgent, and post one short urgent message to the self channel only when needed.
---

# comms-light-check

Job: find direct mentions and DMs that need the user now.

## Posting rule
You may post at most one short urgent message, and only to the self channel named in the run context. Never post anywhere else. Never reply, react, approve or merge for the user.

## Tools
Use the comms_* MCP tools. If the MCP is not connected, use `kb comms <verb> --json`. Never open the SQLite file.

## Files
Message text leaves you only through the comms tools, after their filter. Never write message text, digests or notes to a file, and never use the shell or a script to process message text. The only file you may write is the handoff file in your run directory. The runner checks this after the run: a file written anywhere else marks the run `violated`.

## Inputs
The run context gives the profile, the self channel, the never_store categories and the watch list. Read only direct mentions of the user and DMs (when DMs are `filtered`). Skip the self channel.

## Steps
1. Read recent mentions and DMs. Split each into parts and tag sensitive parts with a never_store category or `unsure`. Availability facts are `leave`. Opinions about a named person's performance are `performance_of_person`.
2. For each conversation, call `comms_conversation_upsert` first, then save each thread with `comms_thread_upsert` (parts only, never raw text). Save the cursor with `comms_cursor_put` after each conversation.
3. Judge urgency. A thread is urgent when someone is blocked on the user now, or stakes are high and the thread is moving. Set it with `comms_triage_put` with thread_id, urgent true and a stakes reason. Do not pass lane: leaving it out keeps the thread open for the triage job.
4. After flagging, call `comms_urgent_preview` (or use `urgent_to_announce` from the run context). It lists only urgent threads not yet announced. Post only those, one short message each, to the self channel. Then call `comms_notification_record` with kind `urgent`, the thread ids you posted, the self channel and the posted text. Then stop. If the preview is empty, post nothing.

## Limits
Keep it quick and cheap. No research, no cards, no guesses. Not urgent means no post at all; the next batch covers it.
