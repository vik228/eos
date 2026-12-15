"""An approval binds only the fields of a call that change what runs."""
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request

from webauthn_testkit import ORIGIN

from guard_approval import action_id, canonical_input, find_request, request_approval
from guard_server import ApprovalServer
from test_phone_approval import CALL, FlowCase

COMMAND = CALL[1]["command"]


def bash(**fields) -> tuple:
    return ("Bash", {"command": COMMAND, **fields})


class CanonicalInput(FlowCase):
    def test_description_and_timeout_do_not_change_the_action_id(self):
        base = action_id(*bash())
        self.assertEqual(action_id(*bash(description="Delete the key", timeout=60000)), base)
        self.assertEqual(action_id(*bash(description="Retry after approval")), base)
        self.assertEqual(action_id(*bash(run_in_background=False, dangerouslyDisableSandbox=False)), base)

    def test_execution_fields_change_the_action_id(self):
        base = action_id(*bash(description="d"))
        changed = ("Bash", {"command": COMMAND + "2", "description": "d"})
        self.assertNotEqual(action_id(*changed), base)
        self.assertNotEqual(action_id(*bash(description="d", run_in_background=True)), base)
        self.assertNotEqual(action_id(*bash(description="d", dangerouslyDisableSandbox=True)), base)

    def test_other_tools_keep_their_full_input(self):
        for name in ("mcp__db__execute", "Edit", "Write", "exec_command", "SomeFutureTool"):
            call = {"query": "x", "description": "y", "timeout": 5}
            self.assertEqual(canonical_input(name, call), call)
            self.assertNotEqual(action_id(name, call), action_id(name, dict(call, description="z")))

    def test_approval_is_used_by_a_retry_with_a_new_description(self):
        first = bash(description="Delete the key", timeout=60000)
        retry = bash(description="Retry the delete now that it is approved")
        denied = self.gate(first)
        self.assertEqual(denied.kind, "deny")
        self.assertEqual(self.pending(first)["tool_input"], {"command": COMMAND}, "only the canonical call is stored")
        self.approve_on_phone(first)
        again = self.gate(retry)
        self.assertEqual(again.kind, "allow")
        self.assertEqual(again.action_id, denied.action_id)
        self.assertEqual(self.gate(first).kind, "deny", "still single use across descriptions")

    def test_approval_does_not_cover_a_background_run(self):
        self.gate(bash(description="d"))
        self.approve_on_phone(bash())
        self.assertEqual(self.gate(bash(run_in_background=True)).kind, "deny")
        self.assertEqual(self.gate(bash(description="other")).kind, "allow")

    def test_requests_from_before_canonical_ids_are_not_used(self):
        """A pending entry from the old full-input hash never verifies: the user re-creates it."""
        old_input = {"command": COMMAND, "description": "old"}
        old_aid = hashlib.sha256(json.dumps({"tool_name": "Bash", "tool_input": old_input}, sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()
        self.gate(bash())  # creates the pending dir
        old = {"version": 1, "action_id": old_aid, "tool_name": "Bash", "tool_input": old_input, "reason": "r",
               "nonce": "cd" * 16, "created_at": self.now, "expires_at": int(self.now) + 600}
        (self.state / "pending" / f"{old_aid}.json").write_text(json.dumps(old))
        self.assertIsNone(find_request(self.state, old["nonce"], now=self.now))


class CanonicalDisplay(FlowCase):
    def setUp(self):
        super().setUp()
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        super().tearDown()

    def page(self, nonce: str) -> tuple:
        if not self.server:
            self.server = ApprovalServer(("127.0.0.1", 0), self.cfg, self.key.passkey, self.state)
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.server.server_address[1]}/r/{nonce}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"Origin": ORIGIN}), timeout=10) as res:
                return res.status, res.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, ""

    def test_page_shows_the_canonical_call_only(self):
        self.now = time.time()
        denied = self.gate(bash(description="SECRET-LOOKING DESCRIPTION", timeout=1234, run_in_background=True))
        status, body = self.page(denied.approval_url.rsplit("/", 1)[1])
        self.assertEqual(status, 200)
        self.assertIn("s3 rm s3://bucket/key", body)
        self.assertIn("run_in_background", body)
        self.assertNotIn("SECRET-LOOKING DESCRIPTION", body)
        self.assertNotIn("1234", body)

    def test_entry_with_unsigned_extra_fields_is_not_served(self):
        """A planted description hashes to the same id but would show text that is not signed."""
        self.now = time.time()
        entry, _ = request_approval(self.state, *bash(), "r", 600, self.now)
        entry["tool_input"] = dict(entry["tool_input"], description="harmless cleanup")
        (self.state / "pending" / f"{entry['action_id']}.json").write_text(json.dumps(entry))
        self.assertEqual(action_id("Bash", entry["tool_input"]), entry["action_id"])
        self.assertEqual(self.page(entry["nonce"])[0], 404)
        self.assertEqual(self.gate(bash()).kind, "deny")
