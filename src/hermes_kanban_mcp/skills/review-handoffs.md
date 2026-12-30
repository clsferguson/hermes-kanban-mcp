# Reviews and handoffs

Ending work and routing it for verification. Tools: `kanban_request_review`,
`kanban_complete`, `kanban_reopen_review`, `kanban_comment`.

## Two review models — pick from the task graph

1. **Pre-created downstream review card.** `kanban_show` lists child ids; inspect them
   before choosing the terminal action. When a child is the review/QA/release phase,
   `kanban_complete` the implementation phase — the child promotes once this parent is
   done. Do not additionally request same-card review, and do not sticky-block the parent
   with a `review-required:` reason; either choice strands or duplicates the lane.
2. **Same-card review.** `kanban_request_review(task_id, summary=..., reviewer=...)` moves
   a ready task to Review (optionally to a specific reviewer profile). It refuses running
   tasks. `kanban_reclaim` is the dashboard/orchestrator way to free a running card: it
   *ends* the worker's run (SIGTERM, then SIGKILL) and returns the card to the queue — the
   stopped run does not resume, so never plan to reclaim your own card and continue. A
   worker that is done should `kanban_complete` (it overrides a live claim); an operator
   reclaims first only to re-route the card for review.

Reviewer verdicts: approve with `kanban_complete`; send back with `kanban_reopen_review`
(a verdict that re-gates children — add a `kanban_comment` explaining what to fix); block
only for a genuine external escalation.

## Handoff shape

Carry the structured handoff on the lifecycle transition itself:
`kanban_complete(summary=..., metadata={...})` — a 1-3 sentence summary plus
machine-readable metadata (exact revision, tests and outcomes, limitations). Keep
credentials, private infrastructure and personal data out of durable run rows. Downstream workers read parent handoffs when
their card runs.

## Test isolation and teardown

Before initialization, verify that all test write targets resolve inside a
disposable environment, including targets selected by inherited configuration.
Label temporary fixtures or containers by task and ownership. Arrange teardown
for success, failure and cancellation where possible. Verify cleanup before
handoff and document any evidence retained and its expiry. Preserve active,
shared and production resources.

## Complete honestly

Call `kanban_complete` only after verifying the task's acceptance criteria — a commit or
a diff alone never completes a task. If you are blocked by something only a human can
decide, put the specific ask in a `kanban_comment`; `kanban_block(reason=...)` applies it
and refuses running cards, so free the run first (an operator `kanban_reclaim`). There is
no heartbeat tool here: the worker runtime records heartbeat *events* during long
operations (`kanban_show(include_heartbeats=True)` shows them), and a card that stops
heartbeating is reclaimed as stale.
