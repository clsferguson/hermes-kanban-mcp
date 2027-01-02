# Safe state changes

Read the current task and dependency graph first using `kanban_show`. Every status
verb has a specific meaning and some can stop workers or release dependents.

| Tool | Intended starting state / effect |
| --- | --- |
| `kanban_unblock` | Blocked or Scheduled; may return to ready/todo/review. |
| `kanban_block`, `kanban_request_review` | Ready; refuse running work. |
| `kanban_schedule` | Todo, ready or blocked; deliberate wait on time/event. |
| `kanban_move` | Targets triage/todo/ready; refuses running, review, done and archived. |
| `kanban_reopen_review` | Review; changes-requested verdict. |
| `kanban_reopen` | Done/archived; re-gates dependents and may stop workers. |
| `kanban_complete` | Outcome decision from an eligible state (not Triage); can override an active claim and release children. |
| `kanban_archive` | Preserve history while removing from board; can affect dependencies. |
| `kanban_delete` | Permanent deletion; prefer archive if preservation is wanted. |
| `kanban_reclaim`, `kanban_terminate_run` | Stop a running worker and return work to queue; the stopped run does not resume. |

An authorized operator can reclaim before rerouting a running task. Never use it
as a worker-side pause. Scheduled is for planned waits, Blocked for genuine
impediments or decisions; dependencies are for automatic release when satisfied.
Do not change a task simply to reduce board clutter or manufacture progress.

`kanban_bulk_update` is not atomic. It can bypass per-verb guards in ordinary typed
mode unless strict bulk policy is enabled. Discovery mode enforces the disabled-verb
policy for bulk calls. Prefer the narrowest permitted tool, and never route around
a disabled capability with bulk updates, another API, direct database edits or
an agent handoff. Verify each write and each result after a bulk action. Status
may change between the pre-read and write; if it did, re-read and reassess.

### Timed versus event holds

Use the defined `until` field on `kanban_schedule` for a future ISO 8601 time with explicit timezone. Read back `scheduled_until` and assignee. Without until, Scheduled normally waits for an explicit unblock. Never substitute Ready, a Triage card, or an extra client automation for a timed hold.
