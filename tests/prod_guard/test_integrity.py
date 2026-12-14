"""G2: the guard runs only from a copy its user cannot change; hook output format."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from webauthn_testkit import ORIGIN, ROOT, TestAuthenticator

from guard_approval import action_id, challenge_for, read_json, store_assertion
from guard_integrity import changeable_paths, install_problems, manifest_problems

HOOK = ROOT / "configs/agents/claude/hooks/eos-prod-guard"
INSTALLER = ROOT / "scripts/eos-prod-guard-install"
CONFIG = {"version": 1, "admin_aws_profiles": ["acme-admin"], "readonly_aws_profiles": ["acme-ro"],
          "approval": {"rp_id": "approve.example.test", "origin": ORIGIN}}
OTHER_UID = os.geteuid() + 4242


def load_script(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Integrity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.key = TestAuthenticator()
        (self.dir / "config.json").write_text(json.dumps(CONFIG))
        (self.dir / "passkey.json").write_text(json.dumps(self.key.record()))
        self.installed = self.dir / "install"
        load_script(INSTALLER, "installer").stage(self.installed, self.dir / "config.json",
                                                  self.dir / "passkey.json", "test")

    def tearDown(self):
        self.tmp.cleanup()

    def test_user_owned_or_writable_paths_are_untrusted(self):
        target = self.dir / "config.json"
        self.assertTrue(any("owned by the current user" in p for p in changeable_paths([target])))
        self.assertEqual(changeable_paths([target], uid=OTHER_UID, writable=lambda p: False), [])
        flagged = changeable_paths([target], uid=OTHER_UID, writable=lambda p: p == self.dir)
        self.assertEqual(flagged, [f"{self.dir} is writable by the current user"])
        link = self.dir / "link"
        link.symlink_to(target)
        self.assertTrue(any(str(link) in p for p in changeable_paths([link])))
        self.assertEqual(changeable_paths([target], uid=0), [])

    def test_staged_copy_matches_manifest(self):
        self.assertEqual(manifest_problems(self.installed), [])
        manifest = json.loads((self.installed / "manifest.json").read_text())
        self.assertIn("eos-prod-guard", manifest["files"])
        self.assertNotIn("aws_credential_broker.py", manifest["files"], "examples are never installed")
        self.assertEqual(install_problems(self.installed, uid=OTHER_UID, writable=lambda p: False), [])

    def test_g2_user_changeable_install_is_refused(self):
        problems = install_problems(self.installed)
        self.assertTrue(any("guard_shell.py" in p for p in problems), problems)

    def test_tampered_or_extra_files_are_refused(self):
        (self.installed / "guard_shell.py").write_text("# rewritten classifier\n")
        (self.installed / "json.py").write_text("# shadows the stdlib\n")
        problems = manifest_problems(self.installed)
        self.assertTrue(any("guard_shell.py does not match" in p for p in problems))
        self.assertTrue(any("json.py is not in the manifest" in p for p in problems))
        self.assertTrue(manifest_problems(self.dir))  # no manifest at all

    def run_hook(self, hook: Path, payload: dict):
        return subprocess.run([str(hook)], input=json.dumps(payload), capture_output=True, text=True,
                              env={"HOME": str(self.dir), "PATH": "/usr/bin:/bin"}, check=False)

    def test_g2_hooks_refuse_and_block_with_exit_2(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(self.dir)}
        for hook in (HOOK, self.installed / "eos-prod-guard"):
            with self.subTest(hook=hook):
                out = self.run_hook(hook, payload)
                self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
                self.assertIn("refusing to run from a changeable install", out.stderr)
                self.assertEqual(out.stdout, "")
        check = subprocess.run([str(self.installed / "eos-prod-guard"), "--self-check"], capture_output=True,
                               text=True, check=False)
        self.assertEqual(check.returncode, 2)

    def test_engine_gate_cli_refuses_outside_an_install(self):
        out = subprocess.run([sys.executable, str(self.installed / "guard_engine.py"), "--gate"], input="{}",
                             capture_output=True, text=True, check=False)
        self.assertEqual(out.returncode, 2)
        self.assertIn("changeable install", out.stderr)


class ManagedSettings(unittest.TestCase):
    """The installer registers the hook in a Claude Code managed-settings drop-in."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.managed = Path(self.tmp.name).resolve() / "ClaudeCode"
        self.installer = load_script(INSTALLER, "installer_managed")
        self.prefix = Path("/usr/local/libexec/eos-prod-guard")
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()

    def tearDown(self):
        self.quiet.__exit__(None, None, None)
        self.tmp.cleanup()

    def write(self, now=1):
        return self.installer.write_managed(self.managed, self.prefix, owner=None, now=now)

    def test_drop_in_holds_the_fail_closed_hook_entry(self):
        target = self.write()
        self.assertEqual(target, self.managed / "managed-settings.d" / "50-eos-prod-guard.json")
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        entry = json.loads(target.read_text())["hooks"]["PreToolUse"][0]
        self.assertEqual(entry, self.installer.hook_entry(self.prefix))
        self.assertIn("mcp__.*", entry["matcher"])
        self.assertIn("failing closed", entry["hooks"][0]["command"])
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), [target.name], "no temp files left")
        self.assertEqual(self.write(), target)  # idempotent

    def test_default_path_is_the_documented_macos_location(self):
        with unittest.mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(str(self.installer.dropin_path(self.installer.default_managed_dir())),
                             "/Library/Application Support/ClaudeCode/managed-settings.d/50-eos-prod-guard.json")

    def test_foreign_file_is_backed_up_and_restored_on_uninstall(self):
        target = self.managed / "managed-settings.d" / "50-eos-prod-guard.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"env": {"KEEP": "1"}}')
        self.write(now=42)
        backup = self.managed / "eos-prod-guard-backups" / "50-eos-prod-guard.json.42"
        self.assertEqual(backup.read_text(), '{"env": {"KEEP": "1"}}')
        self.assertFalse(backup.name.endswith(".json"), "backups must not load as drop-ins")
        self.assertIn("restored", self.installer.remove_managed(self.managed))
        self.assertEqual(target.read_text(), '{"env": {"KEEP": "1"}}')
        self.assertIn("left", self.installer.remove_managed(self.managed), "a foreign file is never removed")

    def test_uninstall_removes_only_our_drop_in(self):
        target = self.write()
        self.assertIn("removed", self.installer.remove_managed(self.managed))
        self.assertFalse(target.exists())
        self.assertIn("no managed settings", self.installer.remove_managed(self.managed))

    def test_managed_dirs_must_belong_to_the_owner(self):
        (self.managed / "managed-settings.d").mkdir(parents=True)
        with self.assertRaises(SystemExit) as caught:
            self.installer.write_managed(self.managed, self.prefix, owner=(OTHER_UID, 0))
        self.assertIn("must be owned by", str(caught.exception))
        self.assertFalse((self.managed / "managed-settings.d" / "50-eos-prod-guard.json").exists())

    def test_server_managed_settings_are_reported(self):
        home = Path(self.tmp.name)
        (home / ".claude-work").mkdir()
        (home / ".claude-work" / "remote-settings.json").write_text("{}")
        self.assertEqual(self.installer.server_managed_sources(home), [])
        (home / ".claude-x").mkdir()
        (home / ".claude-x" / "remote-settings.json").write_text('{"permissions": {}}')
        self.assertEqual(self.installer.server_managed_sources(home), [str(home / ".claude-x" / "remote-settings.json")])


