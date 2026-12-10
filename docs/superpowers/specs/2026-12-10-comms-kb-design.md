# EOS Comms KB - design spec

Date: 2026-12-10. Status: design locked with the owner, not built.
Target repo: EOS. Code read for this spec: `main` at `715b767`.

This is the generic design. Every name, channel and thread in it is made up. A real installation
configures it through its own local `comms.yaml`, which never enters this repo.

Decision ids in brackets, for example [Q14a] or [B2], point to the owner's discussion registers. An
implementer does not need those registers; the spec is complete without them. Lines marked "default"
were decided by the design agent because they followed from an owner decision; the owner was told and
can overturn them.

---

## 1. What this is

A user gets many messages at work: asks, reviews, design threads. Some need a reply, some need a
decision, most need nothing. The Comms KB is a set of scheduled jobs that:

1. read the user's message sources through an agent that already has access to them,
2. sort what matters into three lanes,
3. research each item and write a short card with pointers,
4. tell the user in batches, and at once when something is urgent,
5. learn the user's judgment over time from cases the user confirms.

It never replies for the user. It drafts; the user approves.

### Worked example

Asha tags the user in `#platform` at 15:10: "Can you review PR 42? I think the migration order is
wrong."

- The 15:30 light check sees a direct mention. It is not urgent (nobody is blocked today).
- At 18:00 the batch job sends one message to the user's own channel:
  "3 pending. Asks: PR 42 review (Asha, 3h). Decisions: 1. Waiting on others: 1."
- The user opens a chat with the KB MCP connected and says "show pending".
- The chat lists the cards. The PR 42 card says who asked, what for, links to the PR and the thread,
  the two files that touch the migration order, and one earlier case where the user ruled on migration
  order. It also shows a labelled guess: "Predicted call: ask for the order to be reversed (based on
  case `migration-ordering`, sub-decision 3)".
- The user says "draft a reply: order is fine, but add a rollback step". The chat drafts it. The user
  edits one line and approves. The edit is stored as a label.

### A case that must not happen

The agent finds a design thread, predicts the user's call, and posts it. The team starts building on
a guess. This spec prevents it three ways: scheduled jobs cannot post anywhere except the user's own
channel, a prediction never enters a draft, and a draft is sent only after the user approves it.

---

## 2. Non-goals

- No automatic replies, approvals, merges or reactions. [Q1, Q17]
- No reading of alert or bot channels. A separate watch tool owns those. [Q5]
- No vector database and no graph database at the start. [B1a]
- No training of a personal model on the user's data. Kept as a future direction (section 20).
- No new chat UI. Review happens in any chat client that has the KB MCP connected. [B2]
- Mechanism is not configurable. Lanes, the unconfirmed tier and shadow mode are fixed. Only what
  differs per person is config (section 5).

---

## 3. Words used in this spec

| Word | Meaning |
|---|---|
| Source | Where messages come from. Reached through the tools an agent profile already has. |
| Thread | One conversation unit from a source, with a state (open ask, answered, waiting). |
| Lane | One of three lists: `asks`, `decisions`, `waiting`. [Q7a] |
| Card | What the user sees for one item: who, what, context, pointers, stakes, guess. |
| Case | A topic with a table of sub-decisions, built from the user's past calls. [Q14a] |
| Risk item | A decision nobody re-made (drift). Lives outside the case library. [Q14c] |
| Observation | A pattern seen in exactly one case. Not yet a pattern. [Q22] |
| Pattern | Something seen in two or more confirmed cases. |
| Label | The user's correction or confirmation of something the agent judged. |
| Guess | The agent's predicted call for an item, scored later against the real call. [Q26] |
| Batch | The message sent to the user at fixed times with what is pending. [B3] |
| Sitting | A short review of items that need labels or confirmation. Triggered by count. [Q28] |
| Shared layer | A third knowledge root, readable from every profile, holding only allow-listed patterns. [Q20] |

---

## 4. Architecture

Three places hold things. Each has one job.

