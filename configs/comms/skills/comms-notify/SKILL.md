---
name: comms-notify
description: Post the batch summary text to the self channel and record the notification.
---

# comms-notify

Job: tell the user what is pending, in one message.

## Posting rule
Post exactly the batch text from `comms_batch_preview` to the self channel named in the run context, and nowhere else. Then call `comms_notification_record`. Never reply, react, approve or merge for the user.

## Tools
Use the comms_* MCP tools. If the MCP is not connected, use `kb comms <verb> --json`. Never open the SQLite file.

## Files
Message text leaves you only through the comms tools, after their filter. Never write message text, digests or notes to a file, and never use the shell or a script to process message text. The only file you may write is the handoff file in your run directory. The runner checks this after the run: a file written anywhere else marks the run `violated`.

## Steps
1. Call `comms_batch_preview`. It returns the message text and the card ids, and writes nothing.
2. If the text is empty (nothing pending), stop. Post nothing and record nothing.
3. Post the text unchanged, as one message, to the self channel. Do not edit, shorten, add or reorder anything.
4. Call `comms_notification_record` with kind `batch`, the card ids, the self channel and the exact text you posted. It refuses any other channel.

## Limits
One message per run. If the post fails, do not record, and do not retry in another channel. Report the failure.
