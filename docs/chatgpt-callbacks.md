# ChatGPT callback setup and current limitations

This guide is for ChatGPT users who already have a working
[Docker deployment](deployment.md). Native callbacks are optional: a working
MCP tool connection does not by itself establish that a conversation supports
event-triggered tasks.

## Authentication: three separate connections

| Connection | Required configuration |
| --- | --- |
| ChatGPT to the MCP server | A remotely reachable HTTPS Streamable HTTP endpoint at `/mcp`, an authenticated ChatGPT plugin connection, and a verified MCP transport identity. |
| MCP server to Hermes | `HERMES_URL` and the dashboard session credential (`HERMES_TOKEN`), loaded securely into the running MCP process. The dashboard itself can stay on the private network. |
| MCP server to ChatGPT's callback receiver | Outbound HTTPS to the destination supplied by ChatGPT and the per-subscription signing secret supplied with that destination. The server signs the verification and event requests automatically. |

The MCP's own HTTP authentication uses the distinct
`HERMES_KANBAN_MCP_ACCESS_TOKEN` (minimum 32 characters). Set
`HERMES_KANBAN_MCP_PUBLIC_URL` to the external HTTPS resource base URL,
and keep the upstream origin protected. If your ChatGPT client uses OAuth,
place an OAuth-capable gateway in front of the MCP. It must authorize the
client before forwarding requests that the MCP can authenticate. A forwarded
identity header alone does not establish an authenticated principal.

Cloudflare Access with managed OAuth is one working deployment pattern, not
a protocol requirement or the only possible gateway. Complete the normal
OAuth connection flow in ChatGPT, keep the dashboard and MCP credentials
separate, and do not publish an unauthenticated origin. Do not turn off
authentication to troubleshoot callbacks. The legacy
`HERMES_KANBAN_EVENTS_CREDENTIALS` setting is for compatible custom clients;
a verified MCP transport identity is the recommended route and is required
for callback context records. A shared service credential represents one
identity, not independently authenticated end users.

ChatGPT creates the callback URL and signing key. You do **not** need to create
an additional inbound webhook host, open a port for callbacks, or configure
ChatGPT's webhook signing key in your Docker stack. Keep all callback URLs,
keys and dashboard credentials private. The MCP must have outbound HTTPS
access, working DNS and accurate time. The receiver must successfully answer
a signed, short-lived verification challenge before the subscription is
activated. See [OpenAI's MCP Events documentation](https://developers.openai.com/plugins/build/mcp-events)
for client eligibility, protocol and delivery requirements.

## Verify each step separately

1. Enable `HERMES_KANBAN_EVENTS=1`, choose monitored boards and provide
   persistent private event storage. Enable contexts only if needed. Recreate
   the container and refresh the client's tools.
2. Confirm an ordinary read-only Kanban request succeeds. A successful MCP
   connection or callback challenge alone does not verify that the MCP can
   access the Hermes dashboard. In particular, if a deployment loads the
   dashboard token from a protected file, preserve that startup configuration
   when testing a different image.
3. Confirm the event catalog and subscribe to a harmless, exact task completion
   event. Check registration and redacted delivery diagnostics before causing
   the completion. Do not start unrelated work.
4. Record whether the dashboard event occurred, whether the server's delivery
   was acknowledged, which conversation the client actually woke, and whether
   the result appeared in visible history. These are different checks.
5. Revoke the test subscription when finished. Keep the event store intact.

## Observed ChatGPT interoperability limitations (January 2027)

- Existing-conversation callback delivery has been demonstrated on both the
  original December 27, 2026 build (`8f67c73`, MCP 0.3.0) and stable
  `v2027.01.04`.
- Requesting a fresh conversation in Dot with
  `run_in_current_thread: false` resulted in the saved routing mode
  `existing_chat` on both images. In the historical-image control, ordinary
  registration succeeded and a real completion callback was received in the
  existing Dot conversation about 1.8 seconds after the event. The old
  image also used a separate, compatible event store for the test.
- A Work-session retest on the historical image also registered a plain completion subscription successfully but saved `existing_chat` after requesting `run_in_current_thread: false`. The original image's isolated event store independently confirmed the matching subscription and its revocation. No task was released for this fresh-session attempt, so new-chat delivery was not tested. This reproduces the registration-mode symptom on the old image as well as the current one in Dot.
- Work has sometimes rejected a native subscription during validation. In
  separate cases, callbacks completed their work but the resulting turns
  did not appear in the original Work conversation on web or Android.
  These symptoms were reported to OpenAI. The cause has not been established.
- Earlier callbacks appeared to open new conversations despite existing-chat
  configuration. That observation does not establish a supported fresh-chat
  routing capability.

The MCP sends matching events to the authenticated client's registered
destination. It cannot select a ChatGPT conversation, model or reasoning
level. Context records provide handoff data, not a routing mechanism. A
successful webhook acknowledgement does not prove a conversation was opened
or a turn displayed. For ChatGPT, use existing-session callbacks by default.
Do not offer fresh-session routing as a normal supported option until a
controlled test confirms both the saved routing mode and actual new-chat
delivery. Keep the provider-neutral fresh context mode available to other
clients. Inspect run history when available; if the client cannot register
native callbacks, polling is available but does not wake a chat.

### Repeatable compatibility check

Periodically verify the live server version, read-only board access and native
registration availability. Use a dedicated, unassigned scratch task with no
dependents and a narrow, short-lived completion subscription. Request fresh
routing only for this explicit test and inspect what the client actually saved.
If the saved mode is not fresh, revoke the grant without releasing the task;
record the result rather than retrying or changing server configuration. When
the client confirms fresh routing, complete only the approved scratch task,
observe its actual destination, and revoke the temporary grant. Record registration,
server acknowledgment, visible conversation result and any unknowns separately.
Dot and Work results are not interchangeable; a change in one warrants a
separate controlled check in the other. Do not use this test to run unrelated
agent work or consume additional ongoing callback slots.

When comparing versions, use a pinned image and a separate event store or
a compatible backup. Do not downgrade a migrated live database, disable
authentication, or reset subscriptions to try to fix client-side behavior.
