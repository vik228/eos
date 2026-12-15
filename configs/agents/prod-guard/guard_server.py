"""Local phone approval server for the prod write guard (stdlib only).

serve     Shows a pending request (the exact call, rebuilt from the stored call
          so what you see is what gets signed), asks for the passkey over the
          request's challenge, verifies the assertion and stores it for the
          hook. Runs only from the root-owned install.
register  One-time: creates the phone passkey and writes its public key to a
          staging file that `eos-prod-guard-install` copies into the install.

The server binds to loopback only. To reach it from the phone, put a tunnel in
front (Cloudflare Tunnel plus Cloudflare Access, or Tailscale Serve); see
docs/PROD_WRITE_GUARD.md. The passkey is the real gate; the hook verifies every
assertion again before it allows anything.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from guard_approval import (SERVER_LOG, action_id, canonical_input, challenge_for, find_request, log_event, short_id,
                            state_dir, store_assertion, stored_sign_count, write_private)
from guard_config import ENGINE_DIR, GuardConfig, config_path, is_installed, load_config, passkey_path
from guard_webauthn import (Passkey, WebAuthnError, b64url_decode, b64url_encode, parse_passkey,
                            verify_assertion, verify_registration)

MAX_BODY = 65536
REQUEST_RE = re.compile(r"^/r/([0-9a-f]{32})$")
ASSERT_RE = re.compile(r"^/r/([0-9a-f]{32})/assertion$")
REGISTER_TIMEOUT = 600
ASSERTION_FIELDS = ("credential_id", "client_data_json", "authenticator_data", "signature")
CSP = ("default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'unsafe-inline'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

COMMON_JS = r"""
const dec = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - s.length % 4) % 4)), c => c.charCodeAt(0));
const enc = b => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const box = document.getElementById('ceremony');
const say = t => { document.getElementById('status').textContent = t; };
async function post(body) {
  const res = await fetch(location.pathname + (box.dataset.post || ''), {method: 'POST',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const out = await res.json();
  say(out.ok ? out.message : 'Not accepted: ' + out.error);
  if (out.ok) document.getElementById('go').disabled = true;
}
"""
APPROVE_JS = COMMON_JS + r"""
document.getElementById('go').addEventListener('click', async () => {
  say('Waiting for your passkey...');
  try {
    const cred = await navigator.credentials.get({publicKey: {
      challenge: dec(box.dataset.challenge), rpId: box.dataset.rpId, timeout: 120000,
      allowCredentials: [{type: 'public-key', id: dec(box.dataset.credentialId)}],
      userVerification: 'required'}});
    const r = cred.response;
    await post({credential_id: enc(cred.rawId), client_data_json: enc(r.clientDataJSON),
                authenticator_data: enc(r.authenticatorData), signature: enc(r.signature)});
  } catch (e) { say('Not approved: ' + e.message); }
});
"""
REGISTER_JS = COMMON_JS + r"""
document.getElementById('go').addEventListener('click', async () => {
  say('Creating the passkey...');
  try {
    const cred = await navigator.credentials.create({publicKey: {
      challenge: dec(box.dataset.challenge), timeout: 300000, attestation: 'none',
      rp: {id: box.dataset.rpId, name: 'EOS prod guard'},
      user: {id: dec(box.dataset.userId), name: 'eos-prod-guard', displayName: 'EOS prod guard'},
      pubKeyCredParams: [{type: 'public-key', alg: -7}],
      authenticatorSelection: {userVerification: 'required', residentKey: 'preferred'}}});
    await post({credential_id: enc(cred.rawId), client_data_json: enc(cred.response.clientDataJSON),
                attestation_object: enc(cred.response.attestationObject)});
  } catch (e) { say('Not registered: ' + e.message); }
});
"""


def page(title: str, body: str) -> bytes:
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{font:16px -apple-system,system-ui,sans-serif;margin:1.2em;max-width:46em}}
pre{{white-space:pre-wrap;word-break:break-all;background:#f2f2f2;padding:.8em;border-radius:6px}}
button{{font-size:1.1em;padding:.7em 1.4em}}.warn{{color:#a40000}}</style></head>
<body><h1>{html.escape(title)}</h1>{body}</body></html>""".encode("utf-8")


def describe_call(entry: dict) -> str:
    """The whole signed call: the command or code first, then every other argument."""
    tool_input = canonical_input(entry.get("tool_name", ""), entry.get("tool_input"))
    if isinstance(tool_input, dict):
        for key in ("command", "code"):
            if isinstance(tool_input.get(key), str):
                rest = {k: v for k, v in tool_input.items() if k != key}
                if not rest:
                    return tool_input[key]
                return (f"{tool_input[key]}\n\nOther arguments:\n"
                        + json.dumps(rest, indent=2, ensure_ascii=False, sort_keys=True))
    return json.dumps(tool_input, indent=2, ensure_ascii=False, sort_keys=True)


def signed_challenge(entry: dict) -> bytes:
    """The challenge for the call as stored and shown, never for a stored action_id alone."""
    return challenge_for(action_id(entry["tool_name"], entry.get("tool_input")), entry["nonce"], entry["expires_at"])


class ApprovalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, cfg: GuardConfig, passkey: Optional[Passkey], state: Path,
                 registration: Optional[dict] = None):
        self.cfg, self.passkey, self.state, self.registration = cfg, passkey, state, registration
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "eos-prod-guard"
    sys_version = ""

    def log_message(self, fmt, *args):  # keep request lines (nonces) out of terminal scrollback
        return

    # ---- responses -----------------------------------------------------------
    def send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        for key, value in (("Content-Type", ctype), ("Content-Length", str(len(body))),
                           ("Content-Security-Policy", CSP), ("X-Frame-Options", "DENY"),
                           ("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store"),
                           ("X-Content-Type-Options", "nosniff")):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code: int, data: dict) -> None:
        self.send(code, json.dumps(data).encode("utf-8"), "application/json")

    def send_page(self, code: int, title: str, body: str) -> None:
        self.send(code, page(title, body), "text/html; charset=utf-8")

    # ---- GET -----------------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        srv: ApprovalServer = self.server
        if path == "/static/approve.js":
            return self.send(200, APPROVE_JS.encode(), "text/javascript; charset=utf-8")
        if path == "/static/register.js":
            return self.send(200, REGISTER_JS.encode(), "text/javascript; charset=utf-8")
        reg = srv.registration
        if reg and path == f"/register/{reg['token']}":
            return self.registration_page(reg)
        match = REQUEST_RE.match(path)
        if match and srv.registration is None:
            return self.approval_page(match.group(1))
        self.send_page(404, "Not found", "<p>No such page.</p>")

    def approval_page(self, nonce: str) -> None:
        srv: ApprovalServer = self.server
        entry = find_request(srv.state, nonce)
        if entry is None or srv.passkey is None:
            return self.send_page(404, "No pending request", "<p>This request does not exist, expired, or was used.</p>")
        challenge = signed_challenge(entry)
        left = max(0, int((entry["expires_at"] - time.time()) // 60))
        body = f"""<p class="warn">Approve only if you expect this exact call. It runs once.</p>
<p><b>Tool:</b> {html.escape(entry['tool_name'])}<br><b>Why it needs approval:</b> {html.escape(str(entry.get('reason', '')))}<br>
<b>Request:</b> {short_id(entry['action_id'])} &middot; expires in about {left} min</p>
<pre>{html.escape(describe_call(entry))}</pre>
<div id="ceremony" data-post="/assertion" data-challenge="{b64url_encode(challenge)}"
 data-rp-id="{html.escape(srv.passkey.rp_id)}" data-credential-id="{b64url_encode(srv.passkey.credential_id)}">
<button id="go">Approve with passkey</button></div><p id="status"></p>
<script src="/static/approve.js"></script>"""
        self.send_page(200, "Approve prod write", body)

    def registration_page(self, reg: dict) -> None:
        body = f"""<p>Create the passkey on the phone you will approve with. Use the phone's own
passkey store, with Face ID, Touch ID or a PIN.</p>
<div id="ceremony" data-challenge="{b64url_encode(reg['challenge'])}" data-rp-id="{html.escape(self.server.cfg.approval.rp_id)}"
 data-user-id="{b64url_encode(reg['user_id'])}"><button id="go">Create passkey</button></div><p id="status"></p>
<script src="/static/register.js"></script>"""
        self.send_page(200, "Register approval passkey", body)

    # ---- POST ----------------------------------------------------------------
    def read_body(self) -> Optional[dict]:
        srv: ApprovalServer = self.server
        if self.headers.get("Origin") != srv.cfg.approval.origin:
            self.send_json(403, {"ok": False, "error": "wrong origin"})
            return None
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 < length <= MAX_BODY:
            self.send_json(413, {"ok": False, "error": "bad body size"})
            return None
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = None
        if not isinstance(data, dict):
            self.send_json(400, {"ok": False, "error": "body must be a JSON object"})
            return None
        return data

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        srv: ApprovalServer = self.server
        reg = srv.registration
        if reg and path == f"/register/{reg['token']}":
            data = self.read_body()
            return None if data is None else self.register(reg, data)
        match = ASSERT_RE.match(path)
        if match and reg is None:
            data = self.read_body()
            return None if data is None else self.accept_assertion(match.group(1), data)
        self.send_json(404, {"ok": False, "error": "not found"})

    def accept_assertion(self, nonce: str, data: dict) -> None:
        srv: ApprovalServer = self.server
        entry = find_request(srv.state, nonce)
        if entry is None or srv.passkey is None:
            return self.send_json(404, {"ok": False, "error": "no such request, or it expired"})
        assertion = {k: data.get(k) for k in ASSERTION_FIELDS}
        challenge = signed_challenge(entry)
        try:
            verify_assertion(srv.passkey, assertion, challenge, stored_sign_count(srv.state / "used", srv.passkey))
        except WebAuthnError as exc:
            log_event(srv.state, "phone_rejected", log=SERVER_LOG, nonce=nonce, why=str(exc))
            return self.send_json(400, {"ok": False, "error": str(exc)})
        store_assertion(srv.state, entry, assertion)
        self.send_json(200, {"ok": True, "message": "Approved once. Ask the agent to retry the identical command."})

    def register(self, reg: dict, data: dict) -> None:
        srv: ApprovalServer = self.server
        if reg.get("result") is not None:
            return self.send_json(409, {"ok": False, "error": "already registered"})
        try:
            key = verify_registration(b64url_decode(data.get("client_data_json")),
                                      b64url_decode(data.get("attestation_object")), reg["challenge"],
                                      srv.cfg.approval.rp_id, srv.cfg.approval.origin)
            if b64url_decode(data.get("credential_id")) != key.credential_id:
                raise WebAuthnError("credential id does not match the attested credential")
        except WebAuthnError as exc:
            return self.send_json(400, {"ok": False, "error": str(exc)})
        write_private(reg["out"], key.to_record(time.time()))
        reg["result"] = key
        reg["done"].set()
        self.send_json(200, {"ok": True, "message": f"Passkey registered. Fingerprint {key.fingerprint}. "
                                                   "Go back to your terminal."})


# ---- CLI -----------------------------------------------------------------------
def _usable_config(path: Path) -> GuardConfig:
    cfg = load_config(path)
    if cfg.strict:
        raise SystemExit(f"config problem: {cfg.error}")
    if cfg.approval is None:
        raise SystemExit(f"{path} has no approval section; see docs/PROD_WRITE_GUARD.md")
    return cfg


def serve(args) -> int:
    from guard_integrity import install_problems
    problems = install_problems(ENGINE_DIR)
    if problems:
        print("refusing to serve from a changeable install:\n  " + "\n  ".join(problems[:10]), file=sys.stderr)
        return 2
    cfg = _usable_config(config_path(os.environ))
    try:
        passkey = parse_passkey(json.loads(passkey_path(os.environ).read_text(encoding="utf-8")))
    except (OSError, ValueError, WebAuthnError) as exc:
        raise SystemExit(f"no usable registered passkey: {exc}")
    state = state_dir(os.environ)
    if not (state / "pending").is_dir():
        raise SystemExit(f"no approval state at {state}; install with the prod guard installer")
    server = ApprovalServer((cfg.approval.listen_host, cfg.approval.listen_port), cfg, passkey, state)
    print(f"approval server on http://{cfg.approval.listen_host}:{cfg.approval.listen_port} "
          f"for {cfg.approval.origin}, passkey {passkey.fingerprint}, state {state}, uid {os.geteuid()}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def register(args) -> int:
    if is_installed() and not args.out:
        raise SystemExit("run register from the EOS checkout, or pass --out")
    cfg = _usable_config(config_path(os.environ))
    out = Path(args.out).expanduser() if args.out else passkey_path(os.environ)
    if out.exists() and not args.force:
        raise SystemExit(f"{out} exists; pass --force to replace it")
    out.parent.mkdir(parents=True, exist_ok=True)
    reg = {"token": secrets.token_urlsafe(24), "challenge": secrets.token_bytes(32),
           "user_id": secrets.token_bytes(16), "out": out, "done": threading.Event(), "result": None}
    server = ApprovalServer((cfg.approval.listen_host, cfg.approval.listen_port), cfg, None,
                            state_dir(os.environ), registration=reg)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Open this on your phone within {REGISTER_TIMEOUT // 60} minutes and create the passkey:\n"
          f"  {cfg.approval.origin}/register/{reg['token']}\n"
          f"(the tunnel must forward {cfg.approval.origin} to "
          f"http://{cfg.approval.listen_host}:{cfg.approval.listen_port})", flush=True)
    finished = reg["done"].wait(REGISTER_TIMEOUT)
    server.shutdown()
    server.server_close()
    if not finished:
        print("registration timed out; nothing was written", file=sys.stderr)
        return 1
    print(f"Registered. Public key written to {out}\n  fingerprint {reg['result'].fingerprint}\n"
          "Note the fingerprint: `sudo scripts/eos-prod-guard-install` shows it again before installing.")
    return 0


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(prog="eos-prod-guard-server", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the approval server (installed copy only)")
    reg = sub.add_parser("register", help="one-time phone passkey registration")
    reg.add_argument("--out", help="where to write the public key (default: .prod-guard.passkey.json in the checkout)")
    reg.add_argument("--force", action="store_true", help="replace an existing staging file")
    args = parser.parse_args(argv)
    return serve(args) if args.command == "serve" else register(args)