```
                 +------------------+        +---------------------------+
 sources  -----> |  scheduled jobs  | -----> |  local store (SQLite)     |
 (via agent      |  (agent or code) |        |  threads, cards, labels,  |
  profile tools) +------------------+        |  guesses, observations,   |
                          |                  |  case index, run ledger   |
                          | kb propose       +---------------------------+
                          v                               ^
                 +------------------+                     | comms_* MCP tools
                 |  knowledge base  | <-------------------+
                 |  (markdown)      |        +---------------------------+
                 |  cases, risks,   | <----- |  chat session (user)      |
                 |  patterns        |        |  review, label, draft     |
                 +------------------+        +---------------------------+
```

- **Knowledge base (markdown).** Curated things that change slowly and pass the user's review: cases,
  the risk list, patterns. Uses the existing propose, review, promote flow. A pending proposal is the
  "unconfirmed" state; a promoted file is "confirmed". No new mechanism. [B1a, Q14f]
- **Local store (SQLite).** High-volume working state. Lives outside the KB and outside any git
  repo. Default path: `${EOS_COMMS_STATE_ROOT:-$HOME/.local/share/eos/comms}/<profile>/comms.sqlite3`.
  Follow the path-resolution style of `state_directory` in `kb/src/eos_kb/storage.py:37`.
- **Config (YAML).** Everything personal. Lives outside the repo (section 5).

Rule: agents never open the SQLite file. They call tools (section 8). This keeps the schema free to
change without rewriting job skills.

Profiles stay isolated. Each profile has its own store and its own config. The only cross-profile
path is the shared layer (section 17).

---

## 5. Configuration

One file per profile: `${EOS_PROFILE_ROOT:-$HOME/.config/eos/profiles}/<profile>/comms.yaml`.
The repo ships `configs/comms/comms.example.yaml` with made-up values only.

```yaml
version: 1
profile: work

self_channel: "self-dm"            # the only place a scheduled job may post

sources:
  chat:
    kind: connector                # "whatever tools the agent profile has"
    watch: ["platform", "data", "infra"]     # allow list, never "everything"
    direct_messages: filtered      # none | filtered
  email:
    kind: connector
    mode: trigger_only             # an email only points to the real item [Q16]

filters:
  never_store:                     # categories; terms are the user's own
    - leave
    - compensation
    - performance_of_person
    - role_change_of_person
    - health
    - family
    - personal_finance
  on_unsure: drop_message          # fail closed

text_window_days: 90               # after this only id and state remain [B1b]

lanes:
  urgent_judge: agent              # what counts as urgent is judged, then labelled

delivery:
  batch_times: ["10:00", "14:00", "18:00"]
  timezone: "Asia/Kolkata"
  empty_batch: skip

sitting:
  trigger_items: 20
  max_age_days: 7
  max_items: 20
  max_per_day: 1
  expire_unlabelled_days: 21
  cross_side_trigger_observations: 5
  cross_side_max_days: 30

shared:
  allow_list: [reasoning_style, communication_style, learning_interests, technical_skills]

harness:
  primary:  { agent: claude, small: "<small-model>", mid: "<mid-model>", large: "<large-model>" }
  fallback: { agent: codex }
  daily_caps: { claude: 200, codex: 20 }      # runs per day; tune on real numbers

jobs:
  sync:           { schedule: "before_batch", runner: agent, size: small, skill: comms-sync }
  light_check:    { schedule: "every 30m",    runner: agent, size: small, skill: comms-light-check }
  triage:         { schedule: "before_batch", runner: agent, size: small, skill: comms-triage }
  card_research:  { schedule: "before_batch", runner: agent, size: mid,   skill: comms-card }
  batch_notify:   { schedule: "batch_times",  runner: agent, size: small, skill: comms-notify }
  case_extract:   { schedule: "daily 02:00",  runner: agent, size: large, skill: comms-case-extract }
  watch_refresh:  { schedule: "weekly",       runner: agent, size: small, skill: comms-watch-refresh }
  sitting_prep:   { schedule: "hourly",       runner: code }
  text_expiry:    { schedule: "daily 03:00",  runner: code }
  store_check:    { schedule: "daily 03:30",  runner: agent, size: small, skill: comms-store-check,
                    harness: fallback }
```

Validation: a config that names an unknown job, lane, size or filter category fails at load with the
exact key. No silent defaults for anything in `filters` or `self_channel`.

