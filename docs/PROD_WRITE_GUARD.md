# Prod Write Guard

The prod write guard is a tool-call hook that stops coding agents from changing
production by mistake. Reads go through. Writes to production, and any use of
an admin profile, need a one-shot approval that only you can give, bound to
the exact call.

It is opt-in. Nothing is installed until you configure it and register it.

## What it decides

For every guarded tool call the engine returns one of:

| Decision | Meaning |
|---|---|
| `allow` | Not a guarded write. Normal agent permissions still apply. |
| `needs_approval` | A guarded write. Denied unless you approved this exact call. |
| `deny` | Never allowed, not even with approval: the call touches the approval state, the approve command, or the guard config. |

What needs approval:

- **AWS CLI**: any operation outside the read-only allowlist, on any profile.
  Global flags (`--profile`, `--region`, `--output`, ...) are parsed wherever
  they appear. Read-only means `get-*`, `list-*`, `describe-*`, `head-*`,
  `batch-get-*`, `lookup-*`, `search-*`, `filter-*`, `query`, `scan`, `wait`,
  a few explicit pairs (`logs tail`, `logs start-query`, `sts assume-role`,
  `eks update-kubeconfig`), `s3 ls`, and `s3 cp`/`s3 sync` only to a local
  destination. Unknown or unparseable commands count as writes.
- **Admin or unknown profiles**: any AWS call (read or write) using an admin
  profile, a profile not listed as read-only (unless you set
  `unlisted_profiles_are_admin` to false), or a profile taken from a variable
  the guard cannot resolve (`--profile "$P"`, `AWS_PROFILE=$X`). `sso`,
  `login` and `configure` stay allowed so you can refresh credentials.
- **Scripts and wrappers**: `./x.sh`, `bash x.sh`, `sh -c`, `source`, `eval`,
  `env`, `xargs`, `sudo`, `timeout`, `python file.py`, `python -c`, `make`,
  `npm`/`uv run` and similar, and scripts on your `PATH` under your home
  directory. The guard reads the local script (and Makefile or
  `package.json`) and requires approval when the command line, its env
  assignments, or the script mention an admin profile, `AWS_PROFILE`, a
  profile variable, a configured production marker, or a cloud tool together
  with a delete/put/create style operation. Shell scripts are also analyzed
  command by command with variables passed in, so `PROFILE=<admin> ./x.sh`
  where `x.sh` runs `aws --profile "$PROFILE" ...` is caught.
- **kubectl** write verbs (`apply`, `delete`, `exec`, `scale`, `rollout
  restart`, ...) on a production context, or when the context cannot be
  determined (`--kubeconfig` without `--context`, no current context).
- **terraform/tofu** `apply`, `destroy`, `import`, `state rm|mv|push`, ...;
  **helm** `install|upgrade|uninstall|rollback`; **argocd** `app sync|delete|...`.
- **psql / clickhouse-client** write or DDL SQL when a production marker
  appears in the command or its environment.
- **aws-mcp**: `run_script` passes only if a static scan (Python `ast`) finds
  nothing but literal `call_boto3(service_name="...", operation_name="...")`
  calls whose operation is on the read-only allowlist. Dynamic operation
  names, `**kwargs`, aliases of `call_boto3`, `getattr`/`eval`/`exec`,
  dunder attributes, imports of `boto3`, and other `aws_mcp` helpers all need
  approval. Presigned URLs pass only when every request is a download.
  Documentation and region tools pass. Any other aws-mcp tool needs approval.
- **Other MCP servers** you list in the config: tools whose name matches a
  write pattern, and SQL tools whose query is a write.

## Configuration

All environment-specific values live in an ignored local file. Nothing
private belongs in the repository.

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

The file path defaults to `.prod-guard.local.json` in the EOS checkout and can
be overridden with `EOS_PROD_GUARD_CONFIG` in the agent's environment.

**Fail closed.** If the file is missing, unreadable, not valid JSON, has an
unknown key, or has a wrong type, the guard runs in strict mode: every profile
is admin, every cluster is production, every SQL write is production, and
aws-mcp `run_script` always needs approval. The deny reason says
`failing closed` and names the problem. Unrelated commands such as `git
status` still pass.

Check a decision without installing anything:

```bash
printf '%s' '{"tool_name":"Bash","tool_input":{"command":"aws --profile my-ro s3 ls"},"cwd":"'"$PWD"'"}' \
  | python3 configs/agents/prod-guard/guard_engine.py
```

## Approving a call

When a call is denied, the reason ends with a command like:

