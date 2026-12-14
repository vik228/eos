# Prod Write Guard

The prod write guard is a tool-call hook that stops coding agents from changing
production by mistake. Reads go through. Writes to production, credential
minting, and any use of an admin profile need a one-shot approval that only you
can give, on your phone, with a passkey, bound to the exact call.

It is opt-in. Nothing is installed until you configure it, register a passkey,
and run the installer yourself.

What it is and is not:

- The **guard** is an accident guard with a strong approval step. The approval
  cannot be forged by an agent (it is a passkey signature checked against a
  public key), and the guard code cannot be edited by an agent (it runs from a
  root-owned copy). The classification of commands is static and can be evaded
  by an agent that is trying to hide what it does.
- The **hard boundary** is credentials. Keep admin credentials away from your
  user and issue them only through the passkey-gated broker described in
  [ADR 0008](../adr/0008-phone-approval-for-prod-writes.md). The guard is the
  UX on top of that.

## What it decides

| Decision | Meaning |
|---|---|
| `allow` | Not a guarded write. Normal agent permissions still apply. |
| `needs_approval` | A guarded write. Denied unless you approved this exact call on your phone. |
| `deny` | Never allowed: the call touches the approval state, the passkey staging file, the guard config, or the human-only commands (`eos-prod-guard-install`, `eos-prod-guard-server`). |

What needs approval:

- **AWS CLI**: any operation outside the read-only allowlist, on any profile.
  Global flags are parsed wherever they appear. Read-only means `get-*`,
  `list-*`, `describe-*`, `head-*`, `batch-get-*`, `lookup-*`, `search-*`,
  `filter-*`, `query`, `scan`, `wait`, a few explicit pairs (`logs tail`,
  `eks update-kubeconfig`), `s3 ls`, and `s3 cp`/`s3 sync` to a local
  destination. Unknown or unparseable commands count as writes.
- **Credential minting** on an admin or unlisted profile:
  `configure export-credentials`, `configure get` of a secret key or token,
  `sts get-session-token`, `sts get-federation-token`, `sts assume-role*`,
  `sts assume-root`. `sso get-role-credentials` always needs approval because
  the role is named in the command. `sso login`, `login`, and other
  `configure` subcommands stay allowed so you can refresh credentials.
- **Admin or unknown profiles**: any AWS call using an admin profile, a profile
  not listed as read-only (unless `unlisted_profiles_are_admin` is false), or a
  profile taken from a variable the guard cannot resolve.
- **Scripts and wrappers**: `./x.sh`, `bash x.sh`, `sh -c`, `source`, `eval`,
  `env`, `xargs`, `sudo`, `timeout`, `python file.py`, `python -c`, `make`,
  `npm`/`uv run` and similar. The guard reads the local script and requires
  approval when the command line or the script mentions an admin profile,
  `AWS_PROFILE`, a profile variable, a production marker, or a cloud tool with a
  delete/put/create style operation. Shell scripts are analyzed command by
  command with variables passed in.
- **Obfuscated code near cloud or prod markers**: inline interpreter code
  (`python -c`, `node -e`, ...) or a script file that uses `__import__`,
  `importlib`, `exec`, `eval`, `compile`, `base64`, `codecs`, `marshal`,
  `pickle`, `getattr` with a built string, `require` with a built string, and
  similar, together with any cloud or prod marker anywhere in the code or the
  command line (`aws`, `boto3`, a quoted service name such as `'s3'`,
  `client(`, `Bucket`, `AWS_*`, an admin profile, a configured prod marker).
  The only read-only signal the guard trusts is a `readonly_commands` entry.
- **kubectl** write verbs on a production context or an unknown context;
  **terraform/tofu** `apply`, `destroy`, `import`, `state rm|mv|push`;
  **helm** `install|upgrade|uninstall|rollback`; **argocd** `app sync|delete|...`.
- **psql / clickhouse-client** write or DDL SQL when a production marker
  appears in the command or its environment.
- **aws-mcp**: `run_script` passes only if a static scan finds nothing but
  literal read-only `call_boto3(...)` calls. Credential minting operations
  (`AssumeRole`, `GetSessionToken`, ...) need approval. Presigned URLs pass only
  when download-only. Any other aws-mcp tool outside the read list needs
  approval.
- **Other MCP servers** you list in the config: tools whose name matches a
  write pattern, and SQL tools whose query is a write.

**Static scanning is not adversary-proof.** A determined agent can hide a call
from any pattern (fully encoded payloads, code fetched at run time, a program
outside your home directory, a fake `kubectl` on `PATH` that reports a dev
context). These rules catch mistakes and lazy bypasses. Use the credential
broker for the real boundary.

## How approval works