What is config and what is not:

- Config: sources, watch list, filter categories and their terms, times, thresholds, models, caps,
  paths, the shared allow list.
- Fixed: the three lanes, the unconfirmed tier, shadow-mode rules, "never post except self channel",
  "prediction never enters a draft".

---

## 6. Jobs

A job is: schedule + runner + (for agent jobs) agent, model size and skill + inputs + outputs +
limits. [B1d, job shape]

### 6.1 Runner

New script `scripts/eos-comms` (Python, like `scripts/render-chat-targets`), with subcommands:

```
eos-comms validate            # load and check comms.yaml
eos-comms install             # write and load one schedule entry per job
eos-comms run <job> [--dry]   # run one job now
eos-comms status              # last run per job, caps used today
eos-comms uninstall
```

- **Schedule install.** Follow `scripts/install-kb-audit` and
  `configs/launchd/com.vikas.eos-kb-audit.plist.in`: render a template per job, lint it, load it.
  Add a systemd user-timer template for Linux. Symbolic schedules (`before_batch`, `batch_times`)
  resolve from `delivery.batch_times`; `before_batch` means 20 minutes earlier.
- **Agent jobs.** Reuse the command builder in `kb/src/eos_kb/remote_agents.py:179`
  (`_build_agent_command`) so the per-profile wrappers, the pinned Codex home and the allowed-agent
  table (`ALLOWED_AGENTS_BY_PROFILE`, line 21) keep applying. Each run is a named session, so the
  chat can later continue it with `agent_followup`. Record the run id on every card the run writes.
- **Code jobs.** Plain Python in `kb/src/eos_kb/comms/`. No model call. Cursor handling, dedupe,
  state changes, expiry and the batch message text are code, never an agent. This is where most
  tokens are saved. [B5]
- **Limits per job.** `post: self_channel_only | none`, `kb_write: propose | none`, a wall-clock
  timeout, and the daily cap of its harness. The skill repeats the posting rule in words; the runner
  also checks the run's tool-call log afterwards and marks the run `violated` if a post went anywhere
  else.
- **Fallback.** When the primary harness is at its cap or fails with a rate-limit error, a job with a
  fallback runs there. A job without one waits for the next slot. No job retries more than once.
- **Run ledger.** Every run writes a row: job, harness, model, start, end, exit, token counts when
  the harness reports them, items touched. `eos-comms status` reads it. After two weeks of use the
  split between harnesses is re-tuned from these rows, not from guesses.
- **Sleep.** On macOS a job that needs more than a few minutes holds `caffeinate`. A run that
  overlaps a system sleep is marked failed, not partial.

### 6.2 Job list

| Job | Runner | Reads | Writes | Posts |
|---|---|---|---|---|
| `sync` | agent, small | sources, cursors | threads, cursors | no |
| `light_check` | agent, small | direct mentions and DMs only | threads, urgent flag | self channel, only when urgent |
| `triage` | agent, small + Jev first pass | threads, case index | lane, stakes, guess | no |
| `card_research` | agent, mid (large when stakes are high) | thread, linked items, cases | card | no |
| `batch_notify` | agent, small | lanes | notification row | self channel |
| `case_extract` | agent, large | threads in window, existing cases | `kb propose` items, observations | no |
| `watch_refresh` | agent, small | source membership and activity | adds applied, removals proposed [Q12] | no |
| `sitting_prep` | code | labels due, guesses unclear | sitting queue | no |
| `text_expiry` | code | threads past the window | clears text, keeps id and state | no |
| `store_check` | agent, small, fallback harness | store, case files | consistency report | no |

`sync` is incremental: one cursor per conversation, stored after each conversation, so a failed run
loses at most one conversation's progress.

---

## 7. Store schema

SQLite, one file per profile. Create with a `schema_version` table and forward-only migrations.

