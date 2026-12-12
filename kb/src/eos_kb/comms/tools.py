"""Comms tools. The MCP server and `kb comms` both call these functions.

No tool here sends a message to anyone. Sending an approved reply is done by the
chat's own connector after the user says so.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
from pathlib import Path
from typing import Any, Callable, Mapping

from .errors import CommsError, StoreError
from .notify import comms_batch_preview, comms_notification_record, comms_urgent_preview
from .seed import comms_claim_evidence, comms_seed_claims, comms_seed_record
from .tools_cases import (comms_case_propose, comms_case_search, comms_guess_report, comms_guess_score,
                          comms_observation_put, comms_shadow_report, comms_sitting_answer)
from .tools_links import comms_link_put
from .tools_read import (comms_card, comms_conversations, comms_labels, comms_pending, comms_sitting,
                         comms_status, comms_threads)
from .tools_write import (comms_card_put, comms_conversation_upsert, comms_cursor_put, comms_draft_record,
                          comms_guess_put, comms_label, comms_resolve, comms_sync_skip, comms_thread_upsert,
                          comms_triage_put)

READ_TOOLS: tuple[str, ...] = ("comms_pending", "comms_card", "comms_sitting", "comms_status", "comms_threads",
                               "comms_conversations", "comms_labels", "comms_batch_preview", "comms_urgent_preview",
                               "comms_case_search", "comms_shadow_report", "comms_guess_report",
                               "comms_seed_claims")
TOOL_FUNCTIONS: dict[str, Callable[..., dict[str, Any]]] = {
    fn.__name__: fn for fn in (
        comms_pending, comms_card, comms_sitting, comms_status, comms_threads, comms_conversations,
        comms_labels, comms_batch_preview, comms_urgent_preview, comms_conversation_upsert, comms_cursor_put, comms_sync_skip, comms_thread_upsert,
        comms_triage_put, comms_card_put, comms_link_put, comms_guess_put, comms_label, comms_draft_record, comms_resolve,
        comms_notification_record, comms_case_search, comms_shadow_report, comms_guess_report,
        comms_case_propose, comms_observation_put, comms_guess_score, comms_sitting_answer,
        comms_seed_record, comms_claim_evidence, comms_seed_claims)
}
_INTERNAL = ("environ", "conn", "now", "profile", "kb_root")


def dispatch(profile: str, name: str, args: Mapping[str, Any] | None = None, *,
             environ: Mapping[str, str] | None = None, kb_root: Path | str | None = None) -> dict[str, Any]:
    fn = TOOL_FUNCTIONS.get(name)
    if fn is None:
        raise CommsError(f"unknown comms tool: {name}")
    args = dict(args or {})
    for key in _INTERNAL:
        if key in args:
            raise CommsError(f"{key} is not a tool argument", key)
    extra: dict[str, Any] = {"kb_root": kb_root} if "kb_root" in inspect.signature(fn).parameters else {}
    try:
        inspect.signature(fn).bind(profile, environ=environ, **extra, **args)
    except TypeError as exc:
        raise CommsError(f"bad arguments for {name}: {exc}") from exc
    try:
        result = fn(profile, environ=environ, **extra, **args)
    except sqlite3.Error as exc:
        raise StoreError(f"store error in {name}: {exc}", "store") from exc
    if "text" not in result:  # the MCP reply is built from "text"; some slice 2 tools return data only
        result = {"text": json.dumps(result, ensure_ascii=False, sort_keys=True, default=str), **result}
    return result
