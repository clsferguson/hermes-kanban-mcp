# Task creation

How to file work so the right agent can pick it up. Tools: `kanban_create`,
`kanban_create_task`, `kanban_edit`, `kanban_move`, `kanban_specify`.

## Two creation tools

| Tool | Use when |
| --- | --- |
| `kanban_create` | "Just file it": lands in **Triage**, no assignee, cannot dispatch. The safest default; enable it without allowing work. |
| `kanban_create_task` | Full options: `assignee`, `parents`, `workspace_kind`/`workspace_path`, `skills`, `priority`, `tenant`, model/provider/reasoning overrides, `goal_mode`, `goal_max_turns`, `max_runtime_seconds`, `project_id`, `idempotency_key`. An assigned, ungated task lands in **ready** and a dispatcher can spawn a worker immediately. |

Triage tasks are not dispatched: a specifier/orchestrator (or a human) fleshes them out
(`kanban_specify`, auxiliary LLM) and routes them (`kanban_move` to todo/ready, or
`kanban_assign`).

## Priority and parked work

Use -10 to +10 as a dashboard-compatible convention. Reserve +10 for critical
work, use +8 or +9 for high-priority work, 0 for ordinary work, and negative
values for backlog. Compare against the existing queue before choosing priority.
The API continues to accept legacy integer priorities. Priority neither releases
dependencies nor preempts running work.

For work that needs a deliberate timing decision, leave the card unassigned and
record the decision owner, prerequisites and release criteria. Request
`initial_status="blocked"` on compatible Hermes. This server refuses unsupported
create fields before creating a card when it detects the missing capability.
Read back the state with `kanban_show`. If a successful call returns an
unassigned, unclaimed ready card, use `kanban_block(task_id, reason=...)` and
verify that the card is blocked. If blocking fails, report the actual state
and keep it unassigned. A low priority is insufficient to hold work.

## Edit later, narrowly

`kanban_edit` changes content and settings (title, body, priority, model/reasoning
overrides). It never changes status or assignee; those have their own tools
(`kanban_move`, `kanban_assign`).

## Retry-safe creation

Pass `idempotency_key` (for example `nightly-ops-2026-12-25`): if a non-archived task with
that key exists, its id is returned instead of creating a duplicate. Use it for anything
that can be retried — cron jobs, automation, and calls whose outcome is unknown.

## Verify after creating

`kanban_show(task_id)` and check `status`, `assignee` and parent links before assuming the task will run. A task with open parents waits
in `todo`; the dispatcher promotes it when every parent is done/archived.

## Common error modes

- Empty title → tool error.
- Assignee that is not a configured profile → the task stays `ready` with a
  `skipped_nonspawnable` event; check `kanban_assignees` / `kanban_list_profiles` first.
- The create fields `initial_status`, `completion_contract`, `max_retries` and
  `branch_name` require compatible Hermes support. Read any tool error and verify
  the stored state after a successful create.
