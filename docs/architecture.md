# Architecture and maintenance

The project is a Python MCP facade over the Hermes dashboard API. It does not modify
the dispatcher or read the private Kanban database. Optional events form a distinct,
disabled-by-default subsystem.

| Module | Responsibility |
| --- | --- |
| `server.py` | Compose the MCP server, register task/workflow handlers and configure runtime |
| `client.py` | HTTP transport and dashboard route construction |
| `tool_policy.py` | Tool metadata, selection, shared bulk policy and discovery categories |
| `tool_discovery.py` | Catalogue search, SDK argument validation and meta dispatch |
| `tool_types.py` | Shared schema annotations and payload helpers |
| `board_views.py` | Bounded, deterministic board/task response projections |
| `tool_attachments.py` | Attachment handlers and content conversion |
| `events/tools.py` | Read-only event catalogue/poll tool registration |
| `events/hub.py`, `tailer.py` | Event ingestion, fanout and source cursor reconciliation |
| `events/store.py` | Single-writer durable subscriptions, retained feed and outbox |
| `events/extension.py`, `webhook.py` | Native event contract, verification and delivery |
| `guides.py`, `skills/` | Versioned client-facing workflow guidance |

## Contracts to preserve

- Typed and discovery modes use the same tool functions, schemas and result contracts.
- New optional tools must appear in their catalogue category when registered, respect
  selection and have route/schema tests.
- Dashboard requests and task projection remain separate. All status transitions retain
  their individual tool and documented semantics.
- Event identity survives retry. A board generation separates reused row IDs; source
  reset detection requires an authoritative allocation cursor or board identity;
  the current upstream retained-row maximum is only a reconciliation hint.
- Durable event delivery is at least once. Reconcile canonical task state after a
  truncated replay or reset. Neither events nor a successful review grant authority
  to perform a separate action.

## Development workflow

Start from current `dev`, isolate changes, run the relevant tests, compare public
tool schemas if moving registrations, and push a tested candidate. See
[release channels](release-channels.md) for the automated publication contract and
[event design](events-subsystem-design.md) for historical protocol rationale.

Avoid reviving the historical provider-adapter implementation: it is not part of
the accepted development baseline. Prefer the existing standard webhook and poll
interfaces until a specific additional provider contract is validated.
