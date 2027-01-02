# Native MCP event callbacks

With optional events enabled, the server can send signed HTTPS notifications to an
authorized recipient; clients without native events can poll. A notification is data,
not a new authorization to act.

## ChatGPT compatibility

Use an authenticated HTTPS MCP connection with a verified transport principal.
Keep the Hermes dashboard credential separate from the MCP access credential.
ChatGPT supplies the callback URL and signing secret; the server needs outbound
HTTPS, not a new inbound webhook listener. Verify ordinary board reads as well
as the signed callback challenge. Never disable authentication to troubleshoot.

Prefer existing-conversation callbacks in ChatGPT. Fresh-chat routing requests
have been saved as existing-chat on both the original and current MCP images;
Work has also shown registration failures and missing visible conversation turns.
Do not offer or promise fresh-chat delivery as a normal ChatGPT workflow until
that client explicitly demonstrates it. A context handoff cannot fix routing.
A controlled test may probe the client's preference, saved mode, acknowledgment
and actual visible destination separately. Other clients may support different
routing; preserve the provider-neutral event interface.

## Native ChatGPT action arguments

ChatGPT generates its own `subscribe_to_events` action from the native
event catalog. Some client versions expose `triggers` as `Array<unknown>`
rather than showing its object fields. For a plain single-task completion
subscription, use the following verified action arguments (replace example
values with the actual board and exact task ID):

```json
{
  "title": "Task completion",
  "prompt": "Read the completed card and report its result.",
  "run_in_current_thread": true,
  "triggers": [
    {
      "event": "kanban.task.completed",
      "params": {"board": "default", "task_id": "t_example"}
    }
  ]
}
```

Use `kanban_events_list` with board, task_id and native_event to retrieve the exact event filter schema and a ready-to-use ChatGPT trigger object, without guessing. The trigger uses `event` and `params`, not the wire-protocol field names
`name` and `arguments`. Do not invent filters, manually create callback URLs,
or pass signing keys in the action. If validation fails, inspect the saved
tasks and redacted server diagnostics before an evidence-based retry.
A successful registration must be checked for the intended routing.
The native schema and ChatGPT's generated action are different layers.

## Delayed callback smoke tests

Prefer a single authorized, disposable scratch card created with `kanban_create_task` and intended for a verified
lightweight profile, with a unique harmless completion marker and no
dependencies. Hold the task safely before assigning or releasing it; Triage
can be processed by Zero or an auto-decomposer. Register and verify the
task-scoped callback first. On cores that support initial_status=blocked, use that creation gate; otherwise verify the unassigned card cannot dispatch and do not rely on Triage. Park the unassigned card on a supported Hermes timed schedule before using `kanban_assign`; don't assign an unheld Ready card. Leave enough time to verify
`status=scheduled`, the intended assignee and the persisted
`scheduled_until` deadline through `kanban_show`, then end the initiating
turn before the deadline. An assigned Ready card may execute immediately.
An unassigned card will not reliably execute itself.

Use the typed `until` parameter of `kanban_schedule` for an ISO 8601
deadline with explicit timezone. Verify the returned persisted deadline.
Hermes versions that cannot report its deadline are refused; do not guess
a free-text date or change the board through another interface. Do not add a second ChatGPT
automation merely to complete the task. A manual control with no worker
requires a separately authorized manual completion instead.

Verify event occurrence, delivery acknowledgement, callback execution and
user-visible conversation history independently. A successful callback can
still be absent from visible Work history. Check the client's automation
quota; retire obsolete test subscriptions with authorization and preserve
the exact test evidence until confirmed.

## Register before releasing work

1. Discover actual event definitions via native events/list. Use exact board, task
   and event (e.g. kanban.task.completed). Only subscribe to authorized recipients
   and meaningful lifecycle events; don't create self-triggering comment/update loops.
2. Confirm no auto-decomposer/specifier will process Triage before relying on it
   (see Task creation); otherwise use an authorized safe hold. Save the original
   events_board, events_generation and events_cursor from the first create attempt.
   For retries, preserve the initial pre-create checkpoint, not a later response cursor.
   Establish and verify the subscription **before** releasing an approved task.
   Native replay may recover fast completions from the original confirmed cursor. A Triage task cannot be completed directly; never release a test task merely to force a callback without authorization.
3. Native events/subscribe requires a verified principal or configured recipient
   credential; signed challenge verification must succeed. Keep URLs and signing
   keys private. The client decides where a callback runs and whether it supports
   automatic renewal. Keep the intended instructions short and explicit.
4. Verify signature, event ID, event name and scope; deduplicate on eventId.
   Read the canonical task with `kanban_show` before acting. A receipt does not
   establish that the consumer completed or displayed a turn. Do not resume work
   without the user’s applicable authorization.

## Recovery and maintenance

Renew the same authorized grant before refreshBefore; a failed renewal leaves
the established valid grant unchanged. Restarting does not extend a lease.
Revoke temporary grants after testing. `kanban_events_list(board=..., diagnostics=True)`
can show redacted delivery, retry, queue, and subscription health.

Use `kanban_events_poll` for tool-only clients. Save next_cursor and generation
per board; respect nextPollMs; deduplicate. Reconcile against the actual board
when truncated, reconciliation_required, or a resync notice indicates uncertainty.

For native replay, retain a confirmed receipt checkpoint for each board. The top-level
cursor is the source tail, not acknowledged delivery; replay.complete does not mean
delivery succeeded. For a drainable partial replay, use replay.resumeCursor after
draining. If reconciliationRequired, terminalCapacityBlocked, retained terminal losses
or a generation/history gap arise, stop automatic continuation and inspect canonical
card state. Repair the receiver and only revoke/re-register the affected grant if
authorized, using the last confirmed checkpoint. A lower retained row maximum alone
cannot prove board recreation. Do not reset state, silently skip missing history, or
jump to the newest cursor just to clear an error.

Shared callback contexts require a separate optional feature; if available, read its
guide. For exact wire behavior and longer recovery details, use the client integration
and deployment documentation.
