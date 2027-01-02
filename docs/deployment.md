# Docker setup and deployment guide

This guide takes you from a running Hermes Agent to a working MCP connection, then walks through the optional features one at a time. You don't need to enable everything on day one.

**Jump to:** [Hermes setup](#prepare-hermes) · [Docker Compose / Portainer](#install-the-docker-container) · [Connect an assistant](#connect-a-client) · [Tool permissions](#choose-which-tools-your-assistant-needs-optional) · [Callbacks](#enable-event-callbacks-optional) · [Shared inbox](#optional-callback-context-records) · [Troubleshooting](#troubleshooting)

## Before you begin

You need:

- A working [Hermes Agent](https://github.com/NousResearch/hermes-agent) installation with its Kanban dashboard.
- A Docker host with Docker Compose, or Portainer managing that host.
- An MCP-compatible assistant. Native event callbacks are optional and depend on the client.

The connection looks like this:

```text
Your assistant  →  Hermes Kanban MCP  →  Hermes dashboard / Kanban
```

The MCP container is just the bridge. You do not need to install another copy of Hermes or give the container access to your Hermes database.

## Prepare Hermes

Find the address of your Hermes **dashboard**, not its model API. For example:

- Gateway web app: `http://hermes.lan:9120`
- Standalone Hermes dashboard: typically port `9119`

Use the actual address and port of your installation. The separate OpenAI-compatible API (normally port 8642) is not used here.

On a non-loopback dashboard, you need Hermes 0.23.0 or later and session-token authentication enabled. If you already provisioned a persistent dashboard token, reuse it. Otherwise, generate a strong random value on a trusted machine:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Set it in the environment of the running Hermes gateway as `HERMES_DASHBOARD_SESSION_TOKEN`. For example, if your gateway loads your profile's `.env` file:

```dotenv
HERMES_DASHBOARD_SESSION_TOKEN=<your generated dashboard token>
```

If Hermes runs under systemd or Docker, configure the service's environment instead when that overrides the profile's `.env`. Keep the setting private. Apply/restart the gateway when it is safe to interrupt it; leave browser sign-in and session-token authentication enabled.

The MCP container must be able to reach the dashboard over the private network. Inside a container, `localhost` means the container itself, not the Docker host. If Hermes runs on the same host, use its reachable private address or a configured host-gateway address. Hermes must listen on that interface and accept the URL's host name. Do not expose the dashboard publicly just to make Docker work.

See [Hermes-side requirements](reference.md#hermes-side-requirements) for host checks, service-specific token configuration and connection diagnostics.

## Choose a channel

| Channel | Image | When to use it |
| --- | --- | --- |
| Stable | `ghcr.io/clsferguson/hermes-kanban-mcp:latest` | Normal use |
| Development | `ghcr.io/clsferguson/hermes-kanban-mcp:dev` | Test upcoming features on a separate deployment |
| Pinned | Image digest or exact commit tag from a release | Keep a specific version or roll back |

The stable image supports AMD64 and ARM64. See [release channels](release-channels.md) and [GitHub releases](https://github.com/clsferguson/hermes-kanban-mcp/releases).

## Install the Docker container

### Prepare the settings

Generate a **second, different** random token for the MCP connection (at least 32 characters), using the same command as above. You now have two credentials with different jobs:

| Variable | What goes in it |
| --- | --- |
| `HERMES_TOKEN` | The persistent dashboard token from Hermes setup. Only the MCP server needs this. |
| `HERMES_KANBAN_MCP_ACCESS_TOKEN` | The new token that your authorized MCP clients will use. |

Neither is your model provider's API key. The dashboard credential grants owner-level Hermes access. Keep the two tokens separate and never commit them or paste them into an assistant conversation.

Create a directory for your stack. If using Docker Compose from the command line, create a private `.env` file there:

```bash
mkdir -p hermes-kanban-mcp
cd hermes-kanban-mcp
touch .env
chmod 600 .env
```

Edit that file with your own values, replacing the placeholders:

```dotenv
HERMES_URL=http://hermes.lan:9120
HERMES_TOKEN=<your dashboard token>
HERMES_KANBAN_MCP_ACCESS_TOKEN=<your separate MCP token>
HERMES_BOARD=default
HERMES_KANBAN_EVENTS=0
HERMES_KANBAN_EVENTS_CONTEXTS=0
HERMES_KANBAN_EVENTS_BOARDS=default
```

Set both board variables to your actual board slug if it is not `default`. The first chooses the default board for ordinary tools. The second selects the boards the event subsystem monitors (a comma-separated list).

### Container service (streamable HTTP)

Save this as `compose.yaml`, or paste it into Portainer's stack editor:

```yaml
services:
  hermes-kanban-mcp:
    image: ghcr.io/clsferguson/hermes-kanban-mcp:latest
    container_name: hermes-kanban-mcp
    restart: unless-stopped
    ports:
      - "127.0.0.1:8000:8000"
    environment:
      HERMES_URL: "${HERMES_URL:?Set the dashboard URL}"
      HERMES_TOKEN: "${HERMES_TOKEN:?Set the dashboard token}"
      HERMES_KANBAN_MCP_ACCESS_TOKEN: "${HERMES_KANBAN_MCP_ACCESS_TOKEN:?Set the MCP token}"
      HERMES_BOARD: "${HERMES_BOARD:-default}"
      HERMES_KANBAN_EVENTS: "${HERMES_KANBAN_EVENTS:-0}"
      HERMES_KANBAN_EVENTS_CONTEXTS: "${HERMES_KANBAN_EVENTS_CONTEXTS:-0}"
      HERMES_KANBAN_EVENTS_BOARDS: "${HERMES_KANBAN_EVENTS_BOARDS:-default}"
      HERMES_KANBAN_EVENTS_STATE_DIR: /data/events
      HERMES_KANBAN_EVENTS_PAYLOAD_PREVIEW: "0"
    volumes:
      - hermes_kanban_mcp_data:/data/events

volumes:
  hermes_kanban_mcp_data:
    external: true
    name: hermes_kanban_mcp_data
```

This is a complete stack with persistent storage ready for events, but both event features start disabled. The port is deliberately bound to the Docker host's loopback address.

### Prepare persistent storage

On the Docker host, create the named volume once:

```bash
docker volume create hermes_kanban_mcp_data
```

The published image runs as the non-root `nobody` user (Debian UID/GID 65534). For a **new, empty** volume, initialize ownership once so the container can store its event database safely:

```bash
docker run --rm --network none --user 0:0 --entrypoint /bin/sh \
  -v hermes_kanban_mcp_data:/data/events \
  ghcr.io/clsferguson/hermes-kanban-mcp:latest \
  -c 'chown 65534:65534 /data/events && chmod 700 /data/events'
```

Do not run that initialization against an existing event store without checking its ownership and backing it up first. Keep existing mounts and their contents when upgrading. Only one running server should write to a given event volume.

### Start with Docker Compose

In the directory containing your Compose and environment files:

```bash
docker compose up -d
docker compose ps
docker compose logs --tail 50 hermes-kanban-mcp
```

Never share logs or configuration containing credentials.

### Start with Portainer instead

1. In your intended Docker environment, create a volume named `hermes_kanban_mcp_data`. Initialize the new volume as described above on the same Docker host.
2. Add a stack named `hermes-kanban-mcp` and paste the Compose example into the Web editor.
3. In the stack's environment variables, supply the values from the example `.env` file. Portainer substitutes these into the stack.
4. Deploy the stack. Open the container's logs to confirm it starts.

Keep the tokens in your private stack environment; don't publish a stack file containing them. Don't mount the Docker socket or run the MCP service privileged.

## Connect a client

The Streamable HTTP endpoint is `/mcp`:

```text
http://127.0.0.1:8000/mcp
```

For a local MCP client that supports custom HTTP headers, select Streamable HTTP and configure the `Authorization: Bearer <your MCP token>` header in its protected connection settings. Do not use the dashboard token here.

For clients running elsewhere, choose a private routed network or a trusted authenticated HTTPS reverse proxy. If the proxy runs in another container, share a private Docker network with it, remove the published host port, and have the proxy reach the MCP service on port 8000. For a proxy on the Docker host, the loopback port in the example is suitable. Do not expose an anonymous MCP service to the internet.

For cloud-hosted clients such as ChatGPT:

- The cloud service needs to reach your authenticated HTTPS endpoint, not your LAN-only address.
- The MCP service verifies a static bearer token; it is **not** itself an OAuth authorization server. If your client requires OAuth, use a compatible authenticated gateway/reverse proxy. The gateway must validate client authorization before granting access to the private upstream service. A bare forwarded identity header is not authentication.
- Keep the origin inaccessible except through trusted paths and preserve the MCP protocol endpoints. Add the following setting under the Compose service's `environment:` mapping (replace the example host with your own external resource URL):

  ```yaml
      HERMES_KANBAN_MCP_PUBLIC_URL: "https://kanban.example.com"
  ```

  The client connects to the corresponding `https://kanban.example.com/mcp` endpoint. Follow your OAuth gateway's documentation for its resource/discovery configuration.
- Add the endpoint using your client's MCP connection settings and complete its supported authentication flow. Re-scan its tools after configuration changes. Exact client screens and feature availability depend on your client and account.

For more on auth and how webhook ownership works, see [MCP bearer authentication](reference.md#optional-mcp-level-bearer-auth) and the [event design's deployment identity discussion](events-subsystem-design.md).

## Check a deployment

Start with a read-only request in your connected assistant:

```text
Use my Hermes Kanban MCP. List the available workflow guides,
confirm which board you can read, and show its task counts.
Do not create, move, dispatch, or change any tasks.
```

Before tool filtering, expect 49 tools in normal typed mode. If the assistant connects but cannot read the board, check the dashboard URL, dashboard token and Hermes host restrictions. If it cannot initialize the MCP connection, check the MCP endpoint, client authentication and reverse proxy.

## Choose which tools your assistant needs (optional)

You can use all tools for a trusted administrator, or narrow the available features using the Compose service's `environment` section. For example, to observe the board without changing anything:

```yaml
      HERMES_KANBAN_TOOLS: "@readonly"
```

Other useful examples:

| Setting | Effect |
| --- | --- |
| `HERMES_KANBAN_TOOLS: "@core"` | Original five task tools (including creates and comments) |
| `HERMES_KANBAN_EXCLUDE_TOOLS: "kanban_delete*,kanban_bulk_update,kanban_terminate_run"` | Excludes these specific operations |
| `HERMES_KANBAN_BULK_STRICT: "1"` | Enforces disabled per-verb tools in bulk updates |
| `HERMES_KANBAN_META_TOOLS: "1"` | Exposes discovery and call rather than the full typed tool list |

These are alternative examples; select the actual policy you want. Add the setting to the YAML under the service's `environment:` mapping; adding an unrelated variable only to Portainer's substitution list does not pass it to the container. Leave full typed mode on if your client supports it. Discovery mode is helpful for clients with a limited tool budget.

The default is all available tools, including powerful task operations. Start with read-only if you are unsure. If you restrict a write tool, check all alternative state-changing tools, especially bulk update. Annotations alone are not access control. Server tool selection is shared by clients of that server; it is not per-user or per-tenant authorization.

Recreate the container after an environment change, reconnect/re-scan the client, and verify the available tools.

### Regular Kanban workflows

The normal tools already support task creation, assignment, dependencies, comments, attachments, review states, scheduling, live worker diagnostics and logs. The built-in workflow guides explain how to use them. Ask your assistant to list the available guides and read the relevant one before coordinating work. In discovery mode it finds and invokes the same guide tools through the catalog. An index remains available as an MCP resource, and guides for disabled workflows are omitted. To keep a task from running prematurely, create it in Triage, check its content and dependencies, and release it only when authorized.

Hermes auxiliary-model helpers for specification, decomposition and estimation use Hermes's own configured model. They may need a longer client timeout; the default `HERMES_LLM_TIMEOUT` is 180 seconds.

### Hermes home-channel updates

If you want notifications in Telegram, Discord or another configured Hermes home channel, check `kanban_home_channels` and use `kanban_home_subscribe` for the task and desired supported platform. These are Hermes notifications, independent of MCP event callbacks. They require the messaging platform and home channel to be configured in Hermes first. Use `kanban_home_unsubscribe` when no longer wanted.

## Enable event callbacks (optional)

For ChatGPT in particular, see the [callback authentication checklist and current client limitations](chatgpt-callbacks.md).

This is what lets a compatible assistant receive a notice when a task completes, rather than needing to ask for its status manually.

### Turn events on

Change the stack environment variable to:

```dotenv
HERMES_KANBAN_EVENTS=1
HERMES_KANBAN_EVENTS_CONTEXTS=0
HERMES_KANBAN_EVENTS_BOARDS=default
```

Recreate the container (`docker compose up -d` or redeploy the Portainer stack), keeping the existing named volume. Re-scan your MCP connection. There should now be 51 typed tools before filtering, including `kanban_events_list` and `kanban_events_poll`. The container already includes the event dependency.

Verify that the board is monitored using `kanban_events_list`. If your client supports native MCP Events, it can discover event types, register signed HTTPS webhooks and renew them automatically **if the client's own implementation supports renewal**. The signing key and callback URL belong to the subscription mechanism; they aren't the two service credentials from setup.

### Set up a task-specific callback

For ChatGPT or another native event-capable client, ask it to set up a small, controlled notification-only test:

```text
Check whether this connection supports native MCP event subscriptions.
If it does, use an explicitly approved scratch/test task to subscribe
to its completion event. Confirm the subscription is registered before
the test task is released or completed. Notify me when the callback
arrives, then stop the test subscription. Do not start unrelated work.
If native callbacks are not available, explain the polling alternative.
```

Approve the creation/completion of a harmless, unassigned test task on a suitable scratch board that is included in your monitored boards. Wait for the subscription to be established, then complete the test through the dashboard or another authorized path. Check that the notice arrives and remove the test subscription when finished.

For ongoing use, the client can subscribe to an exact board/task and event, such as `kanban.task.completed`. A new task can finish very quickly; keep it in Triage until its subscription is confirmed. Don't assume that a delivered webhook proves the client posted a message. Inspect the original conversation or run history and the canonical Kanban card if necessary.

Clients without native callbacks can call `kanban_events_poll` to retrieve changes. This is polling, not an automatic conversation wake. Custom client developers can use the [integration kit](client-integration.md) for registration, signing, replay and a durable inbox example.

## Optional callback context records

A task-specific callback is useful when you want to return to the same conversation. A shared inbox can instead receive completion notices for multiple registered tasks through one subscription, where supported by the client.

Enable this second feature:

```dotenv
HERMES_KANBAN_EVENTS=1
HERMES_KANBAN_EVENTS_CONTEXTS=1
```

Redeploy with the same persistent volume, then re-scan. Expect 55 typed tools before filtering, including:

- `kanban_callback_context_save` – save a task's topic and optional handoff.
- `kanban_callback_context_get` – retrieve a specific context.
- `kanban_callback_context_list` – list your saved context metadata.
- `kanban_callback_context_revoke` – stop future notifications for that context.

This requires a verified MCP transport principal, such as the configured MCP bearer connection. The older recipient credential alone is not sufficient. Use a dedicated trusted connection: a shared service token represents one identity, not separate users.

### Using the shared inbox

1. In the originating conversation, create a task in Triage and retain the event checkpoint returned in its create result.
2. Have the assistant save a context with the exact board, task, completion event, cursor and generation from that result. Give it a short, non-sensitive topic.
3. Register a board-scoped completion subscription with `registered_contexts_only: true` through a client that supports this event argument. Confirm registration before releasing the task. Further tasks can register their own matching contexts using the same authorized connection without making additional subscriptions for each task.
4. A callback includes the topic and an opaque context ID, rather than the full conversation or stored handoff. The receiving assistant can look up the ID when needed.
5. For an existing conversation, use `mode: existing`. For a client with independently verified fresh-session routing, use `mode: fresh` and save a structured summary: project, objective, status, references, constraints, blockers and next steps. ChatGPT users should default to existing-context handoffs until the client demonstrates actual new-chat delivery; fresh mode remains a provider-neutral feature, not a ChatGPT routing switch.

If your assistant can register native event subscriptions, this is a starting prompt:

```text
Help me configure a shared completion-notification inbox for my
Hermes Kanban MCP. First verify that the context tools and the
registered_contexts_only event option are available. Explain which
conversation the client can route notices to. After I approve, create
one board-scoped completion subscription restricted to registered
contexts and verify it using an approved scratch task. Preserve
existing task-specific callbacks. Do not release the task until the
context and subscription are confirmed.
```

Example instructions for the receiving client's saved automation:

```text
When a registered task completion callback arrives, tell me the topic
and that its saved context is available. Wait for me to say go ahead
before fetching the context or doing any further work.
```

The client controls whether the callback wakes an existing conversation, is routed to a dedicated inbox or opens a new conversation. The server cannot select arbitrary conversations, set the model's reasoning level or bypass automation quotas. Existing task-specific subscriptions remain available and unchanged.

The context database (`callback-contexts.sqlite3`) is separate from the JSON event store. Records expire after seven days by default (30 days maximum). The database is not encrypted. Keep the volume and backups private, and avoid storing credentials, personal details or full conversation histories. Disabling contexts cancels associated pending context-only sends as they are encountered; it is not a pause.

See the [complete shared inbox workflow](client-integration.md#optional-shared-callback-inbox-and-fresh-session-handoff) for exact fields, expiry, revocation and recovery.

## Advanced event settings (optional)

The defaults are a good starting point. Add these to the Compose service's `environment:` mapping only if needed:

| Setting | Default | Purpose |
| --- | --- | --- |
| `HERMES_KANBAN_EVENTS_TTL_SECONDS` | 3600 | Default webhook lease duration (seconds) |
| `HERMES_KANBAN_EVENTS_REFRESH_WINDOW` | 300 | Renewal lead time (seconds) |
| `HERMES_KANBAN_EVENTS_DRAIN_INTERVAL` | 1 | Queue processing interval (seconds) |
| `HERMES_KANBAN_EVENTS_PAYLOAD_PREVIEW` | 0 | Optional bounded preview of allowlisted fields instead of metadata-only summaries |
| `HERMES_KANBAN_EVENTS_CREDENTIALS` | Unset | Legacy named recipient credentials for custom compatibility clients |

Keep payload previews off unless you understand what will be sent; previews are not semantic redaction. A restart does not renew the lease. The client must renew subscriptions before the deadline. On expiry, a reconnect or replay may require comparing the actual task state to the previous receipt checkpoint.

The legacy credential route is for compatible custom clients; new authenticated deployments should use the MCP bearer identity. See [event authentication and delivery](reference.md#optional-event-subscriptions-disabled-by-default) and [client integration](client-integration.md).

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Container keeps restarting | Required settings, dashboard URL, minimum MCP token length, event volume permissions. Read the container logs. |
| MCP returns 401 | The client's MCP bearer token or OAuth gateway authorization, not the dashboard token. |
| MCP connects but board reads fail | Hermes dashboard is reachable from the container, dashboard token was loaded by the gateway, correct port and accepted host name. |
| Port is unreachable remotely | Loopback is intentional. Use an approved private network or authenticated proxy, not an unauthenticated public port. |
| Events/tools missing | Correct image version, event flags, monitored boards and tool policy. Recreate, then re-scan the client. |
| Event store permission error | Verify the container's UID and ownership of the mounted volume. Fix only that volume after backing it up; do not make it world-writable. |
| Callback registration fails | Verified identity, supported native client, valid recipient endpoint and signed challenge. Inspect redacted diagnostics. |
| Card completed but no callback | Verify the board/task/event filter and subscription, client run history, lease expiry, delivery errors and whether retained replay is needed. |
| Callback delivered but no chat message | An HTTP acknowledgement only confirms receipt at the endpoint; check the client's run history. The server cannot guarantee the UI displayed a turn. |
| Context tools missing or denied | Enable both flags, re-scan, make sure the tools are allowed and the connection has a verified principal. |

Use `kanban_events_list` with `diagnostics=true` for redacted delivery statistics when events are enabled. Don't reset the event store to try to fix an individual subscription. For retained-history gaps or uncertain board identity, read the actual cards and follow the [recovery instructions](client-integration.md#3-recover-and-poll).

## Update and back up

For Compose:

```bash
docker compose pull
docker compose up -d
```

In Portainer, pull/redeploy the desired stack image. Automatic image updaters can follow the stable `:latest` tag if you use one. After an update, repeat the read-only connection check and review client tools.

Keep the named volume, credentials and known-good image digest. Back up the event volume with the writer stopped or using a consistent storage snapshot. Never remove the volume just to update the image. If rolling back across changes to stored data, follow the relevant release notes and restore a compatible backup when necessary. Do not run two servers against one event store.

## Local source (stdio)

Docker is not required for a local stdio-capable client. In a checked-out, pinned revision:

```sh
uv sync --frozen
uv run --frozen hermes-kanban-mcp --transport stdio
```

Set `HERMES_URL`, `HERMES_TOKEN` and optionally `HERMES_BOARD` in the client environment. Install the events extra (`uv sync --frozen --extra events`) if needed and use a private writable state directory. HTTP bearer authentication is transport-specific; the HTTP token does not turn stdio into an authenticated transport principal.

A stdio client can also use `uvx --from <pinned-git-or-local-source> hermes-kanban-mcp`. For private repositories, use an existing Git credential mechanism, not a token embedded in a URL.

## More information

- [Full tool catalog and configuration reference](reference.md)
- [Custom client integration, webhook protocol and recovery](client-integration.md)
- [Release channels](release-channels.md)
- [Architecture](architecture.md)

### Typed invocation

For models that need every parameter visible directly, use the default typed tool mode (`HERMES_KANBAN_META_TOOLS=0`, or omit the setting). Refresh the client's tool list after changing modes. The optional compact discovery mode exposes a generic dynamic argument object; use the catalog's exact schema and never supply unknown fields. ChatGPT's native event subscription action is generated separately by ChatGPT in either mode. See [the interface audit](interface-audit.md).
