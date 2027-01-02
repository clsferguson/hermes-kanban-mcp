# Interface parity audit

Compared the agent-facing dashboard routes and request models from installed Hermes core
`d8778557` and the local source checkout `bf6916a4` with the MCP dev baseline `1a00717`. The review covers creation,
updates and status verbs, links, attachments, board reads, run visibility,
diagnostics, messaging and auxiliary helpers.

| Area | Result |
| --- | --- |
| Timed Scheduled | Core supports ISO 8601 deadlines; dashboard PATCH uses its documented SCHEDULED_UNTIL marker. Expose a typed until field, validate future explicit offset, check returned persisted deadline; warn on unverified result. No new scheduler. |
| Board list | Add opt-in compact transport; keep full transport default because compact omits timing fields. Task detail already supports paired run-state filters. |
| Create and edit | Current dashboard creation and patch models are covered; newer guarded create-only options remain capability-gated. No atomic timed-create field is available in this dashboard route. |
| Run, links, attachments, notification and auxiliary routes | Existing agent-facing endpoints represented. Admin writes remain intentionally excluded, not missing features. Core-only CLI features without dashboard routes are not silently imitated. |
| Handoff inputs | Defined metadata model with concrete fields and named text facts. Arbitrary metadata object keys are refused; migrate old keys to facts or summary. |
| Native callback schema | Event input schemas already use primitive declared filter fields. ChatGPT owns the outer subscribe_to_events action; no server-side replacement can select its conversation. Expose the exact event definition and trigger example through typed native_event on kanban_events_list. Actual hosted schema rendering remains a client compatibility check. Keep optional filters optional; forcing them required would break legitimate board-wide subscriptions. |
| Discovery | Standard default typed mode supplies individual schemas without a raw args object. Explicit legacy discovery mode retains its compact dynamic invocation for compatibility, rejects unknown fields before calling the handler, as does the standard typed surface, and must be chosen deliberately. Operators who want fully typed invocation set HERMES_KANBAN_META_TOOLS=0 and refresh tools. |

The audit does not expand the admin surface, change access controls, create
autonomous callback workflows, or make production changes. Review all changes
against the exact candidate; verify hosted UI callback behavior separately.
