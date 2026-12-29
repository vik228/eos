"""Launch one agent run through remote_agents and wait for it. Tests replace this with a fake."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping


@dataclass(frozen=True)
class LaunchRequest:
    profile: str
    job: str
    name: str
    prompt: str
    agent: str
    model: str | None
    timeout_seconds: float
    comms_run_id: int
    extra_args: tuple[str, ...] = ()  # harness-specific, from comms.harness.launch_options
    extra_env: dict[str, str] = field(default_factory=dict)
    # Called once the agent process has started, with its run id and output log path, so the ledger row
    # can name the log before the run ends. A runner that dies mid-run leaves that trail for recovery.
    on_started: Callable[[str, Path | None], None] | None = field(default=None, compare=False)
    cwd: str | None = None


@dataclass(frozen=True)
class LaunchOutcome:
    agent_run_id: str | None
    exit_code: int | None
    timed_out: bool = False
    log_path: Path | None = None


Launcher = Callable[[LaunchRequest], LaunchOutcome]


def _caffeinate(pid: object, environ: Mapping[str, str]) -> subprocess.Popen[bytes] | None:
    if sys.platform != "darwin" or environ.get("EOS_COMMS_NO_CAFFEINATE") == "1":
        return None
    if not isinstance(pid, int) or pid <= 0 or not shutil.which("caffeinate"):
        return None
    return subprocess.Popen(["caffeinate", "-i", "-w", str(pid)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_default_launcher(environ: Mapping[str, str] | None = None) -> Launcher:
    env = os.environ if environ is None else environ

    def launch(request: LaunchRequest) -> LaunchOutcome:
        from eos_kb import remote_agents as agents

        meta = agents.start_remote_agent(
            request.profile, name=request.name, prompt=request.prompt, agent=request.agent,
            model=request.model, force_new=True, skip_git_repo_check=(request.agent == "codex"),
            extra_args=request.extra_args, extra_env=request.extra_env, job=request.job, cwd=request.cwd,
        )
        run_id = str(meta["run_id"])
        run_dir = agents._runs_root(request.profile) / run_id
        if request.on_started is not None:
            request.on_started(run_id, run_dir / "output.log")
        exit_file = run_dir / "exit_code"
        poll = float(env.get("EOS_COMMS_POLL_SECONDS", "2"))
        deadline = time.monotonic() + request.timeout_seconds
        guard = _caffeinate(meta.get("pid"), env)
        timed_out = False
        try:
            while not exit_file.is_file():
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                time.sleep(poll)
        finally:
            if guard is not None:
                guard.terminate()
        if timed_out:
            agents.stop_remote_agent(request.profile, run_id=run_id)
            return LaunchOutcome(run_id, None, True, run_dir / "output.log")
        text = exit_file.read_text(encoding="utf-8").strip()
        return LaunchOutcome(run_id, int(text) if text.lstrip("-").isdigit() else 1, False,
                             run_dir / "output.log")

    return launch
