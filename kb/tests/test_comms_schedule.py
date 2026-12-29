from __future__ import annotations

import os
import plistlib
import shutil
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from eos_kb.comms import schedule
from eos_kb.comms.config import JobConfig, parse_config

REPO = Path(__file__).resolve().parents[2]
UTC, IST = ZoneInfo("UTC"), ZoneInfo("Asia/Kolkata")


def cfg():
    data = yaml.safe_load((REPO / "configs" / "comms" / "comms.example.yaml").read_text())
    return parse_config(data, profile="work")


def job(text: str) -> JobConfig:
    return JobConfig("sync", text, "agent", size="small", skill="comms-sync")


def env(tmp_path: Path) -> dict[str, str]:
    return {"EOS_ROOT": str(REPO), "HOME": str(tmp_path), "EOS_SKIP_LAUNCHCTL": "1"}


def times(text: str, batch=("10:00", "14:00", "18:00")):
    return [(t.hour, t.minute, t.weekday) for t in schedule.resolve_schedule(job(text), batch).calendar]


def named_times(name: str, batch=("10:00", "14:00", "18:00")):
    item = JobConfig(name, "before_batch", "agent", size="small", skill="x")
    return [(t.hour, t.minute) for t in schedule.resolve_schedule(item, batch).calendar]


def test_before_batch_is_staggered_sync_triage_card_research_with_midnight_wrap():
    assert times("before_batch") == [(9, 40, None), (13, 40, None), (17, 40, None)]
    assert named_times("triage") == [(9, 45), (13, 45), (17, 45)]
    assert named_times("card_research") == [(9, 50), (13, 50), (17, 50)]
    assert named_times("other") == [(9, 40), (13, 40), (17, 40)]
    assert named_times("sync", ("00:05",)) == [(23, 45)]
    assert named_times("triage", ("00:05",)) == [(23, 50)]
    assert named_times("card_research", ("00:05",)) == [(23, 55)]
    assert times("batch_times") == [(10, 0, None), (14, 0, None), (18, 0, None)]


def test_interval_and_fixed_schedules():
    assert schedule.resolve_schedule(job("every 30m"), ()).interval_seconds == 1800
    assert schedule.resolve_schedule(job("hourly"), ()).interval_seconds == 3600
    assert times("daily 03:00", ()) == [(3, 0, None)]
    assert times("weekly", ()) == [(9, 0, 0)]
    assert times("weekly fri 16:30", ()) == [(16, 30, 4)]


def test_optional_usage_jobs_render_with_existing_templates(tmp_path):
    from dataclasses import replace

    c, e = cfg(), env(tmp_path)
    jobs = {
        "usage_snapshot": JobConfig("usage_snapshot", "daily 23:55", "code"),
        "usage_report": JobConfig("usage_report", "weekly fri 09:00", "agent", size="small",
                                  skill="comms-usage-report", post="self_channel_only", fallback=False),
    }
    c = replace(c, jobs=jobs)
    scheduled, skipped = schedule._scheduled_jobs(c)
    assert {j.name for j in scheduled} == set(jobs) and not skipped
    for name, expected, systemd in [
        ("usage_snapshot", {"Hour": 18, "Minute": 25}, "OnCalendar=*-*-* 23:55:00 Asia/Kolkata"),
        ("usage_report", {"Weekday": 5, "Hour": 3, "Minute": 30}, "OnCalendar=Fri *-*-* 09:00:00 Asia/Kolkata"),
    ]:
        job = jobs[name]
        resolved = schedule.resolve_schedule(job, c.delivery.batch_times)
        plist = plistlib.loads(schedule.render_plist(c, job, resolved, e, UTC).encode())
        assert plist["StartCalendarInterval"] == [expected]
        assert plist["ProgramArguments"][-1] == name
        service, timer = schedule.render_systemd(c, job, resolved, e)
        assert systemd in timer and f'"{name}"' in service


def test_timezone_conversion_to_local_zone():
    entry = schedule.CalendarTime(10, 0)
    assert schedule.to_local(entry, "Asia/Kolkata", UTC) == schedule.CalendarTime(4, 30)
    assert schedule.to_local(entry, "Asia/Kolkata", IST) == schedule.CalendarTime(10, 0)
    # crossing midnight moves the weekday for weekly entries
    weekly = schedule.CalendarTime(1, 0, 0)
    assert schedule.to_local(weekly, "Asia/Kolkata", UTC) == schedule.CalendarTime(19, 30, 6)


