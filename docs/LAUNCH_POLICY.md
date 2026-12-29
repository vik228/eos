# Launch policy

An agent that starts another agent must use an allowed model. It saves tokens. It is **not** a security control: when the policy file is missing or broken, or the hook fails, the launch is allowed, logged, and warned about once.

**Switch off:** set `"mode": "off"` in `.agent-launch-policy.local.json`. `"report"` only logs what would be refused.

## What it checks

| Where | Refused | Changed |
|---|---|---|
| `agent_start`, `agent_followup` | missing or unknown `task_type`, a model not listed for the type, a blocked model | no model: the default of the type, with its effort |
| Scheduled jobs | only a blocked model when the type has no default | the type comes from `jobs` (name pattern); a blocked model is replaced by the default |
| Claude `Agent`, Codex `spawn_agent` | no model, a blocked model, a launch from inside a subagent, a fork of a blocked parent | |
| Shell: `claude -p`, `claude --bg`, `codex exec`, `codex review`, `agent-run start` | no model, a blocked model, a launch from inside a subagent | |
| Follow-up of a long run | | new part at `rollover_tokens` of context |
| Inside a run of `agent_start` | tool calls at `handoff_tokens` | notice at `rollover_tokens`; next part starts by itself |

A Claude fork (`subagent_type: fork`) inherits its model. A Codex fork must be written out: `fork_turns="all"` or `fork_context=true`. Runs keep their type over follow-ups and rollovers.

## Lean start

A task type may have a `setup`. `agent_start`, follow-ups and new parts use it in mode `enforce`. Scheduled jobs keep their own arguments. A type without `setup` starts as before. No flag turns hooks or managed settings off.

| Key | Claude | Codex |
|---|---|---|
| `tools`: built-in tool names | `--tools=...` | not applied |
| `no_mcp`: true | `--strict-mcp-config` | every server in `config.toml` off |
| `mcp`: server names to keep | `--settings` with `deniedMcpServers`: known servers minus names to keep; no server flag with an empty cache | other servers in `config.toml` off |
| `no_edit`: true | `--disallowedTools=Edit,Write,NotebookEdit` | not applied |

Claude launch runs cache server names from earlier `init` lines in `launch-mcp-servers.json` under the profile's remote-runs folder. Cache reads and writes are best effort.

`no_edit` saves context and is not a sandbox: the shell can still write. Keep `Bash` or `Write` in `tools`, or the run cannot write its handoff.

## Limits inside a run

The runner marks its agent with `EOS_AGENT_RUN_DIR`. Your own terminal has no mark and is never limited. In mode `report`, and for scheduled jobs, the limits are only logged.

- At `rollover_tokens` of context: one notice to finish the step and write the handoff. If the agent then ends with `"state": "continue"`, the next part starts by itself.
- At `handoff_tokens`: every tool call is refused, except writing the handoff file. When the run ends and the handoff does not say `completed` or `needs_input`, the next part starts by itself. After `max_parts` parts since the last start or owner follow-up (default 5) the run asks for input.
- `calls` of a type: tool calls over all parts. Passing it is only logged.

Codex writes its token count after the tool call, so there both limits act one call later. The part that was stopped gets status `continued` and `next_run_id`.

## Report

`scripts/eos-launch-report snapshot` adds one line of numbers for today to `~/.local/state/eos/usage-daily.jsonl`. `scripts/eos-launch-report week --baseline <summary.md>` prints the last 7 days. It reads local logs, calls no model and sends nothing. The Codex weekly percent comes from the logs. The Claude one is added by `snapshot` from `claude -p /usage` when that prints it, and is left out otherwise.

Optional comms jobs `usage_snapshot` (code, daily) and `usage_report` (one small agent,
Friday 09:00 in the delivery time zone) use the existing scheduler and install command.
Both are off until named in the comms config. See the commented example for the job
keys and optional `baseline` file. The script prepares the report; the agent only posts
it unchanged to the self channel, with the same post guard as `batch_notify`.

Decisions are logged to `~/.local/state/eos/launch-policy.jsonl` (time, check, harness, type, model, decision, reason, run id). Prompt and command text are not logged.

Not covered: your own terminal, the Claude `Workflow` tool, launches inside scripts that the agent only calls by name, and the KB capture hooks.

## Install

Run from the EOS checkout that the KB connector uses. Repeat the hook step for each Claude and Codex config folder.

```bash
cp agent-launch-policy.local.example.json .agent-launch-policy.local.json   # then edit it
chmod 600 .agent-launch-policy.local.json
scripts/setup-kb                                     # then restart the KB connector

add() { # file matcher harness
  [ -f "$1" ] || echo '{}' > "$1"; cp "$1" "$1.before-launch-policy"
  jq --arg m "$2" --arg c "$PWD/scripts/eos-launch-hook $3" \
    '.hooks.PreToolUse += [{matcher: $m, hooks: [{type: "command", command: $c, timeout: 10}]}]' \
    "$1.before-launch-policy" > "$1"
}
add ~/.claude-work/settings.json '.*' claude
add ~/.codex-work/hooks.json '.*' codex
```

The matcher covers every tool, because the limits inside a run count each call. If you installed an earlier version with `Agent|Bash`, run Rollback first and then this step.

**Codex trust step:** Codex skips an untrusted user hook without any message. Open Codex with that config folder, run `/hooks`, and trust `eos-launch-hook`. Do it again if the command changes.

Check: ask the agent to start a subagent without a model. It must be refused.

## Rollback

Fastest: `"mode": "off"`. To remove the hook:

```bash
remove() {
  jq '.hooks.PreToolUse |= map(select(any(.hooks[]; .command | contains("eos-launch-hook")) | not))' \
    "$1" > "$1.tmp" && cat "$1.tmp" > "$1" && rm "$1.tmp"
}
remove ~/.claude-work/settings.json
remove ~/.codex-work/hooks.json
rm .agent-launch-policy.local.json
```

With no policy file, `agent_start` behaves as before.
