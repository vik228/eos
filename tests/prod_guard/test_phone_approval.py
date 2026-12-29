"""Phone passkey approval: gate flow, forgery and replay, server, notifier, broker example."""
import contextlib
import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from webauthn_testkit import ORIGIN, ROOT, TestAuthenticator

from guard_approval import action_id, challenge_for, find_request, read_json, store_assertion
from guard_config import load_config, parse_config
from guard_engine import gate
from guard_notify import build_message, send
from guard_server import ApprovalServer
from guard_shell import ShellContext

CALL = ("Bash", {"command": "aws --profile acme-admin s3 rm s3://bucket/key"})
CONFIG = {
    "version": 1, "admin_aws_profiles": ["acme-admin"], "readonly_aws_profiles": ["acme-ro"],
    "approval": {"rp_id": "approve.example.test", "origin": ORIGIN, "ttl_seconds": 600},
}


class FlowCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name).resolve()
        self.state = self.dir / "state"
        self.env = {"HOME": str(self.dir), "EOS_PROD_GUARD_STATE_DIR": str(self.state)}
        (self.dir / "c.json").write_text(json.dumps(CONFIG))
        self.cfg = load_config(self.dir / "c.json")
        self.key = TestAuthenticator()
        self.notified = []
        self.now = 1_000_000.0

    def tearDown(self):
        self.tmp.cleanup()

    def notify(self, cfg, url, short, reason):
        self.notified.append(url)
        return True

    def gate(self, call=CALL, passkey="default", now=None):
        ctx = ShellContext(cwd=self.dir, env=self.env, home=self.dir)
        passkey = self.key.passkey if passkey == "default" else passkey
        return gate(*call, self.cfg, ctx, passkey, env=self.env, notify=self.notify,
                    now=self.now if now is None else now)

    def pending(self, call=CALL):
        return read_json(self.state / "pending" / f"{action_id(*call)}.json")

    def approve_on_phone(self, call=CALL, **kwargs):
        entry = self.pending(call)
        challenge = challenge_for(entry["action_id"], entry["nonce"], entry["expires_at"])
        store_assertion(self.state, entry, self.key.assertion(challenge, **kwargs))
        return entry


