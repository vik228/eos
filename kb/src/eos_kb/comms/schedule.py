"""Resolve comms job schedules and render launchd and systemd user timers.

launchd has no time zone: calendar times are converted to the machine's local zone when
`install` runs, using today's UTC offset. Run `eos-comms install` again after a daylight
saving change. systemd gets the delivery time zone as a suffix and needs no re-run.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Mapping
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from eos_kb.paths import eos_root

from .config import BUILT_AGENT_JOBS, BUILT_CODE_JOBS, CommsConfig, JobConfig, _WINDOW_RE

# Minutes before each batch time. Order is sync -> triage -> card_research, so a new tag
# reaches the next batch. Any other job with before_batch uses the default.
BEFORE_BATCH_OFFSETS = {"sync": 20, "triage": 15, "card_research": 10}
BEFORE_BATCH_DEFAULT = 20
RUNNABLE_JOBS = (*BUILT_AGENT_JOBS, *BUILT_CODE_JOBS)
# Installed as one ordered sequence (`eos-comms run pre_batch`) when they keep their default schedules.
PRE_BATCH = "pre_batch"
PRE_BATCH_JOBS = ("sync", "triage", "card_research", "batch_notify")
# launchd and systemd start jobs with almost no PATH. The job gets the PATH of the shell that ran
# `install`, so the harness wrapper finds the same tools as in a terminal. This is the fallback.
DEFAULT_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_PASS_ENV = ("EOS_PROFILE_ROOT", "EOS_COMMS_STATE_ROOT", "EOS_KB_HOME", "EOS_KB_PYTHON", "EOS_COMMS_LOG_ROOT")


@dataclass(frozen=True)
class CalendarTime:
    hour: int
    minute: int
    weekday: int | None = None  # 0 = Monday


@dataclass(frozen=True)
class Schedule:
    interval_seconds: int | None = None
    calendar: tuple[CalendarTime, ...] = ()


def _hhmm(text: str) -> tuple[int, int]:
    hour, minute = text.split(":")
    return int(hour), int(minute)


def resolve_schedule(job: JobConfig, batch_times: tuple[str, ...]) -> Schedule:
    """Turn a schedule string into an interval or a list of times in the delivery zone."""
    text = job.schedule
    if text == "before_batch":
        offset = BEFORE_BATCH_OFFSETS.get(job.name, BEFORE_BATCH_DEFAULT)
        times = []
        for item in batch_times:
            hour, minute = _hhmm(item)
            total = (hour * 60 + minute - offset) % (24 * 60)
            times.append(CalendarTime(total // 60, total % 60))
        return Schedule(calendar=tuple(times))
    if text == "batch_times":
        return Schedule(calendar=tuple(CalendarTime(*_hhmm(item)) for item in batch_times))
    if text == "hourly":
        return Schedule(interval_seconds=3600)
    window = _WINDOW_RE.fullmatch(text)
    if window:
        step, start, end = window.groups()
        first, last = (h * 60 + m for h, m in (_hhmm(start), _hhmm(end)))
        return Schedule(calendar=tuple(CalendarTime(t // 60, t % 60)
                                       for t in range(first, last, int(step))))
    match = re.fullmatch(r"every (\d+)m", text)
    if match:
        return Schedule(interval_seconds=int(match.group(1)) * 60)
    if text.startswith("daily "):
        return Schedule(calendar=(CalendarTime(*_hhmm(text[6:])),))
    if text == "weekly":
        return Schedule(calendar=(CalendarTime(9, 0, 0),))
    parts = text.split()
    if len(parts) == 3 and parts[0] == "weekly":
        return Schedule(calendar=(CalendarTime(*_hhmm(parts[2]), _DAYS.index(parts[1])),))
    raise ValueError(f"unknown schedule: {text}")


def local_zone() -> tzinfo:
    return datetime.now().astimezone().tzinfo or ZoneInfo("UTC")


def to_local(entry: CalendarTime, delivery_tz: str, zone: tzinfo, *, today: datetime | None = None) -> CalendarTime:
    """Convert a delivery-zone time to `zone`, using the UTC offsets in effect around today."""
    source = ZoneInfo(delivery_tz)
    base = (today or datetime.now(source)).astimezone(source)
    day = base.date()
    if entry.weekday is not None:
        day = day + timedelta(days=(entry.weekday - day.weekday()) % 7)
    moment = datetime(day.year, day.month, day.day, entry.hour, entry.minute, tzinfo=source).astimezone(zone)
    return CalendarTime(moment.hour, moment.minute, None if entry.weekday is None else moment.weekday())


def _template(name: str, environ: Mapping[str, str]) -> str:
    root = Path(environ["EOS_ROOT"]).expanduser() if environ.get("EOS_ROOT") else eos_root()
    for folder in ("launchd", "systemd"):
        path = root / "configs" / folder / name
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise FileNotFoundError(name)


def _fill(template: str, values: Mapping[str, str]) -> str:
    for key, value in values.items():
        template = template.replace(f"__{key}__", value)
    return template


def _home(environ: Mapping[str, str]) -> Path:
    return Path(environ.get("HOME", str(Path.home()))).expanduser()


def _root(environ: Mapping[str, str]) -> Path:
    return Path(environ["EOS_ROOT"]).expanduser() if environ.get("EOS_ROOT") else eos_root()


def log_root(platform: str, environ: Mapping[str, str]) -> Path:
    configured = environ.get("EOS_COMMS_LOG_ROOT")
    if configured:
        return Path(configured.replace("$HOME", str(_home(environ)))).expanduser()
    if platform == "darwin":
        return _home(environ) / "Library" / "Logs" / "eos-comms"
    return _home(environ) / ".local" / "state" / "eos-comms" / "logs"


def label(profile: str, job: str) -> str:
    return f"com.eos.comms.{profile}.{job}"


def unit_name(profile: str, job: str) -> str:
    return f"eos-comms-{profile}-{job}"


def _install_dir(platform: str, environ: Mapping[str, str]) -> Path:
    if platform == "darwin":
        return _home(environ) / "Library" / "LaunchAgents"
    config = environ.get("XDG_CONFIG_HOME")
    return (Path(config) if config else _home(environ) / ".config") / "systemd" / "user"


def _passed_env(environ: Mapping[str, str]) -> dict[str, str]:
    values = {"EOS_ROOT": str(_root(environ)), "HOME": str(_home(environ)),
              "PATH": environ.get("PATH") or DEFAULT_PATH}
    values.update({k: environ[k] for k in _PASS_ENV if environ.get(k)})
    return values


def _plist_array(items: list[str]) -> str:
    return "".join(f"\n    <string>{escape(item)}</string>" for item in items) + "\n  "


def _plist_schedule(cfg: CommsConfig, schedule: Schedule, zone: tzinfo) -> str:
    if schedule.interval_seconds is not None:
        return f"  <key>StartInterval</key><integer>{schedule.interval_seconds}</integer>"
    rows = []
    for entry in schedule.calendar:
        local = to_local(entry, cfg.delivery.timezone, zone)
        day = "" if local.weekday is None else f"<key>Weekday</key><integer>{(local.weekday + 1) % 7}</integer>"
        rows.append(f"    <dict>{day}<key>Hour</key><integer>{local.hour}</integer>"
                    f"<key>Minute</key><integer>{local.minute}</integer></dict>")
    return "  <key>StartCalendarInterval</key>\n  <array>\n" + "\n".join(rows) + "\n  </array>"


def render_plist(cfg: CommsConfig, job: JobConfig, schedule: Schedule, environ: Mapping[str, str],
                 zone: tzinfo | None = None) -> str:
    profile = cfg.profile
    logs = log_root("darwin", environ)
    env_xml = "".join(f"\n    <key>{escape(k)}</key><string>{escape(v)}</string>"
                      for k, v in _passed_env(environ).items()) + "\n  "
    args = [str(_root(environ) / "scripts" / "eos-comms"), "--profile", profile, "run", job.name]
    return _fill(_template("com.eos.comms.job.plist.in", environ), {
        "LABEL": escape(label(profile, job.name)), "PROGRAM_ARGUMENTS": _plist_array(args),
        "ENVIRONMENT": env_xml, "SCHEDULE": _plist_schedule(cfg, schedule, zone or local_zone()),
        "STDOUT": escape(str(logs / f"{profile}-{job.name}.log")),
        "STDERR": escape(str(logs / f"{profile}-{job.name}.error.log")),
    })


def _sd_quote(value: str, *, expand_vars: bool = True) -> str:
    """Quote for a unit file. `$VAR` is expanded only in ExecStart, so `$$` is used only there.

    Environment= values are stored as written: a doubled `$$` would be kept as two characters.
    """
    text = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (text.replace("$", "$$") if expand_vars else text) + '"'


def _timer_lines(cfg: CommsConfig, schedule: Schedule) -> str:
    if schedule.interval_seconds is not None:
        minutes = max(schedule.interval_seconds // 60, 1)
        return f"OnBootSec=2min\nOnUnitActiveSec={minutes}min"
    lines = []
    for entry in schedule.calendar:
        day = "" if entry.weekday is None else f"{_DAYS[entry.weekday].capitalize()} "
        lines.append(f"OnCalendar={day}*-*-* {entry.hour:02d}:{entry.minute:02d}:00 {cfg.delivery.timezone}")
    return "\n".join(lines) + "\nPersistent=true"


def render_systemd(cfg: CommsConfig, job: JobConfig, schedule: Schedule,
                   environ: Mapping[str, str]) -> tuple[str, str]:
    profile = cfg.profile
    logs = log_root("linux", environ)
    description = f"EOS comms {job.name} ({profile})"
    exec_start = " ".join(_sd_quote(a) for a in
                          [str(_root(environ) / "scripts" / "eos-comms"), "--profile", profile, "run", job.name])
    env_lines = "\n".join(f"Environment={_sd_quote(f'{k}={v}', expand_vars=False)}" for k, v in _passed_env(environ).items())
    service = _fill(_template("eos-comms-job.service.in", environ), {
        "DESCRIPTION": description, "EXEC_START": exec_start, "ENVIRONMENT": env_lines,
        "STDOUT": str(logs / f"{profile}-{job.name}.log"), "STDERR": str(logs / f"{profile}-{job.name}.error.log"),
    })
    timer = _fill(_template("eos-comms-job.timer.in", environ), {
        "DESCRIPTION": description, "TIMER_LINES": _timer_lines(cfg, schedule),
        "SERVICE_UNIT": f"{unit_name(profile, job.name)}.service",
    })
    return service, timer


@dataclass
class InstallReport:
    written: list[Path]
    skipped: list[tuple[str, str]]
    removed: list[Path]


def _skip_load(environ: Mapping[str, str]) -> bool:
    return environ.get("EOS_SKIP_LAUNCHCTL") == "1"


def _run(command: list[str], check: bool) -> None:
    subprocess.run(command, check=check, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _unload(platform: str, path: Path, environ: Mapping[str, str]) -> None:
    if _skip_load(environ) or not path.exists():
        return
    if platform == "darwin":
        _run(["launchctl", "bootout", f"gui/{os.getuid()}", str(path)], False)
    elif path.suffix == ".timer":
        _run(["systemctl", "--user", "disable", "--now", path.name], False)


def _write(path: Path, text: str, lint: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if lint and shutil.which("plutil"):
        try:
            _run(["plutil", "-lint", str(tmp)], True)
        except subprocess.CalledProcessError:
            tmp.unlink(missing_ok=True)
            raise
    os.replace(tmp, path)


def _own_files(platform: str, profile: str, directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    if platform == "darwin":
        pattern = re.compile(rf"^com\.eos\.comms\.{re.escape(profile)}\.[a-z_]+\.plist$")
    else:
        pattern = re.compile(rf"^eos-comms-{re.escape(profile)}-[a-z_]+\.(service|timer)$")
    return sorted(p for p in directory.iterdir() if pattern.match(p.name))


def pre_batch_grouped(cfg: CommsConfig) -> bool:
    """True when sync, triage and card_research run before each batch and batch_notify at it."""
    jobs = cfg.jobs
    return (all(name in jobs and jobs[name].runner == "agent" for name in PRE_BATCH_JOBS)
            and all(jobs[name].schedule == "before_batch" for name in PRE_BATCH_JOBS[:3])
            and jobs["batch_notify"].schedule == "batch_times")


def _scheduled_jobs(cfg: CommsConfig) -> tuple[list[JobConfig], list[tuple[str, str]]]:
    grouped = pre_batch_grouped(cfg)
    jobs: list[JobConfig] = []
    skipped: list[tuple[str, str]] = []
    for name, job in cfg.jobs.items():
        if name not in RUNNABLE_JOBS:
            skipped.append((name, "not built in this release"))
        elif not (grouped and name in PRE_BATCH_JOBS):
            jobs.append(job)
    if grouped:
        # Starts at the sync offset; the sequence waits for the batch time before batch_notify.
        jobs.insert(0, replace(cfg.jobs["sync"], name=PRE_BATCH))
    return jobs, skipped


def install(cfg: CommsConfig, platform: str, environ: Mapping[str, str] | None = None,
            zone: tzinfo | None = None) -> InstallReport:
    env = os.environ if environ is None else environ
    directory = _install_dir(platform, env)
    log_root(platform, env).mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    jobs, skipped = _scheduled_jobs(cfg)
    for job in jobs:
        name = job.name
        schedule = resolve_schedule(replace(job, name="sync") if name == PRE_BATCH else job,
                                    cfg.delivery.batch_times)
        if platform == "darwin":
            path = directory / f"{label(cfg.profile, name)}.plist"
            _write(path, render_plist(cfg, job, schedule, env, zone), True)
            written.append(path)
        else:
            service, timer = render_systemd(cfg, job, schedule, env)
            base = unit_name(cfg.profile, name)
            _write(directory / f"{base}.service", service, False)
            _write(directory / f"{base}.timer", timer, False)
            written.extend([directory / f"{base}.service", directory / f"{base}.timer"])
    removed = [p for p in _own_files(platform, cfg.profile, directory) if p not in written]
    for path in removed:
        _unload(platform, path, env)
        path.unlink(missing_ok=True)
    _load(platform, written, env)
    return InstallReport(written, skipped, removed)


def _load(platform: str, written: list[Path], environ: Mapping[str, str]) -> None:
    if _skip_load(environ) or not written:
        return
    if platform == "darwin":
        for path in written:
            _run(["launchctl", "bootout", f"gui/{os.getuid()}", str(path)], False)
            _run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], True)
        return
    _run(["systemctl", "--user", "daemon-reload"], True)
    for path in written:
        if path.suffix == ".timer":
            _run(["systemctl", "--user", "enable", "--now", path.name], True)


def uninstall(cfg: CommsConfig, platform: str, environ: Mapping[str, str] | None = None) -> list[Path]:
    env = os.environ if environ is None else environ
    removed = _own_files(platform, cfg.profile, _install_dir(platform, env))
    for path in removed:
        _unload(platform, path, env)
        path.unlink(missing_ok=True)
    if platform == "linux" and removed and not _skip_load(env):
        _run(["systemctl", "--user", "daemon-reload"], False)
    return removed
