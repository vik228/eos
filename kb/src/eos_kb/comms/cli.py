"""eos-comms: validate, install, run, status, uninstall and backup for the comms KB."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from . import ledger, schedule, store
from .config import CommsConfig, load_config
from .errors import CommsError
from .runner import RunResult, run_job, run_pre_batch

PRE_BATCH = "pre_batch"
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
    backup = sub.add_parser("backup")
    backup.add_argument("--dest", default=None)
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
        if args.command == "backup":
            return _backup(args, cfg)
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
