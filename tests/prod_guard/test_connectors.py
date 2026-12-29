"""Which running cloudflared processes count as connectors for the approval tunnel (no root needed)."""
import base64
import json
import subprocess
import unittest

from webauthn_testkit import ROOT  # noqa: F401  (puts the guard engine on sys.path)

import guard_connectors as conn

APPROVAL_ID = "fd471f00-d7ea-45ef-b17b-638e1cb9ebbf"
KB_ID = "67d61944-c318-43d4-a198-86720d060351"
HOME = "/Users/you"
CREDS = f"{HOME}/.cloudflared/{APPROVAL_ID}.json"
FILES = {
    f"{HOME}/.cloudflared/config.yml": f"tunnel: {KB_ID}\ncredentials-file: {HOME}/.cloudflared/{KB_ID}.json\n",
    f"{HOME}/.cloudflared/eos-approve.yml": f"tunnel: {APPROVAL_ID}\ncredentials-file: {CREDS}\n",
    f"{HOME}/.cloudflared/named.yml": "tunnel: eos-approve\n",
    f"{HOME}/.cloudflared/by-creds.yml": f"tunnel: eos-approve\ncredentials-file: ~/.cloudflared/{APPROVAL_ID}.json\n",
    CREDS: json.dumps({"TunnelID": APPROVAL_ID}),
}
PS = (f"  2613   501 /opt/homebrew/bin/cloudflared tunnel --config {HOME}/.cloudflared/config.yml run eos-kb\n"
      f"83887   501 cloudflared tunnel --config {HOME}/.cloudflared/eos-approve.yml run eos-approve\n"
      f"  900   501 cloudflared tunnel --config {HOME}/.cloudflared/named.yml run eos-approve\n"
      f"  901   499 /usr/local/libexec/eos-prod-guard-tunnel/cloudflared tunnel --config /x/config.yml run\n"
      "  902   501 /usr/bin/python3 -m cloudflared_helper\n")


def classify(command):
    return conn.classify(command, APPROVAL_ID, CREDS, HOME, FILES.get)[0]


class Classify(unittest.TestCase):
    def test_kb_connector_is_not_flagged(self):
        self.assertEqual(classify(f"cloudflared tunnel --config {HOME}/.cloudflared/config.yml run eos-kb"),
                         conn.OTHER)
        self.assertEqual(classify("cloudflared tunnel run eos-kb"), conn.OTHER, "default config is the KB tunnel")

    def test_approval_connector_is_flagged(self):
        for command in (f"cloudflared tunnel --config {HOME}/.cloudflared/eos-approve.yml run eos-approve",
                        "cloudflared tunnel --config=~/.cloudflared/eos-approve.yml run",
                        f"cloudflared tunnel run {APPROVAL_ID.upper()}",
                        f"cloudflared tunnel --credentials-file ~/.cloudflared/{APPROVAL_ID}.json run x",
                        f"cloudflared tunnel --config {HOME}/.cloudflared/by-creds.yml run eos-approve"):
            with self.subTest(command=command):
                self.assertEqual(classify(command), conn.APPROVAL)

    def test_token_is_decoded(self):
        def token(tid):
            return base64.b64encode(json.dumps({"a": "acct", "t": tid, "s": "secret"}).encode()).decode().rstrip("=")
        self.assertEqual(classify(f"cloudflared tunnel run --token {token(APPROVAL_ID)}"), conn.APPROVAL)
        self.assertEqual(classify(f"cloudflared tunnel run --token {token(KB_ID)}"), conn.OTHER)
        self.assertEqual(classify("cloudflared tunnel run --token garbage"), conn.UNKNOWN)

    def test_unknown_config_is_only_warned(self):
        for command in (f"cloudflared tunnel --config {HOME}/.cloudflared/named.yml run eos-approve",
                        f"cloudflared tunnel --config {HOME}/.cloudflared/missing.yml run",
                        "cloudflared tunnel --config relative.yml run"):
            with self.subTest(command=command):
                self.assertEqual(classify(command), conn.UNKNOWN)
        verdict, _ = conn.classify("cloudflared tunnel run", APPROVAL_ID, CREDS, None, FILES.get)
        self.assertEqual(verdict, conn.UNKNOWN, "no home: default config cannot be resolved")

    def test_access_client_is_not_a_connector(self):
        self.assertEqual(classify("cloudflared access tcp --hostname h --url localhost:1"), conn.OTHER)


class Find(unittest.TestCase):
    def found(self):
        def run(args):
            self.assertEqual(args[0], "/bin/ps")
            return subprocess.CompletedProcess(args, 0, PS, "")
        return conn.find_connectors(APPROVAL_ID, CREDS, [499, None], run=run, home_of=lambda uid: HOME,
                                    read=FILES.get)

    def test_only_the_approval_connector_blocks_and_the_daemon_is_excluded(self):
        found = {c.pid: c.verdict for c in self.found()}
        self.assertEqual(found, {2613: conn.OTHER, 83887: conn.APPROVAL, 900: conn.UNKNOWN})
        problems, warnings = conn.report(self.found())
        self.assertEqual(len(problems), 1)
        self.assertIn("pid 83887", problems[0])
        self.assertIn("kill 83887", problems[0])
        self.assertEqual(len(warnings), 1)
        self.assertIn("pid 900", warnings[0])

    def test_kb_connector_alone_passes(self):
        def run(args):
            return subprocess.CompletedProcess(args, 0, PS.splitlines()[0] + "\n", "")
        found = conn.find_connectors(APPROVAL_ID, CREDS, [499], run=run, home_of=lambda uid: HOME, read=FILES.get)
        self.assertEqual(conn.report(found), ([], []))


if __name__ == "__main__":
    unittest.main()
