# Shared callback inbox and handoffs

The optional context store lets multiple registered task events use one supported
subscription. Ordinary task-specific callbacks remain available. The MCP server
cannot choose arbitrary conversations, open new sessions itself, change model
reasoning or override client automation limits.

For ChatGPT, default to an existing-conversation handoff. The requested
fresh-chat routing preference currently may be saved as existing-chat. Do not
present fresh-chat handoff as a supported normal ChatGPT option until a controlled
client test confirms the saved routing mode **and** actual new-chat delivery.
Only probe it in an explicitly authorized smoke test. A fresh context record
remains available to clients that support fresh-session routing; it does not
select the receiver. When the mode is wrong, revoke the test grant and keep the
task in its safe hold rather than releasing it as a fresh-chat test.

1. Confirm that configured automatic Triage processing cannot release the task
   before setup (see Task creation), or use an authorized safe hold. Capture
   the exact events_board, events_generation, events_cursor and task ID. Preserve
   the original pre-create checkpoint across retries, not a later response cursor.
   Never guess a checkpoint.
2. Use `kanban_callback_context_save` with task_id, event_name, board, generation,
   after_cursor and a short non-sensitive topic. Use mode existing for a simple
   reference; use mode fresh with a structured handoff (project, objective, status,
   references, constraints, blockers, next_steps). Save only essential context.
3. Confirm a board-scoped native subscription with registered_contexts_only: true
   under the same verified principal before releasing the task. Further authorized
   tasks can register contexts under that grant. Do not duplicate existing
   task-specific callbacks without a reason.
4. A callback carries topic and context_id, not the full handoff. For a fresh
   notification-only session, the client's saved instructions should acknowledge
   the topic and wait for the user before retrieving or acting. Use
   `kanban_callback_context_get(context_id=...)` when authorized and read the canonical task
   using `kanban_show`. Historical context is not new user authorization.
5. Use `kanban_callback_context_list` to inspect owned metadata and
   `kanban_callback_context_revoke` to stop that context's future eligible
   notifications. Records expire (default seven days, maximum thirty).
   Repeating an identical save does not renew it. Revocation doesn't unsubscribe
   the whole grant or recall in-flight/already-delivered notices.

A verified transport principal is required, not just a legacy recipient credential.
A shared static bearer represents one identity; protect the private SQLite store
and backups, which are not encrypted. Do not store credentials, personal details
or entire chat transcripts. If context is missing or stale, reconcile the card and
report the issue; do not invent replacement handoffs or try to bypass owner checks.
