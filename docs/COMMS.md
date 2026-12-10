# Comms KB

Scheduled jobs that read your message sources through an agent you already run,
sort what needs you into lanes, write short cards, and tell you in batches.
It never replies for you. Design: `docs/superpowers/specs/2026-12-10-comms-kb-design.md`.

This build is slice 1: config, store, the `comms_*` tools, the runner and
schedules, and the jobs `sync`, `light_check`, `triage` (asks and waiting
lanes), `card_research`, `batch_notify` and `text_expiry`. The decisions lane,
cases, sitting and the shared layer come later; their jobs report `not_built`.

## Files and where they live

| What | Path | In the repo? |
|---|---|---|
| Example config | `configs/comms/comms.example.yaml` | yes, made-up values |
| Your config | `${EOS_PROFILE_ROOT:-$HOME/.config/eos/profiles}/<profile>/comms.yaml` | never |
| Store | `${EOS_COMMS_STATE_ROOT:-$HOME/.local/share/eos/comms}/<profile>/comms.sqlite3` | never |
| Job skills | `configs/comms/skills/<skill>/SKILL.md` | yes |

`eos-comms validate` refuses a config inside the EOS checkout, and the store
refuses a path inside it.

## Commands

```bash
scripts/eos-comms --profile work validate
scripts/eos-comms --profile work run sync --dry     # shows the plan, launches nothing
scripts/eos-comms --profile work run text_expiry
scripts/eos-comms --profile work status             # last run per job, caps used today
scripts/eos-comms --profile work install            # one launchd (macOS) or systemd timer (Linux) entry per job
scripts/eos-comms --profile work uninstall
scripts/eos-comms --profile work backup [--dest DIR]
kb comms pending --profile work
kb comms labels --profile work --last 1
```

`install` with `EOS_SKIP_LAUNCHCTL=1` writes and lints the schedule files
without loading them. launchd has no time zone setting, so batch times are
converted to the machine's zone at install time: re-run `install` after a
daylight saving change. systemd timers carry the zone themselves.

## Rules the code enforces

- Scheduled jobs post only to `self_channel`. After every agent run the runner
  reads the run's tool calls; a post anywhere else, or any post from a job
  whose rule is `post: none`, marks the run `violated`.
- Message text is stored only after the sensitivity filter. Unsure means the
  whole message is dropped. `threads.filtered_parts` counts the cuts.
- `text_expiry` clears stored text after `text_window_days`; id, state and
  permalink stay.
- Jev is used only with the profile's own key (`TYPESAFE_API_KEY_<PROFILE>`)
  and only for sources with `jev: allowed`.
- A draft that contains a stored guess is refused.

## Backup and restore test

Labels cost your time, so back up the store and check that a backup restores:

```bash
scripts/eos-comms --profile work backup --dest /tmp/comms-restore-test
# prints the file and its integrity check and row counts
cp /tmp/comms-restore-test/comms-<stamp>.sqlite3 /tmp/comms-restore-test/restored.sqlite3
sqlite3 /tmp/comms-restore-test/restored.sqlite3 'PRAGMA integrity_check; SELECT COUNT(*) FROM labels;'
```

The counts must match `backup`'s output. To restore for real, stop the
scheduled jobs (`uninstall`), copy the backup over `comms.sqlite3`, run
`validate` and `status`, then `install` again. `kb/tests/test_comms_store.py`
runs the same round trip.
