# Diagnostics

Investigate stuck or failing work using evidence, not elapsed time or repeated retries.

## Read first

- `kanban_diagnostics` and `kanban_stats`: distress signals, queue age and counts.
- `kanban_active_workers`: active claims, heartbeats, profiles and run IDs. A worker
  waiting for available capacity is not necessarily hung.
- `kanban_show`: current state, parents, comments, run history, child results and events.
  It returns compact sections by default; expand only what matters. Heartbeats are
  omitted by default; request them when diagnosing claim liveness.
- `kanban_task_log(task_id=..., tail=...)`: bounded tail of worker output. `kanban_get_run` gives status,
  outcome and timing; `kanban_inspect_run` gives actual process statistics.

Read current activity and correlate the same run ID. CPU, heartbeat, log activity,
and real progress are different signals. Look at prior run errors and the latest
known output; do not infer success or failure from silence alone.

## Diagnose, then act

Inspect the concrete failure, prerequisite state, capacity and current card state.
Common outcomes include timed_out, crashed, spawn_failed, reclaimed, gave_up and
protocol_violation. A small bounded retry is justified only after a change in
conditions or meaningful new evidence. Do not retry a denied tool via alternate
paths, work around authorization, loop on identical errors or repeat writes to
discover whether the first succeeded.

Summarize the exact card/run, last verified state, cause (or best-supported
hypothesis), and proposed next step. No worker termination, reclaim, dispatch,
state change, or retry merely because progress appears slow; follow the user’s
authorization for those actions. If a decision is needed, report the specific ask.
