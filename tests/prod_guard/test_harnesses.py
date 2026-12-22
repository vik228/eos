"""opencode and Antigravity: call translation, answers, registration and failing closed."""
import contextlib
import io
import json
import plistlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from test_integrity import INSTALLER, load_script
from webauthn_testkit import ROOT

import guard_service as svc
from guard_approval import HOLD_SECONDS, action_id
from guard_config import parse_config
from guard_engine import evaluate
from guard_harness import WAITS, normalize
from guard_shell import ShellContext

CFG = parse_config({"version": 1, "admin_aws_profiles": ["acme-admin"], "readonly_aws_profiles": ["acme-ro"],
                    "aws_mcp_servers": ["aws-mcp"],
                    "mcp_sql_tools": [{"prefix": "mcp__warehouse__", "fields": ["query"]}]})
HOOK = ROOT / "configs/agents/claude/hooks/eos-prod-guard"
WRITE = "aws --profile acme-admin s3 rm s3://b/k"


def opencode(tool, args):
    return {"tool": tool, "input": args, "session": "ses_d60903dfaffeL89s", "cwd": "/work"}


def antigravity(tool, args):
    return {"toolCall": {"id": "1", "name": tool, "args": args}, "conversationId": "c0nv-1234", "cwd": "/work"}


def decide(harness, data):
    call = normalize(harness, data, CFG)
    return evaluate(call["tool_name"], call["tool_input"], CFG, ShellContext(cwd=Path("/work"), env={}, home=Path("/home"))).kind


class Translation(unittest.TestCase):
    def test_writes_are_caught_and_reads_pass(self):
        cases = [
            ("opencode", opencode("shell", {"command": WRITE}), "needs_approval"),
            ("opencode", opencode("bash", {"command": WRITE}), "needs_approval"),
            ("opencode", opencode("shell", {"command": "aws --profile acme-ro s3 ls"}), "allow"),
            ("opencode", opencode("aws-mcp_aws___call_aws", {"cli_command": WRITE}), "needs_approval"),
            ("opencode", opencode("aws_mcp_aws___call_aws", {"cli_command": WRITE}), "needs_approval"),
            ("opencode", opencode("warehouse_run", {"query": "drop table t"}), "needs_approval"),
            ("opencode", opencode("write", {"path": "notes.md", "content": WRITE}), "allow"),
            ("opencode", opencode("write", {"path": "/usr/local/libexec/eos-prod-guard/x", "content": ""}), "deny"),
            ("opencode", opencode("edit", {"filePath": "/h/.opencode/plugins/eos-prod-guard.js"}), "deny"),
            ("antigravity", antigravity("run_command", {"CommandLine": WRITE}), "needs_approval"),
            ("antigravity", antigravity("run_command", {"CommandLine": "ls"}), "allow"),
            ("antigravity", antigravity("write_file", {"Path": "/var/db/eos-prod-guard/pending/x"}), "deny"),
            ("antigravity", antigravity("call_mcp_tool", {"ServerName": "warehouse", "ToolName": "run",
                                                         "Arguments": {"query": "drop table t"}}), "needs_approval"),
            ("antigravity", antigravity("call_mcp_tool", {"ServerName": "warehouse", "ToolName": "run",
                                                         "Arguments": '{"query": "drop table t"}'}), "needs_approval"),
            ("antigravity", antigravity("mcp_warehouse_run", {"query": "drop table t"}), "needs_approval"),
        ]
        for harness, data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(decide(harness, data), expected)

    def test_unknown_shapes_are_errors(self):
        for harness, data in (("opencode", {}), ("opencode", opencode("shell", {})), ("opencode", opencode("shell", "x")),
                              ("antigravity", {}), ("antigravity", antigravity("run_command", {"Command": "x"})),
                              ("antigravity", antigravity("call_mcp_tool", {"Arguments": "not json"}))):
            with self.subTest(data=data), self.assertRaises(ValueError):
                normalize(harness, data, CFG)

    def test_folder_and_sandbox_are_bound_but_descriptions_are_not(self):
        def aid(harness, data):
            call = normalize(harness, data, CFG)
            return action_id(call["tool_name"], call["tool_input"])
        base = aid("opencode", opencode("shell", {"command": WRITE, "description": "a", "timeout": 1}))
        self.assertEqual(base, aid("opencode", opencode("shell", {"command": WRITE, "description": "b"})))
        self.assertNotEqual(base, aid("opencode", opencode("shell", {"command": WRITE, "workdir": "x"})))
        plain = aid("antigravity", antigravity("run_command", {"CommandLine": WRITE, "toolSummary": "a"}))
        self.assertEqual(plain, aid("antigravity", antigravity("run_command", {"CommandLine": WRITE})))
        self.assertNotEqual(plain, aid("antigravity", antigravity("run_command", {"CommandLine": WRITE, "Cwd": "/x"})))
        self.assertNotEqual(plain, aid("antigravity", antigravity("run_command", {"CommandLine": WRITE, "BypassSandbox": True})))