```
conversations(id PK, source, name, kind, cursor, last_synced_at, watch_state)
threads(id PK, conversation_id, root_ts, permalink, state, lane, urgent,
        stakes_level, stakes_reason, owner, last_activity_at,
        text, text_expires_at, filtered_parts INTEGER)
cards(id PK, thread_id, run_id, created_at, body_md, pointers_json, status)
guesses(id PK, thread_id, predicted_call, backing_cases_json, confidence,
        real_call, score, scored_by, scored_at)
labels(id PK, subject_kind, subject_id, kind, value, source, created_at)
observations(id PK, text, category, case_ref, count, first_seen_at, last_seen_at)
case_index(case_id PK, path, topic, people_json, keywords_json,
           confirmation, latest_subdecision_id, updated_at)
subdecision_index(id PK, case_id, question, call, valid_from, superseded_by)
sitting_queue(id PK, kind, subject_id, priority, created_at, expires_at, done_at)
notifications(id PK, kind, sent_at, item_ids_json, channel)
runs(id PK, job, harness, model, started_at, ended_at, exit, tokens_in, tokens_out, note)
shadow(id PK, case_kind, agent_would_confirm, user_decision, decided_at)
```

- `threads.state`: `open_ask | answered | waiting_on_other | closed | info`. A short "checking"
  reply from the user leaves an ask open; "done" or "approved" closes it. The agent's own posts in
  the self channel are excluded from sync.
- `threads.text` holds filtered text only (section 9). `text_expiry` sets it to NULL when
  `text_expires_at` passes. The row, its state and its permalink stay. [B1b]
- `case_index` and `subdecision_index` are derived from the markdown cases and can be rebuilt at any
  time: `eos-comms reindex`. Markdown is the source of truth.
- `labels.source`: `explicit` (user said so), `draft_edit` (diff between a draft and what the user
  approved), `auto_score` (the real reply clearly matched or contradicted a guess).

Backup: `eos-comms backup` writes a dated copy using the SQLite backup API. Labels cost the user's
time; losing them is the expensive failure. Document a restore test.

---

## 8. Tool surface

New MCP tools in `kb/src/eos_kb/mcp_tools.py` (definitions near `TOOL_DEFINITIONS`, line 642; dispatch
in `dispatch_tool`, line 934). Implementation in `kb/src/eos_kb/comms/tools.py`. The same functions
back a CLI: `kb comms <verb>`.

Read tools (annotated read-only):

- `comms_pending(lane?, limit?)` - cards per lane, short form.
- `comms_card(id)` - one full card, with the run id that researched it.
- `comms_case_search(query, limit?)` - index filter, then BM25, then Jev re-rank when available.
- `comms_sitting()` - the current sitting queue, ordered.
- `comms_status()` - last run per job, caps used.

Write tools (annotated local writes):

- `comms_thread_upsert(...)`, `comms_card_put(...)`, `comms_guess_put(...)` - used by jobs.
- `comms_label(subject_kind, subject_id, kind, value)` - used by the chat.
- `comms_draft_record(thread_id, draft, approved_text)` - stores the pair; the diff becomes a
  `draft_edit` label.
- `comms_resolve(card_id, outcome)` - the user cleared an item.

There is no tool that sends a message to anyone but the user. Sending an approved reply is done by
the chat's own source connector after the user says so; the KB server never sends.

Add one line to the MCP server instructions (`kb/src/eos_kb/chat_rules.py`, `SERVER_INSTRUCTIONS`)
only if it still fits in 512 characters: when the user says "pending" or "sitting", call
`comms_pending` or `comms_sitting`.

---

## 9. Sensitivity filter

Runs before anything is written to the store or proposed to the KB. [Q15f, Q15g]

- The filter drops the sensitive part of a message and keeps the rest. It does not drop the whole
  message unless it cannot tell where to cut; then it drops the whole message (fail closed).
- Categories come from `filters.never_store`. Opinions about a named person's performance count as
  sensitive even when the topic is work.
- A bare availability fact ("X is away tomorrow") is treated as `leave` and not stored.
- `threads.filtered_parts` counts how many parts were cut, so the user can audit the filter without
  seeing what was cut.

Worked example. Message: "I am on leave tomorrow, family function. Please look at PR 42, the
migration order looks wrong." Stored: "Asked to look at PR 42; concern: migration order." Count: 1.

### Jev

Jev (`kb/src/eos_kb/jev.py`) is an external API. Use it only when the profile has its own key.