def test_conversion_follows_ambient_local_zone():
    local = schedule.local_zone()
    got = schedule.to_local(schedule.CalendarTime(10, 0), "Asia/Kolkata", local)
    expected = {"UTC": (4, 30), "Asia/Kolkata": (10, 0)}.get(os.environ.get("TZ", ""))
    if expected:
        assert (got.hour, got.minute) == expected


def test_plist_parses_with_interval_and_calendar(tmp_path):
    c = cfg()
    text = schedule.render_plist(c, c.jobs["light_check"], schedule.resolve_schedule(c.jobs["light_check"], c.delivery.batch_times), env(tmp_path), UTC)
    data = plistlib.loads(text.encode())
    assert data["Label"] == "com.eos.comms.work.light_check" and data["StartInterval"] == 1800
    assert data["ProgramArguments"] == [str(REPO / "scripts" / "eos-comms"), "--profile", "work", "run", "light_check"]
    assert data["EnvironmentVariables"]["EOS_ROOT"] == str(REPO) and data["RunAtLoad"] is False
    assert data["StandardOutPath"].endswith("Library/Logs/eos-comms/work-light_check.log")
    text = schedule.render_plist(c, c.jobs["sync"], schedule.resolve_schedule(c.jobs["sync"], c.delivery.batch_times), env(tmp_path), UTC)
    calendar = plistlib.loads(text.encode())["StartCalendarInterval"]
    assert [(d["Hour"], d["Minute"]) for d in calendar] == [(4, 10), (8, 10), (12, 10)]


def test_plist_values_are_xml_escaped(tmp_path):
    e = {**env(tmp_path), "EOS_KB_PYTHON": "/tmp/a&b <x>/python"}
    c = cfg()
    data = plistlib.loads(schedule.render_plist(c, c.jobs["sync"], schedule.Schedule(interval_seconds=300), e, UTC).encode())
    assert data["EnvironmentVariables"]["EOS_KB_PYTHON"] == "/tmp/a&b <x>/python"


def test_systemd_files(tmp_path):
    c = cfg()
    service, timer = schedule.render_systemd(c, c.jobs["sync"], schedule.resolve_schedule(c.jobs["sync"], c.delivery.batch_times), env(tmp_path))
    assert "Type=oneshot" in service and f'"{REPO}/scripts/eos-comms" "--profile" "work" "run" "sync"' in service
    assert "OnCalendar=*-*-* 09:40:00 Asia/Kolkata" in timer and "OnCalendar=*-*-* 17:40:00 Asia/Kolkata" in timer
    assert "Unit=eos-comms-work-sync.service" in timer and "WantedBy=timers.target" in timer
    _, weekly = schedule.render_systemd(c, c.jobs["watch_refresh"], schedule.resolve_schedule(c.jobs["watch_refresh"], ()), env(tmp_path))
    assert "OnCalendar=Mon *-*-* 09:00:00 Asia/Kolkata" in weekly
    _, every = schedule.render_systemd(c, c.jobs["light_check"], schedule.resolve_schedule(c.jobs["light_check"], ()), env(tmp_path))
    assert "OnUnitActiveSec=30min" in every
    _, daily = schedule.render_systemd(c, c.jobs["case_extract"], schedule.resolve_schedule(c.jobs["case_extract"], ()), env(tmp_path))
    assert "OnCalendar=*-*-* 02:00:00 Asia/Kolkata" in daily
    service, hourly = schedule.render_systemd(c, c.jobs["sitting_prep"], schedule.resolve_schedule(c.jobs["sitting_prep"], ()), env(tmp_path))
    assert "OnUnitActiveSec=60min" in hourly and '"run" "sitting_prep"' in service


