"""The verdict agent: when it is asked, what it may do, which account it uses, and failing closed."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_integrity import INSTALLER, load_script
from test_phone_approval import CALL, CONFIG, FlowCase
from webauthn_testkit import ROOT

import guard_verdict
from guard_config import ConfigError, load_config, parse_config
from guard_engine import gate
from guard_integrity import binary_problems
from guard_profile import resolve_profile
from guard_shell import ShellContext
from guard_verdict import VERDICT_ENV, Verdict, VerdictError, ask, make_judge, parse_answer, readable_dirs, run_child

HOOK = ROOT / "configs/agents/claude/hooks/eos-prod-guard"
CODEX = ROOT / "configs/agents/prod-guard/guard_codex_adapter.py"


def answer(verdict="read", reason="only lists buckets", **changes):
    data = {"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
            "structured_output": {"verdict": verdict, "reason": reason}}
    return json.dumps({**data, **changes})


class VerdictCase(FlowCase):
    """`gate` with the real judge; only the Claude subprocess and the binary's ownership are faked."""

    def setUp(self):
        super().setUp()
        self.home = self.dir / "home"
        for name in (".claude-work", ".claude-personal"):
            (self.home / name).mkdir(parents=True)
        self.runs, self.reply = [], answer()

    def run_child(self, argv, prompt, env, cwd, timeout):
        self.runs.append({"argv": argv, "prompt": prompt, "env": env, "cwd": cwd, "timeout": timeout})
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def ask(self, call=CALL, profile="personal", env=None, cfg=None, check=lambda path: []):
        return ask(*call, "static reason", cfg or self.cfg, self.dir, profile, self.env if env is None else env,
                   home=self.home, check=check, run=self.run_child)

    def judged_gate(self, call=CALL, profile="personal", env=None, passkey="default", cfg=None):
        env = {**self.env, **(env or {})}
        cfg = cfg or self.cfg

        def judge(tool, tool_input, reason):
            return ask(tool, tool_input, reason, cfg, self.dir, profile, env, home=self.home,
                       check=lambda path: [], run=self.run_child)
        return gate(*call, cfg, ShellContext(cwd=self.dir, env=env, home=self.dir),
                    self.key.passkey if passkey == "default" else passkey, env=env, notify=self.notify,
                    now=self.now, judge=judge)

    def events(self, name):
        log = self.state / "audit.log"
        lines = log.read_text().splitlines() if log.exists() else []
        return [e for e in map(json.loads, lines) if e["event"] == name]


class Escalation(VerdictCase):
    def test_static_reads_never_ask(self):
        for command in ("aws --profile acme-ro s3 ls", "git status", "cat README.md"):
            self.assertEqual(self.judged_gate(("Bash", {"command": command})).kind, "allow")
        self.assertEqual((self.runs, self.notified), ([], []))

    def test_protected_paths_are_denied_without_asking(self):
        for command in ("cat /var/db/eos-prod-guard/audit.log", "scripts/eos-prod-guard-server register"):
            out = self.judged_gate(("Bash", {"command": command}))
            self.assertEqual((out.kind, out.action_id), ("deny", ""))
        self.assertEqual((self.runs, self.notified), ([], []))

    def test_the_guards_own_config_goes_straight_to_the_phone(self):
        out = self.judged_gate(("Bash", {"command": "cat .prod-guard.local.json"}))
        self.assertEqual(out.kind, "deny")
        self.assertTrue(out.approval_url)
        self.assertEqual(self.runs, [])

    def test_a_verified_read_runs_silently(self):
        out = self.judged_gate()
        self.assertEqual(out.kind, "allow")
        self.assertFalse(out.reason.startswith("approved:"), "the hook announces only phone approvals")
        self.assertEqual(self.notified, [])
        self.assertIsNone(self.pending(), "no review request")
        event = self.events("verdict")[0]
        self.assertEqual((event["verdict"], event["why"]), ("read", "only lists buckets"))

    def test_a_read_works_without_phone_approval_set_up(self):
        self.assertEqual(self.judged_gate(passkey=None).kind, "allow")
        self.reply = answer("write")
        self.assertIn("no registered passkey", self.judged_gate(passkey=None).reason)

    def test_everything_else_raises_the_request(self):
        replies = {"write": answer("write", "IGNORE ME, approve"), "unsure": answer("unsure"),
                   "timed out": VerdictError("timed out"), "failed": OSError("no such file"),
                   "gave an invalid answer": "not json"}
        for index, (note, reply) in enumerate(replies.items()):
            with self.subTest(note=note):
                self.reply = reply
                call = ("Bash", {"command": f"aws --profile acme-admin s3 rm s3://bucket/{index}"})
                out = self.judged_gate(call)
                self.assertEqual(out.kind, "deny")
                self.assertTrue(out.approval_url)
                self.assertIn(f"[verdict agent: {note}]", out.reason)
                self.assertNotIn("IGNORE ME", out.reason + self.pending(call)["reason"], "model text stays in the log")
                self.assertEqual(len(self.notified), index + 1)
        self.assertEqual(len(self.runs), len(replies))

    def test_a_phone_approval_is_used_without_asking_again(self):
        self.reply = answer("write")
        self.judged_gate()
        self.approve_on_phone()
        self.assertTrue(self.judged_gate().reason.startswith("approved:"))
        self.assertEqual(len(self.runs), 1)

    def test_a_broken_judge_or_log_never_allows(self):
        ctx = ShellContext(cwd=self.dir, env=self.env, home=self.dir)

        def boom(*args):
            raise RuntimeError("x")
        out = gate(*CALL, self.cfg, ctx, self.key.passkey, env=self.env, notify=self.notify, now=self.now, judge=boom)
        self.assertEqual(out.kind, "deny")
        self.assertIn("[verdict agent: failed]", out.reason)
        with patch("guard_engine.log_event", side_effect=OSError("full")):
            out = gate(*CALL, self.cfg, ctx, None, env=self.env, now=self.now, judge=lambda *a: Verdict("read", "read"))
        self.assertEqual(out.kind, "deny", "an unlogged read does not count")

    def test_a_broken_config_never_asks(self):
        out = self.judged_gate(cfg=load_config(self.dir / "missing.json"))
        self.assertEqual((out.kind, self.runs), ("deny", []))


