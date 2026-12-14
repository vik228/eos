#!/usr/bin/env bash
# Prod write guard: unit tests on the current and the system Python, hook refusal
# from changeable copies (G2), engine CLI decisions for the reviewed bypasses (G1, G3),
# opt-in fail-closed settings rendering, and public-repo hygiene of guard files.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOOK="$ROOT/configs/agents/claude/hooks/eos-prod-guard"
INSTALLER="$ROOT/scripts/eos-prod-guard-install"
ENGINE="$ROOT/configs/agents/prod-guard/guard_engine.py"
fail() { echo "FAIL: $*" >&2; exit 1; }

unit() { "$1" -m unittest discover -s "$ROOT/tests/prod_guard" >/dev/null 2>&1 || "$1" -m unittest discover -s "$ROOT/tests/prod_guard"; }
unit python3
# The installed hook runs on the system interpreter; keep the guard compatible with it.
[[ -x /usr/bin/python3 ]] && unit /usr/bin/python3

tmp="$(mktemp -d)"
tmp="$(cd "$tmp" && pwd -P)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/home" "$tmp/repo"
cat >"$tmp/guard.json" <<'EOF'
{"version": 1, "admin_aws_profiles": ["acme-admin"], "readonly_aws_profiles": ["acme-ro"],
 "prod_kube_contexts": ["prod"],
 "approval": {"rp_id": "approve.example.test", "origin": "https://approve.example.test"}}
EOF

payload() { python3 -c 'import json,sys; print(json.dumps({"tool_name": sys.argv[1], "tool_input": {"command": sys.argv[2]}, "cwd": sys.argv[3]}))' "$1" "$2" "$tmp/repo"; }
decide() {
  payload "$1" "$2" | env -i HOME="$tmp/home" PATH="/usr/bin:/bin" EOS_PROD_GUARD_CONFIG="$tmp/guard.json" \
    python3 "$ENGINE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["kind"])'
}

# G2: the repo hook and a user-owned staged copy refuse to run and block (exit 2).
"$INSTALLER" --stage "$tmp/install" --config "$tmp/guard.json" --passkey "$ROOT/tests/fixtures/prod-guard-passkey.example.json"
for hook in "$HOOK" "$tmp/install/eos-prod-guard"; do
  rc=0
  payload Bash 'git status' | env -i HOME="$tmp/home" PATH=/usr/bin:/bin "$hook" >"$tmp/out" 2>"$tmp/err" || rc=$?
  [[ "$rc" == 2 ]] || fail "$hook did not block from a changeable install (exit $rc)"
  grep -q 'refusing to run from a changeable install' "$tmp/err" || fail "$hook refusal message: $(cat "$tmp/err")"
  [[ ! -s "$tmp/out" ]] || fail "$hook printed a decision while refusing"
done
rc=0
printf '{}' | python3 "$tmp/install/guard_engine.py" --gate >/dev/null 2>&1 || rc=$?
[[ "$rc" == 2 ]] || fail "engine --gate ran from a changeable install"

# G1: the old self-approval path is gone; approvals need a passkey signature (unit tests cover forgery).
[[ ! -e "$ROOT/scripts/eos-prod-guard-approve" ]] || fail "unsigned approve command still exists"

# G3: credential minting and obfuscated SDK calls need approval through the engine CLI.
[[ "$(decide Bash 'aws configure export-credentials --profile acme-admin')" == needs_approval ]] || fail "export-credentials allowed"
[[ "$(decide Bash 'aws sts get-session-token --profile acme-admin')" == needs_approval ]] || fail "get-session-token allowed"
obf="python3 -c \"m=__import__('bo'+'to3');m.client('s3').delete_object(Bucket='b',Key='k')\""
[[ "$(decide Bash "$obf")" == needs_approval ]] || fail "obfuscated boto3 allowed"
[[ "$(decide Bash 'aws --profile acme-ro s3 ls')" == allow ]] || fail "read-only call not allowed"
[[ "$(decide Bash 'scripts/eos-prod-guard-server register')" == deny ]] || fail "registration not hard-denied"

