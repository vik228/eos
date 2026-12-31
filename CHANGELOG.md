# Changelog

## Unreleased

- Prod write guard: a call the static rules flag now goes to a read-only Claude
  agent before it reaches the phone. A verified read runs silently; `write`,
  `unsure`, a timeout or any error raises the review request as before. The
  agent runs from a root-owned, signature-checked copy of Claude Code, under the
  session's own profile (`~/.claude-work` or `~/.claude-personal`). Model and
  timeout are set in the new `verdict` config section (default `sonnet`, 45s).
  Reinstall to use it.
- Prod write guard: the session's profile now comes from `EOS_AGENT_PROFILE` and
  the harness's config folder. It was read from `EOS_AGENT_PROFILE_NAME`, which
  holds the owner's display name, so closed Claude, Codex and Antigravity
  sessions could not be reopened after an approval.
- Prod write guard: an approval now binds the canonical call, so a Claude Code
  `Bash` retry with a new `description` or `timeout` uses the approval instead
  of creating a new request. `Bash` binds `command`, `run_in_background` and
  `dangerouslyDisableSandbox`; every other tool still binds its full input. The
  pending request, signed challenge and phone page all use the canonical call.
  Pending requests from before this change no longer verify; retry to get a new
  one.
- Prod write guard: on macOS the installer now runs the approval server, and
  cloudflared when `approval.tunnel` is set, as root-owned LaunchDaemons under a
  hidden `_eosguard` account, so an agent running as the user can neither edit
  nor stop them. Approval state moves to `/var/db/eos-prod-guard` with one
  writer per entry (`pending/`, `used/` the user's; `assertions/` and
  `audit-server.log` the service account's). The installer refuses while
  another process holds the approval port and prints how to stop the old tmux
  sessions; afterwards it, and `--check-daemons`, fail unless the server runs as
  `_eosguard` and alone holds the port. The approval page shows every argument
  of the call. `--uninstall` boots the daemons out; `--remove-service-account`
  also removes the account, state and logs.
- Prod write guard v2 (`docs/PROD_WRITE_GUARD.md`): a harness-agnostic engine
  (`configs/agents/prod-guard/`) with a Claude Code `PreToolUse` adapter. AWS
  CLI global flags are parsed anywhere and operations are classified by an
  explicit read-only allowlist (unknown means write); credential minting
  (`configure export-credentials`, `sts get-session-token`, `assume-role*`, ...)
  needs approval on admin or unlisted profiles; aws-mcp `run_script` passes when
  a static scan finds only read-only `call_boto3` calls; scripts and wrappers
  are read and analyzed, and obfuscated code near a cloud or prod marker needs
  approval. Approvals are phone passkey (WebAuthn) signatures over a challenge
  bound to the exact call, verified by public key only (stdlib P-256), single
  use, and logged; `eos-prod-guard-server` serves the approval and one-time
  registration pages on loopback, with an optional ntfy or Slack link
  notification. The guard runs only from a root-owned, manifest-checked copy
  made by `sudo scripts/eos-prod-guard-install` and fails closed otherwise.
  Settings live in an ignored `.prod-guard.local.json`; missing or invalid
  config fails closed. The installer registers the hook in Claude Code managed
  settings (a root-owned `managed-settings.d` drop-in, backed up and removed by
  `--uninstall`), so an agent cannot remove it through `settings.json`;
  rendering into user settings (`EOS_PROD_GUARD_CLAUDE_PROFILES`) is a fallback.
  Approvals expire after 180 seconds by default.
- ADR 0008: phone passkey approval for prod writes, root-owned install, and an
  example passkey-gated AWS `credential_process` broker as the hard boundary.

- Comms: a required tool returned by ToolSearch counts as connected, so a run
  that found it but did not call it is no longer `source_unavailable`.
- Comms KB slice 2 (`docs/COMMS.md`): case files in the profile KB proposed by
  the new `case_extract` job and confirmed by you with `kb review` and `kb
  promote`; `eos-comms reindex`; the decisions lane with `conflicts_with`;
  guesses with backing cases, automatic scoring and a count-first agreement
  report; the `sitting_prep` code job and `comms_sitting` / `comms_sitting_answer`;
  shadow-mode autonomy with a manual `eos-comms autonomy grant|revoke` that
  refuses without a terminal or inside a job (self-confirmed is store-only);
  after-run checks that mark a job `violated` for grant, revoke, review,
  promote, or a KB proposal from a `kb_write: none` job; new tools
  `comms_case_search`, `comms_case_propose`, `comms_observation_put`,
  `comms_guess_score`, `comms_shadow_report`, `comms_guess_report` (schema 4).
- Comms connectors (#55): URL text in `kb comms` arguments no longer marks a
  run `violated` (real network writes still do, and `kb comms ... <(curl ...)`
  is now caught); jobs declare `requires`, and a clean run whose required tool
  never connected is `source_unavailable` (no cap used, retried next slot,
  `failed` on the third in a row); Claude runs wait for connecting MCP servers
  (`harness.mcp_startup_wait_seconds`); `jobs.<job>.mcp_servers` blocks every
  other known MCP server per run; `items_touched` counts `kb comms` CLI saves;
  new `sync.first_read_days` and `sources.<name>.workspace_url`.
- Comms runner follow-ups: schedule files carry the install shell's `PATH` and
  `HOME`; a `sync` that skips watched conversations is `partial` with the
  skipped ids and reasons (new `comms_sync_skip` tool, schema 3), shown by
  `eos-comms status`; `items_touched` counts saved threads; a file written
  outside the run directory marks the run `violated`; every harness a job can
  run on needs a daily cap; offline runs are `skipped_offline` and a skipped
  batch is sent late within `delivery.offline_catch_up_hours`; the pre-batch
  jobs run as one ordered `pre_batch` sequence; watch entries take ids with
  readable names; quoted `gh` writes are caught.
- Added the Comms KB, slice 1 (`docs/COMMS.md`): `comms.yaml` loader and
  validation, a per-profile SQLite store with forward-only migrations and
  backup, the `comms_*` MCP tools and `kb comms <verb>`, the `eos-comms`
  runner with launchd and systemd schedule templates, a run ledger with
  daily caps, one fallback retry and a post-violation check, the jobs
  `sync`, `light_check`, `triage` (asks, waiting), `card_research`,
  `batch_notify` and `text_expiry`, and their skills. Jev for comms uses
  only the profile's own key. `scripts/eos-comms-guard` (run by
  `tests/test_open_source_config.sh`) fails on Slack-style ids and workspace
  permalinks in comms files. `start_remote_agent` takes
  `skip_git_repo_check` for Codex runs outside a git checkout.
- Added an optional `model` parameter to the `agent_start` MCP tool. Claude
  runs pass `--model <value>` on both new (`--session-id`) and resumed
  (`--resume`) turns; Codex runs pass `--model <value>` to `exec` and
  `exec resume` (verified against codex-cli 0.174). gemini and opencode
  ignore it. The model is stored on the run, so later follow-ups, reuse by
  name, and context rollovers keep it until a new `model` is passed. Values
  are validated so they cannot be parsed as another CLI flag. Status and
  snapshot output show the active model.
- Fixed the Google Sheets bridge Apps Script so rows added through the Sheets
  API are processed: `installTrigger()` now also installs a 1-minute
  time-driven `processPendingRows` trigger, because `values.append` does not
  fire `onChange`. Re-running `installTrigger()` replaces both triggers.
  Existing installs need the new script pasted in and `installTrigger()` run
  once. Rows stuck in `processing` are still not retried automatically (now
  documented). Added `tests/test_sheets_bridge.sh` (mocked, needs node).
- Enabled `codex` on the work MCP endpoint (`agent_start` and the full
  lifecycle) through the `codex-work` harness. Remote Codex runs now pin
  `CODEX_HOME` per profile and pass `CODEX_<PROFILE>_DIR`, follow-ups resume
  the native thread with `exec resume`, and resume commands are profile
  specific. `tools/list` narrows the `agent` enum per endpoint (work: claude,
  codex).
- Fixed cross-profile run access: a `run_id` such as `../personal/<id>`, an
  absolute path, a forged `active_run.txt`, or a `meta.json` copied from the
  other profile is no longer resolved. Follow-ups re-canonicalize the stored
  cwd and refuse when it no longer stays inside the profile workspace.

- Added Colab GPU kernels to Neovim notebooks: Shift+Enter runs the cell on
  Colab when a session is available (single in-flight connect with queued
  waiters, late `--create` intent honored at drain), otherwise locally.
  The winbar shows `kernel: colab (<session>)`, `kernel: local`, or
  `kernel: connecting…` per buffer.
- Added busy-aware Colab idle handling: kernels reporting busy survive idle
  checks (true idle starts after completion) and `colab-stop`'s busy verdict
  is honored instead of deinitializing the running kernel. Unknown link
  state never reads as idle. Quitting Neovim still ends remote kernels
  (molten's own ExitPre shuts them down); the busy protection covers the
  idle timer and explicit `:ColabStop` while editing.
- Added Drive support: `scripts/colab-drive status|mount`, `:ColabDrive`
  (terminal split for browser consent), and a post-connect probe. Cells use
  `/content/drive/MyDrive`; `drive.mount()` from cells is unsupported.
- Fixed the `scripts/colab` shim swallowing stdin (broke `ssh --proxy-mode`);
  candidates are canonicalized for self-exclusion with a re-exec depth guard,
  stale entry points fall through, and resolution is location-based for
  minimal environments.
- Fixed quitting one Neovim killing the shared Colab forward: lease files
  (one per connected nvim, stale ones pruned by pid check) decide, so only
  the last lease holder stops it; siblings keep it alive.
- Added `scripts/remove-intel-brew` (dry-run default, ARM + manifest guards)
  for the macOS 27 Intel-tree cleanup.

- Added the OKF-compatible shared knowledge runtime, bounded retrieval,
  freshness and coverage auditing, proposal governance, recoverable sessions,
  bug investigation gates, migration tooling, agent policy adapters, wrappers,
  scheduled audits, and adherence benchmarks.
- Redesigned the KB freshness gate: per-doc `freshness: tracked | historical`
  with `review_every` windows, a durable `.eos/freshness-gate.json` new-doc
  boundary that fails closed, hash-bound review events written only by
  `kb promote`, and session-scoped expiry (an expired tracked doc blocks only
  the session that used it; contradictions and drift stay KB-wide).
  `stale_after` is inert and `reviewed_at` is informational only.
- Added an optional TypeSafe Jev decision layer for retrieval: opt-in `--jev`
  flags on `kb search` and `kb context`, a standalone `scripts/eos-jev-filter`,
  work/personal API key routing, and graceful BM25 fallback.
- Added a local retrieval usage log (`usage.jsonl` in KB state) and
  `scripts/eos-kb-usage` to summarize plain vs `--jev` calls, Jev tokens, and
  escalations. The knowledge-management skill now treats `--jev` as an
  escalation for weak natural-language results instead of an optional flag.
- Added optional `related_projects` on KB workspace routes, rendered from
  `EOS_WORK_RELATED_PROJECTS`, so a workspace's default retrieval scope can
  include sibling projects. Explicit `--project` stays a strict override.
- Fixed `kb context --jev` skipping section routing inside registered
  workspaces; routing is now disabled only by an explicit `--project`, matching
  `kb search --jev`.
- Fixed `eos-jev-filter` tests reading the host `.eos.local` and live API keys.
- Fixed workspace-scoped `kb search` and `kb context` returning no results when
  concepts lack an `eos.project` tag. A concept's project now falls back to its
  `projects/<slug>/` path, and concepts outside `projects/` stay visible as
  shared knowledge under every project scope.
- Fixed child processes of a long-lived EOS session ignoring `.eos.local`
  changes. The config guard is no longer exported, and `scripts/eos-jev-filter`
  now loads EOS config so `status` reflects configured keys.

## 0.1.0 - 2026-07-01

- Created EOS repository structure.
- Migrated v1 dotfiles into modular EOS configs.
- Added semantic tmux workspace commands.
- Added bootstrap, verification, tests, docs, and ADRs.
- Added keybindings reference and productivity guide.
- Defaulted Claude to auto permission mode and Codex to no approval prompts in EOS workspaces.
- Made the backend workspace directory configurable with `EOS_BACKEND_DIR`.
- Made backend Neovim launch with the backend directory explicitly.
- Kept agent tmux windows open after normal Claude/Codex/Gemini exits.
- Made research Neovim launch with the resolved research directory explicitly.
