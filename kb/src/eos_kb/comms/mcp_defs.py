"""MCP tool definitions for the comms tools. No tool here sends a message to anyone."""

from __future__ import annotations

from typing import Any

# Mirrors _READ_ONLY_IDEMPOTENT and _WRITE_LOCAL in eos_kb.mcp_tools (a test keeps them equal).
_READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
_NOTE = " Never sends a message."
_S = {"type": "string"}
_I = {"type": "integer"}
_B = {"type": "boolean"}
_LANE = {"type": "string", "enum": ["asks", "decisions", "waiting"]}
_STATE = {"type": "string", "enum": ["open_ask", "answered", "waiting_on_other", "closed", "info"]}
_PARTS = {
    "type": "array",
    "description": "Message split into parts. Each part: text, category (a never_store category or null), unsure (bool).",
    "items": {"type": "object", "properties": {"text": _S, "category": {"type": ["string", "null"]},
                                               "unsure": _B}, "required": ["text"]},
}


def _tool(name: str, description: str, props: dict[str, Any] | None = None,
          required: tuple[str, ...] = (), write: bool = False) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": props or {}}
    if required:
        schema["required"] = list(required)
    return {"name": name, "annotations": dict(_WRITE if write else _READ),
            "description": description + _NOTE, "inputSchema": schema}