- Required change: for comms calls, do not use the generic fallback in `_api_key`
  (`jev.py:51`, `os.environ.get("TYPESAFE_API_KEY")`). A profile without its own key gets no Jev and
  falls back to BM25. Otherwise one profile's content can leave on another profile's account.
- Whether filtered message text may be sent to Jev is a per-installation choice:
  `sources.*.jev: allowed | never` in config, default `never`.

---

## 10. Lanes and ranking

Three lanes, each ranked on its own. One merged score was rejected: fifteen explicit review asks would
bury the one design thread that matters. [Q7a]

- **asks** - someone is waiting on the user. Rank: is someone blocked, age, author and role.
- **decisions** - a discussion that conflicts with a recorded decision, or has no decision at all.
  Rank: stakes. [Q7b]
- **waiting** - the user asked someone else. Rank: days waiting, and whether the user's own work is
  blocked.

Stakes are judged by the agent and stored with a one-line reason that covers two things: how hard it
is to undo, and how much breaks if it is wrong. A config value that is trivial to change can still be
high stakes. The user's labels correct the judgment. [Q7c]

Rules for the decisions lane:

- Compare against the latest sub-decision of a topic, found through `subdecision_index` where
  `superseded_by IS NULL`. Never an earlier one.
- A thread in an area the user delegated still enters the lane when stakes are high. The card names
  the area's owner. [Q7d]
- A sample of threads ranked low goes into the sitting, because a low-ranked miss is otherwise never
  seen and never labelled.

Urgent: `light_check` flags a thread urgent when someone is blocked on the user now, or stakes are
high and the thread is moving. An urgent item is sent to the self channel at once as one short
message. "Was this really urgent" is a label. [B4]

---

## 11. Card

```
[asks] PR 42 review - Asha, #platform, 3h ago
Ask: review PR 42; concern is the migration order.
Context: PR 42 adds two migrations; 0007 creates the table 0006 reads.
Pointers:
  - thread: <permalink>
  - PR: <link>, files `migrations/0006_*.py`, `migrations/0007_*.py`
  - case: migration-ordering, sub-decision 3 (latest)
Stakes: medium - easy to revert before release, blocks one person.
Predicted call (guess, not a decision): ask for the order to be reversed.
  Based on: migration-ordering #3. Confidence 0.6.
Researched by run: 20261210-1740-comms-card-ab12
```

- The prediction is always labelled as a guess and names its backing cases. It never appears in a
  draft reply. [Q26]
- Research depth has a budget per card: follow links one hop (the PR, the ticket, the doc), plus
  `comms_case_search`. No open-ended exploration.
- Email items: the email is only the trigger. The card is built from the real item it points to.
  [Q16]

---

## 12. Cases, risks and patterns in the KB

Layout in the profile's KB:

```
projects/comms/00-index.md
projects/comms/_pending-kb-updates.md
projects/comms/cases/<topic-slug>.md
projects/comms/risks.md
projects/comms/patterns.md
```

A case file is one topic with a table of sub-decisions. [Q14a]

```markdown
---
title: Migration ordering
type: Note
case_id: migration-ordering
people: ["Asha", "Ravi"]
keywords: ["migration", "order", "rollback"]
allow_list_category: null
---
# Migration ordering

## Sub-decisions
| id | date | question | options | call | kind | valid_from | superseded_by |
|----|------|----------|---------|------|------|------------|---------------|
| 1 | 2026-03-02 | One migration per PR? | yes / no | yes | explicit | 2026-03-02 | 3 |
| 2 | 2026-04-11 | Who owns rollback scripts? | author / reviewer | author | delegated | 2026-04-11 | |
| 3 | 2026-05-20 | One migration per PR, with exceptions? | ... | allow paired create+backfill | scope_clarified | 2026-05-20 | |

## Quotes
- 2026-05-20, <permalink>: "pair them when the backfill cannot run without the table"
  (short, verbatim, in the original language, with a one-line gloss when it is not English)

## Scope
Applies when ... Does not apply when ...

## Linked risk items
- risks.md#cache-layer-drift
```

- `kind` is one of `explicit`, `delegated`, `accepted_other_view`, `scope_clarified`, `reversed`.
  Use `reversed` only when the user says the earlier call was wrong. A later call that covers a
  different thing is `scope_clarified`. The pilot showed an agent mislabels this; do not infer it.
