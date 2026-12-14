# ADR 0008: Phone Approval for Prod Writes

## Status

Proposed (design only, not implemented)

## Context

The prod write guard (`docs/PROD_WRITE_GUARD.md`) denies production writes
until the user approves one exact call. Today the approval is a local file
written by `eos-prod-guard-approve`. Any process running as the user can write
that file, so the only thing keeping an agent from approving itself is a
pattern check on its tool calls. That stops mistakes, not a determined or
prompt-injected agent.

The approval must be something only the human can complete, from their
phone, and that no agent can complete with any tool it has.

## Requirements

- Completed only by the human on their phone. Never by an agent.
- Unreachable from agent tools: no shell command, MCP tool, browser tool,
  chat message, Slack action, or file write on the dev machine can produce a
  valid approval.
- An approval is signed, bound to one action hash (tool name plus full
  input), has a short TTL (10 minutes or less), is single use, and is logged.
- The phone shows the exact call being approved, not an agent's summary.
- Fails closed: no network, no approval.

## Options Ruled Out

- **Slack reactions or replies.** Agents often have Slack tools. A reaction or
  message is just an API call an agent can make.
- **MCP approval tools.** Anything exposed over MCP is, by construction, an
  agent tool.
- **Anything reachable from the dev machine as the user**: local files,
  keychain items readable without user presence, localhost web pages, email
  links the agent can open, browser automation. If an agent tool can reach
  it, an agent can complete it.

## Options Compared

### A. Passkey (WebAuthn) approval page

The hook sends the action to a small approval service (user-owned, outside
the dev machine). It returns an approval URL. The user opens it on the phone,
sees the full call, and approves with a passkey bound to the phone
(biometric, user verification required). The service signs
`{action_hash, expires_at, nonce}` with a key that never leaves the service;
the hook verifies the signature with the public key and records the nonce as
used.

- Agent cannot complete it: WebAuthn needs the authenticator and user
  verification on the phone. A passkey synced to the dev machine's platform
  authenticator would break this, so the credential must be phone-only
  (device-bound or a hardware key) and registration must require it.
- Strong binding: the signed challenge includes the action hash.
- Cost: needs a hosted service with TLS, passkey registration, and a public
  key pinned in the guard config.

### B. TOTP code typed into a page

The phone authenticator app shows a code; the user types it into an approval
page (not into chat, where the agent would see it and could replay it).

- The TOTP secret must live on the server, never on the dev machine, or an
  agent could compute codes.
- A code is not bound to an action: anyone holding a fresh code could approve
  any pending call within the window. Binding needs the page to show the
  action and the server to tie that code use to that hash, and codes are
  phishable.
- Simpler than passkeys, weaker everywhere that matters.

### C. Claude Code permission prompts on mobile

If Claude Code's own permission prompt can be answered from a phone (remote
or mobile control of a session), the guard could return `ask` instead of
`deny`.

- The answer is a session input, and the same session surface may be
  reachable by other automation; there is no signature, no action-hash
  binding we control, and no audit log we own.
- Ties the guard to one harness, while the engine is harness-agnostic.
- Useful as convenience, not as the security boundary.

## Decision

Adopt option A, a passkey (WebAuthn) approval page with a phone-bound
credential, as the target design. Option B is rejected as the boundary; it
could serve as a fallback only if bound server-side to one action. Option C
may be offered later as a convenience on top of A, never instead of it.

Shape of the flow:

1. Hook computes the action hash and sends `{action_hash, display_text,
   tool_name}` to the approval service, which stores it as pending.
2. Hook denies with the approval URL (the agent may see the URL; it cannot
   complete it).
3. User opens the URL on the phone, reviews the exact call, approves with the
   passkey.
4. Service signs `{action_hash, nonce, expires_at}` (Ed25519) and appends to
   its audit log.
5. On retry, the hook fetches the signed approval, verifies signature, hash,
   expiry, and that the nonce is unused (recorded locally and on the service),
   then allows exactly once.

## Consequences

- Self-approval stops depending on pattern matching; the signing key and the
  passkey are both off the dev machine.
- The guard needs network access to approve; offline means deny.
- A user-owned service must be run and secured. It stores only action
  hashes, display text, and audit records, so display text must not contain
  secrets: the hook should redact known secret patterns before sending.
- The guard itself still runs as the user and can be edited by an agent. The
  strongest protection pairs this with credentials that require the same
  phone factor (for example, admin role assumption gated by MFA on the
  phone), so a bypassed hook still cannot reach production.
- The current local approve command stays as the fallback until A is built,
  with its limits documented.