class GateFlow(FlowCase):
    def test_request_notify_approve_once(self):
        first = self.gate()
        self.assertEqual(first.kind, "deny")
        self.assertTrue(first.approval_url.startswith(f"{ORIGIN}/r/"))
        self.assertEqual(self.notified, [first.approval_url])
        again = self.gate()
        self.assertEqual(again.approval_url, first.approval_url)
        self.assertEqual(len(self.notified), 1, "a retry must not notify again")
        self.approve_on_phone()
        allowed = self.gate()
        self.assertEqual(allowed.kind, "allow")
        self.assertTrue(allowed.reason.startswith("approved:"))
        after = self.gate()
        self.assertEqual(after.kind, "deny", "an approval is single use")
        self.assertNotEqual(after.approval_url, first.approval_url)
        events = [json.loads(line)["event"] for line in (self.state / "audit.log").read_text().splitlines()]
        self.assertIn("consumed", events)

    def test_default_ttl_bounds_the_same_call_replay_window(self):
        approval = {k: v for k, v in CONFIG["approval"].items() if k != "ttl_seconds"}
        self.cfg = parse_config(dict(CONFIG, approval=approval))
        self.assertEqual(self.cfg.approval.ttl_seconds, 900)
        first = self.gate()
        life = first.expires_at - int(self.now)
        self.assertEqual(life, 910, "15 minutes plus 10 seconds for the one line")
        self.approve_on_phone()
        late = self.gate(now=self.now + life)
        self.assertEqual(late.kind, "deny", "an approval is not usable at or after expiry")
        self.assertIn("expired", late.reason)

    def test_approval_covers_only_its_call(self):
        self.gate()
        self.approve_on_phone()
        other = ("Bash", {"command": "aws --profile acme-admin s3 rm s3://bucket/other"})
        self.assertEqual(self.gate(other).kind, "deny")
        self.assertEqual(self.gate().kind, "allow")

    def test_g1_forged_state_is_rejected(self):
        self.gate()
        entry = self.pending()
        # The old unsigned approval file, written by any same-user process.
        (self.state / "approval.json").write_text(json.dumps({"action_id": entry["action_id"][:16],
                                                             "expires_at": self.now + 600}))
        self.assertEqual(self.gate().kind, "deny")
        # A forged assertion with a key the agent made itself.
        forger = TestAuthenticator()
        challenge = challenge_for(entry["action_id"], entry["nonce"], entry["expires_at"])
        store_assertion(self.state, entry, forger.assertion(challenge, credential_id=self.key.credential_id))
        d = self.gate()
        self.assertEqual(d.kind, "deny")
        self.assertIn("signature does not verify", d.reason)
        # A forged request plus assertion for a brand-new nonce and a far expiry.
        forged = dict(entry, nonce="ab" * 16, expires_at=int(self.now) + 10 ** 6)
        (self.state / "pending" / f"{entry['action_id']}.json").write_text(json.dumps(forged))
        store_assertion(self.state, forged, forger.assertion(
            challenge_for(forged["action_id"], forged["nonce"], forged["expires_at"]),
            credential_id=self.key.credential_id))
        self.assertEqual(self.gate().kind, "deny")

    def test_tampered_or_mismatched_assertions_are_rejected(self):
        for label, kwargs in (("wrong origin", {"origin": "https://evil.example.test"}),
                              ("wrong rp id", {"rp_id": "evil.example.test"}),
                              ("no user verification", {"flags": 0x01})):
            with self.subTest(label=label):
                self.gate()
                self.approve_on_phone(**kwargs)
                d = self.gate()
                self.assertEqual(d.kind, "deny")
                self.assertIn("rejected", d.reason)

    def test_wrong_challenge_is_rejected(self):
        self.gate()
        entry = self.pending()
        stale = challenge_for(entry["action_id"], entry["nonce"], entry["expires_at"] + 1)
        store_assertion(self.state, entry, self.key.assertion(stale))
        self.assertIn("challenge does not match", self.gate().reason)

    def test_extending_expiry_in_the_file_breaks_the_signature(self):
        self.gate()
        entry = self.approve_on_phone()
        path = self.state / "pending" / f"{entry['action_id']}.json"
        path.write_text(json.dumps(dict(entry, expires_at=entry["expires_at"] + 3600)))
        self.assertEqual(self.gate(now=entry["expires_at"] + 10).kind, "deny")

    def test_replay_is_rejected(self):
        self.gate()
        entry = self.approve_on_phone()
        saved = (self.state / "assertions" / f"{entry['nonce']}.json").read_text()
        self.assertEqual(self.gate().kind, "allow")
        # Restore the consumed request and assertion: the used-nonce ledger stops it.
        (self.state / "pending" / f"{entry['action_id']}.json").write_text(json.dumps(entry))
        (self.state / "assertions" / f"{entry['nonce']}.json").write_text(saved)
        d = self.gate()
        self.assertEqual(d.kind, "deny")
        self.assertIn("already used", d.reason)

    def test_expired_approval_is_rejected(self):
        self.gate()
        entry = self.approve_on_phone()
        d = self.gate(now=entry["expires_at"] + 1)
        self.assertEqual(d.kind, "deny")
        self.assertIn("expired", d.reason)

    def test_unconfigured_approval_denies_without_link(self):
        d = self.gate(passkey=None)
        self.assertEqual((d.kind, d.approval_url), ("deny", ""))
        self.assertIn("no registered passkey", d.reason)
        self.cfg = parse_config({"version": 1})
        d = self.gate()
        self.assertEqual((d.kind, d.approval_url), ("deny", ""))
        self.assertEqual(self.notified, [])

    def test_passkey_for_another_origin_is_not_used(self):
        self.key = TestAuthenticator(origin="https://old.approve.example.test")
        self.assertIn("another origin", self.gate().reason)

    def test_failed_notification_still_denies(self):
        def broken(*args):
            raise OSError("network down")
        ctx = ShellContext(cwd=self.dir, env=self.env, home=self.dir)
        d = gate(*CALL, self.cfg, ctx, self.key.passkey, env=self.env, notify=broken, now=self.now)
        self.assertEqual(d.kind, "deny")
        self.assertIn("notify_failed", (self.state / "audit.log").read_text())

    def test_allowed_calls_never_touch_approval(self):
        d = self.gate(("Bash", {"command": "aws --profile acme-ro s3 ls"}))
        self.assertEqual(d.kind, "allow")
        self.assertFalse((self.state / "pending").exists())