def test_install_darwin_writes_runnable_jobs_only_and_cleans_stale(tmp_path):
    c, e = cfg(), env(tmp_path)
    directory = tmp_path / "Library" / "LaunchAgents"
    directory.mkdir(parents=True)
    stale = directory / "com.eos.comms.work.watch_refresh.plist"
    other = directory / "com.eos.comms.personal.sync.plist"
    stale.write_text("x"); other.write_text("x")
    report = schedule.install(c, "darwin", e, UTC)
    names = sorted(p.name for p in report.written)
    assert names == sorted(f"com.eos.comms.work.{j}.plist" for j in ("pre_batch", "light_check", "case_extract", "sitting_prep", "text_expiry"))
    assert {n for n, _ in report.skipped} == {"watch_refresh", "store_check"}
    assert not stale.exists() and other.exists() and report.removed == [stale]
    for path in report.written:
        plistlib.loads(path.read_bytes())
    by_name = {p.name: plistlib.loads(p.read_bytes()) for p in report.written}
    case = by_name["com.eos.comms.work.case_extract.plist"]
    assert case["ProgramArguments"][-2:] == ["run", "case_extract"]
    assert case["StartCalendarInterval"] == [{"Hour": 20, "Minute": 30}]  # 02:00 Asia/Kolkata in UTC
    sitting = by_name["com.eos.comms.work.sitting_prep.plist"]
    assert sitting["ProgramArguments"][-2:] == ["run", "sitting_prep"]
    assert sitting["StartInterval"] == 3600
    if shutil.which("plutil"):
        assert os.system(f"plutil -lint {report.written[0]} >/dev/null") == 0
    assert (tmp_path / "Library" / "Logs" / "eos-comms").is_dir()
    assert sorted(p.name for p in schedule.uninstall(c, "darwin", e)) == names
    assert not any(p.exists() for p in report.written) and other.exists()


def test_install_and_uninstall_linux(tmp_path):
    c, e = cfg(), env(tmp_path)
    report = schedule.install(c, "linux", e)
    base = tmp_path / ".config" / "systemd" / "user"
    assert (base / "eos-comms-work-pre_batch.timer").is_file() and (base / "eos-comms-work-pre_batch.service").is_file()
    assert "OnCalendar=*-*-* 09:40:00 Asia/Kolkata" in (base / "eos-comms-work-pre_batch.timer").read_text()
    assert not (base / "eos-comms-work-sync.timer").exists() and len(report.written) == 10
    assert len(schedule.uninstall(c, "linux", e)) == 10 and not list(base.iterdir())


