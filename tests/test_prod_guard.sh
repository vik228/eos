#!/usr/bin/env bash
# Prod write guard: engine unit tests, Claude adapter E2E with the approve
# command, opt-in settings rendering, and public-repo hygiene of guard files.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOOK="$ROOT/configs/agents/claude/hooks/eos-prod-guard"
APPROVE="$ROOT/scripts/eos-prod-guard-approve"
fail() { echo "FAIL: $*" >&2; exit 1; }

python3 -m unittest discover -s "$ROOT/tests/prod_guard" >/dev/null 2>&1 \
  || python3 -m unittest discover -s "$ROOT/tests/prod_guard"

tmp="$(mktemp -d)"
tmp="$(cd "$tmp" && pwd -P)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/home" "$tmp/repo"
cat >"$tmp/guard.json" <<'EOF'
{"version": 1, "admin_aws_profiles": ["acme-admin"], "readonly_aws_profiles": ["acme-ro"],
 "prod_kube_contexts": ["prod"]}
EOF

hook() {
  local payload
  payload="$(python3 -c 'import json,sys; print(json.dumps({"tool_name": sys.argv[1], "tool_input": {"command": sys.argv[2]}, "cwd": sys.argv[3]}))' "$1" "$2" "$tmp/repo")"
  printf '%s' "$payload" | env -i HOME="$tmp/home" PATH="/usr/bin:/bin" \
    EOS_PROD_GUARD_CONFIG="${GUARD_CONFIG:-$tmp/guard.json}" EOS_PROD_GUARD_STATE_DIR="$tmp/state" "$HOOK"
}
approve() {
  env -i HOME="$tmp/home" PATH="/usr/bin:/bin" EOS_PROD_GUARD_STATE_DIR="$tmp/state" "$APPROVE" "$@"
}

# Read on a read-only profile with global flags first: allowed, no output.
out="$(hook Bash 'aws --profile acme-ro --region eu-west-1 s3api list-objects-v2 --bucket b')"
[[ -z "$out" ]] || fail "read-only call was not allowed: $out"

# Admin write: denied with an approve command bound to this call.
write_cmd='aws --profile acme-admin s3 rm s3://bucket/key'
out="$(hook Bash "$write_cmd")"
grep -q '"permissionDecision": "deny"' <<<"$out" || fail "admin write not denied: $out"
aid="$(grep -oE 'eos-prod-guard-approve [0-9a-f]{16}' <<<"$out" | awk '{print $2}')"
[[ -n "$aid" ]] || fail "deny message has no action id: $out"

# An approval for this call does not cover a different call.
approve --list | grep -q "$aid" || fail "pending list misses $aid"
approve "$aid" | grep -q 's3 rm s3://bucket/key' || fail "approve did not show the exact call"
other="$(hook Bash 'aws --profile acme-admin s3 rm s3://bucket/other')"
grep -q '"permissionDecision": "deny"' <<<"$other" || fail "approval leaked to another call"

# The approved call runs once, then is denied again.
out="$(hook Bash "$write_cmd")"
grep -q 'one-shot approval used' <<<"$out" || fail "approved call not allowed: $out"
out="$(hook Bash "$write_cmd")"
grep -q '"permissionDecision": "deny"' <<<"$out" || fail "approval was reusable: $out"
grep -q '"event": "consumed"' "$tmp/state/audit.log" || fail "consumption not logged"
[[ "$(stat -f '%Lp' "$tmp/state" 2>/dev/null || stat -c '%a' "$tmp/state")" == 700 ]] || fail "state dir not private"

# Agents can never run the approve command.
out="$(hook Bash "$APPROVE $aid")"
grep -q 'never approvable' <<<"$out" || fail "approve command was not hard-denied: $out"
if approve 0000000000000000 >/dev/null 2>&1; then fail "unknown id was approved"; fi

# Missing config fails closed; broken input fails closed.
out="$(GUARD_CONFIG="$tmp/missing.json" hook Bash 'aws --profile acme-ro s3 ls')"
grep -q 'failing closed' <<<"$out" || fail "missing config did not fail closed: $out"
rc=0
printf 'not json' | env -i HOME="$tmp/home" PATH=/usr/bin:/bin EOS_PROD_GUARD_STATE_DIR="$tmp/state" "$HOOK" \
  >/dev/null 2>"$tmp/err" || rc=$?
[[ "$rc" == 2 ]] && grep -q 'failing closed' "$tmp/err" || fail "bad input did not fail closed (exit $rc)"

# Engine CLI is usable by other harnesses.
printf '%s' '{"tool_name":"Bash","tool_input":{"command":"aws --profile acme-ro s3 ls"},"cwd":"/"}' \
  | env -i HOME="$tmp/home" PATH=/usr/bin:/bin EOS_PROD_GUARD_CONFIG="$tmp/guard.json" \
    python3 "$ROOT/configs/agents/prod-guard/guard_engine.py" | grep -q '"kind": "allow"' || fail "engine CLI"

# Rendering is opt-in per Claude profile, idempotent, and reversible.
render() {
  env -i HOME="$tmp/rhome" PATH="/usr/bin:/bin" EOS_ROOT="$ROOT" EOS_PROD_GUARD_CLAUDE_PROFILES="$1" \
    "$ROOT/scripts/merge-agent-settings" >/dev/null
}
count() { python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(sum(h.get("command")==sys.argv[2] for e in d["hooks"].get("PreToolUse",[]) for h in e["hooks"]))' "$1" "$HOOK"; }
mkdir -p "$tmp/rhome/.claude-work"
printf '%s\n' '{"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"/legacy/guard.py"}]}]}}' \
  >"$tmp/rhome/.claude-work/settings.json"
render ""
[[ "$(count "$tmp/rhome/.claude-work/settings.json")" == 0 ]] || fail "guard rendered without opt-in"
render "claude-work"
render "claude-work"
[[ "$(count "$tmp/rhome/.claude-work/settings.json")" == 1 ]] || fail "guard not rendered exactly once"
[[ "$(count "$tmp/rhome/.claude/settings.json")" == 0 ]] || fail "guard rendered into a profile not opted in"
grep -q '/legacy/guard.py' "$tmp/rhome/.claude-work/settings.json" || fail "existing guard entry was removed"
render ""
[[ "$(count "$tmp/rhome/.claude-work/settings.json")" == 0 ]] || fail "opt-out did not remove the guard"
grep -q '/legacy/guard.py' "$tmp/rhome/.claude-work/settings.json" || fail "opt-out removed another hook"

# Public repo hygiene: no em dash, and no 12-digit account-like ids except placeholders.
guard_files=("$ROOT"/configs/agents/prod-guard/*.py "$HOOK" "$APPROVE" "$ROOT/prod-guard.local.example.json" \
  "$ROOT/tests/prod_guard/test_prod_guard.py" "$ROOT/docs/PROD_WRITE_GUARD.md" "$ROOT"/adr/0008-*.md)
em_dash="$(printf '\342\200\224')"
! LC_ALL=C grep -l "$em_dash" "${guard_files[@]}" || fail "em dash in guard files"
ids="$(grep -ohE '\b[0-9]{12}\b' "${guard_files[@]}" | grep -vxE '123456789012|111122223333' || true)"
[[ -z "$ids" ]] || fail "account-like ids in guard files: $ids"

echo "prod guard ok"