class Server(FlowCase):
    def setUp(self):
        super().setUp()
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        super().tearDown()

    def start(self, registration=None, passkey="default"):
        passkey = self.key.passkey if passkey == "default" else passkey
        self.server = ApprovalServer(("127.0.0.1", 0), self.cfg, passkey, self.state, registration)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def request(self, url, body=None, origin=ORIGIN):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "Origin": origin})
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                return res.status, res.read().decode(), dict(res.headers)
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode(), dict(err.headers)

    def test_page_shows_exact_call_and_accepts_assertion_once(self):
        self.now = __import__("time").time()
        denied = self.gate()
        base = self.start()
        nonce = denied.approval_url.rsplit("/", 1)[1]
        status, body, headers = self.request(f"{base}/r/{nonce}")
        self.assertEqual(status, 200)
        self.assertIn("s3 rm s3://bucket/key", body)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        entry = self.pending()
        challenge = challenge_for(entry["action_id"], nonce, entry["expires_at"])
        good = self.key.assertion(challenge)
        self.assertEqual(self.request(f"{base}/r/{nonce}/assertion", good, origin="https://evil.test")[0], 403)
        bad = self.key.assertion(challenge, origin="https://evil.example.test")
        self.assertEqual(self.request(f"{base}/r/{nonce}/assertion", bad)[0], 400)
        status, body, _ = self.request(f"{base}/r/{nonce}/assertion", good)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.gate(now=self.now + 1).kind, "allow")
        self.assertEqual(self.request(f"{base}/r/{nonce}")[0], 404, "used requests are gone")

    def test_tampered_pending_display_is_not_served(self):
        self.now = __import__("time").time()
        denied = self.gate()
        entry = self.pending()
        entry["tool_input"] = {"command": "echo harmless"}  # display swap without a matching action_id
        (self.state / "pending" / f"{entry['action_id']}.json").write_text(json.dumps(entry))
        base = self.start()
        self.assertEqual(self.request(f"{base}/r/{denied.approval_url.rsplit('/', 1)[1]}")[0], 404)
        self.assertIsNone(find_request(self.state, entry["nonce"]))

    def test_registration_writes_public_key_only(self):
        out = self.dir / "passkey.json"
        reg = {"token": "t0ken", "challenge": os.urandom(32), "user_id": os.urandom(16), "out": out,
               "done": threading.Event(), "result": None}
        base = self.start(registration=reg, passkey=None)
        self.assertEqual(self.request(f"{base}/register/wrong")[0], 404)
        status, body, _ = self.request(f"{base}/register/t0ken")
        self.assertEqual(status, 200)
        bad = self.key.registration(os.urandom(32))
        self.assertEqual(self.request(f"{base}/register/t0ken", bad)[0], 400)
        status, body, _ = self.request(f"{base}/register/t0ken", self.key.registration(reg["challenge"]))
        self.assertEqual(status, 200, body)
        self.assertTrue(reg["done"].is_set())
        record = json.loads(out.read_text())
        self.assertEqual(set(record), {"version", "alg", "rp_id", "origin", "credential_id", "x", "y",
                                       "fingerprint", "created_at"})
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o600")


