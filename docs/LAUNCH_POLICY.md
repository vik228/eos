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

A Claude fork (`subagent_type: fork`) inherits its model. A Codex fork must be written out: `fork_turns="all"` or `fork_context=true`. Runs keep their type over follow-ups and rollovers.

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
add ~/.claude-work/settings.json 'Agent|Bash' claude
add ~/.codex-work/hooks.json '.*' codex
```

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