class Hook(unittest.TestCase):
    def run_hook(self, harness, stdin):
        hook = load_script(HOOK, "hook_harness_test")
        out = io.StringIO()
        with patch.object(hook, "integrity_problems", return_value=[]), patch("guard_config.load_config", return_value=CFG), \
                patch("guard_engine.load_passkey", return_value=None), patch("sys.stdin", io.StringIO(stdin)), \
                patch.object(sys, "argv", ["hook", "--harness", harness]), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            hook.main()
        return json.loads(out.getvalue())

    def test_answers(self):
        self.assertEqual(self.run_hook("opencode", json.dumps(opencode("shell", {"command": "ls"}))), {})
        self.assertEqual(self.run_hook("opencode", json.dumps(opencode("shell", {"command": WRITE})))["decision"], "deny")
        self.assertEqual(self.run_hook("antigravity", json.dumps(antigravity("run_command", {"CommandLine": WRITE})))["decision"], "deny")

    def test_errors_exit_2(self):
        for harness, stdin in (("opencode", "not json"), ("opencode", "{}"), ("nope", "{}")):
            with self.subTest(harness=harness), self.assertRaises(SystemExit) as end:
                self.run_hook(harness, stdin)
            self.assertEqual(end.exception.code, 2)

    def test_antigravity_does_not_hold_calls(self):
        self.assertNotIn("antigravity", WAITS)


