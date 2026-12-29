"""Launch policy: which model an agent may start on. Stdlib and Python 3.9: the hook imports it too.

It saves tokens and is not a security control: its own fault never blocks a launch.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path

FAMILIES = ("haiku", "sonnet", "opus", "fable", "luna", "terra", "sol", "astra")


def harnesses(spec):
    """The model lists of a task type, without its "setup" and "calls"."""
    return {h: es for h, es in spec.items() if h not in ("setup", "calls")}


def _extras_ok(spec):
    setup = spec.get("setup", {})
    lists, switches = ("tools", "mcp"), ("no_mcp", "no_edit")
    return (
        isinstance(spec.get("calls", 0), int)
        and set(setup) <= {*lists, *switches}
        and all(isinstance(setup.get(k, []), list) for k in lists)
        and all(isinstance(v, str) for k in lists for v in setup.get(k, []))
        and all(isinstance(setup.get(k, False), bool) for k in switches)
    )


class Refusal(Exception):
    """A valid policy says no. The message tells the caller how to retry."""


def family(model):
    return next((t for t in re.split(r"[^a-z0-9]+", model.lower()) if t in FAMILIES), model.lower())


def blocked(policy, model, child=False):
    names = policy["blocked"] + (policy["blocked_subagent"] if child else [])
    return bool(model) and family(model) in names


def log_path():
    return Path(os.environ.get("EOS_LAUNCH_LOG") or Path.home() / ".local/state/eos/launch-policy.jsonl")


def log(**fields):
    """One private line per decision, never prompt or command text."""
    path = log_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a") as out:
            out.write(json.dumps({"ts": dt.datetime.now(dt.timezone.utc).isoformat(), **fields}) + "\n")
    except OSError:
        pass


def load(root):
    """Return (policy, warning). No policy means allow; the warning comes once until the file works."""
    path = Path(os.environ.get("EOS_LAUNCH_POLICY") or Path(root) / ".agent-launch-policy.local.json")
    marker = log_path().with_suffix(".warned")
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
        ok = (
            policy["mode"] in ("off", "report", "enforce")
            and isinstance(policy["rollover_tokens"], int)
            and all(isinstance(policy[k], list) for k in ("blocked", "blocked_subagent"))
            and all(isinstance(v, str) for v in policy["jobs"].values())
            and all(isinstance(policy.get(k, 0), int) for k in ("handoff_tokens", "max_parts"))
            and all(_extras_ok(t) for t in policy["types"].values())
            and all(
                e and isinstance(e, str)
                for t in policy["types"].values()
                for es in harnesses(t).values()
                for e in es
            )
        )
        if not ok:
            raise ValueError("wrong field")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        reason = "policy_fault:" + type(exc).__name__
        log(decision="allow", reason=reason)
        if marker.exists():
            return None, ""
        try:
            marker.touch()
        except OSError:
            pass
        return None, f"Launch policy is not applied ({reason}): {path}"
    marker.unlink(missing_ok=True)
    return (None if policy["mode"] == "off" else policy), ""


def child_models(policy, harness):
    """The models a subagent or shell launch may name."""
    found = [e.split()[0] for t in policy["types"].values() for e in t.get(harness, [])]
    return ", ".join(m for m in dict.fromkeys(found) if not blocked(policy, m, child=True))


def pick(policy, harness, model, task_type):
    """(model, effort) for a typed run. The first entry of a type is its default."""
    types = policy["types"]
    spec = types.get(task_type)
    shown = {task_type: spec} if spec and model else types
    listing = "; ".join(
        f"{name}: " + ", ".join(f"{h} {e}" for h, es in harnesses(t).items() for e in es)
        for name, t in shown.items()
    )
    if spec is None:
        raise Refusal(f"Launch policy: set task_type to one of these. {listing}")
    for entry in (e.split() for e in spec.get(harness, [])):
        if blocked(policy, entry[0]) or (model and family(entry[0]) != family(model)):
            continue
        # A bare family name ("sol") becomes the full ID of the entry.
        chosen = entry[0] if not model or model.lower() == family(model) else model
        return chosen, entry[1] if len(entry) > 1 else None
    what = f"model '{model}'" if model else f"a {harness} launch without a model"
    raise Refusal(f"Launch policy: {what} is not allowed for task_type '{task_type}'. Allowed: {listing}")