```text
! ~/personal/eos/scripts/eos-prod-guard-approve 3f9c0a1b2c4d5e6f
```

Type it yourself in the Claude Code prompt (the `!` prefix runs it in your
shell, outside the agent's tools), or run it in your own terminal. It prints
the exact call you are approving. The approval:

- covers only the call with that id (a hash of the tool name and full input),
- works once and expires after 10 minutes,
- is recorded in `~/.local/state/eos/prod-guard/audit.log` (mode 600) along
  with every needs-approval and consumed event.

`eos-prod-guard-approve --list` shows pending calls. The state directory can
be moved with `EOS_PROD_GUARD_STATE_DIR`. Agent tool calls that mention the
approve command or the state directory are always denied.

## Install for Claude Code

Do this yourself after reviewing the code. Replace `<profile>` with your
Claude config directory, for example `.claude-work`.

1. **Back up the current settings and any existing guard.**

   ```bash
   stamp="$(date +%Y%m%d-%H%M%S)"
   mkdir -p ~/personal/eos/backups/prod-guard-$stamp
   cp -a ~/<profile>/settings.json ~/personal/eos/backups/prod-guard-$stamp/
   cp -a ~/<profile>/hooks ~/personal/eos/backups/prod-guard-$stamp/ 2>/dev/null || true
   ```

2. **Write and check the config** (see Configuration). Try a few commands you
   run often through the engine CLI above.

3. **Register the hook.** Either let EOS render it:

   ```bash
   # in .eos.local
   : "${EOS_PROD_GUARD_CLAUDE_PROFILES:=claude-work}"
   ```

   then run `scripts/install-agent-instructions --agent claude` (or
   `scripts/merge-agent-settings`). Rendering adds the guard first in
   `PreToolUse` for the listed profiles only and removes it from any profile
   that is no longer listed. It never touches other hook entries.

   Or add it by hand at the start of `hooks.PreToolUse` in
   `~/<profile>/settings.json`:

   ```json
   {
     "matcher": "Bash|Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|mcp__.*",
     "hooks": [{"type": "command", "command": "/absolute/path/to/eos/configs/agents/claude/hooks/eos-prod-guard",
                "timeout": 15, "statusMessage": "Prod write guard"}]
   }
   ```

4. **Remove the previous guard entry**, if you had one, from
   `hooks.PreToolUse`. Two guards both run, and a deny from either wins, so
   the old one would keep blocking reads. Install the new entry first so
   there is no unguarded moment.

5. **Verify** in a new session: a read on a read-only profile runs; an admin
   write is denied with an approve command; that command allows it once.

## Rollback

```bash
cp -a ~/personal/eos/backups/prod-guard-<stamp>/settings.json ~/<profile>/settings.json
```

If you used rendering, also clear `EOS_PROD_GUARD_CLAUDE_PROFILES` in
`.eos.local`, otherwise the next merge adds the guard again. Approval state in
`~/.local/state/eos/prod-guard` can be deleted at any time.

## Other harnesses

The engine has no Claude dependency. `guard_engine.py --gate` reads
`{"tool_name", "tool_input", "cwd"}` on stdin, applies the approval step, and
prints `{"kind": "allow"|"deny", "reason", "action_id"}`. An adapter only maps
that to its harness:

- **Codex**: a `PreToolUse` command hook in `~/.codex*/hooks.json`, like the
  existing EOS hook. Codex sends shell calls with `tool_name` and a `command`
  that may be a list; the engine accepts both. Block with
  `{"decision": "block", "reason": ...}` and never emit `"continue": false`.
  There is no in-prompt `!` shell that bypasses hooks in every Codex version,
  so run the approve command in your own terminal. Which MCP calls reach
  Codex `PreToolUse` depends on the Codex version and must be tested before
  relying on it.
- **opencode**: a plugin with a `tool.execute.before` handler that spawns
  `python3 guard_engine.py --gate` with the tool name and args (`bash` maps to
  the shell rules) and throws an error with the reason on `deny`.

Both are documented, not shipped, until they are tested against the real
harnesses.

## Limits

The guard catches mistakes and the bypasses listed above. It is not a sandbox:
an agent running shell commands as your user can, with enough effort, defeat
any check that runs as your user, for example by building a path from pieces
or rewriting the hook. Keep admin credentials short-lived and behind a second
factor. See [ADR 0008](../adr/0008-phone-approval-for-prod-writes.md) for the
approval design that moves the final yes off the machine.

Content the guard cannot read (a script piped in from the network, a program
outside your home directory, a Python module run with `-m`) is judged only by
its command line.
