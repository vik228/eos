# Comms KB

Scheduled jobs that read your message sources through an agent you already run,
sort what needs you into lanes, write short cards, and tell you in batches.
It never replies for you. Design: `docs/superpowers/specs/2026-12-10-comms-kb-design.md`.

This build is slice 1 (config, store, the `comms_*` tools, the runner and
schedules, and the jobs `sync`, `light_check`, `triage`, `card_research`,
`batch_notify` and `text_expiry`), slice 2: the case library, the decisions
lane, guesses and scoring, the sitting, and shadow-mode autonomy (see "Slice 2"
below), and slice 3: the shared layer and the seed interview (see "Shared layer"
below). `watch_refresh` and `store_check` are not built yet; their jobs report
`not_built`.

## Files and where they live

| What | Path | In the repo? |
|---|---|---|
| Example config | `configs/comms/comms.example.yaml` | yes, made-up values |
| Your config | `${EOS_PROFILE_ROOT:-$HOME/.config/eos/profiles}/<profile>/comms.yaml` | never |
| Store | `${EOS_COMMS_STATE_ROOT:-$HOME/.local/share/eos/comms}/<profile>/comms.sqlite3` | never |
| Job skills | `configs/comms/skills/<skill>/SKILL.md` | yes |
| Shared root | `${EOS_SHARED_KNOWLEDGE_ROOT:-$HOME/.local/share/eos/shared-knowledge}/<category>/<slug>.md` | never |

`eos-comms validate` refuses a config inside the EOS checkout, and the store
refuses a path inside it.

## Commands

```bash
scripts/eos-comms --profile work validate
scripts/eos-comms --profile work run sync --dry     # shows the plan, launches nothing
scripts/eos-comms --profile work run text_expiry
scripts/eos-comms --profile work run pre_batch      # sync, triage, card_research, then batch_notify
scripts/eos-comms --profile work status             # last run per job, notes for partial/failed runs, caps used today
scripts/eos-comms --profile work install            # one launchd (macOS) or systemd timer (Linux) entry per schedule
scripts/eos-comms --profile work uninstall
scripts/eos-comms --profile work backup [--dest DIR]
scripts/eos-comms --profile work reindex [--kb PATH]   # rebuild the case index from the KB
scripts/eos-comms --profile work autonomy              # shadow and guess reports (read only)
kb comms pending --profile work
kb comms labels --profile work --last 1
```

`install` with `EOS_SKIP_LAUNCHCTL=1` writes and lints the schedule files
without loading them. launchd has no time zone setting, so batch times are
converted to the machine's zone at install time: re-run `install` after a
daylight saving change. systemd timers carry the zone themselves.

`install` writes the `PATH` and `HOME` of the shell that runs it into every
schedule file, because launchd and systemd start jobs with almost no `PATH` and
the harness wrapper's startup check (`eos doctor`) needs tools such as `tmux`
and `nvim`. Run `install` from a normal terminal, and again after moving tools.

When `sync`, `triage` and `card_research` use `before_batch` and `batch_notify`
uses `batch_times`, they are installed as one `pre_batch` schedule. It starts at
the sync offset (20 minutes before each batch), runs the three jobs in order,
waits for the batch time and then runs `batch_notify`. A violation stops the
sequence; a partial or failed step does not. With any other schedule the jobs
keep their own entries.

### Run statuses

- `ok`, `failed`, `timeout`, `violated` as usual.
- `partial`: a `sync` that did not read every watched conversation. A watched
  conversation counts as read only when its cursor was saved during the run. The
  note lists each skipped id and name with the reason the agent recorded through
  `comms_sync_skip`, or `not read, no reason given`. Exit code 0.
- `skipped_offline`: no connectivity host answered before launch (any one of
  `api.anthropic.com`, `slack.com`, `chatgpt.com` on 443; override with
  `EOS_COMMS_CONNECTIVITY_HOSTS=host:port,...`). No harness, no cap use, no
  retry, exit code 0. A `batch_notify` skipped offline is sent by the next agent
  job that finds the network up, if it is less than
  `delivery.offline_catch_up_hours` (default 3) late; an older one folds into
  the next batch, which is built from all open cards.