1. A guarded call is denied. The hook records a pending request in
   `~/.local/state/eos/prod-guard/pending/`: the full call, the reason,
   `action_id` (SHA-256 of the tool name and full input), a random nonce, and an
   expiry (3 minutes by default, `approval.ttl_seconds`).
2. The hook sends a notification with a link (ntfy or a Slack webhook). The
   notification is only a pointer, never the approval. By default it contains
   only a short request id and the link.
3. You open the link on your phone. The local approval server shows the exact
   call, rebuilt from the stored call, and asks for your passkey over the
   challenge `sha256(domain, action_id, nonce, expiry)`.
4. The server checks the assertion and stores it next to the request.
5. When the agent retries the identical call, the hook rebuilds `action_id` from
   the call it is about to run, rebuilds the challenge, and verifies the
   signature, challenge, origin, rpId hash, user presence and verification,
   sign count, credential id, and expiry against the registered public key. It
   allows the call once and records the nonce as used.

**Same-call replay window.** An approval is bound to the exact call (tool name
and full input), not to the session, working directory, environment, or the
agent that asked. Until it expires, the first identical call from any agent
session of your user consumes it. Pending requests for the same call are
reused until expiry, so one approval covers exactly one run. Keep the window
short: the default is 180 seconds, which is enough to open the link and use the
passkey. Do not approve a request you did not just see the agent ask for.

The verifier holds only a public key. Nothing in the state directory is
trusted: a forged `approval.json`, a forged assertion made with another key, an
edited expiry, or a pending request whose displayed call was swapped all fail
verification. Everything is logged to `audit.log` (mode 600).

## Files

| Path | What | Who can change it |
|---|---|---|
| `configs/agents/prod-guard/`, the hook, `scripts/eos-prod-guard-*` | Source in the checkout | You and agents. Changes take effect only when you reinstall. |
| `.prod-guard.local.json` | Your config (ignored by Git) | Copied into the install. |
| `.prod-guard.passkey.json` | Registered public key (ignored by Git) | Copied into the install. |
| `/usr/local/libexec/eos-prod-guard/` | The installed copy: engine, hook, server, `config.json`, `passkey.json`, `manifest.json` | root only (`root:wheel`, 0755/0644). |
| `~/.local/state/eos/prod-guard/` | Pending requests, assertions, used nonces, audit log | Your user. Untrusted by design. |

The installed hook refuses to run, and blocks the call with exit 2, if any of
its files, the config, the passkey, the Python interpreter, or any parent
directory can be changed by the current user, or if the files do not match the
manifest. `eos-prod-guard --self-check` shows the status.

## Configuration

```bash
cd ~/personal/eos
cp prod-guard.local.example.json .prod-guard.local.json
chmod 600 .prod-guard.local.json
$EDITOR .prod-guard.local.json
```

| Key | Meaning |
|---|---|
| `version` | Must be `1`. |
| `admin_aws_profiles` | Write-capable profiles. Any use needs approval. |
| `readonly_aws_profiles` | Profiles whose reads pass freely. Add `default` if your default profile is read-only. |
| `unlisted_profiles_are_admin` | Default `true`: profiles in neither list are treated as admin. |
| `prod_markers` | Case-insensitive substrings that mean production: account ids, cluster names, host names. |
| `prod_kube_contexts` | Substrings of kube context names that are production. |
| `readonly_commands` | Script basenames that enforce read-only access on the server side. They are skipped. |
| `aws_mcp_servers` | MCP server names that are the AWS MCP server. Default `["aws-mcp", "aws_mcp"]`. |
| `mcp_write_tools` | `{"prefix": "mcp__server__", "write_pattern": "<regex on tool name>"}` |
| `mcp_sql_tools` | `{"prefix": "mcp__server__", "fields": ["query"]}` |
| `approval.rp_id` | Passkey relying party id: the host name you open on the phone, for example `approve.example.com`. Not an IP address. |
| `approval.origin` | Exact page origin, `https://` on `rp_id` or a subdomain (`http://localhost:<port>` only for desktop testing). |
| `approval.listen_host`, `approval.listen_port` | Where the server listens. Loopback only (`127.0.0.1`, `::1`, `localhost`); default port 8765. |
| `approval.ttl_seconds` | Request lifetime and same-call replay window, 60 to 900, default 180. |
| `approval.notifier` | `{"kind": "none"}`, `{"kind": "ntfy", "url": "https://..."}` or `{"kind": "slack_webhook", "url": "https://hooks.slack.com/..."}`; `include_reason` (default false) adds the reason to the message. |

**Fail closed.** If the config is missing, unreadable, not valid JSON, has an
unknown key, or has a wrong type (including the `approval` section), the guard
runs in strict mode: every profile is admin, every cluster is production, and
nothing can be approved. Without a registered passkey or `approval` section,
guarded calls are denied with no approval link.

Check a decision without installing anything (a dry run from the checkout):