- Cases where the user accepted someone else's view are included. [Q14b]
- A claim about cause and effect that no source proves carries the word UNVERIFIED in the case.
- For counting patterns, one topic is one case, however many sub-decisions repeat the pattern. [Q22]

Risk list (`risks.md`): a drift item is a decision that nobody re-made. It is not a case. When the
user later states a call or reasoning with a source, that part becomes a sub-decision in a case and
the two link to each other. Nothing is moved. [Q14c]

Confirmation states:

- `unconfirmed` - `case_extract` queued it with `kb propose`. Usable at once as labelled context on a
  card. Does not count for pattern count, guess scoring or shared candidates.
- `confirmed` - the user promoted it.
- `self_confirmed` - promoted by the agent under earned autonomy (section 14).

---

## 13. Guesses, labels and scoring

- Every item in the decisions lane gets a guess when at least one case backs it.
- Scoring is automatic when the user's real reply in the thread clearly matches or contradicts the
  guess (`scored_by = auto`). Unclear ones go to the sitting.
- Accuracy is reported against the user's own consistency, not against 100 percent. People do not
  make the same call twice in every similar case. Report agreement per case kind with the count, and
  do not hide small counts behind a percentage.
- Three label sources, cheapest first: `draft_edit` (free, comes from normal work), `auto_score`,
  `explicit` (the sitting).

---

## 14. Shadow-mode autonomy

The agent may earn the right to confirm cases itself, per case kind. [Q27]

1. For every unconfirmed case the agent records in `shadow` whether it would confirm.
2. The user's decision in the sitting is recorded next to it.
3. `eos-comms autonomy` reports agreement per case kind. Granting is a manual command by the user:
   `eos-comms autonomy grant <case_kind>`. There is no automatic grant.
4. After a grant, a random sample of self-confirmed cases still enters the sitting. If agreement on
   the sample drops, `eos-comms autonomy` says so and the user revokes.
5. Entry into the shared layer always needs the user's review, with or without autonomy.

The same label and shadow mechanism trains "what is relevant" for delegated areas and "what is
urgent". Do not build a second mechanism.

---

## 15. Sitting

A sitting is label and confirm work. It is not the same as the batch. [Q28]

- Triggers: `trigger_items` waiting, or the oldest item is `max_age_days` old.
- At most `max_per_day` sitting, at most `max_items` items each.
- Order: case confirms that would complete a pattern, then the low-ranked sample, then unclear
  guesses, then the rest oldest first.
- An item not labelled within `expire_unlabelled_days` expires as `unlabelled`. It counts neither as
  agreement nor as disagreement. A skipped item must never look like approval.
- `sitting_prep` (code) fills `sitting_queue`. The next batch message says "sitting ready: N items".
  The user runs it in chat with `comms_sitting`.
- Cross-side matching is a separate sitting (section 17).

---

## 16. Delivery and review

- Batches at `delivery.batch_times`. The message is short: a count per lane and one line per item.
  Full cards open in chat. An empty batch sends nothing. [B3]
- Urgent items go at once (section 10).
- The only place any scheduled job may post is `self_channel`. This is the single exception to "jobs
  never post". [B2]
- Review: the user opens a chat that has the KB MCP connected. `comms_pending` lists cards,
  `comms_card` opens one. For deeper work the chat continues the session that researched the card,
  using the existing `agent_followup` tool with the card's run id.
- Replies: the chat drafts, the user edits and approves, the chat sends through its own connector,
  then calls `comms_draft_record` and `comms_resolve`. Default reply language and tone are part of
  the user's agent profile, not of this spec.

---

## 17. Shared layer

Some of what is learned about the user is general: how they reason, how they write, what they are
learning. It is useful to every profile. Most of it is not general and must stay where it came from.
[Q18-Q25]

- Three layers: profile-only (work), profile-only (personal), shared.
- Shared is a third knowledge root, default `${EOS_SHARED_KNOWLEDGE_ROOT:-$HOME/.local/share/eos/shared-knowledge}`,
  served read-only on every profile's MCP endpoint. Add it next to `kb_roots` in
  `kb/src/eos_kb/mcp_server.py:75` as a separate, read-only root with its own tool
  `shared_profile(category?)`. No write tool exists for it on any endpoint.
