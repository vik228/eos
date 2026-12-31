# Prod Write Guard

The prod write guard is a tool-call hook that stops coding agents from changing
production by mistake. Reads go through. Writes to production, credential
minting, and any use of an admin profile need a one-shot approval that only you
can give, on your phone, with a passkey, bound to the exact call.
The local configure exceptions are `configure list`, `configure get region`,
and `configure get output`. Credential export and secret-key reads still require
approval for admin profiles. Admin profile environment assignments before other
programs require approval, except existing configured immutable read-only commands.

It is opt-in. Nothing is installed until you configure it, register a passkey,
and run the installer yourself.

What it is and is not:

- The **guard** is an accident guard with a strong approval step. The approval
  cannot be forged by an agent (it is a passkey signature checked against a
  public key), and the guard code cannot be edited by an agent (it runs from a
  root-owned copy). The classification of commands is a static scan plus a
  model's check of what the scan flags. An agent that is trying to hide what it
  does can evade the first and may fool the second.
- The **hard boundary** is credentials. Keep admin credentials away from your
  user and issue them only through the passkey-gated broker described in
  [ADR 0008](../adr/0008-phone-approval-for-prod-writes.md). The guard is the
  UX on top of that.

## What it decides

| Decision | Meaning |
|---|---|
| `allow` | Not a guarded write. Normal agent permissions still apply. |
| `needs_approval` | Flagged by the static rules. The verdict agent checks it first; unless it verifies a read, the call is denied until you approve it on your phone. |
| `deny` | Never allowed: the call touches the approval state, the passkey staging file, the guard config, or the human-only commands (`eos-prod-guard-install`, `eos-prod-guard-server`). |

What the static rules flag (each goes to the verdict agent, then to your phone):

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

## The verdict agent

The static rules flag many harmless reads: a script that mentions an admin
profile, a query wrapped in a helper. So a flagged call first goes to a small
Claude agent (`guard_verdict.py`) that reads the scripts and decides.

| Case | What happens |
|---|---|
| The static rules see a clear read | Runs. The agent is not asked. |
| The call is `deny` (protected paths, human-only commands) | Blocked. The agent is not asked. |
| The call mentions the guard's own config | Straight to your phone. The agent is not asked. |
| You already approved this exact call | Runs once. The agent is not asked. |
| Flagged, agent says `read` | Runs silently. No request is created. |
| Flagged, agent says `write` or `unsure` | Blocked, review request on your phone. |
| Timeout, error, invalid answer, no clear profile, Claude copy missing | Same as `unsure`. |

The page and the deny message show only the fixed outcome, such as
`[verdict agent: write]`. The model's own words go to `audit.log` (event
`verdict`, field `why`), because it has read files an agent can write. A `read`
that cannot be logged does not count.

**What the agent can do.** Read, Grep and Glob only, confined to the session
folder, `cd` targets and the folders of local files named in the call. Your home
folder itself, folders above it, and folders such as `~/.ssh` and `~/.aws` are
never opened to it. If any file it asked for was refused, a `read` becomes
`unsure`. It loads no user or project settings, hooks, MCP servers, skills or
`CLAUDE.md`, and saves no session. Its instructions treat the call and every
file as untrusted: comments such as `# read-only` do not count, text that tries
to steer it means `write`, and `read` needs the whole execution path verified.
Printing or minting credentials counts as `write`.

