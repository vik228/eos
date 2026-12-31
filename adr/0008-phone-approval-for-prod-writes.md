# ADR 0008: Phone Approval for Prod Writes

## Status

Accepted and implemented (phone passkey approval, root-owned install, approval
server and tunnel as LaunchDaemons under a service account). The credential
broker in "Hard boundary" is a documented, opt-in example and is not installed
by EOS.

## Context

The prod write guard (`docs/PROD_WRITE_GUARD.md`) denies production writes
until the user approves one exact call. A review of the first version found
three fail-open gaps, each reproduced against the engine CLI:

- **G1, approval forgery.** The approval was an unsigned `approval.json` in the
  user's state directory, keyed by a plain hash of the call. A `python3 -c`
  that built the path by string concatenation passed the guard and could write
  it. Any agent could approve itself.
- **G2, editable guard.** The hook ran from the repository, and edits to the
  classifier source were allowed. An agent could rewrite the guard.
- **G3, evadable scan.** `__import__('bo'+'to3')...delete_object(...)` passed,
  and `aws configure export-credentials --profile <admin>` was treated as local
  setup, putting admin credentials into the agent's context.

The user wants to approve from their phone.

## Amendment: verdict agent before the phone

The static rules flag many reads, and a phone request for each one trains the
user to approve without looking. A flagged call now goes to a read-only Claude
agent first; only its verified `read` runs without the user, and every other
outcome raises the request described below. This accepts that a model can be
fooled, in exchange for requests that are worth reading. The phone approval
itself, and the credential broker as the hard boundary, are unchanged. Details:
"The verdict agent" in `docs/PROD_WRITE_GUARD.md`.

## Requirements

- Completed only by the human, on their phone. No agent tool (shell, MCP,
  browser, chat, file write) can produce a valid approval.
- Bound to one exact call (tool name plus full input), single use, short TTL,
  logged.
- The phone shows the exact call being approved.
- The guard code, its config and the trusted key cannot be changed by the
  agent's user.
- Fails closed everywhere.

## Options compared

- **Passkey (WebAuthn) page, verified by public key.** The phone signs a
  challenge bound to the call with a passkey that needs user verification. The
  verifier needs only the public key, so there is no secret on the machine for
  an agent to steal. WebAuthn also binds the signature to the origin, so a
  look-alike link cannot collect a usable approval. Chosen.
- **TOTP code typed into a page.** The verifier needs the shared secret, which
  would live on the machine where the agent runs, and a code is not bound to a
  call. Rejected.
- **Slack reactions, MCP approval tools, chat replies.** These are API calls an
  agent can make. Rejected; Slack and ntfy are used only to deliver a link.
- **Claude Code remote permission prompts.** No signature, no call binding we
  control, one harness only. Possible later as convenience, never as the gate.
- **A hosted approval service that signs approvals with its own key.** Moves the
  trust to a service we must run and secure. Not needed: the passkey signature
  itself is the approval.

## Decision

### Approval

1. The hook records a pending request: the call, the reason, `action_id`
   (SHA-256 of the canonical call), a 128-bit random nonce, and an expiry
   (default 3 minutes, at most 15). The approval is bound to the exact call,
   not the session: the first identical call before expiry consumes it.
2. It notifies through a pluggable notifier (ntfy or a Slack webhook,
   configured locally). The message is a pointer: a short request id and the
   link, no call text by default.
3. A small local approval server (stdlib Python, loopback only) renders the
   call from the stored request, recomputing `action_id` so a swapped display
   is refused, and runs `navigator.credentials.get` with challenge
   `sha256("eos-prod-guard/approval/v1", action_id, nonce, expiry)`,
   `userVerification: required`, and the registered credential id.
4. The server verifies the assertion and stores it with the request.
5. On retry, the hook recomputes `action_id` from the call it is about to run
   and verifies signature, challenge, origin, rpId hash, user presence and
   verification flags, credential id, sign count and expiry against the
   registered public key, then records the nonce as used and allows once.

