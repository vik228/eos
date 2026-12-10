#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GUARD="$ROOT/scripts/eos-comms-guard"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# Build values at run time so this file itself holds no real-looking id or host.
real_id="C0ABCD""12345"
fake_id="C0TEST""0001"
real_host="acme-corp"".slack.com"

mkdir -p "$tmp/configs/comms" "$tmp/kb/src/eos_kb/comms"
git -C "$tmp" init -q
printf 'self_channel: "self-dm"\nwatch: ["platform"]\nsee https://example.slack.com/archives/x\n' >"$tmp/configs/comms/a.yaml"
printf 'CONFIRMED = "ok"\n' >"$tmp/kb/src/eos_kb/comms/b.py"

"$GUARD" "$tmp"

printf 'id: %s\n' "$fake_id" >>"$tmp/configs/comms/a.yaml"
"$GUARD" "$tmp"

printf 'id: %s\n' "$real_id" >>"$tmp/configs/comms/a.yaml"
if "$GUARD" "$tmp" >"$tmp/out" 2>&1; then
  echo "guard passed a real-looking id"; exit 1
fi
grep -q 'a.yaml:5' "$tmp/out"

sed -i.bak "\$d" "$tmp/configs/comms/a.yaml" && rm -f "$tmp/configs/comms/a.yaml.bak"
"$GUARD" "$tmp"

printf 'see https://%s/archives/x\n' "$real_host" >>"$tmp/configs/comms/a.yaml"
if "$GUARD" "$tmp" >/dev/null 2>&1; then
  echo "guard passed a workspace permalink"; exit 1
fi

"$GUARD" "$ROOT"
echo "comms guard ok"
