#!/usr/bin/env bash
# Slice 2 wiring through scripts/eos-comms: reindex on a temp KB, the autonomy report,
# and grant/revoke refusing without a terminal or inside a job. Temp dirs only.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

export PYTHONPATH="$ROOT/kb/src${PYTHONPATH:+:$PYTHONPATH}"
if [[ -x "$ROOT/kb/.venv/bin/python" ]] && "$ROOT/kb/.venv/bin/python" -c 'import eos_kb.comms.cli' >/dev/null 2>&1; then
  python_bin="$ROOT/kb/.venv/bin/python"
else
  python_bin="$tmp/python-wrapper"
  printf '#!/usr/bin/env bash\nexec uv run --quiet --project "%s/kb" python "$@"\n' "$ROOT" >"$python_bin"
  chmod +x "$python_bin"
fi

mkdir -p "$tmp/home"
export HOME="$tmp/home" EOS_ROOT="$ROOT" EOS_CONFIG_FILE="$tmp/none" EOS_KB_PYTHON="$python_bin"
export EOS_PROFILE_ROOT="$tmp/profiles" EOS_COMMS_STATE_ROOT="$tmp/state" EOS_SKIP_LAUNCHCTL=1
export EOS_WORK_KNOWLEDGE_ROOT="$tmp/knowledge"
unset EOS_COMMS_PROFILE EOS_COMMS_JOB_RUN
mkdir -p "$EOS_PROFILE_ROOT/work"
cp "$ROOT/configs/comms/comms.example.yaml" "$EOS_PROFILE_ROOT/work/comms.yaml"
cp -R "$ROOT/kb/tests/fixtures/comms/kb" "$tmp/knowledge"
comms="$ROOT/scripts/eos-comms"

# Reindex reads the temp KB and reports counts.
"$comms" --profile work reindex | grep -q "^ok: indexed 2 cases"
"$comms" --profile work reindex --kb "$tmp/knowledge" | grep -q "^ok: indexed 2 cases"

# The report prints and grants nothing.
"$comms" --profile work autonomy >"$tmp/report"
grep -q "^Active grants: none" "$tmp/report"
grep -q "your own consistency" "$tmp/report"

# No terminal: grant and revoke are refused with exit 2.
for action in grant revoke; do
  set +e
  "$comms" --profile work autonomy "$action" explicit </dev/null >"$tmp/out" 2>&1
  code=$?
  set -e
  [[ "$code" == "2" ]]
  grep -q "terminal" "$tmp/out"
done

# Inside a job run: refused before anything else.
set +e
EOS_COMMS_JOB_RUN=1 "$comms" --profile work autonomy grant explicit </dev/null >"$tmp/out" 2>&1
code=$?
set -e
[[ "$code" == "2" ]]
grep -q "comms job" "$tmp/out"

# Nothing was granted.
"$comms" --profile work autonomy | grep -q "^Active grants: none"
echo "comms slice 2 ok"
