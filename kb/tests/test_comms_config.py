from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from eos_kb.comms.config import KNOWN_JOBS, comms_config_path, load_config, parse_config
from eos_kb.comms.errors import CommsConfigError, CommsError

FIXTURE = Path(__file__).parent / "fixtures" / "comms" / "valid.yaml"


def base() -> dict:
    return deepcopy(yaml.safe_load(FIXTURE.read_text()))


def mutate(fn):
    data = base()
    fn(data)
    return data


def fails(data, key):
    with pytest.raises(CommsConfigError) as info:
        parse_config(data)
    assert info.value.key == key
    assert key in str(info.value)
    assert isinstance(info.value, CommsError)


def test_valid_fixture_loads(tmp_path):
    cfg = load_config("work", path=FIXTURE, environ={"EOS_ROOT": str(tmp_path)})
    assert cfg.profile == "work" and cfg.self_channel == "self-dm"
    assert set(cfg.jobs) == set(KNOWN_JOBS) - {"usage_snapshot", "usage_report"}
    assert cfg.jobs["light_check"].post == "self_channel_only"
    assert cfg.jobs["sync"].post == "none" and cfg.jobs["case_extract"].kb_write == "propose"
    assert cfg.harness.model_for("primary", "mid") == "mid-model"
    assert cfg.harness.model_for("fallback", "small") is None
    assert cfg.sources["email"].mode == "trigger_only" and cfg.sources["chat"].jev == "never"
    assert cfg.path == FIXTURE


def usage_jobs():
    data = base()
    data["sources"]["chat"].update(server="chat", post_tool="send")
    data["jobs"]["usage_snapshot"] = {"schedule": "daily 23:55", "runner": "code"}
    data["jobs"]["usage_report"] = {
        "schedule": "weekly fri 09:00", "runner": "agent", "size": "small",
        "skill": "comms-usage-report", "post": "self_channel_only", "fallback": False,
        "requires": ["chat.post"], "baseline": "~/baseline.md"}
    return data


def test_optional_usage_jobs():
    cfg = parse_config(usage_jobs())
    assert cfg.jobs["usage_snapshot"].runner == "code"
    assert cfg.jobs["usage_report"].baseline == "~/baseline.md"
    assert "usage_report" not in parse_config(base()).jobs


@pytest.mark.parametrize("change", [
    {"size": "mid"}, {"fallback": True}, {"post": "none"}, {"kb_write": "propose"},
    {"skill": "comms-notify"}, {"requires": []}, {"requires": ["chat.read"]},
])
def test_usage_report_requires_one_small_guarded_posting_run(change):
    data = usage_jobs()
    data["sources"]["chat"]["read_tool"] = "read"
    data["jobs"]["usage_report"].update(change)
    with pytest.raises(CommsConfigError):
        parse_config(data)


def test_usage_snapshot_cannot_launch_an_agent():
    data = usage_jobs()
    data["jobs"]["usage_snapshot"].update(runner="agent", size="small", skill="comms-sync")
    fails(data, "jobs.usage_snapshot")


def test_never_store_accepts_terms_mapping():
    def change(d):
        d["filters"]["never_store"][0] = {"leave": ["pto", "day off"]}
    cfg = parse_config(mutate(change))
    assert cfg.filters.terms == {"leave": ("pto", "day off")}
    assert "leave" in cfg.filters.never_store


@pytest.mark.parametrize("fn,key", [
    (lambda d: d.update(extra=1), "extra"),
    (lambda d: d["jobs"].update(foo=d["jobs"]["sync"]), "jobs.foo"),
    (lambda d: d["jobs"]["sync"].update(size="huge"), "jobs.sync.size"),
    (lambda d: d["filters"]["never_store"].append("gossip"), "filters.never_store[7]"),
    (lambda d: d["lanes"].update(bogus="x"), "lanes.bogus"),
    (lambda d: d.pop("self_channel"), "self_channel"),
    (lambda d: d["filters"].pop("on_unsure"), "filters.on_unsure"),
    (lambda d: d["filters"].update(on_unsure="keep"), "filters.on_unsure"),
    (lambda d: d["filters"].pop("never_store"), "filters.never_store"),
    (lambda d: d["harness"]["primary"].update(agent="gemini"), "harness.primary.agent"),
    (lambda d: d["jobs"]["sitting_prep"].update(size="small"), "jobs.sitting_prep"),
    (lambda d: d["jobs"]["sync"].pop("skill"), "jobs.sync"),
    (lambda d: d["jobs"]["sync"].update(schedule="every 2m"), "jobs.sync.schedule"),
    (lambda d: d.update(text_window_days=0), "text_window_days"),
    (lambda d: d.update(version=2), "version"),
    (lambda d: d["delivery"].update(timezone="Mars/Base"), "delivery.timezone"),
])
def test_invalid_config_names_exact_key(fn, key):
    fails(mutate(fn), key)


def test_profile_mismatch():
    with pytest.raises(CommsConfigError) as info:
        parse_config(base(), profile="personal")
    assert info.value.key == "profile"


