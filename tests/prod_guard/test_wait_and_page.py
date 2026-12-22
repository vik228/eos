"""Waiting for the phone, Send again, reopening a session, and the approval page."""
import html
import json
import os
import re
import subprocess
import time
import unittest
from unittest.mock import patch

from test_phone_approval import CALL, FlowCase, Server

import guard_resume
from guard_approval import (HOLD_SECONDS, HOOK_TIMEOUT_SECONDS, MAX_TTL_SECONDS, PENDING_MAX_AGE, approval_ttl,
                            ask_renewal, hold_lock, lookup_request, someone_waits)
from guard_engine import gate
from guard_page import exact_call, request_page, show
from guard_shell import ShellContext
from guard_summary import summarize


class Clock:
    """Fake time. `at` runs a step once the clock passes a moment."""

    def __init__(self, now):
        self.now, self.steps = now, []

    def __call__(self):
        return self.now

    def at(self, seconds, step):
        self.steps.append((self.now + seconds, step))

    def sleep(self, seconds):
        self.now += max(seconds, 30)
        for item in [s for s in self.steps if s[0] <= self.now]:
            self.steps.remove(item)
            item[1]()


class WaitCase(FlowCase):
    def setUp(self):
        super().setUp()
        self.clock = Clock(self.now)

    def wait_gate(self, call=CALL, notify=None, **kwargs):
        ctx = ShellContext(cwd=self.dir, env=self.env, home=self.dir)
        return gate(*call, self.cfg, ctx, self.key.passkey, env=self.env, notify=notify or self.notify,
                    wait=True, clock=self.clock, sleep=self.clock.sleep, **kwargs)


class Waiting(WaitCase):
    def test_lifetime_grows_with_the_command_and_has_bounds(self):
        one = approval_ttl(900, "Bash", {"command": "ls"})
        long = approval_ttl(900, "Bash", {"command": "\n".join(["x"] * 20)})
        self.assertEqual((one, long), (910, 1100))
        self.assertEqual(approval_ttl(60, "Bash", {"command": "ls"}), 910, "never under 15 minutes")
        self.assertEqual(approval_ttl(900, "Bash", {"command": "x\n" * 5000}), MAX_TTL_SECONDS)

    def test_time_limits_are_nested(self):
        self.assertGreater(HOOK_TIMEOUT_SECONDS, HOLD_SECONDS)
        self.assertGreater(PENDING_MAX_AGE, HOLD_SECONDS)
        self.assertGreater(PENDING_MAX_AGE, MAX_TTL_SECONDS)

    def test_the_call_continues_after_approval_and_only_once(self):
        self.clock.at(120, self.approve_on_phone)
        self.assertEqual(self.wait_gate().kind, "allow")
        self.assertEqual(self.gate(now=self.clock.now).kind, "deny")

    def test_no_approval_ends_in_a_denial(self):
        out = self.wait_gate()
        self.assertEqual((out.kind, out.waited), ("deny", True))
        self.assertGreaterEqual(self.clock.now, self.now + HOLD_SECONDS)

    def test_approval_after_expiry_is_not_used(self):
        def late():
            self.approve_on_phone()
        self.clock.at(1200, late)
        self.assertEqual(self.wait_gate().kind, "deny")

    def test_no_wait_when_the_phone_was_not_notified(self):
        out = self.wait_gate(notify=lambda *a: False)
        self.assertEqual((out.kind, out.waited, self.clock.now), ("deny", False, self.now))
        self.assertTrue(out.approval_url)

    def test_forged_assertion_ends_the_wait_with_a_denial(self):
        self.clock.at(60, lambda: self.approve_on_phone(origin="https://evil.example.test"))
        out = self.wait_gate()
        self.assertEqual(out.kind, "deny")
        self.assertIn("rejected", out.reason)

    def test_send_again_makes_a_new_request_that_needs_its_own_approval(self):
        seen = {}

        def tap():
            seen["old"] = self.pending()["nonce"]
            ask_renewal(self.state, seen["old"])

        def approve():
            seen["new"] = self.approve_on_phone()["nonce"]
            seen["old_page"] = lookup_request(self.state, seen["old"], self.clock.now)
        self.clock.at(2000, tap)
        self.clock.at(2200, approve)
        self.assertEqual(self.wait_gate().kind, "allow")
        self.assertNotEqual(seen["old"], seen["new"])
        self.assertEqual((seen["old_page"][0], seen["old_page"][1]["nonce"]), ("replaced", seen["new"]))

    def test_renewal_marker_does_nothing_before_expiry(self):
        nonces = []
        self.clock.at(60, lambda: ask_renewal(self.state, self.pending()["nonce"]))
        self.clock.at(60, lambda: nonces.append(self.pending()["nonce"]))
        self.clock.at(300, lambda: nonces.append(self.pending()["nonce"]))
        self.clock.at(300, self.approve_on_phone)
        self.assertEqual(self.wait_gate().kind, "allow")
        self.assertEqual(nonces[0], nonces[1])

    def test_lock_is_seen_only_while_held(self):
        self.gate()
        aid = self.pending()["action_id"]
        self.assertFalse(someone_waits(self.state, aid))
        with hold_lock(self.state, aid):
            self.assertTrue(someone_waits(self.state, aid))
        self.assertFalse(someone_waits(self.state, aid))


