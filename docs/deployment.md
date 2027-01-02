# Deployment

The server talks to the Hermes dashboard API, not the separate OpenAI-compatible API.
Use the [configuration reference](reference.md#configuration) and
[Hermes-side requirements](reference.md#hermes-side-requirements) before starting.

## Choose a channel

| Channel | Image | Purpose |
| --- | --- | --- |
| Stable | `ghcr.io/clsferguson/hermes-kanban-mcp:latest` | Stable main builds |
| Development | `ghcr.io/clsferguson/hermes-kanban-mcp:dev` | Tested development prereleases |
| Pinned | Commit-SHA image tag or image digest from a release | Reproducible deployment and rollback |

Development is not production promotion. See [release channels](release-channels.md).
Use the development channel in a separate test deployment before changing stable.

## Container service (streamable HTTP)

Provide environment configuration through your container manager or a protected environment
file. At a minimum set `HERMES_URL` and `HERMES_TOKEN` (the Hermes dashboard session token).
Do not put credentials in repository files or client-visible command lines.

The published container defaults to streamable HTTP on port 8000 with endpoint `/mcp`.
Keep it on a private network; follow the README's MCP authentication guidance for any
remote access. Enable only the tools needed by each client.

When events are enabled, use a persistent volume for `HERMES_KANBAN_EVENTS_STATE_DIR`
and a single writer instance for that store. Restarting does not extend a grant's TTL.
See [event configuration and delivery](reference.md#optional-event-subscriptions-disabled-by-default).

## Local source (stdio)

In a checked-out, pinned revision:

```sh
uv sync --frozen
uv run --frozen hermes-kanban-mcp --transport stdio
```

Set `HERMES_URL`, `HERMES_TOKEN` and optional `HERMES_BOARD` in the client environment.
For the optional event subsystem, install the events extra (`uv sync --frozen --extra events`)
and set `HERMES_KANBAN_EVENTS=1`. No event dependencies are needed for ordinary tools.

A stdio-capable client can also use `uvx --from <pinned-git-or-local-source> hermes-kanban-mcp`.
For private repositories, use an existing Git credential mechanism, not a token embedded in a URL.

## Connect a client

Use the server's private `/mcp` endpoint for streamable HTTP or the pinned stdio command
above. Configure the client's timeout to accommodate `HERMES_LLM_TIMEOUT` when the optional
auxiliary model tools are enabled. Review tool selection and server-side access settings
before reconnecting clients after upgrades.

## Check a deployment

1. Initialize the MCP connection and list tools; expect 49 in the default full typed
   mode, 51 with events, 55 with events and callback contexts, or two in discovery mode (before tool filtering).
2. Read the intended board and verify the default board configuration.
3. If events are enabled, inspect `kanban_events_list` and use an explicitly approved
   test card and recipient to verify delivery and reconciliation.
4. Keep the previous pinned image or commit available for rollback. Do not run two
   concurrent event-store writers against the same persistent volume.


### Optional callback context records

Set `HERMES_KANBAN_EVENTS_CONTEXTS=1` alongside `HERMES_KANBAN_EVENTS=1`
to enable the owner-scoped callback context tools and optional
`registered_contexts_only` subscription argument. This is disabled by
default and does not migrate or replace `events-store.json`. It creates
`callback-contexts.sqlite3` in the configured persistent events state
directory. Keep the directory operator-owned/private; the record database
is not encrypted. A verified MCP transport principal is required for the
context tools and context-only registration. Use a dedicated trusted
authenticated connection, not an anonymous or shared untrusted one.
Rescan the plugin to discover the opt-in tools and event fields.
Disabling context records stops context-only sends and cancels their queued
notifications as they are encountered; it is not a pause. Re-enable and
reconcile/replay from a confirmed checkpoint if needed. Ordinary grants
are unchanged.
See [client integration](client-integration.md#optional-shared-callback-inbox-and-fresh-session-handoff).