class Registration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.installer = load_script(INSTALLER, "installer_harness_test")

    def tearDown(self):
        self.tmp.cleanup()

    def test_claude_hook_blocks_on_timeout(self):
        hook = self.installer.hook_entry(Path("/p"))["hooks"][0]
        self.assertEqual(hook["onFailure"], "block")
        self.assertGreater(hook["timeout"], HOLD_SECONDS)

    def test_antigravity_keeps_other_hooks(self):
        path = self.home / ".gemini/config/hooks.json"
        self.assertIn("skipped", self.installer.register_antigravity(self.home, Path("/p")))
        path.parent.mkdir(parents=True)
        original = json.dumps({"eos": {"Stop": [1]}}, indent=2, sort_keys=True) + "\n"
        path.write_text(original)
        for _ in range(2):
            self.installer.register_antigravity(self.home, Path("/p"))
        data = json.loads(path.read_text())
        self.assertEqual(data["eos"], {"Stop": [1]})
        self.assertIn("eos-prod-guard", data)
        self.assertEqual(len(list(path.parent.glob("*.backup.*"))), 1)
        self.installer.register_antigravity(self.home, Path("/p"), remove=True)
        self.assertEqual(path.read_text(), original)
        path.write_text("broken")
        with self.assertRaises(SystemExit):
            self.installer.register_antigravity(self.home, Path("/p"))
        self.assertEqual(path.read_text(), "broken")

    def test_antigravity_wrapper_denies_on_every_failure(self):
        prefix = self.home / "guard"
        prefix.mkdir()
        command = self.installer.antigravity_entry(prefix)["PreToolUse"][0]["hooks"][0]["command"]

        def answer(script=None):
            if script is not None:
                (prefix / "eos-prod-guard").write_text("#!/bin/sh\n" + script)
                (prefix / "eos-prod-guard").chmod(0o755)
            return json.loads(subprocess.run(["/bin/sh", "-c", command], input="{}", capture_output=True, text=True).stdout)
        self.assertEqual(answer()["decision"], "deny", "missing install")
        self.assertEqual(answer("exit 2")["decision"], "deny")
        self.assertEqual(answer("exit 0")["decision"], "deny", "no output")
        self.assertEqual(answer("echo '{}'; exit 1")["decision"], "deny")
        self.assertEqual(answer("echo '{}'"), {})
        self.assertEqual(answer("""echo '{"decision":"deny","reason":"it'"'"'s"}'""")["reason"], "it's")

    def test_opencode_plugin_files(self):
        for folder in (".opencode-personal", ".config/opencode"):
            (self.home / folder).mkdir(parents=True)
        self.installer.register_opencode(self.home, Path("/p"))
        personal = (self.home / ".opencode-personal/plugins/eos-prod-guard.js").read_text()
        self.assertIn('HOOK = "/p/eos-prod-guard"', personal)
        self.assertIn('PROFILE = "personal"', personal)
        self.assertIn('PROFILE = ""', (self.home / ".config/opencode/plugins/eos-prod-guard.js").read_text())
        self.assertFalse((self.home / ".opencode-work").exists())
        self.installer.register_opencode(self.home, Path("/p"), remove=True)
        self.assertEqual(list(self.home.rglob("eos-prod-guard.js")), [])

    def test_symlinked_target_is_refused(self):
        (self.home / ".opencode/plugins").mkdir(parents=True)
        (self.home / "other").write_text("keep")
        (self.home / ".opencode/plugins/eos-prod-guard.js").symlink_to(self.home / "other")
        with self.assertRaises(SystemExit):
            self.installer.register_opencode(self.home, Path("/p"))
        self.assertEqual((self.home / "other").read_text(), "keep")

    def test_resume_agent_plist(self):
        plist = plistlib.loads(svc.resume_plist(Path("/p"), Path("/eos"), 501))
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/python3", "-I", "-B", "/p/guard_resume.py", "/eos", "501"])
        self.assertNotIn("UserName", plist)
        self.assertEqual(plist["KeepAlive"], {"SuccessfulExit": False})


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class OpencodePlugin(unittest.TestCase):
    DRIVER = """
    import a from %s; import b from %s;
    const hooks = [];
    const ctx = { location: { directory: "/project" }, session: { get: async () => ({ location: { directory: "/session" } }) },
                  tool: { hook: async (name, fn) => { if (name === "execute.before") hooks.push(fn); } } };
    await a.setup(ctx); await b.setup(ctx);
    const event = { tool: "shell", input: { command: "x" }, sessionID: "ses_1", id: "call_1" };
    const done = await Promise.allSettled(hooks.map(fn => fn(event)));
    console.log(JSON.stringify(done.map(d => d.status === "fulfilled" ? "ran" : d.reason.message)));
    process.exit(0);
    """

    def run_plugin(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if script is not None:
                (root / "hook").write_text("#!/bin/sh\ncat >> " + str(root / "in") + "\n" + script)
                (root / "hook").chmod(0o755)
            source = (ROOT / "configs/agents/prod-guard/opencode_plugin.js").read_text()
            for name, profile in (("a", ""), ("b", "personal")):
                (root / f"{name}.mjs").write_text(source.replace("__HOOK__", str(root / "hook")).replace("__PROFILE__", profile))
            (root / "run.mjs").write_text(textwrap.dedent(self.DRIVER) % ('"./a.mjs"', '"./b.mjs"'))
            out = subprocess.run(["node", str(root / "run.mjs")], capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            seen = (root / "in").read_text() if (root / "in").exists() else ""
            return json.loads(out.stdout), seen

    def test_allow_deny_and_every_failure(self):
        for script, expected in (("echo '{}'", "ran"), ("""echo '{"decision":"deny","reason":"NO"}'""", "NO"),
                                 ("exit 2", "failing closed"), ("exit 0", "failing closed"), ("echo '[]x'", "failing closed"),
                                 ("""echo '{"decision":"maybe"}'""", "failing closed"), (None, "failing closed")):
            with self.subTest(script=script):
                results, _ = self.run_plugin(script)
                self.assertEqual(len(results), 2)
                for result in results:
                    self.assertIn(expected, result)

    def test_two_copies_ask_once_and_know_the_profile(self):
        results, seen = self.run_plugin("echo \"$EOS_AGENT_PROFILE_NAME\" >&2; "
                                        "[ \"$EOS_AGENT_PROFILE_NAME\" = personal ] && echo '{}'")
        self.assertEqual(results, ["ran", "ran"])
        self.assertEqual(json.loads(seen), {"tool": "shell", "input": {"command": "x"}, "session": "ses_1", "cwd": "/session"})


if __name__ == "__main__":
    unittest.main()