- Entry is by allow list only (`shared.allow_list`). Anything not in a listed category stays out.
  One list, both directions.
- A shared entry carries: the pattern, its scope (when it applies, when it does not), and a
  sanitised example with names, repos, products and clients removed. The evidence stays in the
  origin KB.
- A pattern becomes a shared candidate only when two or more confirmed cases back it.
- Flow: the agent adds an optional `shared_candidate` block to a normal proposal in the origin KB's
  own queue. The block shows the original next to the sanitised draft and lists what was removed. The
  user reviews once; promote writes the decision to the origin KB and the sanitised entry to shared.
  An un-reviewed draft never sits anywhere the other profile can read.
- Cross-side counting: an agent on one side cannot see the other side. Single-case observations stay
  in their own store. A local command, `kb shared match`, run by the user at a terminal, prints both
  sides' observation lists side by side and lets the user mark matches. No agent session ever reads
  both. It is offered when either side has `cross_side_trigger_observations` new observations, or
  after `cross_side_max_days`.
- Seed interview: skill `comms-seed-interview`, run once per allow-list category in a chat. Answers
  are stored as `stated`. Mining later adds `observed` support or a contradiction. A contradiction is
  shown to the user and never resolved by the agent. Interview answers still pass the allow list.

Worked example of sanitising (made up). Origin (work): "In the billing-export review with Ravi, he
checked the claim 'the invoice table cannot take a new column' against the migration tests before
pushing back." Shared: "Pattern: verifies the other side's stated constraint in code or docs before
pushing back. Scope: design reviews where a constraint is asserted without a source. Example: in a
design review someone said a table could not change; he read the tests, found it could, then pushed
back."

---

## 18. Retrieval

1. Filter by `case_index` fields (people, keywords, confirmation, latest sub-decision).
2. BM25 through the existing retrieval (`kb/src/eos_kb/retrieval.py:443` `search`, `:651` `context`).
3. Jev re-rank (`kb/src/eos_kb/jev_retrieval.py:221` `rerank_results`) when the profile has a key and
   config allows it.

Cards are summary-first: a short card per case; the full case is read only when needed. Thread state
is precomputed in the store so a job does not re-read a thread to know whether an ask is open.

Add a vector index only after the low-ranked sample shows, with counts, that steps 1-3 miss cases a
user would have matched.

---

## 19. Harness split

- No agent where code does the job.
- The harness with the larger account is primary for everything that reads sources or needs
  judgment. Size per job: small for sync, light check and notify; mid for card research; large only
  for case extraction and high-stakes cards.
- The harness with the smaller account is primary for small, rare, store-side jobs, and the fallback
  for source-facing jobs when the primary is at its cap.
- All of it is config (`harness`, per-job `size` and `harness`). Rebalance from the run ledger.

---

## 20. Future direction, not in this build

Training a small local model on the user's own confirmed cases and approved replies (adapter
fine-tuning) is a later option. It needs the confirmed, labelled data this system produces, so
nothing here blocks it. Keep labels and approved drafts exportable as JSONL: `eos-comms export`.

---

## 21. Open-source guard

- Fixtures are synthetic. No real message, name, channel id or permalink in the repo.
- Extend `tests/test_open_source_config.sh` (pattern at line 16): scan `configs/comms/`,
  `kb/src/eos_kb/comms/`, `kb/tests/fixtures/comms/` and the comms skills for the existing private
  pattern, and fail on any Slack-style id (`[CDGU][A-Z0-9]{8,}`) or workspace permalink outside a
  fixtures allow list of clearly fake ids.
- `comms.yaml`, the store and backups are never under the repo. `eos-comms validate` refuses a config
  path inside `EOS_ROOT`.

---

## 22. Slices

Build in this order. Each slice ends with something the user can run.

**Slice 0 - two checks before any code (one hour).**
- A scheduled, unattended run of the primary harness can read one channel through its connector and
  write a file. If it cannot, stop and report; the ingestion design depends on it.
- The same for the fallback harness. If it cannot read the source, it stays store-side only.