Only ES256 (P-256) is accepted; phone passkeys use it. Verification is
implemented in the standard library (P-256 ECDSA, a minimal CBOR decoder, the
authenticator data and client data checks), cross-checked against OpenSSL in
the tests. No dependency: the hook runs as `python3 -I` from a root-owned copy,
and a third-party package would live in a site-packages directory the user may
be able to write, reopening G2.

Registration is a one-time command (`eos-prod-guard-server register`) that
serves a registration page with a random token and writes only the public key
and its fingerprint to an ignored staging file.

The server never needs to be public. To reach it from the phone, a Cloudflare
Tunnel with Cloudflare Access in front, or Tailscale Serve, forwards an HTTPS
host name to loopback. Exposing it publicly is allowed only behind Access (or
an equivalent identity gate). The passkey remains the real gate.

### Integrity (G2)

`eos-prod-guard-install`, run by the human with sudo, copies the engine, the
hook, the server, the config and the registered public key into a root-owned
directory (`/usr/local/libexec/eos-prod-guard`, `root:wheel`, 0755/0644) with a
SHA-256 manifest. It refuses uncommitted guard changes, runs the hook's
self-check as the invoking user, and shows the source commit, the config diff
and the passkey fingerprint before swapping the copy in. The Claude hook
command points at the install through a `/bin/sh` wrapper that exits 2 when the
install is missing or the hook fails. Before importing any guard module, the
hook checks that its directory and integrity module are not changeable by the
current user, then checks every file, the config, the passkey, the interpreter
and all parent directories (ownership or write access, which includes ACLs) and
the manifest. Any problem fails closed. The repository stays editable; changes
take effect only on reinstall.

### Approval server isolation

The approval server and, when configured, cloudflared run as root-owned
LaunchDaemons (`/Library/LaunchDaemons/local.eos.prod-guard.*.plist`) under a
hidden service account, `_eosguard`, created by the installer. Before this, the
server ran as the human's user in tmux, so an agent could stop it, bind its own
server on the approval port, and show a harmless call while the phone signed
the challenge of a harmful pending request. A LaunchAgent would not help: it
runs in the user's launchd domain as the user, who can unload, edit or kill it.

The shared state moves to a root-owned system directory
(`/var/db/eos-prod-guard`; `/usr/local/var` is often user-writable through
Homebrew) with one writer per entry: `pending/` and `used/` are the user's
(group `_eosguard`, setgid), `assertions/` and `audit-server.log` are the
service account's. An installed copy ignores the state-directory environment
override. The server recomputes `action_id` from the stored call, signs over
that, and shows the whole call, every argument included. The installer refuses
to start while another process holds the approval port, and fails unless the
server daemon runs as `_eosguard` and alone holds the port afterwards;
`--check-daemons` repeats that check.

### Static scanning (G3)

Static scanning stays as an accident guard and is documented as not
adversary-proof. Credential minting (`configure export-credentials`,
`configure get` of secret keys, `sts get-session-token`,
`sts get-federation-token`, `sts assume-role*`, `sts assume-root`) needs
approval on admin or unlisted profiles; `sso get-role-credentials` always does.
Inline interpreter code and script files that use obfuscation primitives
(`__import__`, `importlib`, `exec`, `eval`, `compile`, `base64`, `getattr` or
`require` with a built string, and similar) need approval when any cloud or
prod marker appears anywhere in the code or the command line.

### Hard boundary (documented, opt-in, not installed)

The guard runs as the agent's user, so it is UX, not a security boundary. The
boundary is credentials: the admin AWS profile has no credentials of its own and
gets them only from a broker that requires the same phone passkey approval.

`configs/agents/prod-guard/examples/aws_credential_broker.py` is an example
`credential_process`:

- It runs as root through one narrow sudoers rule
  (`sudo -n .../aws_credential_broker.py <profile>`), so the agent cannot read
  its source credentials, ledger or cache.
