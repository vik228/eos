"""LaunchDaemon setup: plists, tunnel config, state layout, port and ownership checks (no root needed)."""
import json
import os
import plistlib
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from webauthn_testkit import ORIGIN, TestAuthenticator

import guard_service as svc
from guard_approval import SYSTEM_STATE_DIR, action_id, request_approval, state_dir, store_assertion
from guard_config import ConfigError, parse_config
from guard_server import describe_call

AGENT, SVC = 504, 499
TUNNEL = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"


class Rendering(unittest.TestCase):
    def test_server_plist_runs_the_installed_server_as_the_service_account(self):
        plist = plistlib.loads(svc.server_plist(Path("/opt/guard")))
        self.assertEqual(plist["Label"], svc.SERVER_LABEL)
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/python3", "-I", "-B", "/opt/guard/eos-prod-guard-server",
                                                     "serve"])
        self.assertEqual((plist["UserName"], plist["GroupName"]), ("_eosguard", "_eosguard"))
        self.assertTrue(plist["KeepAlive"] and plist["RunAtLoad"])
        self.assertEqual(plist["Umask"], 0o022, "assertions must stay readable by the hook's user")
        self.assertEqual(plist["StandardErrorPath"], str(svc.LOG_DIR / "server.log"))

    def test_tunnel_plist_and_config_use_only_the_root_owned_copy(self):
        plist = plistlib.loads(svc.tunnel_plist(Path("/t")))
        self.assertEqual(plist["ProgramArguments"], ["/t/cloudflared", "tunnel", "--config", "/t/config.yml", "run"])
        self.assertEqual(plist["UserName"], "_eosguard")
        text = svc.tunnel_config(TUNNEL, "approve.example.test", "127.0.0.1", 8765, Path("/t"))
        self.assertIn("credentials-file: /t/credentials.json", text)
        self.assertIn("service: http://127.0.0.1:8765", text)
        self.assertTrue(text.rstrip().endswith("service: http_status:404"))
        self.assertIn("http://[::1]:8765", svc.tunnel_config(TUNNEL, "a.test", "::1", 8765))

    def test_tunnel_id_comes_only_from_a_valid_credentials_file(self):
        self.assertEqual(svc.tunnel_id(json.dumps({"TunnelID": TUNNEL.upper()}).encode()), TUNNEL)
        for bad in (b"{}", b"not json", json.dumps({"TunnelID": "x\nservice: evil"}).encode()):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                svc.tunnel_id(bad)

    def test_tunnel_config_section(self):
        base = {"version": 1, "approval": {"rp_id": "approve.example.test", "origin": ORIGIN}}
        tunnel = {"kind": "cloudflared", "credentials_file": "/x/c.json", "cloudflared": "/x/cloudflared"}
        cfg = parse_config(dict(base, approval=dict(base["approval"], tunnel=tunnel)))
        self.assertEqual(cfg.approval.tunnel.credentials_file, "/x/c.json")
        self.assertEqual(cfg.approval.host, "approve.example.test")
        for bad in (dict(tunnel, kind="ngrok"), dict(tunnel, cloudflared="cloudflared"), dict(tunnel, extra=1)):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_config(dict(base, approval=dict(base["approval"], tunnel=bad)))


class StateLayout(unittest.TestCase):
    def test_each_side_writes_only_its_own_directories(self):
        plan = {e.path.name: e for e in svc.state_plan(Path("/s"), AGENT, 20, SVC, SVC)}
        self.assertEqual((plan["s"].uid, plan["s"].mode), (0, 0o755), "root owns the root: no renames")
        for name in ("pending", "used"):
            self.assertEqual((plan[name].uid, plan[name].gid, plan[name].mode), (AGENT, SVC, 0o2750))
        self.assertEqual((plan["assertions"].uid, plan["assertions"].mode), (SVC, 0o755))
        self.assertEqual(plan["audit-server.log"].uid, SVC)
        for entry in plan.values():
            self.assertFalse(entry.mode & 0o002, f"{entry.path} is world-writable")
            if entry.uid != AGENT:
                self.assertFalse(entry.mode & 0o020 and entry.gid != SVC, f"{entry.path} writable by agent")

    def test_installed_copy_ignores_the_state_override(self):
        env = {"EOS_PROD_GUARD_STATE_DIR": "/tmp/elsewhere"}
        self.assertEqual(state_dir(env, installed=True), SYSTEM_STATE_DIR)
        self.assertEqual(state_dir(env, installed=False), Path("/tmp/elsewhere"))
        self.assertTrue(str(SYSTEM_STATE_DIR).startswith("/var/"))

    def test_shared_files_are_readable_by_the_other_side(self):
        old = os.umask(0o077)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                call = ("Bash", {"command": "aws s3 rm s3://b/k"})
                entry, _ = request_approval(state, *call, "why", 180, now=1000.0)
                store_assertion(state, entry, {"signature": "x"}, now=1000.0)
                pending = state / "pending" / f"{action_id(*call)}.json"
                self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o640)
                self.assertEqual(stat.S_IMODE((state / "assertions" / f"{entry['nonce']}.json").stat().st_mode), 0o644)
                server_log = (state / "audit-server.log").read_text()
                self.assertIn(entry["action_id"], server_log)
                self.assertNotIn("assertion_stored", (state / "audit.log").read_text())
        finally:
            os.umask(old)