```bash
printf '%s' '{"tool_name":"Bash","tool_input":{"command":"aws --profile my-ro s3 ls"},"cwd":"'"$PWD"'"}' \
  | python3 configs/agents/prod-guard/guard_engine.py
```

## Reaching the server from your phone

WebAuthn needs HTTPS on a real host name, and the server listens on loopback
only. Put one of these in front. Never bind the server to a public interface.

**Cloudflare Tunnel plus Cloudflare Access.** Exposing the approval page on the
internet is allowed only behind Cloudflare Access (or an equivalent identity
gate), never as an open public URL. The passkey is still the real gate; Access
keeps the page and its call details away from everyone else.

```bash
cloudflared tunnel login
cloudflared tunnel create eos-approve
cloudflared tunnel route dns eos-approve approve.example.com
cat > ~/.cloudflared/eos-approve.yml <<'EOF'
tunnel: eos-approve
credentials-file: /Users/<you>/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: approve.example.com
    service: http://127.0.0.1:8765
  - service: http_status:404
EOF
cloudflared tunnel --config ~/.cloudflared/eos-approve.yml run eos-approve
```

In the Cloudflare Zero Trust dashboard add a self-hosted Access application for
`approve.example.com` with a policy that allows only your identity, and a short
session. Then set `approval.rp_id` to `approve.example.com` and
`approval.origin` to `https://approve.example.com`.

**Tailscale Serve (private alternative).** Nothing is public; the phone needs
Tailscale running.

```bash
tailscale serve --bg --https=443 http://127.0.0.1:8765
```

Use the machine's `https://<machine>.<tailnet>.ts.net` name as `origin` and its
host name as `rp_id`. Do not use Tailscale Funnel.

The passkey is bound to `rp_id`. Changing the host name means registering a
new passkey and reinstalling.

## Install

Do every step yourself, in your own terminal. Never let an agent run them.

1. **Review and commit** the guard source you are about to trust:

   ```bash
   cd ~/personal/eos
   git status && git log -1
   git diff origin/main -- configs/agents/prod-guard configs/agents/claude/hooks/eos-prod-guard scripts/eos-prod-guard-*
   ```

   The installer refuses uncommitted changes to guard files.

2. **Write the config** (see Configuration) with the `approval` section, and
   start the tunnel (see above).

3. **Register the phone passkey** (one time):

   ```bash
   scripts/eos-prod-guard-server register
   ```

   Open the printed `https://<rp_id>/register/<token>` link on your phone and
   create the passkey in the phone's own passkey store with Face ID, Touch ID,
   or a PIN. The command writes only the public key to
   `.prod-guard.passkey.json` and prints its fingerprint. Write the fingerprint
   down.

4. **Install the root-owned copy:**

   ```bash
   sudo scripts/eos-prod-guard-install
   ```

   It stages the copy next to `/usr/local/libexec/eos-prod-guard`, runs the
   hook's self-check as your user, and shows the source commit, the config diff
   against the current install, and the passkey fingerprint. Confirm only if the
   fingerprint matches step 3. Use `--prefix` for another location; every parent
   directory must be root-owned.

   It then registers the hook in Claude Code managed settings as a root-owned
   drop-in, `/Library/Application Support/ClaudeCode/managed-settings.d/50-eos-prod-guard.json`
   on macOS (`/etc/claude-code/` on Linux), the system directory Claude Code
   reads for managed settings. Managed hooks merge with every user, project and
   local hook, apply to every Claude profile on the machine, and
   `disableAllHooks` outside managed settings cannot turn them off, so an agent
   cannot remove the guard by editing `settings.json`. An existing file at that
   name is backed up to `.../ClaudeCode/eos-prod-guard-backups/` and restored on
   uninstall. Pass `--no-managed-settings` to skip this and use step 8 instead.

5. **Start the approval server** from the install, in a terminal or tmux window
   you keep open (or a user LaunchAgent that runs the same command):

   ```bash
   /usr/local/libexec/eos-prod-guard/eos-prod-guard-server serve
   ```

6. **Check:** `/usr/local/libexec/eos-prod-guard/eos-prod-guard --self-check`
   prints `trusted`, the origin, and the passkey fingerprint.

7. **Fallback only (skip when step 4 registered managed settings).** Back up Claude settings, replacing `<profile>` with your Claude config
   directory (for example `.claude-work`):

   ```bash
   stamp="$(date +%Y%m%d-%H%M%S)"
   mkdir -p ~/personal/eos/backups/prod-guard-$stamp
   cp -a ~/<profile>/settings.json ~/personal/eos/backups/prod-guard-$stamp/
   ```