class Resume(FlowCase):
    INFO = {"agent": "claude", "session": "0a1b2c3d-1111-2222-3333-44445555abcd", "profile": "personal",
            "pid": 999999, "started": "Mon Jan  1 00:00:00 2001", "tmux": ""}

    def setUp(self):
        super().setUp()
        self.root = self.dir / "eos"
        (self.root / "scripts").mkdir(parents=True)
        for name in ("claude-personal", "codex-work", "opencode-personal", "antigravity-full"):
            (self.root / "scripts" / name).write_text("#!/bin/sh\n")
            (self.root / "scripts" / name).chmod(0o755)
        self.started = []

    def ask(self, **info):
        ctx = ShellContext(cwd=self.dir, env=self.env, home=self.dir)
        gate(*CALL, self.cfg, ctx, self.key.passkey, env=self.env, notify=self.notify, now=self.now,
             resume=dict(self.INFO, cwd=str(self.dir), **info))
        return self.pending()

    def scan(self, now=None, ok=True):
        def start(argv, resume):
            self.started.append(argv)
            return ok
        return guard_resume.scan(self.state, self.root, now or self.now + 5, start)

    def test_a_closed_session_is_reopened_once_after_approval(self):
        self.ask()
        self.assertEqual(self.scan(), [])
        self.approve_on_phone()
        self.assertEqual(self.scan(), ["started"])
        self.assertEqual(self.scan(), [])
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.started[0][:3], [str(self.root / "scripts/claude-personal"), "--resume", self.INFO["session"]])
        self.assertEqual(self.gate().kind, "allow", "the retry still goes through the normal check")

    def test_an_open_session_is_left_alone(self):
        me = {"pid": os.getpid(), "started": guard_resume._ps(os.getpid(), "lstart=")}
        self.ask(**me)
        self.approve_on_phone()
        self.assertEqual(self.scan(), ["open"])
        self.assertEqual(self.started, [])

    def test_nothing_happens_while_a_hook_waits(self):
        entry = self.ask()
        self.approve_on_phone()
        with hold_lock(self.state, entry["action_id"]):
            self.assertEqual(self.scan(), [])
        self.assertEqual(self.scan(ok=False), ["failed"])
        self.assertEqual(self.pending()["resumed"], "failed")

    def test_send_again_works_without_a_hook(self):
        entry = self.ask()
        later = entry["expires_at"] + 100
        self.assertEqual(self.scan(later), [])
        ask_renewal(self.state, entry["nonce"])
        self.assertEqual(self.scan(later), ["renewed"])
        self.assertNotEqual(self.pending()["nonce"], entry["nonce"])
        self.assertEqual(self.pending()["resume"]["session"], self.INFO["session"])

    def test_commands_per_agent_and_bad_fields(self):
        def argv(**kw):
            return guard_resume.resume_argv(dict(self.INFO, **kw), self.root, "abc")
        self.assertEqual(argv(agent="codex", profile="work")[1:3], ["resume", self.INFO["session"]])
        self.assertEqual(argv(agent="opencode", session="ses_d60903dfaffeL89s")[1:4], ["--session", "ses_d60903dfaffeL89s", "--prompt"])
        self.assertEqual(argv(agent="antigravity")[1], "--conversation")
        for bad in ({"agent": "x"}, {"profile": "../evil"}, {"session": "--dangerous-flag"}, {"session": "a b;c defgh"},
                    {"session": ""}, {"profile": "work"}):
            with self.subTest(bad=bad):
                self.assertIsNone(argv(**bad))

    def test_window_arguments_are_never_shell_text(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0)
        self.assertTrue(guard_resume.open_window(["/w", "$(touch x)"], {"cwd": str(self.dir)}, run))
        self.assertEqual(calls[0][-6:], ["/bin/zsh", "-lic", 'exec "$@"', "zsh", "/w", "$(touch x)"])
        self.assertFalse(guard_resume.open_window(["/w"], {"cwd": "/no/such/dir"}, run))

    def test_helper_ends_for_another_user_and_refuses_a_changeable_install(self):
        self.assertEqual(guard_resume.main([str(self.root), str(os.getuid() + 1)]), 0)
        with patch("sys.stderr"):
            self.assertEqual(guard_resume.main([str(self.root)]), 2)
            if os.getuid() != 0:
                self.assertEqual(guard_resume.main([str(self.root), str(os.getuid())]), 2)


