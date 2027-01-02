# Hermes Kanban MCP

[![Latest release](https://img.shields.io/github/v/release/clsferguson/hermes-kanban-mcp)](https://github.com/clsferguson/hermes-kanban-mcp/releases/latest)

Connect ChatGPT, your IDE, or another MCP-compatible assistant to a self-hosted [Hermes Agent](https://github.com/NousResearch/hermes-agent) Kanban board.

Create tasks, assign them to your Hermes agents, follow their progress, and review the results without leaving your AI conversation. With optional event subscriptions, supported clients can also receive a notification when a task finishes or needs attention.

## Why this exists

Hermes already has a Kanban board and workers that can carry out tasks. This project makes that workflow accessible to other AI assistants through the Model Context Protocol (MCP).

It is a bridge to Hermes, not a replacement for its dashboard, workers, or scheduler. Hermes remains responsible for running the work; the connected assistant can coordinate it.

## What you can do

- Create, assign, schedule and prioritize tasks.
- Link tasks into a workflow, such as development followed by an independent review.
- Read task results, comments, attachments, worker logs and diagnostics.
- Send task updates to configured Hermes home channels, such as Telegram.
- Receive optional completion, review and blocked-task notifications in compatible MCP clients.
- Limit which tools a client can access, or use a compact two-tool discovery mode.

## Built-in workflow guides

The MCP ships its own concise, platform-neutral agent guidance. There is nothing extra to install. Assistants can use `kanban_guide_list` and `kanban_guide_get`, or MCP resources under `kanban://guides/*`. In discovery mode the guide tools are available through the same discovery/call interface.

| Guide | What it helps an assistant do |
| --- | --- |
| Task creation | File clear, retry-safe tasks without premature dispatch. |
| Delegation | Choose profiles, dependencies and release gates without deadlocks. |
| Reviews and handoffs | Produce complete evidence and independently verify outcomes. |
| Diagnostics | Investigate stuck or failing work without busy loops. |
| Safe state changes | Understand status transitions, worker control and bulk risks. |
| Notifications | Set up Hermes messaging updates. |
| Attachments | Share bounded work artifacts and protect private information. |
| Event callbacks (optional) | Register and recover reliable task notifications. |
| Shared callback inbox (optional) | Save and retrieve task context for later conversations. |

Only relevant guides are advertised: optional or entirely unavailable workflows are omitted, and partially available guides identify disabled steps. Tool policy still controls what the assistant may actually invoke.

[More about the workflow guides](docs/reference.md#workflow-guides-bundled-skills).

## Quick start

You'll need:

- A running Hermes Agent instance with its Kanban dashboard API reachable from the MCP server.
- The Hermes dashboard session token (not the OpenAI-compatible API key).
- Docker, or Python 3.11+ with [uv](https://docs.astral.sh/uv/) for a local installation.

See [Hermes-side requirements](#hermes-side-requirements) before installing.

### Docker (recommended)

The published image supports AMD64 and ARM64. A minimal Docker Compose example:

```yaml
services:
  hermes-kanban-mcp:
    image: ghcr.io/clsferguson/hermes-kanban-mcp:latest
    restart: unless-stopped
    ports:
      - "127.0.0.1:8000:8000"
    environment:
      HERMES_URL: ${HERMES_URL:?Set the Hermes dashboard URL}
      HERMES_TOKEN: ${HERMES_TOKEN:?Set the dashboard session token}
      HERMES_KANBAN_MCP_ACCESS_TOKEN: ${HERMES_KANBAN_MCP_ACCESS_TOKEN:?Set a separate MCP access token}
```

Set the three variables in your container manager or a private environment file. `HERMES_URL` points to your Hermes dashboard (for example, `http://hermes.lan:9120`). Use a separate strong access token of at least 32 characters for the MCP endpoint.

The example binds to loopback. For access from other devices, use a trusted private network or an authenticated HTTPS reverse proxy. Do not expose an unauthenticated MCP endpoint to the internet.

Connect your client to `http://127.0.0.1:8000/mcp` (or your authenticated remote endpoint), using the Streamable HTTP transport and the configured MCP bearer token. Remote clients may require a supported OAuth setup; see the [deployment guide](docs/deployment.md).

### Local installation (stdio)

For a client running locally:

```bash
git clone https://github.com/clsferguson/hermes-kanban-mcp.git
cd hermes-kanban-mcp
uv sync --frozen
uv run --frozen hermes-kanban-mcp --transport stdio
```

Provide `HERMES_URL` and `HERMES_TOKEN` in the client's environment. For a reproducible installation, check out a specific [release](https://github.com/clsferguson/hermes-kanban-mcp/releases) first.

### Try it with your assistant

Once connected, start with a read-only request:

```text
Use the Hermes Kanban MCP workflow guides to understand my board.
Show me the active tasks, any blocked tasks that need my attention,
and what the workers are doing. Don't change anything yet.
```

When you're ready, ask your assistant to create a task in Triage, choose the appropriate Hermes profile, and set up any dependencies or review steps. You can inspect the same work in the Hermes dashboard.

## Configuration

| Setting | Purpose | Default |
| --- | --- | --- |
| `HERMES_URL` | Hermes dashboard URL | Required |
| `HERMES_TOKEN` | Hermes dashboard session token | None |
| `HERMES_BOARD` | Default board | Active board |
| `HERMES_KANBAN_MCP_ACCESS_TOKEN` | Authenticate HTTP MCP clients | Off |
| `HERMES_KANBAN_TOOLS` | Allowlist of tools; supports `@core` and `@readonly` | All available tools |
| `HERMES_KANBAN_EXCLUDE_TOOLS` | Denylist of tools | None |
| `HERMES_KANBAN_BULK_STRICT` | Enforce individual tool restrictions for bulk updates | Off |
| `HERMES_KANBAN_META_TOOLS` | Use two discovery/call tools instead of the full list | Off |
| `HERMES_KANBAN_EVENTS` | Enable event notifications | Off |
| `HERMES_KANBAN_EVENTS_CONTEXTS` | Enable optional shared callback contexts | Off |

The default typed interface has 49 tools (51 with events, 55 with both events and callback contexts), before filtering. Use `@readonly` if you only want an assistant to observe the board. If restricting write operations, also restrict bulk updates or enable strict bulk policy.

See the [complete configuration and tool reference](docs/reference.md#configuration) for all settings and command-line flags.

### Hermes-side requirements

For a non-loopback dashboard, use Hermes 0.23.0 or newer with session-token authentication enabled. Configure `HERMES_DASHBOARD_SESSION_TOKEN` in the Hermes gateway environment and give the MCP server the same value as `HERMES_TOKEN`.

This credential has owner-level access to Hermes. Keep it private, and never reuse it as the MCP client-facing access token. The dashboard must be reachable from the MCP server, and its host validation must accept the configured URL.

[Full Hermes setup instructions](docs/reference.md#hermes-side-requirements).

## Optional event subscriptions (disabled by default)

Normally, an assistant checks the board when you ask it to. Events allow a compatible client to register a callback and receive a notification when something changes.

For example, you could ask an assistant to create a development task, subscribe to its completion, and return to the results when notified. ChatGPT supports native MCP event callbacks; clients without that feature can poll for events instead.

Enable events with `HERMES_KANBAN_EVENTS=1`. Use a persistent, private event-state volume, single writer, and authenticated access for webhooks. The Docker image already includes the optional event dependency; source installations need the events extra.

Event delivery supports finite subscription leases, signed HTTPS notifications, bounded retries, retained history and polling. These help recover from interruptions, but cannot guarantee delivery after retention expires, nor do they guarantee that a client successfully completes or displays a response.

### Shared callback inbox

If your client supports it, one shared callback subscription can receive notifications for multiple registered tasks rather than using a separate automation for every task.

Enable it with `HERMES_KANBAN_EVENTS_CONTEXTS=1` alongside events. Callback notices carry a short topic and a context ID; the originating assistant can store a project summary, references and next steps for a later session to retrieve when needed.

Existing session-specific callbacks still work as before. The client decides which conversation receives a callback, whether a new conversation opens, and which model runs. This server cannot override those choices or client automation limits.

Context records require a verified MCP identity and are stored in a separate, private SQLite database. A shared access token represents one identity, not individual users. The database is not encrypted; don't store secrets or full conversation histories there.

See [event setup and authentication](docs/reference.md#optional-event-subscriptions-disabled-by-default) and the [client integration guide](docs/client-integration.md) for the callback workflow, recovery and context tools.

## Updates

- **Stable:** `ghcr.io/clsferguson/hermes-kanban-mcp:latest`. Use this for ordinary deployments.
- **Development:** `ghcr.io/clsferguson/hermes-kanban-mcp:dev`. Tested prereleases for evaluating upcoming changes.
- **Pinned:** Use a release's exact commit tag or image digest for reproducible installs and rollback.

Pull and recreate your container using your normal Docker update process. Preserve the event-state volume if events are enabled.

See [release channels](docs/release-channels.md) and [releases](https://github.com/clsferguson/hermes-kanban-mcp/releases).

## Documentation and development

- [Deployment and client setup](docs/deployment.md)
- [Tool catalog, configuration and operational reference](docs/reference.md)
- [Client integration and event examples](docs/client-integration.md)
- [Architecture](docs/architecture.md)
- [Event-store evaluation](docs/event-store-evaluation.md)

To run the test suite from a source checkout:

```bash
uv sync --frozen
uv run pytest
```

Feedback and bug reports are welcome in [GitHub Issues](https://github.com/clsferguson/hermes-kanban-mcp/issues).

## Credits and license

Based on [Logan Johnson's original Hermes Kanban MCP](https://github.com/ljohnson20/hermes-kanban-mcp). This independently maintained fork extends the original work with broader coordination tools, workflow guides and optional event delivery.

[MIT](LICENSE).