**Slice 1 - pipeline and two lanes.**
Config loader and validation, store and migrations, tool surface, runner and schedule install,
`sync`, `light_check`, `triage` for `asks` and `waiting`, `card_research`, `batch_notify`,
`text_expiry`, run ledger, backup. Acceptance: with synthetic fixtures, a tag becomes a card in the
asks lane, appears in the next batch message, opens through `comms_pending`, and a draft edit is
stored as a label.

**Slice 2 - case library and the decisions lane.**
Case file format and validator, `reindex`, `case_extract`, `comms_case_search`, risk list,
observations, guesses and auto-scoring, the decisions lane, sitting, shadow table and
`eos-comms autonomy`. Acceptance: a synthetic thread that conflicts with the latest sub-decision of a
fixture case lands in the decisions lane with a guess; an earlier, superseded sub-decision does not
trigger a conflict.

**Slice 3 - shared layer and seed interview.**
Shared root and `shared_profile`, the `shared_candidate` proposal block, promote to two targets,
`kb shared match`, `comms-seed-interview`. Acceptance: a proposal with a shared candidate promotes to
both roots; an entry outside the allow list is refused; no tool on either endpoint can write to the
shared root; an unreviewed candidate is not readable from the other profile.

Slice 3 opens the first cross-profile path in EOS. It gets a separate review focused on isolation.

---

## 23. Tests

Unit (pytest, `kb/tests/test_comms_*.py`):

- Config: unknown key, missing `self_channel`, config path inside the repo - each fails with the key.
- Filter: cuts the sensitive part, keeps the work part; unsure -> whole message dropped;
  performance opinion about a named person is cut; `filtered_parts` is right.
- Store: migrations forward-only; cursor saved per conversation; `text_expiry` clears text and keeps
  id, state, permalink.
- Lanes: "checking" keeps an ask open, "done" closes it; the agent's own self-channel posts are
  ignored; each lane ranks by its own rule.
- Decisions lane: compares only against `superseded_by IS NULL`.
- Guess: never present in a draft; auto-score only on a clear match or contradiction.
- Sitting: triggers, caps, order, expiry as `unlabelled` (not agreement).
- Pattern count: two sub-decisions in one topic count as one case.
- Shadow: no grant without the command; sample still queued after a grant.
- Shared: allow list enforced; sanitised example required; shared root has no write tool; candidate
  stays in the origin queue until promote.
- Jev: no generic-key fallback for comms; profile without a key uses BM25 only.
- Runner: daily cap, fallback on cap, one retry at most, `violated` when a post went outside the self
  channel, run ledger row written.
- Reindex rebuilds `case_index` byte-for-byte from markdown.

Shell (`tests/test_comms_*.sh`): `eos-comms validate` on the example config; `install` with
`EOS_SKIP_LAUNCHCTL=1` renders valid schedule files; the open-source guard catches a planted id.

Failure-mode tests written up front: two jobs writing the store at once; a run killed mid-sync; a
thread edited after its text expired; a case file with a malformed table; legacy store at an older
schema version.

Run time-dependent tests under both UTC and the user's local zone before calling them green.

---

## 24. Verifying on a real machine

1. `eos-comms validate` passes on the user's `comms.yaml`.
2. `eos-comms run sync --dry` lists the conversations it would read and posts nothing.
3. `eos-comms run sync`, then `kb comms pending` shows threads with states.
4. Tag yourself in a test channel. Within one `light_check` interval the thread is in the store.
5. `eos-comms run batch_notify` sends exactly one message, to the self channel only. Check the run's
   tool log: no other post.
6. In a chat with the KB MCP: "pending" lists the card; open it; ask for a draft; edit and approve;
   `kb comms labels --last 1` shows a `draft_edit` label.
7. `eos-comms status` shows the run ledger and caps.
8. Put a machine to sleep during a long job; the run is marked failed.

---

## 25. Not verified, check during the build

- That an unattended scheduled run of each harness can use its source connector (slice 0).
- The fallback harness's access to the same sources.
- Token counts per run for connector-based sync; the caps in the example config are placeholders.
- Whether the harness exposes token counts to the run ledger.
- The numbers in `sitting` and `delivery` were chosen without data; review after two weeks.
