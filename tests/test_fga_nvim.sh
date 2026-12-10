#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FMT="$ROOT/scripts/eos-fga-fmt"
tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# 1. Messy indentation, tabs, trailing spaces, multi-line defines, conditions, and comments.
cat >"$tmpdir/messy.fga" <<'EOF'
   model   
schema 1.1   

# Top-level section header
type user

type doc
	relations
   # Inline relations comment
	define owner: [user]   
		define viewer: [user, group#member]
			or owner
			or inherited_view from parent   

condition non_expired_grant(current_time: timestamp, grant_time: timestamp) {
	  # Condition comment
current_time < grant_time   
}
EOF

cat >"$tmpdir/expected.fga" <<'EOF'
model
  schema 1.1

# Top-level section header
type user

type doc
  relations
    # Inline relations comment
    define owner: [user]
    define viewer: [user, group#member]
      or owner
      or inherited_view from parent

condition non_expired_grant(current_time: timestamp, grant_time: timestamp) {
  # Condition comment
  current_time < grant_time
}
EOF

"$FMT" <"$tmpdir/messy.fga" >"$tmpdir/actual.fga"
diff -u "$tmpdir/expected.fga" "$tmpdir/actual.fga" || fail "stdin formatting mismatch"

# 2. --check rejects unformatted input and accepts formatted output.
if "$FMT" --check "$tmpdir/messy.fga"; then
  fail "--check should fail on unformatted file"
fi
"$FMT" --write "$tmpdir/messy.fga"
"$FMT" --check "$tmpdir/messy.fga" || fail "--check should pass after --write"
diff -u "$tmpdir/expected.fga" "$tmpdir/messy.fga" || fail "in-place --write mismatch"

# 3. Idempotency check.
"$FMT" <"$tmpdir/actual.fga" >"$tmpdir/actual2.fga"
diff -u "$tmpdir/actual.fga" "$tmpdir/actual2.fga" || fail "formatter is not idempotent"

echo "fga formatter tests ok"
