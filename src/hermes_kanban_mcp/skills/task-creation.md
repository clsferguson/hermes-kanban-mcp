# Task creation

File work with enough context to execute and verify it, without dispatching it prematurely.

## Before creating

- Confirm the user’s objective, actual project/tenant and board. Use `kanban_list_boards`,
  `kanban_projects`, and `kanban_list` to find existing work; reuse or update a suitable
  open card rather than duplicating it. Tenant is a project label, not an access boundary.
- Choose an assignee only when work is authorized and the profile is verified using
  `kanban_assignees` or `kanban_list_profiles`. Use `kanban_model_options` if an override is required.
- A useful card includes the objective, relevant references and inputs, constraints,
  acceptance criteria, deliverable, and explicitly reserved decisions. Never put secrets
  or full conversation transcripts into task text.

## Create safely

- `kanban_create` files into Triage with no assignee. Use it when you are recording an idea
  or the execution plan is not yet agreed. `kanban_create_task` accepts the full options,
  including tenant, parents, workspace, limits, model overrides, and idempotency. Use
  `triage: true` when the task must be parked before workflow setup.
- An assigned, ungated non-triage task may be dispatched immediately. Establish dependencies,
  notification subscriptions and approval conditions before releasing it. Triage may be
  processed by a configured specifier or auto-decomposer; check `kanban_get_orchestration`
  if that would be disruptive. Do not create an assigned task just to test a connection.
- Use priority -10 to +10 as a dashboard convention, relative to existing work. Priority
  does not preempt a running worker or override dependencies.
- Use Scheduled for intentional time/event waits; use Blocked for missing prerequisites
  or genuine decisions; use dependencies for automatic sequencing. A discretionary hold
  must remain unassigned until authorized. A low priority is not a hold.
- Scheduled is a status, not necessarily a timer. For time-based execution,
  verify the assignee and persisted `scheduled_until` with `kanban_show`.
  Use `kanban_schedule` with its typed `until` ISO 8601 date-time and
  timezone. Verify the persisted deadline rather than relying on free-text
  dates. Older Hermes versions may lack timed scheduling; this tool refuses
  a timed request if the deadline field is absent. A scheduled event-wait without a deadline
  requires an authorized unblock. Do not create a Ready card and assume it
  will wait for callback registration. For delayed smoke tests, park the unassigned card before assignment; make sure its release deadline leaves time to verify the subscription and end the initiating turn. Read the
  native callback guide.
- On a compatible Hermes, `initial_status: blocked` explicitly parks new work. The
  completion_contract, initial_status, max_retries and branch_name options require a fresh
  compatible core schema; unsupported options are refused before creation.

## Retry and verify

Use a stable `idempotency_key` for the same intended task. Sequential retries can return
the existing non-archived task; do not assume concurrent creates are atomically deduplicated.
If a response is lost, list/read the board and reuse the original key. When watching for
completion, retain the original event checkpoint from before creation; see the event guide.

Read back with `kanban_show(task_id=..., board=...)` and verify board, tenant, assignee, status, parent links and
stored options. If a requested hold returned an unassigned ready card, `kanban_block` it
only when authorized and verify; if that fails, report the real state. Do not assign it.
`kanban_edit` changes content/settings, not assignee or status. `kanban_move` changes
open state; `kanban_specify` may rewrite Triage using Hermes’ auxiliary model.
