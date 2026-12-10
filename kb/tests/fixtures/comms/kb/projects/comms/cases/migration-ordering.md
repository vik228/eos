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
| 3 | 2026-05-20 | One migration per PR, with exceptions? | yes / no / paired | allow paired create+backfill | scope_clarified | 2026-05-20 | |

## Quotes
- 2026-05-20, https://example.slack.com/archives/C0TEST0001/p1: "pair them when the backfill cannot run without the table"

## Scope
Applies when a schema change needs a data backfill. Does not apply to index-only changes.

## Linked risk items
- risks.md#cache-layer-drift