- `source_unavailable`: a run that exited cleanly but never had a tool its job
  `requires` (not in the Claude `init` tool list, not returned by a ToolSearch
  call, and never called without an error, for example the Slack connector was
  still `pending`). A tool listed or returned counts as connected even if the
  agent never called it or its calls failed. No cursor moves,
  the run uses no daily cap, nothing is retried now, and the next scheduled slot
  runs again. Exit code 0. A failed, timed-out or violated run keeps that status.
  The third `source_unavailable` run of a job in a row is recorded `failed`
  instead, so a wrong server name or a connector that never connects shows up
  in `status` and counts against the cap.
- `skipped_cap`, `skipped_empty`, `skipped_locked`, `not_built`.

`items_touched` is the number of distinct threads the agent saved through a comms
write tool (`comms_thread_upsert`, `comms_triage_put`, `comms_card_put`,
`comms_guess_put`) that did not return an error, or through the same verbs of
`kb comms ... --args-json '<object>'` in a shell call that did not fail.

### Connectors and MCP servers

- `sources.<name>.server`, `read_tool`, `post_tool` name the MCP server and the
  tools of a source. `jobs.<job>.requires` lists `<source>.read` or
  `<source>.post`; the run context passes the tool names as `required_tools`.
  The skills search once with ToolSearch for a missing tool before they stop.
- Claude runs get `CLAUDE_CODE_MCP_STARTUP_WAIT_MS` and `MCP_TIMEOUT` set to
  `harness.mcp_startup_wait_seconds` (default 60), so the first turn waits for
  connecting servers. Needs Claude Code v2.1.274 or later.
- `jobs.<job>.mcp_servers` lists the only MCP servers a Claude run keeps. Every
  other server name seen in an earlier run's `init` line (kept in
  `comms-mcp-servers.json` next to the store) is blocked for the run through
  `--settings` `deniedMcpServers`. A server added later is blocked from the run
  after the one that first sees it, and the first run after a fresh install
  keeps every server. `--strict-mcp-config` is not used, because
  it drops the claude.ai connectors too. Codex runs get neither option.
- `sync.first_read_days` (default 7): the first sync of a conversation reads
  only this far back. History is not part of a normal sync.
- `sync.reread_max_threads` (default 40) and `sync.reread_max_age_days` (default
  14): the sync and light_check run context lists `open_threads_to_reread`, the
  open or waiting threads (conversation not excluded, active within the age
  limit) whose replies the agent reads again, least recently read first
  (`threads.last_read_at`), at most that many. `reread_limits` repeats both.
- `sync.dm_context_messages` (default 20, 0-200): how many earlier messages of a
  DM the agent reads before it judges a new DM message, so a reply that closes
  the user's own earlier request ("switched it on, please check") is not made
  an ask. 0 turns the read off. The runner passes it in the run context as
  `sync_limits.dm_context_messages` (`SyncConfig.context()`).
- `sources.<name>.workspace_url` is the base of permalinks:
  `<workspace_url>/archives/<channel id>/p<ts without the dot>`, plus
  `?thread_ts=<root ts>&cid=<channel id>` for a reply in a thread.

### Thread identity, replies and cards

- A thread id is `<conversation_id>:<root_ts>`, built by the tool from the
  conversation id and the root ts (the thread parent's ts, never a reply's; a
  16-digit Slack ts gets its dot). `comms_thread_upsert` takes no free-form id:
  a given id that is not canonical is refused with the canonical one named.
- Reply rule. `comms_thread_upsert` takes `reply_by` (`user`, `asker`, `other`),
  `reply_text` (read for the decision, never stored), `handed_over_to`, and for the
  user's own promise `commitment`, `waiting_trigger` and `owner`:

  | Latest reply | Result |
  |---|---|
  | asker says it is fixed or done | closed |
  | user answers | closed or answered |
  | user handed the thread over (anywhere in it, not handed back) | `waiting_on_other`, lane waiting, that person as owner |
  | user's own open promise | waiting, with `waiting_trigger` (what makes it the user's turn) |
  | short "checking" | stays open |

  A state that would reopen a closed thread needs a newer message.