8. **Register the hook.** Either let EOS render it, by adding to `.eos.local`:

   ```bash
   : "${EOS_PROD_GUARD_CLAUDE_PROFILES:=claude-work}"
   # optional, when installed elsewhere:
   # : "${EOS_PROD_GUARD_PREFIX:=/usr/local/libexec/eos-prod-guard}"
   ```

   and running `scripts/merge-agent-settings`. Rendering is skipped while the
   managed settings drop-in exists, so the hook never runs twice. Rendering puts the guard first
   in `PreToolUse` for the listed profiles, removes earlier guard entries, and
   removes it from profiles no longer listed. Or add it by hand at the start of
   `hooks.PreToolUse`:

   ```json
   {
     "matcher": "Bash|Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|mcp__.*",
     "hooks": [{"type": "command", "command": "<output of scripts/eos-prod-guard-install --print-hook-command>",
                "timeout": 15, "statusMessage": "Prod write guard"}]
   }
   ```

   `scripts/eos-prod-guard-install --print-hook-entry` prints this whole entry.

   The command is a small `/bin/sh` wrapper: if the install is missing, or the
   hook exits non-zero for any reason, it exits 2, which blocks the call.

9. **Verify** in a new session: a read on a read-only profile runs; an admin
   write is denied with a link; approving on the phone lets the identical retry
   run once; the next identical call is denied again.

Reinstall (step 4) after every change to the guard source, the config, or the
passkey. Editing the repo alone changes nothing.

## Rollback

```bash
sudo scripts/eos-prod-guard-install --uninstall
```

It removes the managed settings drop-in first (restoring a backed-up file, if
any), then the install. If you used the user-settings fallback, restore those
settings first:

```bash
cp -a ~/personal/eos/backups/prod-guard-<stamp>/settings.json ~/<profile>/settings.json
```

With a hook entry still present and the install removed, every tool call is
blocked. If you used rendering, also clear
`EOS_PROD_GUARD_CLAUDE_PROFILES` in `.eos.local`. The state directory can be
deleted at any time.

## Other harnesses

The engine has no Claude dependency. An adapter calls the installed copy:

```bash
/usr/bin/python3 -I /usr/local/libexec/eos-prod-guard/guard_engine.py --gate
```

It reads `{"tool_name", "tool_input", "cwd"}` on stdin and prints
`{"kind": "allow"|"deny", "reason", "action_id", "approval_url", "expires_at"}`.
`--gate` refuses (exit 2) outside a trusted install; the adapter must treat any
non-zero exit as a block.

- **Codex**: a `PreToolUse` command hook in `~/.codex*/hooks.json`. Codex sends
  shell calls with a `command` that may be a list; the engine accepts both.
  Block with `{"decision": "block", "reason": ...}`. Which MCP calls reach Codex
  `PreToolUse` depends on the Codex version; test before relying on it.
- **opencode**: a plugin with a `tool.execute.before` handler that spawns the
  command above and throws with the reason on `deny` or a non-zero exit.

Both are documented, not shipped, until they are tested against the real
harnesses.

## Limits and remaining risks

- **Static classification is evadable** (see above). The broker is the boundary.
- **Managed settings can be overridden by server-managed settings.** With
  Claude Code's default `first-wins` rule, file-based managed settings are
  ignored when server-managed settings deliver any policy key. The installer
  warns when a profile's cached `remote-settings.json` is not empty; then use
  the user-settings fallback or ask your admin to add the hook there.
- **The user-settings fallback is user-writable.** With `--no-managed-settings`
  an agent could remove the hook entry from `settings.json`.
- **Other user hooks still run.** The guard does not set
  `allowManagedHooksOnly`, because that would also block the EOS hooks. Other
  hooks cannot cancel the guard's deny.
- **The approval server runs as your user.** An agent could stop it and serve a
  look-alike page on the same port that shows a harmless call while asking you
  to sign the challenge of a harmful pending request. Check that the request id
  on the page matches the one in the agent's deny message. Hardening: run the
  server under a separate account.
- **Replay within the expiry window.** The used-nonce ledger lives in your
  user's state directory. An agent that copies an assertion before it is used
  and later deletes the used marker can run the same approved call a second
  time before it expires (`ttl_seconds`, 3 minutes by default). The broker example keeps its
  ledger root-only.
- **Sign counter** lives in user state too, and synced passkeys report 0, so
  cloned-authenticator detection is weak.
- **Synced passkeys** may also exist on the Mac. An agent with browser control
  can start a ceremony there, but finishing it still needs your Touch ID or
  password. Prefer a device-bound passkey or a hardware key if you have one.
- **Registration and install trust you.** The staging file and the installer
  are user-writable before install. Compare the fingerprint, review the diff,
  and keep the guard files committed.
- **Notifications go to a third party.** They carry only a link and a short id
  by default. A leaked ntfy topic or Slack webhook lets someone send fake
  notifications, which grant nothing.
- **Fail closed means blocked.** A broken install or config blocks every call
  the hook sees until you fix it or remove the hook entry.