class InstallSelfCheck(unittest.TestCase):
    """The self-check runs as the user through sudo -u, so it gets the full group list."""

    def test_self_check_runs_through_sudo_without_extra_groups(self):
        installer = load_script(INSTALLER, "installer_self_check")
        user = installer.pwd.getpwuid(os.getuid())
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            (tmp / "config.json").write_text(json.dumps(CONFIG))
            (tmp / "passkey.json").write_text(json.dumps(TestAuthenticator().record()))
            args = installer.argparse.Namespace(
                prefix=str(tmp / "guard"), config=str(tmp / "config.json"), passkey=str(tmp / "passkey.json"),
                allow_dirty=False)
            failed = subprocess.CompletedProcess([], 1, "", "boom")
            sudo_env = {"SUDO_UID": str(os.getuid()), "SUDO_GID": str(os.getgid())}
            with unittest.mock.patch.object(installer.os, "geteuid", return_value=0), \
                    unittest.mock.patch.dict(os.environ, sudo_env), \
                    unittest.mock.patch.object(installer, "git", return_value=""), \
                    unittest.mock.patch.object(installer, "chown_tree"), \
                    unittest.mock.patch.object(installer.subprocess, "run", return_value=failed) as run, \
                    self.assertRaises(SystemExit) as caught:
                installer.install(args)
            self.assertIn("self-check as", str(caught.exception))
            self.assertFalse((tmp / "guard.new").exists(), "a failed self-check leaves nothing staged")
        command, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(command[:7], ["/usr/bin/sudo", "-n", "-u", user.pw_name, "--", "/usr/bin/env", "-i"])
        self.assertEqual(command[-2:], [str(tmp / "guard.new" / "eos-prod-guard"), "--self-check"])
        self.assertIn(f"HOME={user.pw_dir}", command)
        for key in ("user", "group", "extra_groups", "env"):
            self.assertNotIn(key, kwargs)


class HookOutput(unittest.TestCase):
    """The adapter's mapping, with the integrity check stubbed in-process only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.key = TestAuthenticator()
        (self.dir / "c.json").write_text(json.dumps(CONFIG))
        (self.dir / "p.json").write_text(json.dumps(self.key.record()))
        self.env = {"EOS_PROD_GUARD_CONFIG": str(self.dir / "c.json"),
                    "EOS_PROD_GUARD_PASSKEY": str(self.dir / "p.json"),
                    "EOS_PROD_GUARD_STATE_DIR": str(self.dir / "state")}
        self.hook = load_script(HOOK, "eos_prod_guard_hook")
        self.hook.integrity_problems = lambda: []

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, command):
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.dir)})
        out = io.StringIO()
        saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        try:
            with contextlib.redirect_stdout(out), unittest.mock.patch("sys.stdin", io.StringIO(payload)):
                self.hook.main()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return out.getvalue()

    def test_deny_then_phone_approval_then_single_use(self):
        command = "aws --profile acme-admin s3 rm s3://bucket/key"
        denied = json.loads(self.call(command))["hookSpecificOutput"]
        self.assertEqual(denied["permissionDecision"], "deny")
        self.assertIn(f"{ORIGIN}/r/", denied["permissionDecisionReason"])
        self.assertIn("Never try to approve it yourself", denied["permissionDecisionReason"])
        state = self.dir / "state"
        entry = read_json(state / "pending" / f"{action_id('Bash', {'command': command})}.json")
        store_assertion(state, entry["nonce"], self.key.assertion(
            challenge_for(entry["action_id"], entry["nonce"], entry["expires_at"])))
        self.assertIn("phone approval used", self.call(command))
        self.assertIn('"deny"', self.call(command))
        self.assertEqual(self.call("aws --profile acme-ro s3 ls"), "")

    def test_hard_deny_is_never_approvable(self):
        out = json.loads(self.call("scripts/eos-prod-guard-server register"))["hookSpecificOutput"]
        self.assertIn("never approvable", out["permissionDecisionReason"])


if __name__ == "__main__":
    unittest.main()