- One open card per thread. `comms_card_put` needs `live_state` (one short line,
  such as "PR 42 merged (checked via gh)" or "state not checked"), `title` (a
  short human summary of the real ask; id-shaped titles are refused), `action`
  (the one thing the user must do, or `nothing now, waiting on <owner>`) and
  `reads` (threads read in full, including the card's own; only thread ids `<conversation>:<ts>` or Slack permalinks, anything else is refused, and the canonical ids are what is stored). `remark` is required
  when the thread has a `maybe_same` link and must name the other thread. It
  takes `replaces` to refresh the open card. It refuses a closed, answered or
  info thread, a second open card, a card on a secondary thread of a matter, and
  "no reply seen" unless the line says what was checked. The body gets `Action:`,
  `Remark:` and `Linked:` lines.
- Matters. `comms_link_put(thread_id, other_id, kind, key, run_id)` links threads
  about one matter. `same_matter`: `thread_id` is the secondary, `other_id` the
  primary where the work is discussed; the secondary's open card closes as
  `merged`; refused when the primary is closed. `maybe_same`: no merge, both cards
  need a `Remark:` naming the other. `none`: unlink. `key` names the evidence:
  `forward:<permalink>`, `permalink:`, `pr:owner/repo#n`, `change_set:`,
  `ticket:` or `link:`. Links live in the `thread_links` table and
  `threads.matter_id`; `comms_threads` rows carry `matter_id`, `waiting_trigger`
  and `links`. The link tool only writes the local store; it is not a post.
- A reply that is also sent to the channel is saved under its `thread_ts`. A reply
  ts passed as root with a `thread_ts` permalink folds an old orphan thread into
  the parent.
- Migration 7 adds `threads.matter_id`, `threads.waiting_trigger`,
  `cards.title`, `cards.action` and `cards.remark`, and repairs waiting threads
  whose lane and state disagree.
- Card status `merged`: a duplicate card closed by the migration below, kept
  apart from `resolved` and `superseded`; `cards.merged_into` names the survivor.
- Migration 6 merges threads that were saved under variant ids into the
  canonical one, records each old id in `thread_aliases` (an old id in a tool
  call is refused with "merged into <canonical>", never silently redirected),
  closes duplicate open cards as `merged`, adds `threads.last_read_at`, scrubs
  stored text with the never-store patterns, and adds a unique index so a thread
  has one open card.
- The never-store filter applies built-in patterns (for example availability and
  leave) on top of configured terms, to card `body_md`, titles and `live_state`.
- `card_research` reads the whole thread and any forwarded original with the
  source's thread tool (job `requires: [chat.read]`). Its run context carries
  `read_limits: {"max_threads": 4, "max_messages": 200}` (config section `card`:
  `read_max_threads` 1-20, `read_max_messages` 1-1000, `refresh_max_per_run` 0-50; the section is optional)
  and `pr_check: {"tool": "gh", "available": <bool>}`: true when
  `gh` is on `PATH` and `gh auth status` succeeds. Comms jobs may run only
  `gh pr view|list|diff|checks|status`, `gh issue view|list` and `gh auth status`; any other `gh` command
  (merge, review, comment, close, edit, api, repo or issue writes), alone or
  chained, marks the run `violated`. `gh auth status -t` is refused (it prints the token). Known limit: indirect forms such as
  `$(command -v gh) ...` are not caught.

### Card reads, refresh and context (migration 8)

- Migration 8 adds `cards.reads_json` (the `reads` list as given) and
  `cards.format_version` (NULL for a card written before versions; the current
  format is 2, `CARD_FORMAT_VERSION`). `comms_card_put` stores both.
- Migration 9 adds `cards.checks_json`. `comms_card_put` takes an optional `checks` list (at most 6) of
  `{what, result}` or `{what, not_checked}`, one line each, filtered like the other card fields. The body gets
  `Checked: <what> - <result>` or `Not checked: <what> (<reason>)` lines when absent.
- Investigation (`comms/investigate.py`) uses the root-owned policy in `/etc/eos/investigation-policy.json`.
  Config `card.investigate_max_calls` controls the budget; `card.investigation_servers` selects policy servers.
  Missing or invalid policy disables investigation and records a one-line run note.
  The run context lists exact read tools, call refs, argument keys and ask-type check text.
  Unlisted tools, extra call arguments and refs that do not match exactly are denied.
  An unreachable server is recorded as a `not_checked` entry, never retried elsewhere.
- After a `card_research` run, `card_reads.unread_card_reads(conn, run_id,
  tool_calls)` compares each card's `reads` with the run's successful
  `slack_read_thread` calls (channel and ts; a thread id, a permalink or a
  merged alias all match). `flag_unread_cards` keeps such a card open but puts
  "Not verified: thread(s) ... were not read in run N" first in its remark and
  last in its body, so an ask is never hidden and the user sees the gap. The
  note names canonical thread ids only. `unread_card_reads(conn, run_id,
  tool_calls, *, read_tools=("slack_read_thread",), window=None)`: with
  `window=(started_at, ended_at)` it checks every card created in the window,
  whatever its run id or status (flagging touches open cards only).
  `unread_resolves(conn, tool_calls, read_tools=("slack_read_thread",))` returns
  the thread ids resolved by a successful `comms_resolve` call without a
  successful read of that thread in the same log.
- `comms_threads(needs_card=true)` leaves out threads of conversations that are
  not watched (they can never get a card, so they would clog the queue and the
  refresh budget) and lists them in `unwatched_open`; nothing closes them.
  It returns new threads first, then threads whose
  open card is stale: `format_version` NULL or below the current one, or thread
  activity newer than the card. Those rows carry `refresh_card_id`; the card job
  rewrites them with `replaces`, or resolves the card when the re-read shows the
  thread is closed. At most `card.refresh_max_per_run` (default 5, 0-50) stale
  cards are returned per run, oldest card first.
- A reply that closes or fulfils the user's own earlier request is not an ask.
  `apply_reply` has no keyword rule for this: a reply from someone else closes
  a waiting thread only with the plain close words ("done", "approved",
  "merged" ...), as before. The fulfil path is agent-only and strict:
  `comms_thread_upsert` takes `fulfils_user_request` (the ts, `<conversation>:<ts>`
  or permalink of the user's earlier message the agent read). The thread is saved
  closed with a `fulfils_user_request` label and never gets a card. It is
  refused when: the stored thread exists and is not `waiting_on_other`, or has a
  waiting trigger (the user's own commitment never auto-closes); the thread has
  an open card (only `comms_resolve` closes a carded ask); the reference is in
  another conversation or newer than the saved message; the message has a
  question mark or any of you, your, kindly, pls, please, need, approve, review,
  sign, fill, send, update, share, confirm, merge, reply, "let me know" (a
  sentence-final "please check", "can you check", "pls check", "please verify"
  or "check now" is removed first); or it is combined with a user reply, a
  handover or a commitment.

### Forwards from channels outside the watch list

- Only the card job reads a forwarded original, and only in a channel or DM the
  user is already a member of. It never joins a channel.
- A Slack channel id (C or G) that is not on the source's `watch` list is not
  stored: `comms_conversation_upsert` refuses it (an existing row is not
  touched), and `comms_thread_upsert`, `comms_card_put` and `comms_link_put`
  refuse a thread whose conversation is not on the list or whose `watch_state`
  is not `watched`. DMs follow `direct_messages` as before. The DM test
  trusts the stored `kind`, so `comms_conversation_upsert` validates it: one of
  `channel`, `private_channel`, `dm`, `group_dm` (Slack `im` becomes `dm`, `mpim`
  or `mpdm` becomes `group_dm`, `public_channel` becomes `channel`); anything
  else is refused, and `dm` on a `C...` channel id is refused. A stored row
  keeps its existing kind, so old data (`im`, `mpim`) still works. The card names the
  forwarded original by permalink in its body; the forwarded text is not stored
  anywhere else.
- A watch entry given by a plain name (not an id) also matches the conversation
  name.

### Investigation access

The card job checks state through policy-listed read tools and read-only `gh`. When a server is not reachable in
the job's environment, the card says "Not checked: <what> (<server> not
reachable)". A call to a write tool or a write ref on these servers makes the run
`violated`. A card that claims a check with no matching successful call in the run
is flagged "Not verified".

Policy format: `configs/comms/investigation-policy.example.json`; top-level keys are profiles.
The owner installs the private file (use group `root` on Linux):
```sh
sudo install -d -o root -g wheel -m 755 /etc/eos
sudo install -o root -g wheel -m 644 <private-file> /etc/eos/investigation-policy.json
```
Remove the installed file to uninstall. File and parents must be root-owned, without group/other writes or symlinks; macOS `/etc` uses its real parent path.

### Backfill

`eos-comms backfill --days N [--conversation ID]... [--max-messages 200] [--yes]` reads history older
than `sync.first_read_days` for watched conversations, through the sync job's agent and skill. Without
`--yes` (or with `--dry-run`) it only prints the plan: conversations, window, estimated runs (5
conversations per run) and today's cap use. It respects the daily cap, the runtime lock and the job
lock, and also holds the sync lock, so no sync runs meanwhile. Each batch is a `runs` row with job
`backfill`. It never moves a live cursor: the agent is told not to save one, and any cursor that
changed is restored and the run is `violated`.

### Token trim

Every claude comms run starts with `--disable-slash-commands` (the job skill is already in the prompt),
`--disallowedTools` (Workflow, Cron*, PublishPlugin, DesignSync, RemoteTrigger, NotebookEdit,
Agent/Task, Skill, WebSearch, WebFetch, worktree tools, Monitor, PushNotification, ScheduleWakeup), and
the plugins from the config's `enabledPlugins` switched off through the one `--settings` argument. The
claude.ai connectors and the KB stay. card_research without `mcp_servers` keeps the chat source servers,
the KB servers named by the other jobs, and `card.investigation_servers`. Measure a run with
`eos-comms token-report <agent_run_id>`.

## Slice 2: cases, guesses, sitting, autonomy

### Case files and where they live

A case is one topic with a table of sub-decisions (what was asked, the call, its
kind, what superseded it). Format: spec section 12. They live in the profile's
knowledge base, never in this repo:

```
<kb root>/projects/comms/cases/<case_id>.md
<kb root>/projects/comms/risks.md
<kb root>/projects/comms/_pending-kb-updates.md
```

The KB root is `EOS_<PROFILE>_KNOWLEDGE_ROOT` (for example
`EOS_WORK_KNOWLEDGE_ROOT`), else `$HOME/<profile>/knowledge`. A root inside the
EOS checkout is refused.

### Unconfirmed and confirmed

`case_extract` (agent, large model, `kb_write: propose`) reads recent threads and
calls `comms_case_propose`. That creates a governance proposal for the case file
and one line in `_pending-kb-updates.md`. Nothing stable is written.

- `unconfirmed`: an open proposal. Usable at once as labelled context on a card
  and in `comms_case_search`. It does not count for patterns, guess scoring or
  the shared layer.
- `confirmed`: you ran `kb review <proposal_id> --decision accepted` and
  `kb promote <proposal_id>` at a terminal. The promoted file is the truth.
- `self_confirmed`: a store-only state, see autonomy below. It never writes the KB.

No comms tool, job or verb reviews or promotes a proposal. Only one open
proposal per case file; a second is refused naming the first.

### Reindex

The index in the store (`case_index`, `subdecision_index`, `risk_index`, case
search text, proposal states) is rebuilt from the markdown and the proposal
files, so it can always be rebuilt. `eos-comms reindex` does it by hand. The
runner reindexes before `triage`, `card_research` and `case_extract`, and
`sitting_prep` starts with it. A missing KB root or a reindex error is a note on
the run, never a failure, and a missing root leaves the index as it was. A bad
case file gets a row in `reindex_errors`; the rest still index.

### Decisions lane

Three lanes now: asks, decisions, waiting, each ranked on its own. A thread goes
in `decisions` when it conflicts with a recorded decision or has none. Triage
passes `conflicts_with` to `comms_triage_put`: `none`, or the id of the latest
sub-decision of the topic (`<case_id>#<n>`). A superseded id is refused and the
error names the latest one. A delegated area with high stakes still enters the
lane and the card names the owner.

### Guesses and scoring

Every decisions item with at least one backing case gets a guess
(`comms_guess_put`; `backing_cases` must exist). Cards show it as "Predicted call
(guess, not a decision)" with the backing cases and a confidence. A guess never
enters a draft, a notification or the batch text; those tools refuse it.
`comms_guess_score` scores a guess automatically when your real reply clearly
matches or contradicts it; unclear ones go to the sitting. `comms_guess_report`
(also in `eos-comms autonomy`) shows agreement per case kind. Counts are always
shown; a percentage appears only from 10 scored guesses. Your own consistency
(how often your later calls did not reverse earlier ones) is shown next to it.

### Sitting

`sitting_prep` (code job, no model) expires items older than
`sitting.expire_unlabelled_days` as `unlabelled` (neither agreement nor
disagreement), resolves items decided elsewhere, adds open case proposals and a
random sample of low-ranked threads, runs the autonomy step, and opens a sitting
when `sitting.trigger_items` are waiting or the oldest is `sitting.max_age_days`
old (at most `max_per_day` sittings and `max_items` items each). The batch
message gets a line `sitting ready: N items`. In chat, `comms_sitting` lists the
items with the exact command for each; `comms_sitting_answer` records answers
for guesses and rank samples. Case confirms are answered at a terminal with
`kb review` and `kb promote`; the sitting resolves them on the next reindex.

### Shadow mode and autonomy

For every proposal the extract agent records whether it would confirm; your
decision is recorded next to it when the proposal is promoted or rejected.
`eos-comms autonomy` prints the per case kind agreement (counts first) and the
active grants. Granting is manual and never automatic, whatever the agreement:

```bash
scripts/eos-comms --profile work autonomy grant <kind>
scripts/eos-comms --profile work autonomy revoke <kind>
```

Both refuse unless stdin is a terminal and you type the kind name again, and
refuse inside any agent job (the runner sets `EOS_COMMS_JOB_RUN=1`). After a
grant, a proposal whose every new kind is granted and which the agent would
confirm becomes `self_confirmed` in the store only. The proposal stays open in
your queue, and a random sample of them enters the sitting. If agreement on the
sample drops below the pre-grant rate the report says so; you revoke. `revoke`
returns open self-confirmations to `unconfirmed`. Self-confirmed never counts as
confirmed for patterns or the shared layer.

### New tools and commands

- Read: `comms_case_search`, `comms_shadow_report`, `comms_guess_report`;
  `comms_sitting` now returns the open sitting.
- Write: `comms_case_propose`, `comms_observation_put`, `comms_guess_score`,
  `comms_sitting_answer`.
- Terminal only: `eos-comms reindex`, `eos-comms autonomy [grant|revoke <kind>]`.
- Skill: `comms-case-extract`; `comms-triage`, `comms-card` and `comms-notify`
  are updated.
- `install` schedules both: an unattended daily `case_extract` (proposals only, it
  never promotes; you review and promote at a terminal) and an hourly
  `sitting_prep` (`schedule.RUNNABLE_JOBS` includes both). You can still run
  either by hand with `eos-comms run <job>`.
- Automatic guess scoring: `comms_threads` and `comms_card` return each thread's
  guesses (id, predicted call, backing cases, confidence, score, scored_by;
  unscored ones are flagged). When `comms-sync` sees your own reply in a thread
  with an unscored guess, it calls `comms_guess_score`: `match` or `contradict`
  only when the reply clearly matches or contradicts the prediction, otherwise
  `unclear`, which goes to your sitting. The score is an `auto_score` label and
  is never changed once set. `comms-card` shows the stored guess and never
  re-puts one; `comms-triage` writes it.
- `comms_label` and `comms_sitting_answer` are chat-only. A scheduled job that
  calls either is marked `violated`.

## Rules the code enforces

- Scheduled jobs post only to `self_channel`. After every agent run the runner
  reads the run's tool calls; a post anywhere else, or any post from a job
  whose rule is `post: none`, marks the run `violated`. The closed
  read-only KB connector tools (definition has `readOnlyHint` true and
  `openWorldHint` false, such as `eos_rules`) count as reads, but only on a server the job keeps that is not a
  source server.
- Message text is stored only after the sensitivity filter. Unsure means the
  whole message is dropped. `threads.filtered_parts` counts the cuts.
- Free text goes through the filter too. A thread `title` that hits a configured
  term is stored as NULL (counted in `filtered_parts`). A card `body_md` that hits
  a term is refused with the category name, so the agent rewrites the card.
- `text_expiry` clears stored text after `text_window_days`: thread text and
  title, card bodies of those threads, and notification bodies older than the
  window. Id, state and permalink stay.
- `self_channel` MUST be the channel id the source uses for your own channel
  (for example `C0TEST0001`). A name is not accepted for matching. Post targets
  come only from this config value (a leading `#` is stripped), never from stored
  rows. `comms_conversation_upsert` marks a row `excluded` only when its id equals
  `self_channel`; a matching name does nothing, and an existing row keeps its
  watch state. Threads whose conversation id equals `self_channel`, or whose
  stored row is `excluded`, are ignored.
- The shell check on agent tool calls is a best-effort deny list (curl, wget, nc,
  ssh, scp, mail, gh other than the read-only commands above, quoted or not, git push, at any path). An
  interpreter such as `python -c` with urllib cannot be caught by a regex. The
  arguments of `kb comms` are data for the local store, so a permalink in them
  is not a network write. This holds only when the whole command is a plain list
  of `kb comms` (the `kb` on `PATH`, never a path to a `kb`) and harmless
  commands (`echo`, `head`, `tail`, `jq`, `wc`, `uniq`, `grep`), joined by `;`,
  `&&`, `||`, `|` or newlines. Command or process substitution, backticks,
  subshells, heredocs, comments, `$'...'` quotes and a `sh -c` wrapper followed
  by more commands get the full check. `/dev/tcp` and `/dev/udp` are network
  writes anywhere in a command.
- Message text leaves the agent only through the comms tools. A file written
  outside the agent's run directory marks the run `violated`: Write, Edit and
  NotebookEdit calls, codex file changes, and shell redirection (`>`, `>>`,
  `&>`, `tee`). Not caught: files written from inside an interpreter or script,
  other writing commands (`cp`, `mv`, `dd`, `sed -i`, `curl -o`), and what the
  harness stores on its own, such as large tool results it saves to its session
  folder.
- Watch entries are `{ id: <conversation id>, name: <readable name> }` (or a bare
  id). Jobs use the id; the name is only for people.
- A thread needs a known conversation: call `comms_conversation_upsert` first.
- `harness.daily_caps` keys must be agents named in `harness.primary` or
  `harness.fallback`, and a job with `harness: fallback` needs `harness.fallback`.
  Every harness an agent job can run on (primary, and fallback when a job may
  fall back or uses it directly) must have a cap.
- Jev is used only with the profile's own key (`TYPESAFE_API_KEY_<PROFILE>`)
  and only for sources with `jev: allowed`.
- A draft or a notification that contains a stored guess is refused.
- Only you grant autonomy, review or promote. After every agent run the runner
  reads the tool calls; `eos-comms autonomy grant|revoke`, `kb review` or `kb
  promote` marks the run `violated`, and so does `kb_propose` or
  `comms_case_propose` (or `kb comms case-propose`) from a job with `kb_write:
  none`. Like the file check, this reads the log; it is not a sandbox.

## Shared layer

A third knowledge root for what is true of you in every profile: how you
reason, how you write, what you are learning. Everything else stays in the
profile it came from.

- **Read.** Every profile's MCP endpoint has one read tool, `shared_profile
  (category?)`. No tool on any endpoint writes the shared root. The server
  refuses to start when the shared root overlaps a profile knowledge root.
- **Allow list.** `shared.allow_list` in the profile's `comms.yaml`. One list,
  both directions: a profile promotes into, and reads from, only its listed
  categories. Anything else is refused with the key. A profile without a
  `comms.yaml` has the shared layer closed.
- **Entry.** Only `kb promote` writes the shared root. Add a `shared_candidate`
  block to a normal `kb propose` input. It stays in the origin KB's own
  proposal queue (`.eos/proposals/`), which no MCP tool reads, until you review
  and promote it. Promote writes `result_content` to the origin KB and the
  sanitised entry to the shared root; if the origin write fails the entry is
  removed. The promoting session must belong to the origin profile, and the
  origin profile is the one whose knowledge root the proposal lives in
  (`EOS_WORK_KNOWLEDGE_ROOT` or `EOS_PERSONAL_KNOWLEDGE_ROOT`); a candidate in
  any other KB is refused. `title`, `applies_when` and `not_applies_when` must
  be single lines.
- **You at a terminal.** Accepting and promoting a shared candidate needs you
  at a terminal: no agent session (an agent marker in the environment refuses)
  and a TTY on stdin and stdout. Rejecting is open to anyone. This guards
  against agents acting through EOS tools; it is not an OS boundary, because a
  local process running as the same user can still write the shared root
  directly.

```yaml
shared_candidate:
  category: reasoning_style            # must be on the origin profile's allow list
  title: Checks a stated constraint before pushing back
  original: "<origin text; stays in the origin KB>"
  sanitised:
    pattern: Verifies the other side's stated constraint in code or docs first.
    applies_when: a design review where a constraint is asserted without a source
    not_applies_when: the constraint already cites a source
    example: Someone said a table could not change; the tests showed it could.
  removed: ["<each name, repo, product or client you removed>"]   # none may remain in the sanitised text
  basis: cases                         # cases | stated
  case_refs: [case-a, case-b]          # confirmed cases only; one topic is one case
  cross_matches: []                    # match ids from `kb shared match`, one case each; same category, confirmed case
  # basis: stated -> claim_ids: [1, 2]  (seed interview answers of the same category)
```

A `cases` candidate needs two or more confirmed cases (`case_index.confirmation
= confirmed`, filled by `eos-comms reindex` from the promoted case files;
`self_confirmed` and `unconfirmed` do not count).

- **Cross-side matching.** `kb shared match <profile-a> <profile-b>` runs only
  at your own terminal: it refuses without a TTY and inside an agent session.
  It prints both sides' observations that are allow-listed and linked to at
  least one confirmed case (`observation_cases`) and records the pairs you
  mark (`--pair A12:B7`, or typed in). Labels are
  `A<observation id>` and `B<observation id>`, not list positions, so a pair
  given after the lists changed cannot pair a different observation. Each
  side stores the match id and the other profile's name, never the other
  side's text. It is not an MCP tool or a `kb comms` verb. `comms_status`
  shows `cross_side_match` when a match is due, and a batch with cards carries
  one line about it.
- **Seed interview.** The chat skill `configs/comms/skills/comms-seed-interview`
  asks one structured interview per allow-listed category and stores each
  answer with `comms_seed_record` as `stated`. Mining later adds `observed`
  support or a contradiction with `comms_claim_evidence` (confirmed case
  only). A contradiction is queued for the sitting and shown by
  `comms_seed_claims`. No tool or command resolves, edits or deletes a claim
  or a contradiction.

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