**Which account.** A work session uses `~/.claude-work`, a personal session uses
`~/.claude-personal`, and there is no fallback between them. The profile comes
from `EOS_AGENT_PROFILE` (set by the EOS wrappers), the harness's config folder
(`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `OPENCODE_CONFIG_DIR`), the transcript path,
and for opencode and Antigravity the value the installer put in the
registration. All that are present must agree. A conflict, or the `default`
profile, means no agent and a phone request. The helper that reopens closed
sessions uses the same profile.

**Which binary.** An agent can change the Claude binary in your home and the
wrappers in the checkout, so the guard runs neither. The installer copies the
native binary to a root-owned folder beside the install and, on macOS, accepts
the copy only with a valid Claude Code signature from Anthropic's team. The hook
checks before each use that only root can change it. It starts with a new
environment, so variables such as `ANTHROPIC_BASE_URL` from the session have no
effect. The copy does not update itself: reinstall to move to a newer Claude.

**Recursion.** The agent runs with `EOS_PROD_GUARD_VERDICT=1`. The managed guard
hook still checks its tool calls, but with this mark a flagged call is denied at
once, with no agent, request or approval. Setting it yourself only makes the
guard stricter.

## How approval works

1. A call that the verdict agent did not verify as a read is put on hold. The hook records a pending request in
   `/var/db/eos-prod-guard/pending/` (`/var/lib/...` on Linux): the canonical call
   (see below), the reason, `action_id` (SHA-256 of the tool name and canonical
   input), a random nonce, and an expiry. The lifetime is 15 minutes plus 10
   seconds per line of the call, at most 30 minutes.
2. The hook sends a notification with a link (ntfy or a Slack webhook). The
   notification is only a pointer, never the approval. By default it contains
   only a short request id and the link. If it cannot be delivered, the call is
   denied at once with the link in the message.
3. You open the link on your phone. The approval server, running as its own
   account, shows the exact stored call (the command or code, then every other
   argument), recomputes `action_id` from that call, and asks for your passkey
   over the challenge `sha256(domain, action_id, nonce, expiry)`. A pending
   request whose call is not canonical or does not hash to its `action_id` is
   not shown at all.
4. The server checks the assertion and stores it in `assertions/`, which only
   its account can write, and logs the approved `action_id` and tool to
   `audit-server.log`, which your user cannot edit.
5. The waiting hook (or a retry of the identical command) rebuilds `action_id` from
   the call it is about to run, rebuilds the challenge, and verifies the
   signature, challenge, origin, rpId hash, user presence and verification,
   sign count, credential id, and expiry against the registered public key. It
   allows the call once and records the nonce as used.

**The agent continues by itself.** In Claude Code, Codex and opencode the hook
holds the call for up to 12 hours, so after your approval the call runs and the
session goes on. Press Esc in the session to stop the wait. The Mac must be on
and awake. A normal permission prompt of the agent can still appear afterwards.
Antigravity does not wait; see Other harnesses.

**Send again.** An expired page has a "Send again" button. It creates a new
request for the same call with a new nonce and a fresh timer, and opens it. The
new request needs its own passkey approval; the old one can never be used.

**Closed sessions.** If the session was closed before you approved, a small
helper (`guard_resume.py`, a LaunchAgent under your user, from the root-owned
install) opens a tmux window that resumes the session by its id and tells the
agent to retry the identical command. The retry goes through the normal check,
so the helper cannot approve anything. It leaves a session that is still open
alone: there you stopped the wait yourself, and you ask for the retry.

**What the page shows.** A summary that the guard works out from the call
itself, the reason, and the whole command with the relevant parts highlighted.
Long commands are folded; flagged lines are always visible, and one tap shows
the rest. When the guard cannot tell what a call does, it says so. Invisible and
direction-changing characters appear as `U+` codes. "Details" has the exact
signed call as ASCII JSON. The agent, project and description come from the
agent's side: they are labelled as not verified and are not signed. When a
command runs a file, the file's contents are not part of what you approve.

**Canonical call.** An approval binds only the input fields that change what
runs. For Claude Code's `Bash` tool these are `command`, `run_in_background` and
`dangerouslyDisableSandbox` (a `false` flag counts as absent). The `description`
and `timeout` that an agent rewrites on every retry are left out of the hash,
the pending request, the signed challenge and the phone page. Every other tool
(MCP tools, file tools, unknown tools) binds its full input. Native Codex shell inputs bind command, working directory, shell, login, terminal, environment and permission options; display and polling fields are omitted.
A retry must use the identical command; a new description or timeout is fine.
Pending requests created before this rule never verify; retry the call to get a
new request.

**Same-call replay window.** An approval is bound to the exact canonical call
(tool name and canonical input), not to the session, working directory, environment, or the
agent that asked. Until it expires, the first identical call from any agent
session of your user consumes it. Pending requests for the same call are
reused until expiry, so one approval covers exactly one run. The window is 15 to
30 minutes, long enough to notice the phone and read the command. A longer
window also gives another session more time to use the same approval, so read the
project and command before you approve.

The verifier holds only a public key. Nothing in the state directory is
trusted for integrity: a forged `approval.json`, a forged assertion made with
another key, an edited expiry, or a pending request whose displayed call was
swapped all fail verification. The hook logs to `audit.log` (your user, mode
600); the server logs to `audit-server.log` (service account, mode 644).

## Files

| Path | What | Who can change it |
|---|---|---|
| `configs/agents/prod-guard/`, the hook, `scripts/eos-prod-guard-*` | Source in the checkout | You and agents. Changes take effect only when you reinstall. |
| `.prod-guard.local.json` | Your config (ignored by Git) | Copied into the install. |
| `.prod-guard.passkey.json` | Registered public key (ignored by Git) | Copied into the install. |
| `/usr/local/libexec/eos-prod-guard/` | The installed copy: engine, hook, server, `config.json`, `passkey.json`, `manifest.json` | root only (`root:wheel`, 0755/0644). |
| `/usr/local/libexec/eos-prod-guard-claude/` | The verdict agent's copy of Claude Code | root only (`root:wheel`, 0755). |
| `/var/db/eos-prod-guard/` | Shared approval state, `root:wheel` 0755 | root only; the entries below are split by writer. |
| `.../pending/`, `.../used/` | Pending requests; used nonces and sign counter | Your user, group `_eosguard`, 2750, files 0640. Untrusted by design. |
| `.../assertions/`, `.../audit-server.log` | Verified assertions; the server's log | `_eosguard` only, readable by your user. |
| `.../audit.log` | The hook's log | Your user. |
| `/Library/LaunchDaemons/local.eos.prod-guard.{server,tunnel}.plist` | The daemons | root only. |
| `/usr/local/libexec/eos-prod-guard-tunnel/` | cloudflared copy, rendered `config.yml`, credentials copy | `root:_eosguard` 0750, files 0640 (binary 0755). |
| `/Library/LaunchAgents/local.eos.prod-guard.resume.plist` | Starts the helper that reopens closed sessions, as your user. | root only; you can stop the helper, which only ends the reopening. |
| `~/.opencode*/plugins/eos-prod-guard.js`, `~/.config/opencode/plugins/eos-prod-guard.js`, the `eos-prod-guard` key in `~/.gemini/config/hooks.json` | opencode and Antigravity registration | You and agents (see Other harnesses). |
| `/Library/Logs/eos-prod-guard/` | `server.log`, `tunnel.log` | Directory root only; files written by `_eosguard`. |

The state directory sits under `/var/db` because every parent must be
root-owned: on many Macs Homebrew makes `/usr/local/var` user-writable, and a
writable parent lets an agent rename the whole directory.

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
| `approval.ttl_seconds` | Base request lifetime and same-call replay window, 60 to 1800, default 900. Values under 900 count as 900; reading time is added, up to 1800 in total. |
| `approval.notifier` | `{"kind": "none"}`, `{"kind": "ntfy", "url": "https://..."}` or `{"kind": "slack_webhook", "url": "https://hooks.slack.com/..."}`; `include_reason` (default false) adds the reason to the message. |
| `approval.tunnel` | Optional. `{"kind": "cloudflared", "credentials_file": "/Users/<you>/.cloudflared/<tunnel-id>.json", "cloudflared": "/opt/homebrew/bin/cloudflared"}`. The installer then runs the tunnel as a LaunchDaemon too (see Install). |
| `verdict.timeout_seconds` | How long the verdict agent may take, 5 to 120, default 45. A timeout goes to your phone. |
| `verdict.profiles.work.model`, `verdict.profiles.personal.model` | Claude model or alias per profile. Default `sonnet` for both. |
| `verdict.claude_binary` | Optional absolute path of the native Claude binary the installer copies. Default: the newest native one in `~/.local/bin`, `~/.nvm`, `/opt/homebrew/bin` or `/usr/local/bin`. |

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

The manual `cloudflared ... run` above is for the first passkey registration
only. For normal use set `approval.tunnel` and let the installer run the tunnel
as a LaunchDaemon: it copies the cloudflared binary and the credentials file
into a root-owned directory only the service account can read, and renders its
own `config.yml` with a single ingress rule (the approval host to the loopback
port, everything else 404). Your `~/.cloudflared/*.yml` is not used.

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

   It also copies your Claude binary for the verdict agent and prints its path
   and SHA-256. If none is found or the signature is wrong, it warns and goes
   on: every flagged call then goes to your phone.

   It then registers the hook in Claude Code managed settings as a root-owned
   drop-in, `/Library/Application Support/ClaudeCode/managed-settings.d/50-eos-prod-guard.json`
   on macOS (`/etc/claude-code/` on Linux), the system directory Claude Code
   reads for managed settings. Managed hooks merge with every user, project and
   local hook, apply to every Claude profile on the machine, and
   `disableAllHooks` outside managed settings cannot turn them off, so an agent
   cannot remove the guard by editing `settings.json`. An existing file at that
   name is backed up to `.../ClaudeCode/eos-prod-guard-backups/` and restored on
   uninstall. Pass `--no-managed-settings` to skip this and use step 8 instead.

   On macOS the same run sets up the approval server as a LaunchDaemon
   (below). If anything already listens on the approval port, for example a
   server you started earlier in tmux, the installer stops before changing
   anything and prints the commands to stop it, such as:

   ```bash
   tmux kill-session -t eos-guard-server
   tmux kill-session -t eos-guard-register
   tmux kill-session -t eos-approve-tunnel
   lsof -nP -iTCP:8765 -sTCP:LISTEN    # must print nothing
   ```

   With `approval.tunnel` set it also refuses while a `cloudflared` runs as
   your user (a second connector for the same tunnel).

5. **Approval server as a LaunchDaemon (macOS, automatic).** The installer:

   - creates a hidden service account and group, `_eosguard` (uid and gid in
     300 to 499, shell `/usr/bin/false`, home `/var/empty`), once;
   - creates the shared state layout in `/var/db/eos-prod-guard` (see Files)
     before the new hook goes live;
   - writes `/Library/LaunchDaemons/local.eos.prod-guard.server.plist`
     (`/usr/bin/python3 -I -B <prefix>/eos-prod-guard-server serve`,
     `UserName _eosguard`, `RunAtLoad`, `KeepAlive`, logs in
     `/Library/Logs/eos-prod-guard/`) and, with `approval.tunnel`,
     `local.eos.prod-guard.tunnel.plist` for cloudflared;
   - loads them with `launchctl bootstrap system`, then checks that each daemon
     runs, runs as `_eosguard`, and that only the server daemon listens on the
     approval port. Any problem, including the port held by a process of your
     user, fails the install with exit 2.

   **Why a LaunchDaemon, not a LaunchAgent.** A LaunchAgent runs in your user's
   launchd domain as your user: an agent can `launchctl bootout` it, edit its
   plist in `~/Library/LaunchAgents`, or `kill` it, and then bind its own server
   on the port and show you a harmless call while the passkey signs a harmful
   pending request. A LaunchDaemon's plist is root-owned in the system domain,
   only root can unload it, and a process running as another account cannot be
   signalled by your user (EPERM). Only `assertions/` decides what the hook
   accepts, and only the service account can write it.

   On Linux there is no daemon support yet: the state directory is created for
   your user alone and you run the server yourself, with the old same-user risk.

6. **Check:**

   ```bash
   /usr/local/libexec/eos-prod-guard/eos-prod-guard --self-check
   sudo scripts/eos-prod-guard-install --check-daemons
   ```

   The first prints `trusted`, the state directory, the origin, and the
   passkey fingerprint. The second prints each daemon's state, pid and uid and
   fails unless the server runs as `_eosguard` and alone holds the port.

   **Re-registering a passkey** needs the port: run
   `sudo launchctl bootout system/local.eos.prod-guard.server`, then
   `scripts/eos-prod-guard-server register` (the tunnel daemon keeps
   forwarding), then reinstall.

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
                "timeout": 43800, "onFailure": "block",
                "statusMessage": "Prod write guard (if this waits, check your phone)"}]
   }
   ```

   `scripts/eos-prod-guard-install --print-hook-entry` prints this whole entry.
   Keep `onFailure`: without it, a hook that times out lets the call run.

   The command is a small `/bin/sh` wrapper: if the install is missing, or the
   hook exits non-zero for any reason, it exits 2, which blocks the call.

9. **Verify** in a new session: a read on a read-only profile runs; an admin
   write waits and your phone gets a link; approving there lets it run once
   without a retry; the next identical call asks again.

Reinstall (step 4) after every change to the guard source, the config, or the
passkey. Editing the repo alone changes nothing.

## Rollback

```bash
sudo scripts/eos-prod-guard-install --uninstall
```

It removes the managed settings drop-in first (restoring a backed-up file, if
any) and the Codex, opencode and Antigravity registrations, boots out the resume
helper and both LaunchDaemons and removes their plists, removes the tunnel
directory (the credentials copy) and the Claude copy, then the install. It keeps the `_eosguard`
account, `/var/db/eos-prod-guard` and the logs; add `--remove-service-account`
to remove them too. If you used the user-settings fallback, restore those
settings first:

```bash
cp -a ~/personal/eos/backups/prod-guard-<stamp>/settings.json ~/<profile>/settings.json
```

With a hook entry still present and the install removed, every tool call is
blocked. If you used rendering, also clear
`EOS_PROD_GUARD_CLAUDE_PROFILES` in `.eos.local`.

To go back to a server you run yourself, uninstall and reinstall an earlier
commit; the daemon layout and a user-run server cannot share the port.

## Other harnesses

The engine has no Claude dependency. An adapter calls the installed copy:

```bash
/usr/bin/python3 -I /usr/local/libexec/eos-prod-guard/guard_engine.py --gate
```

It reads `{"tool_name", "tool_input", "cwd"}` on stdin and prints
`{"kind": "allow"|"deny", "reason", "action_id", "approval_url", "expires_at"}`.
`--gate` refuses (exit 2) outside a trusted install; the adapter must treat any
non-zero exit as a block.

The installer registers these itself:

- **Codex**: see the Codex section below.
- **opencode 2.x**: a plugin in each existing opencode config folder
  (`~/.opencode-personal`, `~/.opencode`, `~/.opencode-work`,
  `~/.config/opencode`). It sends every tool call to the root-owned hook
  (`eos-prod-guard --harness opencode`) and throws on a deny or on any failure,
  which stops the call. Tested with opencode 2.4.2: a denied command does not
  run, and a held one continues. opencode 1.x has another plugin API and is not
  covered. Restart opencode after the install, including its background service.
- **Antigravity**: an `eos-prod-guard` entry in `~/.gemini/config/hooks.json`;
  other entries stay. Antigravity runs the call when a hook fails or times out,
  so the entry is a wrapper that answers "deny" on every failure. The verdict
  agent runs under the personal profile, the one account Antigravity holds, well
  inside the timeout the entry registers (its docs say seconds). The guard
  does not wait for the phone there: it denies with the phone link, and you ask the
  agent to retry after approving. **Not yet verified in the real app.** Until you
  have seen it block a call, do not rely on it.

Both registrations are files your user can change, so an agent could remove
them. Claude Code and Codex use root-owned registrations instead.

## Limits and remaining risks

- **Static classification is evadable** (see above). The broker is the boundary.
- **The verdict agent can be wrong or fooled.** It is a model reading files that
  the checked agent may have written, and its `read` lets the call run without
  you. Look at the `verdict` events in `audit.log` now and then.
- **Files can change after the verdict.** The agent judges the files as they are;
  a script edited in the moment before it runs is not judged again. The same
  holds for a phone approval, which does not cover file contents either.
- **The Claude account is yours.** Sign-in data in `~/.claude-work` and
  `~/.claude-personal` is writable by your user. A process that tampers with it
  can break verdicts, which then fail closed, or try to influence them.
- **Flagged calls and the files they run are sent to Claude** under the
  session's own profile, the same account the profile's Claude sessions use.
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
- **Restart window.** The server runs as `_eosguard`, so your user cannot stop
  it. If it exits on its own, launchd restarts it after about 10 seconds
  (`ThrottleInterval`), and during a reinstall it is down briefly. A process of
  your user that binds the port in that gap would get the tunnel's traffic.
  `--check-daemons` detects it; still check that the request id on the page
  matches the agent's deny message. A Unix socket in a directory only
  `_eosguard` can write would close this gap (cloudflared can forward to one).
- **Tunnel credentials in your home.** `~/.cloudflared/<tunnel-id>.json` lets
  anyone run a connector for the approval tunnel, and `cert.pem` lets them
  re-route the host name. Either way an agent could serve a look-alike page on
  the real origin. After the install, move both off this account (the daemon
  has its own copy). If an agent may already have read them, create a new
  tunnel and reinstall.
- **Tunnels the installer does not manage** (Tailscale Serve, a cloudflared you
  run yourself) stay under your user's control, with the same look-alike risk.
- **The cloudflared binary** is trusted as it was at install time. The installer
  prints its SHA-256; compare it with the release you expect.
- **Replay within the expiry window.** The used-nonce ledger (`used/`) is still
  written by your user. An agent that deletes a used marker can run the same
  approved call a second time before it expires (15 to 30 minutes). The broker example keeps its ledger root-only.
- **Pending requests are yours.** An agent can delete or hide `pending/` entries
  (denial of service only; a changed entry fails the `action_id` check).
- **Sign counter** lives in `used/` too, and synced passkeys report 0, so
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

### Code that runs and data that is only read

The guard judges text by what consumes it, not by where it appears:

- A heredoc, here-string or pipe that feeds `python`, `node`, `bash` and
  similar is scanned as a program in that language. The same text fed to `cat`,
  `tee` or `grep` is data. A heredoc for any other command (`ssh`,
  `docker exec`) is read as shell, because it may run there.
- A file is scanned when it is run: `python3 file`, `bash file`, `source file`,
  `./file`, `python3 < file`, `cat file | bash`. The name and extension do not
  matter. A file that is only opened, or passed to a script as an argument, is
  not scanned.
- Files that a command writes and then runs are scanned with the text it wrote.
  If the guard cannot work out that text, it judges the whole command.
- In a Python program that cannot start a process, reach the network or run
  built code, words in comments and string constants do not count. If it imports
  a module outside a short list of standard ones, admin profiles and prod
  markers in strings still count.

Known gaps: a program that reads a data file and runs its content with `exec`
is judged only by its own text, and so is a Python program that imports a local
module. Python code with `re.compile(` next to a cloud word still asks.

### Local source and reinstall behavior

Repository source paths are editable and readable without invoking the installer.
Mentioning the installer in a command such as `wc -l` is not installation. Running
it remains human-only. Installed code, shared state, managed settings and daemon
paths remain protected. Local config mentions still require approval because the
config can contain a notification topic; this change does not relax that rule.

A production marker in arguments to a readable local script does not alone
require approval. The script is inspected for guarded operations. Quoted heredoc
text written by `cat` is local data; interpreter execution and obfuscation still
receive scrutiny. Cloud clients remain guarded.

Command-substitution extraction skips single-quoted strings, shell `#` comments,
and quoted heredoc bodies (`<<'EOF'`, `<<"EOF"`, `<<\EOF`) so prose backticks in
variables, comments, or quoted heredocs are not resolved as executable scripts;
unquoted substitutions, double-quoted substitutions, and unquoted heredoc
expansions remain scanned. Script analysis also tracks the set of resolved
active script paths on the call stack so self-referential wrappers break cycles
without tripping the nesting depth limit.

`readonly_commands` now requires an absolute resolved file path. The file and
all parent directories must be non-writable by the agent user. Basenames and
user-writable scripts cannot bypass inspection.

On reinstall, a missing source tunnel credential file can use the installed
copy only when it is a regular root-owned file with mode 0640 and group
`_eosguard`. Its TunnelID must match the UUID filename of the configured source.
A present source takes precedence, including rotated credentials. Neither copy
being present produces a clear error. Custom non-UUID source filenames cannot
prove the tunnel identity when missing and require restoring the source first.

## Codex 0.178.0 adapter

Verified with `codex --version` and upstream tag `rust-v0.178.0`, commit
`1009efd55b938f3e7c7e04d2ca19e4e54b2d389d`:
[release source](https://github.com/openai/codex/tree/rust-v0.178.0/codex-rs).
The config loader always adds the system layer, including when its TOML file
is absent (`config/src/loader/mod.rs`). Hook discovery loads sibling
`hooks.json` and marks System layers managed (`hooks/src/engine/discovery.rs`).
Thus `/etc/codex/hooks.json` needs no new `config.toml`. The installer merges a
root-owned registration there by default. Root ownership of `/etc/codex` and
its parents prevents the agent user from editing or replacing the registration.
This covers all CODEX_HOME values, including both EOS profiles, without duplicate
user registrations. Existing Claude user hooks are untouched; Claude registration
still uses only the managed-settings drop-in.

For systems where system registration is inappropriate, the human can select
`--codex-user-hooks`. It discovers homes from EOS's `scripts/codex-*` CODEX_HOME
configuration, resolving HOME for the invoking user. Explicit runtime home
overrides can be supplied using repeated `--codex-home PATH` flags instead.
User registrations live at `$CODEX_HOME/hooks.json`. They are removable by the
agent user and must be trusted in Codex's `/hooks` UI. Use the same selection
flags when uninstalling. Registration backs up existing files, preserves other
entries and their order and formatting, and is idempotent. Uninstall removes
only the exact guard group; it never restores a backup over later edits.

Payloads contain `tool_name`, `tool_input` and `cwd`. Shell and unified
`exec_command` calls arrive as `Bash` with `tool_input.command`; existing Bash
canonicalization therefore ignores descriptions and timeout on retries. Codex
0.178.0 does not expose all execution options in this payload: approval cannot
bind omitted shell, login or environment options. The shared engine's existing
same-call replay limitation also applies to cwd. Do not treat this as complete
execution isolation.

The adapter calls the same `gate` function as Claude. Allow returns no output;
needs_approval and deny return `hookSpecificOutput` with `hookEventName` equal
to `PreToolUse`, `permissionDecision` equal to `deny`, and
`permissionDecisionReason` containing the shared phone link and retry guidance.
Integrity failures exit 2. No agent may approve its own request.

MCP calls reach the hook with namespaced names and decoded arguments, so the
configured MCP rules apply. `apply_patch` reaches it with the patch in
`tool_input.command`; this does not make arbitrary patch contents cloud commands,
but patch target headers are checked for guard code, installed paths, hooks,
managed settings and local configuration. These edits are denied, including
renames; ordinary patch targets remain allowed.
Most importantly, **write_stdin skips PreToolUse** in this release. Commands
sent to an already running interactive shell are outside this guard. A hook on
initial shell launch cannot inspect later terminal input. The engine now denies
bare shells launched with a tty and requires approval for recognized interactive
shells, REPLs and database clients carrying production markers. Existing cloud
exec-session checks remain in force. One-shot commands retain their normal checks.
Known limit: terminals already open before installation, custom interactive
programs, and dynamically constructed sessions cannot be exhaustively identified
by static command analysis. Their later input has no hook event to inspect.
Keep production
credentials unavailable to agents; this adapter is an accident guard, not an
unbypassable production boundary. Disabling hooks or using another executable
also remains outside this enforcement boundary.

After reviewing and merging this change, the human runs the existing installer
from the updated checkout, using their existing private config and passkey.
Restart Codex sessions afterward. Agents must not run installation themselves.