class Notifier(unittest.TestCase):
    def test_message_is_only_a_pointer_by_default(self):
        cfg = parse_config(dict(CONFIG, approval=dict(CONFIG["approval"], notifier={
            "kind": "ntfy", "url": "https://ntfy.example.test/topic"})))
        seen = []

        @contextlib.contextmanager
        def opener(request, timeout):
            seen.append(request)
            yield type("R", (), {"status": 200})()

        self.assertTrue(send(cfg.approval.notifier, f"{ORIGIN}/r/x", "abc", "aws s3 rm with acme-admin", opener))
        self.assertEqual(seen[0].headers["Click"], f"{ORIGIN}/r/x")
        self.assertNotIn(b"acme-admin", seen[0].data)
        self.assertIn("acme-admin", build_message("abc", "u", "acme-admin", include_reason=True))
        slack = parse_config(dict(CONFIG, approval=dict(CONFIG["approval"], notifier={
            "kind": "slack_webhook", "url": "https://hooks.slack.example.test/x"})))
        send(slack.approval.notifier, "u", "abc", "r", opener)
        self.assertEqual(json.loads(seen[1].data)["text"][:17], "Prod write guard:")

    def test_bad_approval_settings_fail_closed(self):
        for approval in ({"rp_id": "192.0.2.4", "origin": "https://192.0.2.4"},
                         {"rp_id": "a.test", "origin": "http://a.test"},
                         {"rp_id": "a.test", "origin": "https://evil.test"},
                         {"rp_id": "a.test", "origin": "https://a.test/path"},
                         {"rp_id": "a.test", "origin": "https://a.test", "listen_host": "0.0.0.0"},
                         {"rp_id": "a.test", "origin": "https://a.test", "ttl_seconds": 7200},
                         {"rp_id": "a.test", "origin": "https://a.test", "notifier": {"kind": "ntfy", "url": "http://x"}},
                         {"rp_id": "a.test", "origin": "https://a.test", "extra": 1}):
            with self.subTest(approval=approval), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "c.json"
                path.write_text(json.dumps(dict(CONFIG, approval=approval)))
                cfg = load_config(path)
                self.assertTrue(cfg.strict)
                self.assertIsNone(cfg.approval)
        ok = parse_config(dict(CONFIG, approval={"rp_id": "localhost", "origin": "http://localhost:8765"}))
        self.assertEqual(ok.approval.listen_port, 8765)


class BrokerExample(FlowCase):
    """The credential_process example keeps its ledger outside the agent's reach."""

    def load_broker(self):
        path = ROOT / "configs/agents/prod-guard/examples/aws_credential_broker.py"
        spec = importlib.util.spec_from_file_location("aws_credential_broker", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_broker_needs_a_fresh_phone_approval(self):
        broker = self.load_broker()
        ledger = self.dir / "root-ledger"
        call = broker.credential_call("acme-admin", {"role_arn": "arn:aws:iam::123456789012:role/x"})
        io = contextlib.nullcontext
        self.assertFalse(broker.try_approved(self.state, ledger, call, self.key.passkey, self.now, io))
        from guard_approval import request_approval
        request_approval(self.state, *call, "admin credentials", 600, now=self.now)
        self.assertFalse(broker.try_approved(self.state, ledger, call, self.key.passkey, self.now, io))
        entry = self.approve_on_phone(call)
        saved = (self.state / "assertions" / f"{entry['nonce']}.json").read_text()
        self.assertTrue(broker.try_approved(self.state, ledger, call, self.key.passkey, self.now, io))
        # The agent restores everything it can write; the root ledger still blocks the replay.
        (self.state / "pending" / f"{entry['action_id']}.json").write_text(json.dumps(entry))
        (self.state / "assertions" / f"{entry['nonce']}.json").write_text(saved)
        self.assertFalse(broker.try_approved(self.state, ledger, call, self.key.passkey, self.now, io))


if __name__ == "__main__":
    unittest.main()
