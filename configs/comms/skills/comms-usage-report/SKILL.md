---
name: comms-usage-report
description: Post the prepared usage report to the owner's self channel.
---

# comms-usage-report

Post `report_text` from the run context unchanged, as one message, to `self_channel` only.
Use the configured post tool listed in `required_tools`. Search once with ToolSearch if missing.
If it remains unavailable, stop without posting. Do no research or calculation.
Never reply, react, approve or merge. Never post to another channel or retry a failed post.
Write only the handoff file in the run directory. Never write report text to another file.
