#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# Always import eos_kb from this checkout, never from an installed release.
export PYTHONPATH="$ROOT/kb/src${PYTHONPATH:+:$PYTHONPATH}"
# A python that can import eos_kb: the kb venv when it works, else uv run against the project.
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
unset EOS_COMMS_PROFILE
mkdir -p "$EOS_PROFILE_ROOT/work"
cp "$ROOT/configs/comms/comms.example.yaml" "$EOS_PROFILE_ROOT/work/comms.yaml"
comms="$ROOT/scripts/eos-comms"

"$comms" --profile work validate | grep -q "^ok: $EOS_PROFILE_ROOT/work/comms.yaml"

# A profile is required.
if "$comms" validate >"$tmp/out" 2>&1; then echo "expected missing-profile failure" >&2; exit 1; fi
grep -q "profile" "$tmp/out"

# The in-repo example must be refused with the path key and exit 2.
set +e
"$comms" --profile work --config "$ROOT/configs/comms/comms.example.yaml" validate >"$tmp/out" 2>&1
code=$?
set -e
[[ "$code" == "2" ]]
grep -q "^error: path:" "$tmp/out"

# Darwin install renders launchd files and uninstall removes them.
"$comms" --profile work install --platform darwin >"$tmp/install.out"
agents="$HOME/Library/LaunchAgents"
for job in pre_batch light_check case_extract sitting_prep text_expiry; do
  plist="$agents/com.eos.comms.work.$job.plist"
  [[ -f "$plist" ]]
  if command -v plutil >/dev/null 2>&1; then plutil -lint "$plist" >/dev/null; fi
  grep -q "scripts/eos-comms" "$plist"
done
[[ ! -e "$agents/com.eos.comms.work.watch_refresh.plist" && ! -e "$agents/com.eos.comms.work.sync.plist" ]]
grep -q "<key>PATH</key>" "$agents/com.eos.comms.work.light_check.plist"
grep -q "skipped: watch_refresh" "$tmp/install.out"
! grep -q "skipped: case_extract" "$tmp/install.out"
"$comms" --profile work uninstall --platform darwin >/dev/null
[[ -z "$(ls "$agents")" ]]

# Linux install renders systemd user units and uninstall removes them.
"$comms" --profile work install --platform linux >/dev/null
units="$HOME/.config/systemd/user"
grep -q "OnCalendar=.*09:40:00 Asia/Kolkata" "$units/eos-comms-work-pre_batch.timer"
grep -q "Type=oneshot" "$units/eos-comms-work-pre_batch.service"
"$comms" --profile work uninstall --platform linux >/dev/null
[[ -z "$(ls "$units")" ]]

# A code job runs on an empty store.
"$comms" --profile work run text_expiry | grep -q "text_expiry: ok"
"$comms" --profile work status | grep -q "text_expiry: ok"

# Dry run lists what sync would read and launches nothing.
"$comms" --profile work run sync --dry >"$tmp/dry.out"
grep -q '"C0TEST0101"' "$tmp/dry.out"
grep -q '"dry": true' "$tmp/dry.out"
if "$comms" --profile work status | grep -q "^sync:"; then echo "dry run wrote a ledger row" >&2; exit 1; fi

# Jobs that are not built yet report not_built and exit 0.
"$comms" --profile work run watch_refresh | grep -q "watch_refresh: not_built"

# Backup lands next to the store.
"$comms" --profile work backup | grep -q "^ok: $EOS_COMMS_STATE_ROOT/work/backups/comms-"
echo "comms runner ok"
