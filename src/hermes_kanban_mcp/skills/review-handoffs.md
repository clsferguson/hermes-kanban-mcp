# Reviews and handoffs

Use the user's chosen review process. Do not approve your own changes or treat task
completion as permission to release externally.

## Read the graph before choosing a verdict

- Use `kanban_show` to see parent evidence and children. If a downstream review card
  already exists, complete the implementation phase with its verified handoff using
  `kanban_complete`; do not also request same-card review or block it waiting for the
  child that depends on it.
- For same-card review, `kanban_request_review` sends a ready card to Review. It cannot
  move a running worker; an authorized coordinator can `kanban_reclaim` it first,
  which ends that run. A worker must use its own supported runtime handoff, not
  terminate its own process to continue.
- Independent reviewers should compare the exact submitted artifact or revision,
  requirements, diff and tests, and distinguish new regressions from baseline failures.
  Approve only a verified pass with `kanban_complete`; if more work is required, use
  `kanban_reopen_review` and record actionable findings with `kanban_comment`.
  Do not mark a review PASS on the basis of a successful command or a prior verdict
  for different code. Block only for a real missing decision or prerequisite.

## Handoff shape

A short result and structured metadata on the lifecycle transition are easier for
downstream agents to consume:

- Scope and exact revision/artifact or stable reference.
- What changed and why, including important implementation decisions.
- Tests/checks actually run, pass/fail outcomes, and any baseline or untested cases.
- Remaining limitations, follow-up work and required human approvals.

Use `kanban_complete` with summary and metadata where supported. No secrets, personal
data, private infrastructure or full conversation logs in durable handoffs.

Before testing, ensure write targets resolve to a disposable environment. Label
fixtures; clean them up on success, failure or cancellation. Verify cleanup, and
preserve shared/production resources. If acceptance criteria cannot be met, report
real status and a concrete blocker rather than completing the task to clear the column.

Use defined handoff metadata fields (commit, pr, pr_url, tests_run, test_commands, changed_files, findings, decisions and optional named textual facts). Put prose in summary. Do not invent arbitrary JSON fields or treat metadata as authorization.
