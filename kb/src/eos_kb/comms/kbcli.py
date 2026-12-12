"""`kb comms <verb>` handler. cli.py only wires the grammar and calls `run`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Final, Mapping

from .errors import CommsError
from .tools import dispatch

VERBS: Final[dict[str, str]] = {
    "pending": "comms_pending",
    "card": "comms_card",
    "sitting": "comms_sitting",
    "status": "comms_status",
    "threads": "comms_threads",
    "conversations": "comms_conversations",
    "labels": "comms_labels",
    "label": "comms_label",
    "draft-record": "comms_draft_record",
    "resolve": "comms_resolve",
    "thread-upsert": "comms_thread_upsert",
    "triage-put": "comms_triage_put",
    "card-put": "comms_card_put",
    "link-put": "comms_link_put",
    "guess-put": "comms_guess_put",
    "conversation-upsert": "comms_conversation_upsert",
    "cursor-put": "comms_cursor_put",
    "sync-skip": "comms_sync_skip",
    "batch-preview": "comms_batch_preview",
    "urgent-preview": "comms_urgent_preview",
    "notification-record": "comms_notification_record",
    "case-search": "comms_case_search",
    "shadow-report": "comms_shadow_report",
    "guess-report": "comms_guess_report",
    "case-propose": "comms_case_propose",
    "observation-put": "comms_observation_put",
    "guess-score": "comms_guess_score",
    "sitting-answer": "comms_sitting_answer",
    "seed-record": "comms_seed_record",
    "seed-claims": "comms_seed_claims",
    "claim-evidence": "comms_claim_evidence",
}


def _positive(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def configure(verb: str, parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--profile", help="comms profile (default: env EOS_COMMS_PROFILE)")
    parser.add_argument("--args-json", dest="args_json",
                        help="JSON object with the tool arguments; use - to read it from stdin")
    if verb in ("pending", "threads", "case-search"):
        parser.add_argument("--limit", type=_positive)
    if verb in ("pending", "threads"):
        parser.add_argument("--lane", choices=("asks", "decisions", "waiting"))
    if verb == "threads":
        parser.add_argument("--state", choices=("open_ask", "answered", "waiting_on_other", "closed", "info"))
        parser.add_argument("--untriaged", action="store_true", default=None)
        parser.add_argument("--needs-card", dest="needs_card", action="store_true", default=None)
    if verb == "card":
        parser.add_argument("--id", dest="card_id", type=_positive)
    if verb == "labels":
        parser.add_argument("--last", type=_positive)
    if verb in ("seed-record", "seed-claims"):
        parser.add_argument("--category")
    if verb == "seed-record":
        parser.add_argument("--question")
        parser.add_argument("--statement")
        parser.add_argument("--scope")
    if verb == "claim-evidence":
        parser.add_argument("--claim-id", dest="claim_id", type=_positive)
        parser.add_argument("--relation", choices=("observed", "contradicts"))
        parser.add_argument("--case-ref", dest="case_ref")
        parser.add_argument("--note")


def _tool_args(args: argparse.Namespace) -> dict[str, Any]:
    raw = getattr(args, "args_json", None)
    values: dict[str, Any] = {}
    if raw is not None:
        text = sys.stdin.read() if raw == "-" else raw
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CommsError(f"--args-json is not valid JSON: {exc.msg}", "args_json") from exc
        if not isinstance(loaded, dict):
            raise CommsError("--args-json must be a JSON object", "args_json")
        values.update(loaded)
    for flag, key in (("lane", "lane"), ("limit", "limit"), ("state", "state"), ("untriaged", "untriaged"), ("needs_card", "needs_card"),
                      ("card_id", "id"), ("last", "last"), ("category", "category"), ("question", "question"),
                      ("statement", "statement"), ("scope", "scope"), ("claim_id", "claim_id"),
                      ("relation", "relation"), ("case_ref", "case_ref"), ("note", "note")):
        value = getattr(args, flag, None)
        if value is not None:
            values[key] = value
    return values


def run(args: argparse.Namespace, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Run one verb and return the tool result. Raises CommsError on bad input."""
    env = os.environ if environ is None else environ
    profile = getattr(args, "profile", None) or env.get("EOS_COMMS_PROFILE")
    if not profile:
        raise CommsError("--profile is required (or set EOS_COMMS_PROFILE)", "profile")
    verb = args.command_path.split(" ", 1)[1]
    return dispatch(profile, VERBS[verb], _tool_args(args), environ=environ)
