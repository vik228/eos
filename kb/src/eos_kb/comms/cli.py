"""eos-comms: validate, install, run, status, uninstall and backup for the comms KB."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from . import guesses, kb_root, ledger, reindex, schedule, shadow, store
from .config import CommsConfig, load_config
from .casefile import KINDS
from .errors import CommsError
from .runner import RunResult, run_job, run_pre_batch

PRE_BATCH = "pre_batch"
JOB_RUN_ENV = "EOS_COMMS_JOB_RUN"  # the runner sets it for every agent job
# Statuses whose ledger note says what went wrong or what was skipped.
_NOTE_STATUSES = ("partial", "failed", "violated", "timeout", "skipped_offline", "source_unavailable")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eos-comms")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--config", default=None, help="config path (default: the profile's comms.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("validate")
    for name in ("install", "uninstall"):
        item = sub.add_parser(name)
        item.add_argument("--platform", choices=("darwin", "linux"), default=None)
    run = sub.add_parser("run")
    run.add_argument("job")
    run.add_argument("--dry", action="store_true")
    sub.add_parser("status")
    back = sub.add_parser("backfill", help="read older history of watched conversations (plan only without --yes)")
    back.add_argument("--days", type=int, required=True, help="how far back to read, 1-90")
    back.add_argument("--conversation", action="append", default=None, metavar="ID",
                      help="a watched conversation id (repeatable; default: every watched conversation)")
    back.add_argument("--max-messages", type=int, default=200, help="messages read per conversation (default 200)")
    back.add_argument("--dry-run", action="store_true", help="print the plan and do nothing (the default)")
    back.add_argument("--yes", action="store_true", help="actually run the backfill")
    tokens = sub.add_parser("token-report", help="what one agent run loaded and spent, from its output log")
    tokens.add_argument("agent_run_id", help="the agent run id (or a path to an output.log)")
    index = sub.add_parser("reindex", help="rebuild the case index from the KB")
    index.add_argument("--kb", default=None, help="KB root (default: the profile's knowledge root)")
    auto = sub.add_parser("autonomy", help="show the shadow and guess reports; grant or revoke at a terminal")
    auto.add_argument("action", nargs="?", choices=("grant", "revoke"), default=None)
    auto.add_argument("kind", nargs="?", default=None)
    backup = sub.add_parser("backup")
    backup.add_argument("--dest", default=None)
    scan = sub.add_parser("store-scan", help="count (and with --apply remove) never-store text already in the store")
    scan.add_argument("--apply", action="store_true", help="remove it, after a verified backup under pre-store-scan/")
    scan.add_argument("--keep-raw-backup", action="store_true",
                      help="keep the pre-scan backup as is (it then still holds the removed text)")
    return parser


def _error_text(exc: CommsError) -> str:
    text = str(exc)
    return text if exc.key and text.startswith(exc.key) else f"{exc.key}: {text}" if exc.key else text


def _load(profile: str, config: str | None) -> CommsConfig:
    return load_config(profile, path=Path(config).expanduser() if config else None)


def _platform(value: str | None) -> str:
    return value or ("darwin" if sys.platform == "darwin" else "linux")


def _results(args: argparse.Namespace, cfg: CommsConfig) -> list[RunResult]:
    conn = store.open_store(cfg.profile)
    try:
        if args.job == PRE_BATCH and not args.dry:
            return run_pre_batch(cfg.profile, cfg=cfg, conn=conn)
        jobs = [j for j in ("sync", "triage", "card_research", "batch_notify") if j in cfg.jobs] \
            if args.job == PRE_BATCH else [args.job]
        return [run_job(cfg.profile, job, cfg=cfg, conn=conn, dry=args.dry) for job in jobs]
    finally:
        conn.close()


def _run(args: argparse.Namespace, cfg: CommsConfig) -> int:
    code = 0
    for result in _results(args, cfg):
        if result.plan is not None:
            print(json.dumps(result.plan, indent=2))
            continue
        print(f"{result.job}: {result.status}" + (f" ({result.note})" if result.note else ""))
        code = max(code, result.exit_code)
    return code


def _backfill(args: argparse.Namespace, cfg: CommsConfig) -> int:
    from . import backfill

    conn = store.open_store(cfg.profile)
    try:
        plan = backfill.build_plan(cfg, conn, days=args.days, conversations=args.conversation,
                                   max_messages=args.max_messages)
        dry = args.dry_run or not args.yes
        print(backfill.render_plan(plan, dry=dry))
        if dry:
            return 0
        result = backfill.run_backfill(cfg.profile, cfg=cfg, conn=conn, plan=plan)
    finally:
        conn.close()
    print(f"{result.job}: {result.status}" + (f" ({result.note})" if result.note else ""))
    return result.exit_code


def _token_report(args: argparse.Namespace, cfg: CommsConfig) -> int:
    from . import harness

    path = Path(args.agent_run_id).expanduser()
    if not path.is_file():
        from eos_kb import remote_agents

        run_id = args.agent_run_id
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", run_id):
            raise CommsError(f"agent_run_id: {run_id!r} is not a run id", "agent_run_id")
        path = remote_agents._runs_root(cfg.profile) / run_id / "output.log"
    if not path.is_file():
        raise CommsError(f"agent_run_id: no output log at {path}", "agent_run_id")
    print(harness.render_token_report(harness.token_report(path)))
    return 0


def _status(cfg: CommsConfig, conn=None) -> int:
    db = conn or store.open_store(cfg.profile)
    try:
        now = store.utc_now()
        for row in ledger.last_runs(db):
            tokens = f" tokens {row['tokens_in']}/{row['tokens_out']}" if row["tokens_in"] is not None else ""
            items = f" items {row['items_touched']}" if row["items_touched"] else ""
            print(f"{row['job']}: {row['status']} at {row['started_at']} on {row['harness'] or '-'}{tokens}{items}")
            if row["status"] in _NOTE_STATUSES and row["note"]:
                print(f"  {row['note']}")
        for agent, cap in cfg.harness.daily_caps.items():
            used = ledger.runs_today(db, agent, cfg.delivery.timezone, now)
            print(f"cap {agent}: {used}/{cap} today")
    finally:
        if conn is None:
            db.close()
    return 0


def _reindex(args: argparse.Namespace, cfg: CommsConfig) -> int:
    root = kb_root.knowledge_root(cfg.profile, override=args.kb)
    if not root.is_dir():
        raise CommsError(f"kb: {root} is not a directory", "kb")
    conn = store.open_store(cfg.profile)
    try:
        report = reindex.reindex(conn, root)
        bad = conn.execute("SELECT path, error FROM reindex_errors ORDER BY path").fetchall()
    finally:
        conn.close()
    print(f"ok: indexed {report.cases} cases, {report.subdecisions} sub-decisions, {report.risks} risk items "
          f"from {root}")
    for row in bad:
        print(f"error: {row['path']}: {row['error']}")
    return 0


def _autonomy_change(action: str, kind: str | None, cfg: CommsConfig) -> int:
    """Grant or revoke autonomy for one case kind. Only at a terminal, only by the user, never in a job."""
    if os.environ.get(JOB_RUN_ENV):
        raise CommsError("autonomy: refused, this runs inside a comms job; only the user grants or revokes",
                         "autonomy")
    if not kind:
        raise CommsError(f"autonomy: {action} needs a case kind ({', '.join(KINDS)})", "kind")
    if kind not in KINDS:
        raise CommsError(f"kind: {kind!r} is not a case kind ({', '.join(KINDS)})", "kind")
    if not sys.stdin.isatty():
        raise CommsError(f"autonomy: {action} needs an interactive terminal", "autonomy")
    typed = input(f"Type the kind name ({kind}) to {action} autonomy for it: ")
    if typed.strip() != kind:
        raise CommsError(f"autonomy: confirmation did not match {kind!r}; nothing changed", "autonomy")
    conn = store.open_store(cfg.profile)
    try:
        if action == "grant":
            shadow.grant(conn, kind, store.utc_now())
            print(f"granted: {kind}")
        else:
            fallen = shadow.revoke(conn, kind, store.utc_now())
            print(f"revoked: {kind} ({fallen} open self-confirmations fell back to unconfirmed)")
    finally:
        conn.close()
    return 0


def _autonomy(args: argparse.Namespace, cfg: CommsConfig) -> int:
    if args.action:
        return _autonomy_change(args.action, args.kind, cfg)
    if args.kind:
        raise CommsError("autonomy: a case kind needs grant or revoke before it", "kind")
    conn = store.open_store(cfg.profile)
    try:  # the report only reads; nothing here can grant
        print(shadow.report(conn)["text"])
        print(guesses.guess_report(conn)["text"])
    finally:
        conn.close()
    return 0


def _backup(args: argparse.Namespace, cfg: CommsConfig) -> int:
    conn = store.open_store(cfg.profile)
    try:
        dest = Path(args.dest).expanduser() if args.dest else store.store_path(cfg.profile).parent / "backups"
        target = store.backup(conn, dest)
    finally:
        conn.close()
    info = store.verify_backup(target)
    print(f"ok: {target} (integrity {info['integrity']}, schema {info['version']})")
    return 0 if info["integrity"] == "ok" else 1


def _store_scan(args: argparse.Namespace, cfg: CommsConfig) -> int:
    from . import store_scan

    conn = store.open_store(cfg.profile)
    try:
        result = store_scan.scan_with_backup(conn, store.store_path(cfg.profile).parent, cfg.filters,
                                             apply=args.apply, keep_raw_backup=args.keep_raw_backup)
    finally:
        conn.close()
    print(store_scan.render(result))
    return 0


def _install(args: argparse.Namespace, cfg: CommsConfig) -> int:
    report = schedule.install(cfg, _platform(args.platform))
    for path in report.written:
        print(f"wrote: {path}")
    for name, reason in report.skipped:
        print(f"skipped: {name} ({reason})")
    for path in report.removed:
        print(f"removed: {path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    profile = args.profile or os.environ.get("EOS_COMMS_PROFILE")
    if not profile:
        print("error: profile: pass --profile or set EOS_COMMS_PROFILE", file=sys.stderr)
        return 2
    try:
        cfg = _load(profile, args.config)
        if args.command == "validate":
            print(f"ok: {cfg.path}")
            return 0
        if args.command == "run":
            return _run(args, cfg)
        if args.command == "status":
            return _status(cfg)
        if args.command == "backfill":
            return _backfill(args, cfg)
        if args.command == "token-report":
            return _token_report(args, cfg)
        if args.command == "reindex":
            return _reindex(args, cfg)
        if args.command == "autonomy":
            return _autonomy(args, cfg)
        if args.command == "backup":
            return _backup(args, cfg)
        if args.command == "store-scan":
            return _store_scan(args, cfg)
        if args.command == "install":
            return _install(args, cfg)
        for path in schedule.uninstall(cfg, _platform(args.platform)):
            print(f"removed: {path}")
        return 0
    except CommsError as exc:
        print(f"error: {_error_text(exc)}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"error: command failed: {' '.join(map(str, exc.cmd))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