def test_config_path_inside_repo_refused(tmp_path):
    inside = tmp_path / "repo" / "comms.yaml"
    inside.parent.mkdir()
    inside.write_text(FIXTURE.read_text())
    with pytest.raises(CommsConfigError) as info:
        load_config("work", path=inside, environ={"EOS_ROOT": str(tmp_path / "repo")})
    assert info.value.key == "path"


def test_config_path_uses_profile_root():
    env = {"HOME": "/home/you", "EOS_PROFILE_ROOT": "$HOME/p"}
    assert comms_config_path("work", env) == Path("/home/you/p/work/comms.yaml")
    assert comms_config_path("work", {"HOME": "/home/you"}) == Path("/home/you/.config/eos/profiles/work/comms.yaml")


def test_daily_caps_must_name_configured_agents():
    data = mutate(lambda d: d["harness"]["daily_caps"].update({"gemini": 5}))
    fails(data, "harness.daily_caps.gemini")


def test_fallback_job_needs_a_fallback_harness():
    def drop(d):
        d["harness"].pop("fallback")
        d["harness"]["daily_caps"].pop("codex", None)
    data = mutate(drop)
    assert data["jobs"]["store_check"]["harness"] == "fallback"
    fails(data, "jobs.store_check.harness")


def test_every_harness_a_job_can_run_on_needs_a_daily_cap():
    fails(mutate(lambda d: d["harness"]["daily_caps"].pop("claude")), "harness.daily_caps.claude")
    fails(mutate(lambda d: d["harness"]["daily_caps"].pop("codex")), "harness.daily_caps.codex")
    fails(mutate(lambda d: d["harness"].pop("daily_caps")), "harness.daily_caps.claude")


def test_fallback_that_no_job_can_use_needs_no_cap():
    def primary_only(d):
        d["harness"]["daily_caps"].pop("codex")
        d["jobs"].pop("store_check")
        for job in d["jobs"].values():
            job["fallback"] = False
    assert parse_config(mutate(primary_only)).harness.daily_caps == {"claude": 200}


def test_offline_catch_up_hours_default_and_validation():
    assert parse_config(base()).delivery.offline_catch_up_hours == 3
    data = mutate(lambda d: d["delivery"].update({"offline_catch_up_hours": 5}))
    assert parse_config(data).delivery.offline_catch_up_hours == 5
    fails(mutate(lambda d: d["delivery"].update({"offline_catch_up_hours": 0})), "delivery.offline_catch_up_hours")


def test_watch_entries_take_an_id_with_a_readable_name():
    data = mutate(lambda d: d["sources"]["chat"].update(
        {"watch": [{"id": "C0TEST0101", "name": "team-a"}, "C0TEST0102"]}))
    watch = parse_config(data).sources["chat"].watch
    assert [(w.id, w.name) for w in watch] == [("C0TEST0101", "team-a"), ("C0TEST0102", None)]
    fails(mutate(lambda d: d["sources"]["chat"].update({"watch": [{"name": "team-a"}]})),
          "sources.chat.watch[0].id")
    fails(mutate(lambda d: d["sources"]["chat"].update({"watch": [{"id": "C1", "topic": "x"}]})),
          "sources.chat.watch[0].topic")
    fails(mutate(lambda d: d["sources"]["chat"].update({"watch": ["C1", {"id": "C1"}]})),
          "sources.chat.watch[1].id")


def test_sync_reread_limits_default_and_validation():
    sync = parse_config(base()).sync
    assert (sync.reread_max_threads, sync.reread_max_age_days) == (40, 14)
    data = mutate(lambda d: d.update({"sync": {"reread_max_threads": 10, "reread_max_age_days": 3}}))
    sync = parse_config(data).sync
    assert (sync.reread_max_threads, sync.reread_max_age_days) == (10, 3)
    assert sync.first_read_days == 7
    for key in ("reread_max_threads", "reread_max_age_days", "first_read_days"):
        fails(mutate(lambda d, k=key: d.update({"sync": {k: 0}})), f"sync.{key}")
        fails(mutate(lambda d, k=key: d.update({"sync": {k: True}})), f"sync.{key}")
    fails(mutate(lambda d: d.update({"sync": {"reread_max": 5}})), "sync.reread_max")


def test_card_read_limits_default_and_validation():
    card = parse_config(base()).card
    assert (card.read_max_threads, card.read_max_messages) == (4, 200)
    card = parse_config(mutate(lambda d: d.update({"card": {"read_max_threads": 6, "read_max_messages": 50}}))).card
    assert (card.read_max_threads, card.read_max_messages) == (6, 50)
    for key, bad in (("read_max_threads", 0), ("read_max_threads", 21), ("read_max_messages", 1001),
                     ("read_max_messages", True), ("read_max_threads", "4")):
        fails(mutate(lambda d, k=key, b=bad: d.update({"card": {k: b}})), f"card.{key}")
    fails(mutate(lambda d: d.update({"card": {"read_max": 5}})), "card.read_max")