- It requests approval for `{profile, role_arn, duration}` through the same
  pending-request and passkey flow, touching the user's state directory with
  the user's effective uid so planted symlinks cannot reach root files.
- It keeps used nonces and sign counters in a root-only ledger, so a replay
  cannot be restored by the agent.
- On approval it assumes the admin role with root-only source credentials and
  returns credentials for at most 15 minutes, cached root-only until expiry.

This only holds if every other admin credential (long-lived keys, an SSO admin
session) is removed from the user, and the role's trust policy allows only the
broker's source principal. An approval grants admin to whatever runs as the user
for the credential lifetime, so keep it short and scope the role. A dedicated
broker account instead of root is a further hardening; it needs a shared spool
for requests and assertions.

## Consequences

- G1 closed: approvals are passkey signatures over a call-bound challenge; the
  verifier holds no secret. Forged files, foreign keys, edited expiries, wrong
  origins and replays are rejected (tests cover each).
- G2 closed for the guard code, config and key: they run from a root-owned,
  manifest-checked copy, and the hook refuses changeable installs.
- G3 narrowed: the reported cases need approval; the limit of static scanning
  is documented.
- Approval needs the tunnel, the server and the phone; offline means deny.
- A broken install or config blocks every tool call the hook sees.

## Remaining risks

- **Hook registration**: the installer registers the hook in Claude Code
  managed settings (a root-owned `managed-settings.d` drop-in), which user
  settings cannot remove or disable. Server-managed settings that deliver any
  policy key make Claude Code ignore file-based managed settings (default
  `first-wins`); the installer warns, and the user-settings fallback is then
  agent-removable. The broker does not depend on the hook.
- **Restart window**: the server now runs as `_eosguard` and cannot be stopped
  by the user. If it exits on its own, launchd restarts it after about 10
  seconds, and a reinstall stops it briefly; a user process that binds the port
  in that gap gets the tunnel's traffic. The self-check detects it after the
  fact, and the request id on the page must still match the deny message. A
  Unix socket in a directory only `_eosguard` can write would close the gap.
- **Tunnel credentials**: the cloudflared credentials file and `cert.pem` in the
  user's home let an agent run its own connector or re-route the approval host,
  which serves a look-alike page on the real origin. The daemon uses a
  root-owned copy; the user's copies must be moved off the account, and the
  tunnel recreated if an agent may have read them. Tunnels the installer does
  not manage (Tailscale Serve, a user-run cloudflared) keep the old same-user
  risk.
- **Replay window**: the guard's used-nonce ledger (`used/`) is still written by
  the user, so an agent that deletes a used marker can repeat the same approved
  call once more before expiry (3 minutes by default, at most 15). Assertions
  can no longer be planted or removed by the user. The broker's ledger is
  root-only.
- **Pending requests** are the user's: an agent can delete or hide them (denial
  of service only).
- **Sign counter** is in user state and synced passkeys report 0, so cloned
  authenticator detection is weak.
- **Synced passkeys** may be usable on the Mac; completing a ceremony still
  needs the human's biometric or password. A device-bound passkey or hardware
  key is stronger.
- **Registration and install trust the human's review**: the staging file and
  installer are user-writable until installed; the fingerprint check and the
  committed-source rule narrow this.
- **Static scanning** can be evaded by a determined agent.

### Local data and credential reuse follow-up

Wrapper arguments no longer preempt inspection of readable scripts solely on a
production marker. Readonly command exemptions require immutable absolute paths,
not basenames. Repository source references are distinct from invoking human-only
commands. Reinstallation can reuse verified installed tunnel credentials when the
source UUID filename agrees with TunnelID.

Remaining risks: shell analysis is static and bounded, not a complete shell
interpreter. Dynamic imports, generated commands and interpreter execution remain
conservative. Installed path references remain conservative even for reads.
Credential reuse depends on UUID-named source files; arbitrary aliases need the
source restored. Filesystem checks are point-in-time checks and are not a sandbox.