class PageShowsTheWholeCall(unittest.TestCase):
    def test_other_arguments_are_shown_next_to_the_command(self):
        entry = {"tool_input": {"command": "status", "target": "prod-db", "action": "drop"}}
        text = describe_call(entry)
        self.assertTrue(text.startswith("status"))
        self.assertIn('"target": "prod-db"', text)
        self.assertEqual(describe_call({"tool_input": {"command": "ls"}}), "ls")


class Probes(unittest.TestCase):
    def test_parse_lsof_and_port_conflicts(self):
        found = svc.parse_lsof("p48720\nu504\nf3\np900\nu499\nf4\n")
        self.assertEqual(found, [(48720, AGENT), (900, SVC)])
        self.assertEqual(svc.port_conflicts(found, SVC), [(48720, AGENT)])
        self.assertEqual(svc.port_conflicts(found, None), found)
        hint = svc.stop_legacy_hint([(48720, AGENT)], 8765)
        for session in ("eos-guard-server", "eos-guard-register", "eos-approve-tunnel"):
            self.assertIn(f"tmux kill-session -t {session}", hint)

    def test_parse_launchd_reads_only_top_level_keys(self):
        text = "system/x = {\n\tstate = running\n\tpid = 544\n\tendpoints = {\n\t\tstate = active\n\t}\n}\n"
        self.assertEqual(svc.parse_launchd(text), ("running", 544))
        self.assertEqual(svc.parse_launchd("\tstate = not running\n"), ("not running", None))


class SelfCheck(unittest.TestCase):
    ok = svc.Job(True, "running", 900, SVC)

    def test_daemon_owning_the_port_passes(self):
        self.assertEqual(svc.daemon_problems(self.ok, [(900, SVC)], SVC, AGENT), [])

    def test_agent_held_port_fails(self):
        problems = svc.daemon_problems(self.ok, [(900, SVC), (777, AGENT)], SVC, AGENT)
        self.assertTrue(any("agent's user" in p for p in problems))

    def test_wrong_owner_missing_daemon_or_foreign_listener_fail(self):
        cases = [(svc.Job(True, "running", 900, AGENT), [(900, AGENT)]),
                 (svc.Job(False, None, None, None), []),
                 (self.ok, [(901, SVC)])]
        for job, holders in cases:
            with self.subTest(job=job, holders=holders):
                self.assertTrue(svc.daemon_problems(job, holders, SVC, AGENT))
        tunnel_down = svc.Job(True, "waiting", None, None)
        self.assertTrue(svc.daemon_problems(self.ok, [(900, SVC)], SVC, AGENT, tunnel_down))


class Account(unittest.TestCase):
    def fake(self, users, groups):
        calls = []

        def run(args):
            calls.append(args)
            table = users if "/Users" in args else groups
            out = "\n".join(f"{k} {v}" for k, v in table.items()) if "-list" in args else ""
            return subprocess.CompletedProcess(args, 0, out, "")
        return run, calls

    def test_creates_hidden_account_with_a_free_system_id(self):
        run, calls = self.fake({"root": 0, "_oahd": 441, "me": 504}, {"wheel": 0, "_oahd": 441})
        self.assertEqual(svc.ensure_account(run), (499, 499))
        made = [c[3:] for c in calls if "-create" in c]
        self.assertIn([f"/Users/{svc.SERVICE_ACCOUNT}", "IsHidden", "1"], made)
        self.assertIn([f"/Users/{svc.SERVICE_ACCOUNT}", "UserShell", "/usr/bin/false"], made)

    def test_existing_account_is_reused(self):
        run, calls = self.fake({"_eosguard": 450}, {"_eosguard": 450})
        self.assertEqual(svc.ensure_account(run), (450, 450))
        self.assertFalse([c for c in calls if "-create" in c])


if __name__ == "__main__":
    unittest.main()
