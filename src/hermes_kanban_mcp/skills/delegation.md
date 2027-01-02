# Dependency-aware delegation

Design the smallest useful task graph. Each card should have one owner, clear acceptance
criteria, and a handoff another worker can actually use.

## Profiles and dependencies

Verify profiles with `kanban_assignees` and `kanban_list_profiles`; use existing project
conventions and the right role, rather than guessing profile names. Use `kanban_create_task`
with parents or `kanban_link` for existing tasks. Ensure child and parent are on the
intended board; avoid cycles and unnecessary duplicate handoffs.

- Open parents gate a child in todo. It becomes eligible when every parent is done or
  archived. Archiving a prerequisite is not proof its work passed; confirm the result.
- Linking a running child is rejected by the normal tool. `kanban_unlink` can make work
  immediately eligible. Reopening a completed parent with `kanban_reopen` can stop
  dependent workers. Verify actual state before changing links.
- Use `kanban_assign` only when ready for execution; reassignment of running work may
  require an authorized operator to `kanban_reclaim` first. Reclaim ends the worker;
  it is not a pause-and-resume.
- A hold for human approval belongs in Blocked; a deliberate time/event wait belongs
  in Scheduled. A dependency releases automatically, so don't model an approval as
  an ordinary completion unless the approval is genuinely represented by that card.

## Avoid deadlocks and busy waiting

If a task needs support, do not gate that support underneath the blocked task. Reference the
original task in the support card and arrange independent prerequisites. A worker must
report the blocker through its supported runtime handoff; an external coordinator can
`kanban_comment` and `kanban_block` an eligible card. Do not reclaim your own run to
continue working: reclaim terminates it. Check `kanban_show` before assigning or releasing.

Keep worktrees/workspaces isolated for concurrent code work, agree on an integration owner,
and record which exact artifact or revision downstream reviews must verify. A parent marked
done is not a blanket authorization to publish or approve a review.