# Rendering is opt-in per Claude profile, idempotent, reversible, and fails closed when not installed.
cmd="$("$INSTALLER" --print-hook-command --prefix "$tmp/not-installed")"
render() {
  env -i HOME="$tmp/rhome" PATH="/usr/bin:/bin" EOS_ROOT="$ROOT" EOS_PROD_GUARD_CLAUDE_PROFILES="$1" \
    EOS_PROD_GUARD_PREFIX="$tmp/not-installed" EOS_PROD_GUARD_MANAGED_FILE="${2:-$tmp/no-managed.json}" \
    "$ROOT/scripts/merge-agent-settings" >/dev/null 2>&1
}
count() { python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(sum(h.get("command")==sys.argv[2] for e in d["hooks"].get("PreToolUse",[]) for h in e["hooks"]))' "$1" "$cmd"; }
mkdir -p "$tmp/rhome/.claude-work"
printf '%s\n' '{"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"/legacy/guard.py"}]},{"matcher":"Bash","hooks":[{"type":"command","command":"/old/eos/configs/agents/claude/hooks/eos-prod-guard"}]}]}}' \
  >"$tmp/rhome/.claude-work/settings.json"
render ""
[[ "$(count "$tmp/rhome/.claude-work/settings.json")" == 0 ]] || fail "guard rendered without opt-in"
! grep -q '/old/eos/configs' "$tmp/rhome/.claude-work/settings.json" || fail "earlier repo-path guard entry kept"
render "claude-work"
render "claude-work"
[[ "$(count "$tmp/rhome/.claude-work/settings.json")" == 1 ]] || fail "guard not rendered exactly once"
[[ "$(count "$tmp/rhome/.claude/settings.json")" == 0 ]] || fail "guard rendered into a profile not opted in"
grep -q '/legacy/guard.py' "$tmp/rhome/.claude-work/settings.json" || fail "unrelated hook entry was removed"
rc=0
printf '{}' | bash -c "$cmd" >/dev/null 2>"$tmp/err" || rc=$?
if [[ "$rc" != 2 ]] || ! grep -q 'not installed; failing closed' "$tmp/err"; then fail "missing install did not fail closed (exit $rc)"; fi
render ""
[[ "$(count "$tmp/rhome/.claude-work/settings.json")" == 0 ]] || fail "opt-out did not remove the guard"
# Managed settings win: with the root-owned drop-in present, user settings get no guard entry.
render "claude-work"
printf '{}\n' >"$tmp/managed.json"
render "claude-work" "$tmp/managed.json"
[[ "$(count "$tmp/rhome/.claude-work/settings.json")" == 0 ]] || fail "guard rendered into user settings while managed"
[[ "$("$INSTALLER" --print-managed-path --managed-dir /x)" == /x/managed-settings.d/50-eos-prod-guard.json ]] || fail "managed path"

# Public repo hygiene: no em dash, and no 12-digit account-like ids except placeholders.
guard_files=("$ROOT"/configs/agents/prod-guard/*.py "$ROOT"/configs/agents/prod-guard/examples/*.py "$HOOK"
  "$INSTALLER" "$ROOT/scripts/eos-prod-guard-server" "$ROOT/prod-guard.local.example.json"
  "$ROOT"/tests/prod_guard/*.py "$ROOT/docs/PROD_WRITE_GUARD.md" "$ROOT"/adr/0008-*.md)
em_dash="$(printf '\342\200\224')"
! LC_ALL=C grep -l "$em_dash" "${guard_files[@]}" || fail "em dash in guard files"
ids="$(grep -ohE '\b[0-9]{12}\b' "${guard_files[@]}" | grep -vxE '123456789012|111122223333' || true)"
[[ -z "$ids" ]] || fail "account-like ids in guard files: $ids"

echo "prod guard ok"