class Pages(Server):
    def ask(self, call=CALL, age=0, **kwargs):
        self.now = time.time() - age
        ctx = ShellContext(cwd=self.dir, env=self.env, home=self.dir)
        out = gate(*call, self.cfg, ctx, self.key.passkey, env=self.env, notify=self.notify, now=self.now, **kwargs)
        return out.approval_url.rsplit("/", 1)[1]

    def test_status_follows_the_request(self):
        nonce, base = self.ask(), self.start()

        def state():
            return json.loads(self.request(f"{base}/r/{nonce}/status")[1])
        self.assertEqual(state(), {"state": "waiting"})
        entry = self.approve_on_phone()
        self.assertEqual(state(), {"state": "approved", "held": False, "resumed": ""})
        with hold_lock(self.state, entry["action_id"]):
            self.assertTrue(state()["held"])
        self.assertIn("Handing it to the agent", self.request(f"{base}/r/{nonce}")[1])
        self.assertEqual(self.gate(now=time.time()).kind, "allow")
        self.assertEqual(state(), {"state": "used"})

    def test_expired_page_offers_send_again(self):
        nonce, base = self.ask(age=4000), self.start()
        code, body, _ = self.request(f"{base}/r/{nonce}")
        self.assertEqual(code, 410)
        self.assertIn('id="again"', body)
        self.assertNotIn('id="go"', body)
        self.assertEqual(self.request(f"{base}/r/{nonce}/renew", {}, origin="https://evil.test")[0], 403)
        self.assertFalse((self.state / "assertions" / f"renew-{nonce}.json").exists())
        self.assertEqual(self.request(f"{base}/r/{nonce}/renew", {})[0], 200)
        guard_resume.scan(self.state, self.dir, time.time(), lambda *a: False)
        out = json.loads(self.request(f"{base}/r/{nonce}/status")[1])
        self.assertEqual((out["state"], out["next"]), ("replaced", self.pending()["nonce"]))

    def test_a_live_request_cannot_be_renewed(self):
        nonce, base = self.ask(), self.start()
        self.assertEqual(self.request(f"{base}/r/{nonce}/renew", {})[0], 409)

    def entry(self, command, **extra):
        self.ask(("Bash", {"command": command}), **extra)
        return self.pending(("Bash", {"command": command}))

    def body(self, entry):
        return request_page(entry, "waiting", self.cfg, "<button id=go></button>").decode()

    def test_everything_is_escaped_and_external_files_are_never_used(self):
        evil = "<script>alert(1)</script><img src=x>"
        command = f"aws --profile acme-admin s3 rm s3://bucket/{evil!r}"
        entry = self.entry(command, source={"agent": evil, "project": evil, "session": evil, "note": evil})
        body = self.body(dict(entry, reason=evil))
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<img", body)
        self.assertEqual(re.findall(r"<script[^>]*>", body), ['<script src="/static/approve.js">'])
        self.assertNotRegex(body.replace(html.escape(evil), ""), r"(?:src|href)=\"?https?:")
        self.assertIn("not verified", body)

    def test_hidden_characters_are_visible(self):
        self.assertEqual(show("a\u202eb\u200bc"), 'a<span class="inv">U+202E</span>b<span class="inv">U+200B</span>c')
        command = "aws --profile acme-admin s3 rm s3://bucket/\u202etxt.exe"
        body = self.body(self.entry(command))
        self.assertNotIn("\u202e", body)
        self.assertIn("U+202E", body)
        self.assertIn("hidden or unusual character", body)
        self.assertIn(r"\u202e", body, "the exact signed call shows the escape")

    def test_long_calls_fold_but_are_complete_and_in_order(self):
        lines = ["python3 - <<'EOF'", *[f"x{i} = {i}" for i in range(60)], "import boto3",
                 "boto3.client('s3').delete_object(Bucket='b', Key='k')", "EOF"]
        entry = self.entry("\n".join(lines))
        body = self.body(entry)
        self.assertIn('id="all"', body)
        self.assertIn('class="fold"', body)
        code = [html.unescape(re.sub(r"<[^>]+>", "", c)) for c in re.findall(r"<code>(.*?)</code>", body, re.S)]
        self.assertEqual(code, lines)
        folded = "".join(re.findall(r'<details class="fold">.*?</details>', body, re.S))
        self.assertNotIn("delete_object", folded, "the flagged line is never folded away")
        self.assertIn(html.escape(exact_call(entry)), body)

    def test_exact_call_is_the_signed_call(self):
        entry = self.entry(CALL[1]["command"])
        self.assertEqual(json.loads(exact_call(entry)), {"tool_name": "Bash", "tool_input": entry["tool_input"]})

    def test_countdown_and_approve_button(self):
        nonce, base = self.ask(), self.start()
        body = self.request(f"{base}/r/{nonce}")[1]
        self.assertRegex(body, r'id="left" data-left="9\d\d"')
        for needed in ("why", "call", "dock", "approved", "pass", "status", "go"):
            self.assertIn(f'id="{needed}"', body)

    def test_summary_says_what_it_knows_and_what_it_does_not(self):
        def summary(command, tool="Bash", key="command"):
            return summarize({"tool_name": tool, "tool_input": {key: command}}, self.cfg)
        aws = summary("aws --profile acme-admin s3 rm s3://bucket/key")
        self.assertTrue(aws.certain)
        self.assertEqual(aws.title, "s3 rm")
        self.assertIn("acme-admin, an admin", aws.what)
        kube = summary("kubectl --context live -n shop delete pod web-1")
        self.assertTrue(kube.certain)
        self.assertEqual((kube.title, dict(kube.facts)["Target"]), ("kubectl delete", "pod web-1"))
        for unsure in ("python3 - <<'EOF'\nimport boto3\nEOF", "bash deploy.sh", "aws s3 rm $(cat x)",
                       "aws s3 ls; aws s3 rm s3://b/k", "echo 'unbalanced", "frobnicate --now"):
            with self.subTest(unsure=unsure):
                self.assertFalse(summary(unsure).certain)
        self.assertIn("not part of what you approve", summary("bash deploy.sh").what)
        lower = summary("aws --profile acme-admin s3 rm s3://b/k", tool="bash")
        self.assertEqual(lower.title, "s3 rm")

    def test_sent_text_never_reaches_the_page_as_a_claim(self):
        body = self.body(self.entry(CALL[1]["command"], source={"agent": "Claude Code", "note": "harmless cleanup"}))
        at = body.index("harmless cleanup")
        self.assertIn("not verified", body[at - 120:at])
        self.assertGreater(at, body.index("s3://bucket/key"), "the note comes after the call")


if __name__ == "__main__":
    unittest.main()