COMMS_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    _tool("comms_pending", "List open comms cards per lane (asks, decisions, waiting), each lane ranked on its own.",
          {"lane": _LANE, "limit": {**_I, "default": 20}}),
    _tool("comms_card", "Return one full card with the run id that researched it, and the thread's stored guesses (id, predicted_call, backing_cases, confidence, score, scored_by; unscored ones are flagged).", {"id": _I}, ("id",)),
    _tool("comms_sitting", "Show the open sitting: its items in order and what to do for each."),
    _tool("comms_status", "Show the last run per job and the harness caps used today."),
    _tool("comms_threads", "List stored threads with their filtered text. Use untriaged to find threads that need triage and needs_card to find triaged open threads without an open card, then open threads whose card is stale (an old card format, or newer activity than the card): those rows carry refresh_card_id, to pass as replaces. Threads of unwatched conversations are left out and listed in unwatched_open. Each thread carries its stored guesses with ids and score state (a guess, not a decision).",
          {"state": _STATE, "lane": _LANE, "untriaged": _B, "needs_card": _B, "limit": {**_I, "default": 50}}),
    _tool("comms_conversations", "List known conversations with their sync cursors."),
    _tool("comms_labels", "List the newest labels first.", {"last": {**_I, "default": 10}}),
    _tool("comms_batch_preview", "Build the batch message text and card ids from open cards. Writes nothing."),
    _tool("comms_urgent_preview", "List urgent threads not yet announced, as one short message each with the "
          "thread id. Writes nothing."),
    _tool("comms_conversation_upsert", "Save a conversation. Call it before saving threads of that conversation. "
          "The self channel is stored as excluded and never read. A channel id that is not on the source's watch "
          "list is refused. kind is one of channel, private_channel, dm, group_dm (Slack im = dm, mpim = group_dm); "
          "anything else is refused.",
          {"id": _S, "source": _S, "name": _S,
           "kind": {"type": "string", "enum": ["channel", "private_channel", "dm", "group_dm"]}, "watch_state": _S},
          ("id", "source", "name", "kind"), write=True),
    _tool("comms_cursor_put", "Save the sync cursor of one conversation.",
          {"conversation_id": _S, "cursor": _S}, ("conversation_id", "cursor"), write=True),
    _tool("comms_sync_skip", "Record why a sync run did not read a watched conversation, for example "
          "channel_not_found, not_a_member or read_failed. Use the run id from the run context.",
          {"run_id": {"type": ["integer", "string"]}, "conversation_id": _S, "reason": _S},
          ("run_id", "conversation_id", "reason"), write=True),
    _tool("comms_thread_upsert", "Save a thread from tagged message parts. The sensitivity filter runs here; "
          "raw text is never stored. The id is built by the tool as <conversation_id>:<root_ts> (the thread's "
          "root message ts, not a reply ts); do not invent one. A closed thread stays closed unless "
          "last_activity_at is newer than the close. reply_by (user, asker or other) with reply_text (the latest "
          "reply, used only for this rule, never stored) and handover_to (a person's name) update the ask "
          "state and lane. user_reply is the same as reply_by user. handed_over_to (a person's name) is the person "
          "the USER handed the thread to at any point in the thread with no later message handing it back, even "
          "if someone else wrote the latest reply: the thread becomes waiting_on_other, lane waiting, owner that "
          "person, unless the latest reply is from the asker and is not a close word (open_ask again) or a close "
          "word closes it. A thread in waiting_on_other always has lane waiting and an owner: state "
          "waiting_on_other without an owner is refused. For the user's own open promise pass commitment (one "
          "line, not stored) with waiting_trigger (one line: what makes it the user's turn) and owner (who it "
          "waits on); the thread becomes waiting_on_other, lane waiting. A thread of a conversation that is not on "
          "the watch list is refused. A reply ts with a thread_ts permalink "
          "folds an earlier thread saved under that reply ts into the parent (merged_from).",
          {"id": {**_S, "description": "Optional. Built by the tool as <conversation_id>:<root_ts>; a different value is refused."},
           "conversation_id": _S, "root_ts": _S, "permalink": _S, "parts": _PARTS, "state": _STATE,
           "author": _S, "title": _S, "last_activity_at": _S, "user_reply": _S,
           "reply_by": {"type": "string", "enum": ["user", "asker", "other"]}, "reply_text": _S, "handover_to": _S,
           "handed_over_to": _S, "commitment": _S, "waiting_trigger": _S, "owner": _S,
           "fulfils_user_request": {**_S, "description": "The ts or permalink of the USER's own earlier message "
                                    "that you read and that this message fulfils or closes (for example "
                                    "'switched it on, please check'). The thread is saved closed and never gets a "
                                    "card. Agent-only and strict: allowed only for a thread the user is waiting on (waiting_on_other, no "
                                    "waiting trigger, no open card) or a new thread, when the message is in the "
                                    "same conversation and not newer than the saved one. Refused when the message "
                                    "has a question mark or any of: you, your, please, kindly, pls, need, approve, "
                                    "review, sign, fill, send, update, share, confirm, merge, reply, let me know "
                                    "(a closing 'please check' is fine)."}},
          ("conversation_id", "root_ts", "permalink", "parts"), write=True),
    _tool("comms_triage_put", "Set lane and rank inputs for a thread. When lane is omitted only the given urgent, stakes, "
          "blocked, owner and author_rank fields change: lane, state and triage time stay (use this to flag "
          "urgent). Pass lane null when the thread needs nothing (info, triaged). Lane waiting needs an owner; lane "
          "asks is refused for a waiting_on_other thread. waiting_trigger (with lane waiting) is one line on what "
          "makes it the user's turn.",
          {"thread_id": _S, "lane": {"type": ["string", "null"], "enum": ["asks", "decisions", "waiting", None]}, "stakes_level": {"type": "string", "enum": ["low", "medium", "high"]},
           "stakes_reason": _S, "urgent": _B, "blocked": _B, "owner": _S, "author_rank": _I,
           "conflicts_with": {**_S, "description": "Only with lane decisions: 'none' or the latest sub-decision id, "
                              "for example release-freeze#3. A superseded id is refused."},
           "waiting_trigger": _S},
          ("thread_id",), write=True),
    _tool("comms_card_put", "Store the researched card for a thread. One open card per thread: pass replaces with "
          "its id to refresh it. Refused for a closed thread, and for a secondary thread whose primary is still "
          "open (put the card on the primary). title is a short human summary of the real ask, never an id or "
          "a link. action is the one thing the user must do; for a thread waiting on someone else it must start "
          "with 'nothing now, waiting on ' and a name. remark is one line, required when the thread has a "
          "maybe_same link, and must name each linked thread. reads lists the thread ids ('<conversation>:<ts>') or Slack permalinks you read "
          "in full (never message text; anything else is refused) and must include this thread; it is stored and checked against your real read calls. live_state is one line on what was checked just now, for "
          "example 'PR 42 merged (checked via gh)' or 'state not checked'. checks (optional, at most 6) lists what the "
          "read-only investigation looked at: each item is {what, result} or {what, not_checked}, one-line status "
          "only (what at most 80 characters, result and not_checked at most 160), no data rows, no log lines, "
          "no secrets; text that looks like a secret or connection string is refused.",
          {"thread_id": _S, "run_id": {"type": ["integer", "string"]}, "body_md": _S, "live_state": _S,
           "title": _S, "action": _S, "remark": _S, "reads": {"type": "array", "items": _S},
           "checks": {"type": "array", "maxItems": 6, "items": {"type": "object", "properties": {
               "what": _S, "result": _S, "not_checked": _S}, "required": ["what"]}},
           "replaces": _I, "pointers": {"type": ["array", "object"]}},
          ("thread_id", "run_id", "body_md", "live_state", "title", "action", "reads"), write=True),
    _tool("comms_link_put", "Link two threads. kind same_matter: thread_id is the secondary (for example a "
          "forward or a DM), other_id the primary where the work is discussed; key is required, shaped "
          "<type>:<value> with type forward (value = permalink of the original message), permalink, pr "
          "(owner/repo#n), change_set, ticket or link. The secondary's open card is closed as merged into the "
          "primary's. Refused when the primary is closed, is itself a secondary, or the secondary is a primary. "
          "kind maybe_same: both threads stay independent and each card needs a remark naming the other. "
          "kind none: remove the link.",
          {"thread_id": _S, "other_id": _S, "kind": {"type": "string", "enum": ["same_matter", "maybe_same", "none"]},
           "key": _S, "run_id": {"type": ["integer", "string"]}}, ("thread_id", "other_id", "kind"), write=True),
    _tool("comms_guess_put", "Store a labelled guess for a thread. backing_cases must be existing case ids. "
          "A guess never enters a draft or a posted message.",
          {"thread_id": _S, "predicted_call": _S, "backing_cases": {"type": "array", "items": _S},
           "confidence": {"type": "number"}}, ("thread_id", "predicted_call", "confidence"), write=True),
    _tool("comms_label", "Store an explicit label from the user.",
          {"subject_kind": _S, "subject_id": _S, "kind": _S, "value": _S},
          ("subject_kind", "subject_id", "kind", "value"), write=True),
    _tool("comms_draft_record", "Store a reply draft and what the user approved. An edit becomes a draft_edit "
          "label. Refused when the draft contains a stored guess.",
          {"thread_id": _S, "draft": _S, "approved_text": _S}, ("thread_id", "draft", "approved_text"), write=True),
    _tool("comms_resolve", "Mark a card cleared by the user.",
          {"card_id": _I, "outcome": {"type": "string", "enum": ["replied", "done", "dismissed", "not_mine"]}},
          ("card_id", "outcome"), write=True),
    _tool("comms_notification_record", "Record a batch or urgent message already posted to the self channel. "
          "Refuses any other channel.",
          {"kind": {"type": "string", "enum": ["batch", "urgent"]}, "item_ids": {"type": "array", "items": _S},
           "channel": _S, "body": _S}, ("kind", "item_ids", "channel", "body"), write=True),
    _tool("comms_case_search", "Search the case library: past decisions with the latest call per case. "
          "Unconfirmed cases are labelled and do not count.",
          {"query": _S, "limit": {**_I, "default": 10}, "people": {"type": "array", "items": _S},
           "keywords": {"type": "array", "items": _S},
           "confirmation": {"type": "string", "enum": ["unconfirmed", "confirmed", "self_confirmed"]}},
          ("query",)),
    _tool("comms_shadow_report", "Show how often the extract agent's confirm calls match the user's decisions, per case kind."),
    _tool("comms_guess_report", "Show how often scored guesses matched the real call, per case kind."),
    _tool("comms_case_propose", "Propose one case file as an unconfirmed proposal. The user confirms it later at a "
          "terminal. Nothing stable is written.",
          {"case_markdown": _S, "summary": _S, "evidence": {"type": "array", "items": _S},
           "agent_would_confirm": _B, "confidence": {"type": ["string", "number"]}},
          ("case_markdown", "summary", "evidence", "agent_would_confirm", "confidence"), write=True),
    _tool("comms_observation_put", "Record a short observation about a case. Two confirmed cases make a pattern.",
          {"text": _S, "category": _S, "case_ref": _S}, ("text", "category", "case_ref"), write=True),
    _tool("comms_guess_score", "Score a stored guess against the real call (automatic score). "
          "Use unclear when it is not a clear match or contradiction.",
          {"guess_id": _I, "real_call": _S, "verdict": {"type": "string", "enum": ["match", "contradict", "unclear"]}},
          ("guess_id", "real_call", "verdict"), write=True),
    _tool("comms_sitting_answer", "Record the user's answer to one sitting item (a guess, a rank sample, or seen for a claim "
          "contradiction).",
          {"item_id": _I, "value": _S}, ("item_id", "value"), write=True),
    _tool("comms_seed_record", "Store one seed-interview answer in the user's own words as a stated claim. "
          "The category must be on the shared allow list.",
          {"category": _S, "question": _S, "statement": _S, "scope": _S}, ("category", "statement"), write=True),
    _tool("comms_claim_evidence", "Add evidence to a claim: observed or contradicts, backed by a confirmed case. "
          "A contradiction is queued for the user. Nothing resolves it.",
          {"claim_id": _I, "relation": {"type": "string", "enum": ["observed", "contradicts"]},
           "case_ref": _S, "note": _S}, ("claim_id", "relation", "case_ref"), write=True),
    _tool("comms_seed_claims", "List seed claims with observed counts and open contradictions. Show "
          "contradictions to the user; never resolve them.", {"category": _S}),
]