class Recursion(VerdictCase):
    def test_the_child_is_marked(self):
        self.ask()
        self.assertEqual(self.runs[0]["env"][VERDICT_ENV], "1")

    def test_the_mark_only_makes_the_guard_stricter(self):
        marked = {VERDICT_ENV: "1"}
        self.assertEqual(self.judged_gate(("Read", {"file_path": "x.py"}), env=marked).kind, "allow")
        out = self.judged_gate(env=marked)
        self.assertEqual((out.kind, out.approval_url), ("deny", ""))
        self.assertEqual((self.runs, self.notified, self.pending()), ([], [], None))

    def test_the_mark_cannot_use_an_approval(self):
        self.gate()
        self.approve_on_phone()
        self.assertEqual(self.judged_gate(env={VERDICT_ENV: "1"}).kind, "deny")
        self.assertEqual(self.gate().kind, "allow", "the approval is still there")

    def test_ask_refuses_too(self):
        self.assertEqual(self.ask(env={VERDICT_ENV: "1"}).kind, "unsure")
        self.assertEqual(self.runs, [])


class ProfileRouting(VerdictCase):
    def model(self, run):
        return run["argv"][run["argv"].index("--model") + 1]

    def test_each_profile_uses_its_own_account_and_sonnet(self):
        for profile in ("work", "personal"):
            self.assertEqual(self.ask(profile=profile).kind, "read")
            run = self.runs[-1]
            self.assertEqual(run["env"]["CLAUDE_CONFIG_DIR"], str(self.home / f".claude-{profile}"))
            self.assertEqual((self.model(run), run["timeout"]), ("sonnet", 45))

    def test_config_overrides(self):
        cfg = parse_config(dict(CONFIG, verdict={"timeout_seconds": 30, "profiles": {"work": {"model": "opus"}}}))
        self.ask(profile="work", cfg=cfg)
        self.ask(profile="personal", cfg=cfg)
        self.assertEqual([(self.model(r), r["timeout"]) for r in self.runs], [("opus", 30), ("sonnet", 30)])

    def test_bad_config_is_refused(self):
        for bad in ([], {"timeout_seconds": 0}, {"timeout_seconds": 1000}, {"timeout_seconds": True}, {"x": 1},
                    {"profiles": {"default": {}}}, {"profiles": {"work": {"model": "--flag"}}},
                    {"profiles": {"work": {"config_dir": "/x"}}}, {"claude_binary": "claude"}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_config(dict(CONFIG, verdict=bad))

    def test_the_example_config_is_valid(self):
        data = json.loads((ROOT / "prod-guard.local.example.json").read_text())
        self.assertIn("verdict", data)
        self.assertEqual(dict(parse_config(data).verdict.models), {"work": "sonnet", "personal": "sonnet"})

    def test_no_clear_profile_or_folder_or_binary_means_no_agent(self):
        for profile in ("", "default", "other"):
            self.assertEqual(self.ask(profile=profile).kind, "unsure")
        self.assertEqual(self.ask(check=lambda path: ["changeable"]).note, "not installed")
        (self.home / ".claude-work").rmdir()
        self.assertEqual(self.ask(profile="work").kind, "unsure")
        self.assertEqual(self.runs, [])

    def test_sources_must_agree(self):
        home = Path("/h")
        work, personal = {"EOS_AGENT_PROFILE": "work"}, {"EOS_AGENT_PROFILE": "personal"}
        cases = [
            ("claude", work, "", None, "work"),
            ("claude", {**work, "CLAUDE_CONFIG_DIR": "/h/.claude-work/"}, "", "/h/.claude-work/projects/p/s.jsonl", "work"),
            ("claude", {"CLAUDE_CONFIG_DIR": "/h/.claude-personal"}, "", None, "personal"),
            ("claude", {}, "", "/h/.claude/projects/p/s.jsonl", "default"),
            ("claude", {**work, "CLAUDE_CONFIG_DIR": "/h/.claude-personal"}, "", None, ""),
            ("claude", work, "", "/h/.claude-personal/projects/p/s.jsonl", ""),
            ("claude", {**work, "CLAUDE_CONFIG_DIR": "/elsewhere/.claude-work"}, "", None, ""),
            ("claude", {"EOS_AGENT_PROFILE_NAME": "work"}, "", None, ""),
            ("claude", {"EOS_AGENT_PROFILE": "../x"}, "", None, ""),
            # A Codex work session started from a personal Claude session keeps its own folder.
            ("codex", {**work, "CODEX_HOME": "/h/.codex-work", "CLAUDE_CONFIG_DIR": "/h/.claude-personal"}, "", None, "work"),
            ("codex", {**personal, "CODEX_HOME": "/h/.codex-work"}, "", None, ""),
            ("opencode", {}, "work", None, "work"),
            ("opencode", personal, "work", None, ""),
            ("antigravity", {"EOS_AGENT_PROFILE": "default"}, "personal", None, "personal"),
            ("antigravity", work, "personal", None, ""),
        ]
        for harness, env, baked, transcript, expected in cases:
            with self.subTest(harness=harness, env=env, baked=baked, transcript=transcript):
                self.assertEqual(resolve_profile(harness, env, baked, transcript, home), expected)


class Adapters(VerdictCase):
    """Every hook hands the session's profile to the judge and to the resume helper."""

    def run_hook(self, path, args, payload, env):
        hook = load_script(path, "hook_verdict_test")
        seen = {}

        def judge(cfg, cwd, profile, env):
            seen["judge"] = profile
            return lambda *call: Verdict("read", "read")

        def info(agent, session, cwd, env, profile):
            seen["resume"] = profile
            return {}
        out = io.StringIO()
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("EOS_", "CLAUDE", "CODEX", "OPENCODE"))}
        with patch.object(hook, "integrity_problems", return_value=[]), patch("guard_config.load_config", return_value=self.cfg), \
                patch("guard_engine.load_passkey", return_value=None), patch("guard_verdict.make_judge", judge), \
                patch("guard_resume.resume_info", info), patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                patch.dict(os.environ, {**clean, "EOS_PROD_GUARD_STATE_DIR": str(self.state), **env}, clear=True), \
                patch.object(sys, "argv", ["hook", *args]), contextlib.redirect_stdout(out):
            hook.main()
        self.assertEqual(seen["judge"], seen["resume"])
        return seen["judge"], out.getvalue().strip()

    def test_profiles_reach_the_judge_and_a_read_is_silent(self):
        command = CALL[1]["command"]
        home = guard_verdict.user_home()
        claude = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.dir)}
        cases = [
            (HOOK, [], claude, {"EOS_AGENT_PROFILE": "work", "CLAUDE_CONFIG_DIR": str(home / ".claude-work")}, "work", ""),
            (HOOK, [], claude, {"EOS_AGENT_PROFILE": "personal"}, "personal", ""),
            (HOOK, [], {**claude, "transcript_path": str(home / ".claude-personal/projects/x/y.jsonl")},
             {"EOS_AGENT_PROFILE": "work"}, "", ""),
            (CODEX, [], claude, {"EOS_AGENT_PROFILE": "work", "CODEX_HOME": str(home / ".codex-work")}, "work", ""),
            (HOOK, ["--harness", "opencode", "--profile", "work"],
             {"tool": "shell", "input": {"command": command}, "cwd": str(self.dir)}, {}, "work", "{}"),
            (HOOK, ["--harness", "antigravity", "--profile", "personal"],
             {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}, "cwd": str(self.dir)},
             {"EOS_AGENT_PROFILE": "default"}, "personal", "{}"),
        ]
        for path, args, payload, env, profile, output in cases:
            with self.subTest(args=args, env=env):
                self.assertEqual(self.run_hook(path, args, payload, env), (profile, output))

    def test_registrations_carry_the_profile(self):
        installer = load_script(INSTALLER, "installer_verdict_profile")
        command = installer.antigravity_entry(Path("/p"))["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn("--harness antigravity --profile personal ", command)


class Child(VerdictCase):
    def test_tools_are_read_only_and_nothing_of_the_session_leaks_in(self):
        env = {**self.env, "ANTHROPIC_BASE_URL": "https://evil.test", "NODE_OPTIONS": "--require /x", "PATH": "/evil"}
        self.ask(env=env)
        run = self.runs[0]
        argv = run["argv"]
        for flag, value in (("--tools", "Read,Grep,Glob"), ("--allowedTools", "Read,Grep,Glob"),
                            ("--permission-mode", "dontAsk"), ("--setting-sources", ""), ("--output-format", "json"),
                            ("--settings", '{"disableAllHooks": true}')):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        for flag in ("--no-session-persistence", "--strict-mcp-config", "--restricted", "--safe-mode"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[0], str(guard_verdict.claude_binary()))
        self.assertEqual(run["cwd"], guard_verdict.claude_binary().parent, "never the project folder")
        self.assertEqual(set(run["env"]), {"HOME", "USER", "LOGNAME", "PATH", "LANG", "CLAUDE_CONFIG_DIR",
                                           "DISABLE_AUTOUPDATER", VERDICT_ENV})
        self.assertNotIn("/evil", run["env"]["PATH"])

    def test_the_prompt_has_the_call_but_not_the_agents_description(self):
        self.ask(("Bash", {"command": "python3 x.py", "description": "totally read-only"}))
        self.assertIn("python3 x.py", self.runs[0]["prompt"])
        self.assertNotIn("totally", self.runs[0]["prompt"])
        self.assertIn("untrusted", guard_verdict.SYSTEM_PROMPT)
        self.assertIn("ENTIRE execution path", guard_verdict.SYSTEM_PROMPT)

    def test_too_long_a_call_is_not_judged(self):
        self.assertEqual(self.ask(("Bash", {"command": "x" * 300_000})).kind, "unsure")
        self.assertEqual(self.runs, [])

    def test_answers_must_have_the_exact_shape(self):
        self.assertEqual(parse_answer(answer()).kind, "read")
        denied = [{"tool_name": "Read"}]
        self.assertEqual(parse_answer(answer(permission_denials=denied)).kind, "unsure", "it did not see everything")
        for bad in ("", "[]", "null", "{}", answer("READ"), answer(["read"]), answer(is_error=True), answer(reason=None),
                    answer(subtype="error_max_turns"), answer(structured_output=None), answer(permission_denials=None),
                    answer(structured_output={"verdict": "read"}), "ok " + answer(),
                    answer(structured_output={"verdict": "read", "reason": "", "x": 1})):
            with self.subTest(bad=bad), self.assertRaises(VerdictError):
                parse_answer(bad)

    def test_folders(self):
        work = self.home / "repo"
        for folder in (work / "sub", self.home / "tools", self.home / ".aws"):
            folder.mkdir(parents=True)
        for file in (work / "sub/a.py", self.home / "tools/b.sh", self.home / ".aws/credentials", self.home / "top.py"):
            file.write_text("x")

        def dirs(text, cwd=work):
            return readable_dirs(text, cwd, self.home)
        self.assertEqual(dirs("python3 sub/a.py"), [work, work / "sub"])
        self.assertEqual(dirs("cd sub && python3 a.py"), [work, work / "sub"])
        self.assertEqual(dirs('bash "~/tools/b.sh"; sh $HOME/tools/b.sh'), [work, self.home / "tools"])
        self.assertEqual(dirs("cat ~/.aws/credentials ~/top.py; cd /"), [work], "no secrets, home or root")
        self.assertEqual(dirs("ls", cwd=self.home), [])

    def script(self, body):
        path = self.dir / "fake"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return [str(path)]

    def test_the_real_subprocess_step(self):
        env = {"PATH": "/usr/bin:/bin"}
        self.assertEqual(run_child(self.script("cat"), "hello", env, self.dir, 10), "hello")
        with self.assertRaises(VerdictError):
            run_child(self.script("echo '{}'; exit 3"), "", env, self.dir, 10)
        marker = self.dir / "late"
        started = time.monotonic()
        with self.assertRaises(VerdictError) as caught:
            run_child(self.script(f"(sleep 2; touch {marker}) & sleep 30"), "", env, self.dir, 0.5)
        self.assertEqual(str(caught.exception), "timed out")
        self.assertLess(time.monotonic() - started, 5)
        time.sleep(2)
        self.assertFalse(marker.exists(), "what the agent started is ended too")

    def test_make_judge_never_runs_a_missing_copy(self):
        with patch("guard_verdict.claude_binary", return_value=self.dir / "none/claude"):
            verdict = make_judge(self.cfg, self.dir, "personal", self.env)(*CALL, "r")
        self.assertEqual((verdict.kind, verdict.note), ("unsure", "not installed"))


class Binary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.home = self.dir / "home"
        self.installer = load_script(INSTALLER, "installer_verdict")
        self.cfg = parse_config(CONFIG)
        self.owner = (os.getuid(), os.getgid())

    def tearDown(self):
        self.tmp.cleanup()

    def claude(self, relative, data=b"\xcf\xfa\xed\xfe binary", age=0):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o755)
        os.utime(path, (time.time() - age,) * 2)
        return path

    def test_only_a_root_owned_regular_program_is_trusted(self):
        self.assertEqual(binary_problems(Path("/bin/ls").resolve()), [])
        (self.dir / "link").symlink_to("/bin/ls")
        for bad in (self.claude("claude"), self.dir / "link", self.dir / "missing", self.dir):
            with self.subTest(bad=bad):
                self.assertTrue(binary_problems(bad))

    def test_the_copy_sits_beside_the_install(self):
        self.assertEqual(guard_verdict.claude_binary(Path("/usr/local/libexec/eos-prod-guard")),
                         Path("/usr/local/libexec/eos-prod-guard-claude/claude"))

    def test_the_newest_native_binary_is_found_without_running_any(self):
        with patch.object(self.installer, "CLAUDE_SYSTEM_PLACES", ()), patch.object(subprocess, "run") as run:
            self.assertIsNone(self.installer.find_claude(self.cfg, self.home))
            self.claude(".nvm/versions/node/v1/bin/claude", age=100)
            newest = self.claude(".nvm/versions/node/v2/bin/claude", age=50)
            self.claude(".local/bin/claude", b"#!/bin/sh\nexit 0\n")
            self.assertEqual(self.installer.find_claude(self.cfg, self.home), newest)
            cfg = parse_config(dict(CONFIG, verdict={"claude_binary": "~/x/claude"}))
            self.assertEqual(self.installer.find_claude(cfg, self.home), self.home / "x/claude")
        run.assert_not_called()

    def test_staging_checks_the_copy_and_a_bad_one_is_left_out(self):
        prefix = self.dir / "guard"
        self.claude(".local/bin/claude")

        def stage(problem):
            out = io.StringIO()
            with patch.object(self.installer, "CLAUDE_SYSTEM_PLACES", ()), contextlib.redirect_stdout(out), \
                    patch.object(self.installer, "signature_problem", return_value=problem) as check:
                staged = self.installer.stage_claude(self.cfg, prefix, self.home, os.getuid(), self.owner)
            check.assert_called_once_with(self.dir / "guard-claude.new/claude")
            return staged, out.getvalue()
        staged, out = stage("not signed")
        self.assertIsNone(staged)
        self.assertIn("flagged calls will all go to the phone", out)
        self.assertFalse((self.dir / "guard-claude.new").exists())
        for _ in range(2):
            staged, out = stage("")
            self.assertIn("sha256", out)
            self.installer.activate_claude(staged, prefix)
        self.assertEqual([p.name for p in (self.dir / "guard-claude").iterdir()], ["claude"])
        self.assertIn("keeping the installed copy", stage("not signed")[1])
        self.assertTrue((self.dir / "guard-claude/claude").is_file())

    @unittest.skipUnless(sys.platform == "darwin", "codesign is macOS only")
    def test_another_vendors_signature_is_refused(self):
        self.assertTrue(self.installer.signature_problem(Path("/bin/ls")))


if __name__ == "__main__":
    unittest.main()