def test_install_never_calls_launchctl_when_skipped(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not run external commands")
    monkeypatch.setattr(schedule.subprocess, "run", boom)
    monkeypatch.setattr(schedule.shutil, "which", lambda name: None)
    schedule.install(cfg(), "darwin", env(tmp_path), UTC)
    schedule.install(cfg(), "linux", env(tmp_path))


def test_systemd_environment_dollar_is_literal_but_exec_start_is_escaped(tmp_path):
    c = cfg()
    environ = {**env(tmp_path), "EOS_KB_HOME": "/tmp/a$b%c"}
    service, _ = schedule.render_systemd(
        c, c.jobs["sync"], schedule.resolve_schedule(c.jobs["sync"], c.delivery.batch_times), environ)
    assert 'Environment="EOS_KB_HOME=/tmp/a$b%%c"' in service
    assert "$$" not in service
    assert schedule._sd_quote("a$b") == '"a$$b"'


def test_failed_plutil_lint_removes_tmp_file(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(schedule.shutil, "which", lambda name: "/usr/bin/plutil")

    def fail(command, check):
        raise subprocess.CalledProcessError(1, command)
    monkeypatch.setattr(schedule, "_run", fail)
    target = tmp_path / "x.plist"
    with pytest.raises(subprocess.CalledProcessError):
        schedule._write(target, "bad", True)
    assert not target.exists() and not (tmp_path / "x.plist.tmp").exists()


def _doctor_tools() -> list[str]:
    """The tools the harness wrapper's startup check (`eos doctor`) requires on PATH."""
    import re
    match = re.search(r"for tool in ([^;]+); do", (REPO / "scripts" / "eos").read_text())
    assert match, "eos doctor tool list not found"
    return match.group(1).split()


def _fake_tools(tmp_path: Path) -> Path:
    tools = tmp_path / "install-shell-bin"
    tools.mkdir()
    for name in _doctor_tools():
        exe = tools / name
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)
    return tools


def test_rendered_job_can_resolve_the_harness_wrapper_tools(tmp_path):
    import subprocess
    tools = _fake_tools(tmp_path)
    e = {**env(tmp_path), "PATH": f"{tools}:/usr/bin:/bin"}
    c = cfg()
    data = plistlib.loads(schedule.render_plist(
        c, c.jobs["light_check"], schedule.Schedule(interval_seconds=1800), e, UTC).encode())
    rendered = data["EnvironmentVariables"]
    assert rendered["HOME"] == str(tmp_path) and rendered["PATH"] == f"{tools}:/usr/bin:/bin"
    # launchd starts the job with only the rendered variables.
    check = "for t in " + " ".join(_doctor_tools()) + '; do command -v "$t" >/dev/null || { echo "missing $t"; exit 1; }; done'
    probe = subprocess.run(["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in rendered.items()), "/bin/sh", "-c", check],
                           capture_output=True, text=True)
    assert probe.returncode == 0, probe.stdout + probe.stderr
    service, _ = schedule.render_systemd(c, c.jobs["light_check"], schedule.Schedule(interval_seconds=1800), e)
    assert f'Environment="PATH={tools}:/usr/bin:/bin"' in service and f'Environment="HOME={tmp_path}"' in service


def test_rendered_job_without_install_path_uses_the_system_default(tmp_path):
    c = cfg()
    e = {k: v for k, v in env(tmp_path).items() if k != "PATH"}
    data = plistlib.loads(schedule.render_plist(
        c, c.jobs["light_check"], schedule.Schedule(interval_seconds=1800), e, UTC).encode())
    assert data["EnvironmentVariables"]["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"


def test_pre_batch_jobs_install_as_one_sequence_at_the_sync_offset(tmp_path):
    c, e = cfg(), env(tmp_path)
    report = schedule.install(c, "darwin", e, UTC)
    names = sorted(p.name for p in report.written)
    assert names == sorted(f"com.eos.comms.work.{j}.plist" for j in ("pre_batch", "light_check", "case_extract", "sitting_prep", "text_expiry"))
    data = plistlib.loads((tmp_path / "Library" / "LaunchAgents" / "com.eos.comms.work.pre_batch.plist").read_bytes())
    assert data["ProgramArguments"][-2:] == ["run", "pre_batch"]
    assert [(d["Hour"], d["Minute"]) for d in data["StartCalendarInterval"]] == [(4, 10), (8, 10), (12, 10)]


def test_pre_batch_jobs_with_custom_schedules_stay_separate(tmp_path):
    from dataclasses import replace
    c = cfg()
    c = replace(c, jobs={**c.jobs, "triage": replace(c.jobs["triage"], schedule="hourly")})
    names = sorted(p.name for p in schedule.install(c, "darwin", env(tmp_path), UTC).written)
    assert "com.eos.comms.work.pre_batch.plist" not in names and "com.eos.comms.work.triage.plist" in names


@pytest.mark.parametrize(("text", "expected"), [
    ("every 15m 09:10-10:00", [(9, 10, None), (9, 25, None), (9, 40, None), (9, 55, None)]),
    ("every 30m 23:00-24:00", [(23, 0, None), (23, 30, None)]),
])
def test_window_is_calendar_times_in_the_delivery_zone(text, expected, tmp_path):
    from dataclasses import replace
    from eos_kb.comms.config import _check_schedule

    assert _check_schedule(text, "schedule") == text
    item = job(text)
    resolved = schedule.resolve_schedule(item, ())
    assert times(text) == expected and resolved.interval_seconds is None
    c = replace(cfg(), delivery=replace(cfg().delivery, timezone="Asia/Kolkata"))
    plist = plistlib.loads(schedule.render_plist(c, item, resolved, env(tmp_path), UTC).encode())
    local = [schedule.to_local(t, c.delivery.timezone, UTC) for t in resolved.calendar]
    assert [(t["Hour"], t["Minute"]) for t in plist["StartCalendarInterval"]] == [
        (t.hour, t.minute) for t in local]
    _, timer = schedule.render_systemd(c, item, resolved, env(tmp_path))
    assert timer.count("OnCalendar=") == len(expected)
    assert "Asia/Kolkata" in timer and "OnUnitActiveSec" not in timer


@pytest.mark.parametrize("text", ["every 7m 09:00-10:00", "every 0m 09:00-10:00",
    "every 90m 09:00-10:00", "every 15m 24:00-24:00", "every 15m 09:00-24:01",
    "every 15m 10:00-09:00", "every 15m 09:60-10:00", "every 15m 09:00-09:00"])
def test_invalid_window_is_rejected_by_config(text):
    from eos_kb.comms.config import _check_schedule
    from eos_kb.comms.errors import CommsConfigError

    with pytest.raises(CommsConfigError):
        _check_schedule(text, "jobs.light_check.schedule")
