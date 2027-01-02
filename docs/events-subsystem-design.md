# Event Subsystem Design — optional wake-ups for subscribed client conversations

Status: historical design and implementation decision record (not an installation guide).
For current usage, see the [README](../README.md#optional-event-subscriptions-disabled-by-default)
and [architecture](architecture.md). Sections 1–10 record the original proposal; later
sections document implementation corrections. Provider-specific adapters remain unimplemented.
Target: `hermes-kanban-mcp` (upstream `ljohnson20/hermes-kanban-mcp`, v0.2.0 base).
Sources of truth audited: upstream `main @ e2e0574`; installed Hermes `v1.1.0 @ 064c0c9`
(`plugins/kanban/dashboard/plugin_api.py`, `hermes_cli/kanban_db*.py`, `hermes_cli/kanban_db_notify.py`,
`tools/kanban_tools.py`, `hermes_cli/web_server_chat.py`). Protocol docs fetched 2026-12-24 (see §8).

## 1. Goal and non-goals

Goal: when a client harness (e.g. a ChatGPT conversation) creates a Kanban card through this MCP
server, the card's eventual completion / review / blocked events wake that same subscribed
conversation — optionally, portably, and with no ChatGPT-only hardcoding.

Non-goals (MVP):
- No change to Hermes itself (no dispatcher patch, no private SQLite reads, no gateway auth changes).
- No inbound MCP client authentication work (out of scope; fail-closed rules in §6 instead).
- No TypeScript rewrite of the server; no advertising of modes a client does not support.
- No automatic task claiming, tool approval, or model-side actions triggered by an event.
  Events are notifications; the harness/agent decides what to do.

## 2. Verified current state

### 2.1 Upstream server (v0.2.0, `e2e0574`)
- `pyproject.toml`: `mcp>=2.3,<3`, `httpx>=0.27`, Python >=3.11, entry `hermes_kanban_mcp.server:main`.
- 47 typed tools; `EXCLUDED_ROUTES` deliberately excludes the Hermes `("/events", WEBSOCKET)` route
  ("live event stream; MCP tools are request/response (kanban_show returns a task's events)")
  plus admin writes. README repeats the exclusion.
- `HermesClient` is plain httpx with `Authorization: Bearer` (dashboard session token) under
  `/api/plugins/kanban`. There is **no WebSocket client today**; adding one is the only new
  runtime dependency question (§7, MVP-3).
- `build_server(client, enabled/disabled)` supports `HERMES_KANBAN_TOOLS` /
  `HERMES_KANBAN_EXCLUDE_TOOLS` with `@core` / `@readonly` / `@all` presets; tools carry
  `ToolAnnotations`. New event tools must respect the same allow/deny policy and discovery.
- `kanban_show` already returns task events (capped, heartbeat-filtered by default) — the
  read-path building block for the poll fallback.

### 2.2 Hermes event stream (v1.1.0, `064c0c9`)
- `@router.websocket("/events")` in `plugins/kanban/dashboard/plugin_api.py`:
  - Auth: dashboard canonical WS gate (`_ws_auth_ok`: `?token=` constant-time on
    loopback/`--insecure`, one-use socket ticket on the webapp, `?ticket=` 30s single-use or
    `?internal=` for server-spawned clients; plus Host/Origin and loopback-peer guard).
    The MCP server's existing bearer token maps to the `?token=` mode where the deployment
    allows it; verify per deployment (acceptance test).
  - `board` pinned at handshake; archived/deleted board slugs are rejected with 1008
    (no silent resurrection). One WS per board; no multi-board mux.
  - Cursor semantics (`_since_param`): omitted/garbage `since` → stream starts at the board's
    current tail (`MAX(task_events.id)`); explicit `since` (including `0`) replays every row
    with `id > since`.
  - Delivery: `{"events": [...], "cursor": <int>}` batches of at most 200 rows per 300 ms poll
    (`_EVENT_POLL_SECONDS = 0.3`), rows `SELECT id, task_id, run_id, kind, payload, created_at
    FROM task_events WHERE id > ? ORDER BY id ASC LIMIT 200`.
  - No gap, reset, or terminated control events. Board recreation/deletion restarts ids, so a
    persisted cursor can silently point past a reset table (§5.4).
- `task_events` is append-only: `id, task_id, run_id (nullable), kind, payload (JSON), created_at`.
- Kinds observed in source (non-exhaustive; enumerate exactly in tests): `created`,
  `dependency_wait`, `reprioritized`, `commented`, `promoted`, `promoted_manual`, `claimed`,
  `claim_rejected`, `reclaimed`, `reclaim_deferred`, `spawned`, `worker_registered`,
  `worker_bound`, `worker_lost`, `owner_admitted`, `blocked`, `unblocked`, `scheduled`,
  `review_requested`, `changes_requested`, `completed`, `timed_out`, `gave_up`, `failed`
  (via `_record_task_failure`), `stale`, `reconciled`, `skipped_nonspawnable`,
  `respawn_guarded`, `archived`, `archive_worker_termination`, `attached`,
  `attachment_removed`, `edited`, `linked`, `unlinked`, `model_override_set`, `pr_acceptance`,
  `heartbeat`, plus notify bookkeeping. `heartbeat` is the dominant noisy kind.

### 2.3 The parity gap this design closes
- Hermes auto-subscribes the **calling session** to terminal notifications on create
  (`tools/kanban_tools.py:_maybe_auto_subscribe`, `delivery_mode="notify+wake"` for non-TUI;
  gateway slash path likewise). The MCP server's `kanban_create` is an HTTP `POST /tasks`
  with **no calling session**, so no `kanban_notify_subs` row is written; dashboard HTTP
  creates behave the same. `kanban_home_subscribe` writes a passive notify row only.
- Conclusion: external harnesses cannot get wake-ups through Hermes notify at all. They need
  a **durable subscriber identity owned by this MCP server**, fed by the `/events` stream.
  That is what this design adds.

## 3. Protocol landscape (capability matrix)

All rows fetched/verified 2026-12-24. "Supported" = documented by the vendor; anything marked
unverified must not be claimed as tested until an end-to-end run proves it.

| Client / harness | Inbound events wire | Delivery available | Session wake target | Notes / source |
| --- | --- | --- | --- | --- |
| ChatGPT (cloud tasks, web/desktop) | `events/list`, `events/subscribe`, `events/unsubscribe` over Streamable HTTP; capability advertised via legacy `initialize` (`capabilities.events`) **or** MCP 2.0 `2026-07-28` `server/discover` | **webhook only** (ChatGPT supplies callback URL + `whsec_` secret); poll/stream/`gap`/`terminated` explicitly **not supported** | the subscribed ChatGPT conversation | https://developers.openai.com/plugins/build/mcp-events ; eligible cloud conversations, workspace controls apply |
| SEP-3415 `io.modelcontextprotocol/events` (beta ext; SEP Final) | `events/list`, `events/poll`, `events/stream`, `events/subscribe`, `events/unsubscribe`; requires `2026-07-28`+ (`server/discover`, per-request capabilities, `subscriptions/listen`) | poll + push + webhook, per event type | client SDK runs the loop; model sees only arrivals | https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/3415-events-extension.md ; https://github.com/modelcontextprotocol/ext-events/blob/main/specification/beta/events/events.mdx |
| MCP Python SDK v2 (`mcp>=2.3,<3`) | No built-in events extension (only Skills + MCP Apps ship); supported public hook: `Extension` subclass with `methods()`/`MethodBinding`/`settings()` passed to `MCPServer(extensions=[...])`; legacy-client serving supported | server side: implement the extension; client side: `Client(extensions=[...])` / `advertise()` | n/a | https://py.sdk.modelcontextprotocol.io/advanced/writing-extensions/ , /advanced/extensions/ , /whats-new/ |
| MCP Inspector | Supports the official Events extension (per 2026-07-28 docs); Extension Support Matrix row known out of date (issue #3655) — verify before relying | test harness | n/a | https://modelcontextprotocol.io/docs/2026-07-28/tools/inspector |
| Claude Code (channels) | Not MCP events: local stdio channel plugin declaring `capabilities.experimental["claude/channel"]`, pushing `notifications/claude/channel` | local HTTP listener inside the channel process → into the **open** session | running Claude Code session | research preview; Anthropic auth required; not on Bedrock/Vertex/Foundry; org `channelsEnabled`; custom channels need `--dangerously-load-development-channels` (ignored in `-p`/SDK mode); no delivery ack — track state server-side. https://code.claude.com/docs/en/channels , /channels-reference |
| Claude.ai web/Desktop connectors | MCP connectors are tools-only (no documented server→client push) | **poll fallback tool only** | none (no open session to wake) | unverified beyond tool docs; do not claim session wake |
| Codex app-server | Not MCP: JSON-RPC 2.0 `thread/start`, `turn/start`, `turn/*` notifications over stdio/ws/unix | local bridge: push into a thread via app-server API | a Codex thread (CLI/IDE/remote TUI) | `codex app-server --listen ws://...`; ws auth flags; experimental ws transport. https://developers.openai.com/codex/app-server/ |
| OpenCode | Local server HTTP API (`session.list/create`, prompt) + plugin system (`ctx.session.prompt`, hooks, experimental push) | bridge via client SDK/plugin | OpenCode session | session-targeting API documented; native MCP events unverified. https://opencode.ai/docs/build/api , /build/plugins/server/ |
| Qwen Code | `mcpServers` stdio/SSE/streamable-HTTP; `versionNegotiation: auto|legacy` (`server/discover` probe with fallback); `includeTools`/`excludeTools`; `trust` | **poll fallback tool only** | interactive session only while open | https://github.com/QwenLM/qwen-code/blob/main/docs/developers/tools/mcp-server.md |
| DeepSeek | Provider API (chat/completions) ≠ harness. DeepSeek Harness (`dsh`) is a developer-preview, plugin-first (Cordis) runtime; official MCP client plugin registers server tools on `ctx.tools`; community relay-MCP bridges exist | plugin-side adapter (later); poll fallback today | harness sessions | https://api-docs.deepseek.com/ ; https://deepseekdocs.com/en/docs/features/mcp ; github.com/tonytanglab/deepseek-harness-relay-mcp |
| Generic tool-only MCP clients | tools | **poll fallback tool** | none | always available |

Consequence: the portable core is **webhook delivery (ChatGPT-compatible wire) + a cursor-based
poll tool**. Push (`events/stream`) is advertised only where a client is proven to support it;
Claude/Codex/OpenCode/DeepSeek bridges are separate opt-in adapters (§7).

## 4. Architecture

```
Hermes dashboard  ──WS /api/plugins/kanban/events?board=&since=──►  EventTail (per board)
                                                                          │ normalize + filter
                                                                          ▼
SubscriberStore (durable: identities, scopes, cursors, outbox) ──►  DeliveryRouter
                                                                          │
                        ┌─────────────────────────────────────────────────┼──────────────┐
                        ▼                                                 ▼              ▼
                 Webhook plugin (HMAC, SSRF-validated, retries)   Poll tool (any MCP   Push (later,
                        │                                         client, cursor)      proven clients)
                        ▼
                 ChatGPT callback → wakes the subscribed conversation
```

Components (all inside this MCP server; Hermes untouched):

1. **EventTail** — one WS connection per enabled board, `since=<persisted cursor>`, reconnect
   with exponential backoff + jitter, 200-row batch handling, board-reset detection (§5.4).
   Enabled only when the subsystem is on; disabled mode opens no sockets.
2. **Normalizer** — maps Hermes `kind` → event type (§5.1), builds the immutable envelope
   (§5.2), applies per-subscriber filters, suppresses `heartbeat` and run-management noise.
3. **SubscriberStore** — durable state (JSON file or SQLite under a configurable state dir,
   file mode 0600): subscriber identity, principal, scope filters, callback URL/secret refs,
   granted TTL/`refreshBefore`, last cursor, delivery outbox/ledger, audit log. Survives
   restarts; crash recovery resumes from persisted cursors (at-least-once).
4. **DeliveryRouter** — per event, per matching subscriber: webhook POST (signed), or queue for
   poll consumption. Quota + rate limits + bounded retries (§6).
5. **Wire adapters**:
   - `events/list` / `events/subscribe` / `events/unsubscribe` implemented as a custom SDK
     `Extension` (`identifier = "io.modelcontextprotocol/events"`), advertised in
     `server/discover` capabilities (2026-07-28) and in `initialize` capabilities (legacy),
     exactly as the ChatGPT doc specifies. Delivery subset advertised: `["webhook"]` for the
     ChatGPT-compatible catalog; the poll tool is the fallback for everyone else.
   - MCP tools `kanban_events_poll` (+ `kanban_events_list` catalog mirror) for tool-only
     clients, honoring the existing allow/deny policy and annotations
     (`read_only_hint=True`, `idempotent_hint=True`).
6. **Capability manifest** — a small JSON document shipped with the server describing which
   modes each known client supports (generated from §8-style verification), so adapters can be
   installed independently and honestly report support. No mode is advertised without a
   passing test or a documented vendor guarantee.

## 5. Event model

### 5.1 Kind → normalized event type mapping

Categories: `lifecycle` (default-on for wake), `attention` (default-on), `state`, `info`,
`run` (suppressed by default), `noise` (always suppressed).

| Hermes kind | Event type | Category | Wake default |
| --- | --- | --- | --- |
| `created` | `kanban.task.created` | lifecycle | on |
| `completed` | `kanban.task.completed` | lifecycle | on |
| `failed`, `gave_up`, `timed_out` | `kanban.task.run_failed` | lifecycle | on (payload distinguishes retry vs terminal; consumers may `kanban_show` for current status — no N+1 fetch at emit) |
| `reclaimed`, `reclaim_deferred` | `kanban.task.reclaimed` | state | on (retry signal) |
| `blocked` | `kanban.task.blocked` | attention | on (`needs_input` etc. in payload) |
| `unblocked` | `kanban.task.unblocked` | attention | on |
| `review_requested` | `kanban.task.review_requested` | attention | on |
| `changes_requested` | `kanban.task.changes_requested` | attention | on |
| `promoted`, `promoted_manual` | `kanban.task.ready` | state | on |
| `scheduled` | `kanban.task.scheduled` | state | off |
| `archived`, `archive_worker_termination` | `kanban.task.archived` | state | off |
| `terminated` (verify exact kind string in tests) | `kanban.task.terminated` | state | off |
| `commented` | `kanban.task.comment_added` | info | off (loop risk, §6.4) |
| `attached`, `attachment_removed`, `edited`, `reprioritized`, `linked`, `unlinked`, `model_override_set`, `pr_acceptance` | `kanban.task.updated` family | info | off |
| `claimed`, `spawned`, `worker_registered`, `worker_bound`, `worker_lost`, `owner_admitted`, `stale`, `reconciled`, `skipped_nonspawnable`, `respawn_guarded`, `dependency_wait`, `claim_rejected` | — | run | suppressed |
| `heartbeat`, notify bookkeeping | — | noise | always suppressed |

Unknown kinds pass through as `kanban.task.<kind>` in category `info` (never dropped silently;
forward-compatible per SEP-3415 additive-evolution guidance).

### 5.2 Normalized immutable envelope

One envelope shape for all delivery modes (matches SEP-3415 `EventOccurrence` and the ChatGPT
webhook body):

```json
{
  "eventId": "hbkmcp:<board>:<task_events.id>",
  "name": "kanban.task.completed",
  "timestamp": "2026-12-24T21:05:00Z",
  "data": {
    "board": "<slug>",
    "task_id": "t_xxx",
    "run_id": 48,
    "kind": "completed",
    "category": "lifecycle",
    "cursor": 1234,
    "summary": "<=200-char metadata-only pointer: the event kind (opt-in allowlisted preview may add safe fields)>",
  },
  "cursor": "<board>:1234"
}
```

Rules:
- `eventId` is stable and derived from the append-only row id (board-scoped → globally unique
  without coordination); retries preserve it (ChatGPT requirement); dedup key for consumers.
- The default envelope does not copy arbitrary task payload fields. Event text is
  untrusted data, never instructions to the model. The `summary` is
  metadata-only by default (the event kind; `board`/`task_id`/`run_id`/`kind`/`category`/
  `cursor`/`timestamp` are the stable identifiers that cross the wire); operators may opt in
  to a small **allowlisted preview** (`HERMES_KANBAN_EVENTS_PAYLOAD_PREVIEW`:
  `title`/`status`/`author`/`reason`, case-insensitive secret-key exclusion, explicit
  truncation markers and single-line whitespace normalization). The allowlist is not
  semantic redaction: free-text values may contain private or instruction-like text.
  Consumers fetch full task data with `kanban_show` — the summary is a pointer, not a payload
  copy. Preview settings apply to newly normalized events only. Retained events and queued
  deliveries persist their original envelopes and event IDs across upgrades/restarts until
  the existing retention or queue lifecycle removes them. Disabling previews is not a
  retrospective purge; operators requiring removal of old sensitive text need a separate
  planned data-retention operation.
- `timestamp` is the row's `created_at` (epoch seconds → ISO 8601 UTC with timezone).
- `cursor` is opaque to clients; the server persists per-subscriber positions.
- Envelope budget: ≤256 KiB hard cap (ChatGPT doc), typical <1 KiB.

### 5.3 Subscription scopes and filters

`events/subscribe` arguments (inputSchema): `{board?, task_id?, event_types?[], categories?[]}`
— narrow filters only; **no blanket board broadcasts**: a subscriber with no `task_id` and no
explicit `categories` request still gets only wake-default types, and operators can require
`task_id` via config. Subscription identity is deterministic from
(principal, callback URL, event name, arguments) per the ChatGPT guidance; idempotent create
(compare canonical JSON). The harness owns the recipient mapping (conversation ↔ callback);
the server never guesses it. Model-supplied "caller id" arguments are data, never identity.

### 5.4 Cursor lifecycle, gaps, board recreation, races

- **Disconnect/restart**: resume with persisted `since=<cursor>`; Hermes replays `id > since`
  in 200-row batches; consumers dedup by `eventId` (at-least-once).
- **Board reset** (delete+recreate): ids restart; a stale cursor may exceed the new tail.
  The dashboard snapshot `GET /board` exposes `latest_event_id`, the maximum
  retained row ID, not the allocation high-water. Ordinary retention can decrease
  it, including to zero. A retained maximum below the saved event cursor (not
  merely below the previous probe's maximum) flags
  `reset_probe_status: reconciliation_required` without changing the generation
  or cursor; this status stays visible for the lifetime of the tail. A valid
  maximum at or above the cursor is `retained_only` absent a prior reconciliation
  flag, not proof of unchanged identity. Missing/invalid snapshots and failures
  are unknown unless reconciliation was already flagged for that tail.
  An injected authoritative allocation high-water may prove a reset, including
  known zero; the present dashboard adapter never asserts that authority.
  The compact, unique tenant probe is used before reconnect and on bounded idle
  checks. A fast recreation that catches up may remain undetectable.
  When reconciliation is required, consumers must inspect canonical task state
  using board-scoped list/show before taking action. If an administrator independently
  confirms recreation, coordinate a controlled offline rebaseline; no public tool
  performs this automatically. Do not delete event state merely because retention
  lowered the returned maximum.
- **Create-vs-subscribe race**: `kanban_create`/`kanban_create_task` responses include the
  board's persisted tail cursor **before** the create POST (along with `events_generation`
  and `events_board`), not a snapshot after the response. For a configured event board,
  a subsequent task-scoped subscription or poll with `since=events_cursor` can replay
  immediate creation/completion, subject to retention and generation limits. Poll clients
  also pass the generation; reconcile canonical task state on a gap. Specify the board
  explicitly (or configure the Hermes default to match the event board). These fields
  are omitted for an unmonitored board or an unproved implicit board; they are not an atomic upstream transaction
  or a guarantee of historic events for an idempotently reused task. Never rely on
  omitted-`since` (tail) semantics for a just-created card.
- **Poll `maxAgeMs`-style window**: poll results may carry `truncated: true` when the cursor
  fell outside retention/available history, mirroring SEP-3415 semantics.

## 6. Security and reliability

### 6.1 Fail-closed identity (the critical rule)
Trusted-LAN deployments expose this server's tools **anonymously**. Therefore:
- Webhook subscription registration (which causes card material to leave the server) requires
  either (a) a **verified authenticated principal** — e.g. an existing auth reverse proxy whose
  identity is validated by signature/audience/origin, or the deployment's MCP OAuth where
  present — or (b) an **operator-configured scoped recipient credential** presented at
  subscribe time and bound to the subscriber record.
- Anonymous + neither → reject (`-32015`-class error with categorized reason). Forwarded
  headers and user-supplied caller IDs are never trusted as identity.
- Poll subscriptions (no outbound material beyond what the caller can already read via tools)
  may remain anonymous, scoped by the same credential when provided.
- Built-in general MCP client auth stays out of scope; no production auth/network changes.

### 6.2 Outbound webhook hardening (per ChatGPT doc + SEP-3415)
- HTTPS-only callback URLs; no userinfo/fragment; absolute URLs.
- Resolve DNS at connection time; **all** resolved addresses must be public (block private,
  loopback, link-local, CGNAT, reserved ranges); dial the validated IP while preserving the
  hostname for TLS verification (DNS-rebinding safe); **no redirects**; no ambient proxy.
- Verification challenge before delivery: signed `{"type":"verification","challenge":...}` with
  unique `webhook-id`, `webhook-timestamp`, `webhook-signature`, `X-MCP-Subscription-Id`;
  require 2xx + constant-time challenge echo; cache successful verification per
  (principal, URL) for a bounded period; failure → `-32015 CallbackEndpointError` with reason.
- Standard Webhooks HMAC-SHA256 signing (`whsec_` base64 secret, 24–64 bytes decoded);
  sign exactly the serialized bytes sent; `webhook-id` == `eventId`.
- Payload cap 256 KiB; 10 s timeout; bounded retries with exponential backoff + jitter;
  per-subscriber and global quotas; drop-and-audit after the retry bound.
- Secrets: stored 0600 in the state dir, redacted in logs/errors/audit, rotatable by
  re-subscribe, revocable by `events/unsubscribe` and TTL expiry; `refreshBefore` granted TTL
  per the ChatGPT contract.
- Permission checks at delivery time: re-validate scope filters, credential validity, and TTL
  before every POST.

### 6.3 Reliability semantics
At-least-once with stable `eventId` dedup; persisted cursors + outbox; crash recovery resumes
without loss beyond duplicates; no ordering guarantee across boards (board-pinned streams).

### 6.4 Loop and storm prevention
- `heartbeat` and run-management kinds suppressed at normalization (no storms from 300 ms
  worker heartbeats).
- `commented` off by default: a wake that causes the agent to comment would re-wake itself;
  operators may enable it per subscriber with the loop documented.
- The server never acts on its own emitted events (no auto-claim, no auto-approve, no tool
  invocation triggered by delivery); wake = harness decision.
- Poll floor: clients SHOULD space polls ≥1 s (SEP-3415 recommendation); server returns
  `nextPollMs`.

### 6.5 Audit and observability
Append-only delivery audit (subscriber id, eventId, outcome, status code, attempts) with
redacted bodies; counters for tails connected, events normalized, deliveries, retries, drops,
resyncs. Disabled mode emits nothing and opens nothing.

### 6.6 Session semantics (explicit distinctions)
- **Same conversation** (ChatGPT webhook): the harness maps the event to the subscribed
  conversation; works while the conversation exists, even if idle/closed client-side — delivery
  is server→ChatGPT-callback, not client→server.
- **Same active model process** (Claude Code channel, Codex app-server bridge): wake lands in
  the open session/process; if the process is closed, events are lost unless queued — bridges
  must persist and drain (channels give no ack).
- **New session vs resuming**: subscriber records are durable and task-scoped; a resumed
  conversation re-subscribes with `since` from its last known cursor; nothing assumes session
  ids survive.
- **Closed client vs offline**: webhook TTL expiry reclaims server resources; poll cursors
  persist so an offline client catches up on next poll (bounded by retention/window).

## 7. MVP scope vs later adapters

MVP (implementation card, one PR series, disabled by default):
1. Normalizer + event catalog + filters (pure functions; mock-row unit tests).
2. Durable SubscriberStore + cursor/outbox persistence (state dir; 0600; container-volume
   friendly; minimal permissions).
3. EventTail WS client **only if** a WebSocket client is already available in the resolved
   dependency tree (`mcp` SDK deps) — otherwise add an optional extra
   (`pip install "hermes-kanban-mcp[events]"`); disabled mode must instantiate nothing new.
   Verify `?token=`/ticket acceptance against the live dashboard (test).
4. Poll tool pair `kanban_events_list` / `kanban_events_poll` (works with every client today;
   policy + annotations parity with the 47-tool surface).
5. Webhook delivery plugin + ChatGPT-compatible `events/*` Extension (list/subscribe/
   unsubscribe; `delivery:["webhook"]`), challenge verification, HMAC signing, SSRF-safe
   transport, retries/quota/audit, fail-closed identity (§6.1).
6. Acceptance tests (§9) with a fake Hermes event stream and a fake authenticated receiver;
   no live ChatGPT call until Cory approves the end-to-end test.

Later (separate opt-in adapters, independently installable, honest capability manifest):
- Claude Code channels bridge (TypeScript channel plugin: local stdio server pushing
  `notifications/claude/channel`; research-preview flags; no-ack drain queue).
- Codex app-server bridge (push into a thread via `turn/start` on wake).
- OpenCode plugin adapter (session-targeting via client SDK/plugins).
- DeepSeek Harness plugin adapter (developer preview; Cordis plugin; verify support first).
- Push mode (`events/stream`) where a client is proven to support it; SEP-3415 `terminated`
  handling once ChatGPT supports control events.

## 8. Sources (fetched 2026-12-24)

- https://developers.openai.com/plugins/build/mcp-events (webhook-only; challenge; Standard
  Webhooks; 256 KiB; HTTPS/public/no-redirect; `-32015`; idempotent subscribe; TTL refresh)
- https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/seps/3415-events-extension.md
- https://github.com/modelcontextprotocol/ext-events/blob/main/specification/beta/events/events.mdx
- https://code.claude.com/docs/en/channels and /channels-reference (research preview;
  `claude/channel`; `notifications/claude/channel`; allowlist/dev flag; no ack)
- https://developers.openai.com/codex/app-server/ (thread/start, turn/start, notifications;
  stdio/ws/unix; ws auth)
- https://opencode.ai/docs/build/api and /build/plugins/server/ (session list/create/prompt;
  plugin hooks; experimental push)
- https://github.com/QwenLM/qwen-code/blob/main/docs/developers/tools/mcp-server.md
  (mcpServers; versionNegotiation auto/legacy; include/excludeTools; trust)
- https://api-docs.deepseek.com/ ; https://deepseekdocs.com/en/docs/features/mcp ;
  github.com/tonytanglab/deepseek-harness-relay-mcp (Harness developer preview; MCP client
  plugin; relay bridge pattern)
- https://py.sdk.modelcontextprotocol.io/whats-new/ , /advanced/extensions/ ,
  /advanced/writing-extensions/ (v2 = 2026-07-28; Extension API; Skills+Apps only built-in)
- https://modelcontextprotocol.io/docs/2026-07-28/tools/inspector (Inspector supports Events;
  matrix issue #3655 flags staleness)

## 9. Acceptance tests (mock-based; no live ChatGPT until approved)

1. Default-off: no WS sockets, no outbound requests, no store writes, tool list unchanged
   (47 + policy parity), `HERMES_KANBAN_TOOLS` still governs event tools.
2. Kind mapping: every documented kind normalizes to the expected type/category; unknown kinds
   pass through as `info`; heartbeat/notify kinds never delivered.
3. Envelope: stable `eventId` across retries; ≤256 KiB; no secrets/full bodies/directives in
   `data`; ISO timestamps.
4. Two clients isolation: independent subscriptions, filters, cursors, credentials; no
   cross-client leakage.
5. Cross-board denial: board A subscriber never receives board B events; unlisted board
   rejected at subscribe.
6. Anonymous denial: webhook subscribe without verified principal or recipient credential
   fails closed with categorized reason; forwarded headers/caller-id arguments ignored for
   identity.
7. Signature challenge: fresh single-use challenge, constant-time echo check, `-32015` on
   failure; cached verification bounded.
8. Provider signatures: Standard Webhooks HMAC verifies against reference vectors (Python/Node
   interop); `webhook-id` == `eventId`; exact-bytes signing.
9. SSRF/DNS: private/loopback/link-local/CGNAT destinations rejected; multi-address
   resolution all-validated; dial-by-IP with TLS hostname preserved; redirects refused;
   invalid destination surfaces as categorized error, not a crash.
10. Replay/cursor/truncated: disconnect → resume from persisted cursor; board-reset detection
    re-baselines and emits `kanban.board.resynced`; stale-cursor poll returns `truncated: true`.
11. Crash recovery: kill/restart mid-stream resumes without gaps beyond at-least-once
    duplicates; outbox drains idempotently.
12. Retry/drop: bounded exponential backoff + jitter; quota enforcement; drop-and-audit past
    the bound; no infinite loop on a persistently failing receiver.
13. Event storms: heartbeat-heavy board yields zero webhook deliveries by default;
    `commented`-on subscriber demonstrates the documented self-trigger loop behavior.
14. Lifecycle semantics: completion / review-requested / changes-requested / blocked /
    unblocked / ready / archived / terminated map and filter exactly as §5.1;
    retry-vs-terminal distinction preserved in `run_failed` payloads.
15. Expiry/refresh/unsubscribe: TTL grant + `refreshBefore`; expiry reclaims; unsubscribe
    stops delivery immediately; credential rotation/revocation honored at delivery time.
16. Poll fallback parity: `kanban_events_poll` works for a tool-only client with cursors,
    filters, and the same envelopes as webhook delivery; discovery/policy parity with the
    existing tool surface.
17. Wire compatibility: `events/*` Extension answers on both legacy `initialize` and
    `2026-07-28` `server/discover` capability advertisement; unsupported modes are never
    advertised; Inspector round-trip (verify against current Inspector, issue #3655 caveat).

## 10. PR plan (separate commits, PR-ready)

1. `events`: normalizer + catalog + envelope + filters (pure, unit-tested).
2. `events`: durable subscriber store + cursors/outbox + audit (state dir, 0600).
3. `events`: EventTail WS client (optional extra if needed) + board-reset detection.
4. `events`: poll tool pair + policy/annotation parity + docs.
5. `events`: webhook delivery plugin (challenge, HMAC, SSRF transport, retries/quota).
6. `events`: ChatGPT-compatible `events/*` Extension + capability manifest + README section.
7. `tests`: full §9 suite with fake Hermes stream + fake authenticated receiver.

Each commit independently reviewable; disabled-by-default invariant preserved throughout;
no Hermes-side changes; no publishing/deployment in the PR series.


## 11. Documented wire-contract reconciliation (post-review fix)

Live verification of the published image found two defects; both are fixed here.
Authoritative sources re-fetched 2026-12-25: the OpenAI "MCP Events" plugin docs
(https://developers.openai.com/plugins/build/mcp-events) and the MCP ext-events
working-group repository (https://github.com/modelcontextprotocol/ext-events,
beta schema `schema/beta/schema.json`, SEP-3415).

### 11.1 Runtime image ships the locked `[events]` extra

The Dockerfile ran `uv sync --frozen --no-dev` without extras, so the deployed
`/app/.venv` lacked `websockets` even with events enabled (WS tails could not
ingest; the events cursor stayed 0). Both runtime `uv sync` steps now pass
`--extra events`; the lockfile already pins `websockets` under the optional
extra. The runtime feature remains **disabled by default** (`HERMES_KANBAN_EVENTS`
opt-in): the extra is installed, not imported, until enabled mode opens tails.
CI now smokes the events-enabled container (51 tools, `capabilities.events`,
`events/list` definitions, fail-closed anonymous subscribe) and asserts the
packaged image imports `websockets`.

### 11.2 Documented capability advertisement

ChatGPT discovers events via `capabilities.events` in the `initialize` response
(legacy handshake) and in `server/discover` (protocol `2026-07-28`). The SDK's
`ServerCapabilities` model has no `events` field, so
`EventsCapabilityMiddleware` (registered only when the hub is wired) injects an
empty `events` settings object into the serialized result inside the middleware
chain, after the per-version surface sieve — verified on the raw wire in both
eras. The SEP-3415 `extensions["io.modelcontextprotocol/events"]` manifest stays
advertised through the SDK Extension registry (typed in-memory path); note the
SDK's raw-wire sieve drops `extensions` from initialize results, which is why
the `events` capability is the load-bearing advertisement.

### 11.3 Documented `events/*` request/response shapes

- `events/list` returns `{"events": [definitions], "resultType": "complete"}`:
  one definition per stable event name with `description`, `delivery: ["webhook"]`,
  `inputSchema` (board/task_id filters, `additionalProperties: false`) and
  `payloadSchema` (exactly the normalized envelope `data` keys). The previous
  aggregate shape (subscriptions/eventTypes/boards/cursor) moves to an explicit
  compatibility route: `events/list` with `view: "state"`.
- `events/subscribe` accepts `{name, arguments, delivery: {mode, url, secret},
  ttlMs?, cursor?}` and returns `{id, refreshBefore, cursor, truncated,
  resultType}` (+ `deliveryStatus` on refresh of an existing identity). The
  ChatGPT-supplied `whsec_` secret (24-64 decoded bytes) is stored and used for
  signing; a replacement secret at re-subscribe rotates through a bounded
  dual-signature window (Standard Webhooks space-separated signatures).
  `ttlMs` absent -> server default grant; explicit `null` -> no expiry
  (`refreshBefore: null`); positive -> the requested grant (never more);
  zero/negative/oversized (>30 days) -> `-32602` `ttl_out_of_range` (never a
  silent default). Subscription IDs stay deterministic from (principal,
  delivery, callback URL, scope-with-name), so creation and refresh are
  idempotent.
  **Transactional acceptance**: the record upsert/revive and any secret
  rotation commit only after the fresh challenge verifies (one atomic batch):
  a rejected challenge leaves the store exactly as it was — no active record
  for a new identity, the previous good grant/secret intact for a refresh, a
  revoked record stays revoked — and a concurrent unsubscribe landing during
  the awaited verification stays committed-revoked, receiving nothing
  unverified. **Ownership** is checked against the correct principal: A and B
  can both hold a record for the same URL+scope (distinct deterministic
  identities); B stops B's own; a principal with no record of its own gets
  `-32024` when another principal holds the URL+scope (never a silent `{}`).
  **Resume cursor** (`cursor: "<board>:<row>"`): the retained window strictly
  newer than the cursor replays into the subscriber outbox (deduplicated
  against acknowledged deliveries), the returned `cursor` is the current tail
  position, and `truncated: true` explicitly flags a requested position
  outside the retained window — older than evicted history, ahead of the board
  tail (board-reset aware: a dead-generation cursor above the re-baselined
  tail), or on a board outside the subscription scope; a malformed cursor is
  `-32602` `cursor_invalid`. Nothing is silently lost.
- Callback verification before acceptance: fresh single-use challenge,
  `webhook-id` shaped `msg_verification_<rand>`, signed with the subscription
  secret, `X-MCP-Subscription-Id` correlation header on verification and
  deliveries, 2xx + constant-time challenge echo required, success cached per
  (principal, URL) for a bounded period.
- `events/unsubscribe` accepts `{name, arguments, delivery: {mode, url}}` and
  returns `{}`; idempotent (unknown subscription -> `{}`) and authorized against
  the connected principal/credential (mismatch -> `-32024` ForbiddenError).
- The legacy generic route is preserved explicitly: subscribe by `callback_url`
  (server-generated secret), unsubscribe by `subscription_id`, and the
  `kanban_events_list`/`kanban_events_poll` tool pair remains the universal
  poll fallback. No false capability claims: poll/stream/gap/terminated are
  never advertised as native modes.
- Error codes: `-32015` CallbackEndpointError with categorized `data.reason`
  per the published OpenAI docs (registration/identity/url/challenge failures);
  `-32023` NotFoundError (`data.kind: "event"`), `-32024` ForbiddenError,
  `-32025` ResourceExhaustedError, `-32026` UnsupportedError per the ext-events
  beta schema. Known divergence: the beta schema numbers CallbackEndpointError
  `-32027`; the published OpenAI contract wins for ChatGPT compatibility.

### 11.4 Cloudflare-authenticated deployment identity assessment

The production endpoint sits behind the deployment's auth proxy (Cloudflare/NPM
OAuth route) which authenticates the *HTTP hop*, but the container's MCP layer
receives no verifiable client identity unless the deployment wires SDK-level
auth (token verifier / OAuth introspection) that populates
`authenticated_principal`. Without that, every ChatGPT session is anonymous at
the MCP layer, so webhook registration fails closed unless an operator-owned
recipient credential (`HERMES_KANBAN_EVENTS_CREDENTIALS`, additive `credential`
field) is presented at subscribe time — the deployment already configures one.

To register ChatGPT callbacks per-user (principal-bound subscriptions), the
deployment would need additional supported credential/identity integration:
MCP-level auth on the endpoint (e.g. the SDK auth middleware verifying the
proxy's asserted identity) so the verified principal binds to the subscription
record. Forwarded headers alone are data, never identity; no principal is
manufactured and Cloudflare is unchanged by this fix. Anonymous registration
stays rejected end-to-end (verified on the wire in CI and in
`tests/test_events_wire.py`).

### 11.5 Optional MCP-level bearer auth (implemented; design input t_e6f25521 #233)

The selected route is the proven NPM origin-injection pattern plus an app-side
static verifier: a reverse proxy overwrites `Authorization` with the app bearer
only for tunnel-peer requests carrying the Cloudflare Access JWT assertion, and
the application verifies that bearer itself. ChatGPT custom headers are neither
required nor proven.

- App side (`src/hermes_kanban_mcp/auth.py`): optional
  `HERMES_KANBAN_MCP_ACCESS_TOKEN` (>=32 chars, fail-fast on a short value).
  `StaticTokenVerifier` implements the SDK `TokenVerifier` protocol
  (`secrets.compare_digest`) and yields
  `AccessToken(client_id="bearer:kanban-mcp", scopes=[])`; `build_server` passes
  `token_verifier` + `AuthSettings(issuer_url=resource_server_url=<public URL>,
  validate_token_resource=False)` so the SDK's `RequireAuthMiddleware` gates
  every MCP route (structured `401`, `WWW-Authenticate` with resource metadata).
  Unset → no verifier, byte-identical trusted-LAN behavior, credential route
  unchanged. The public URL defaults to the bind `http://<host>:<port>`;
  `HERMES_KANBAN_MCP_PUBLIC_URL` overrides it.
- Principal binding: `authenticated_principal` yields the stable
  credential-bound principal; the extension binds subscribe/refresh/unsubscribe
  owners with zero extension changes and no additive `credential` parameter.
- Credential route distinction (compatibility kept; migration is additive):
  `HERMES_KANBAN_MCP_ACCESS_TOKEN` is the plain dedicated bearer (the NPM
  `API_ACCESS_TOKEN` pattern) — SDK-verified, one stable service principal, no
  `name:token` parsing, no additive `credential` parameter.
  `HERMES_KANBAN_EVENTS_CREDENTIALS` is the legacy operator route — comma-
  separated `name:token` pairs presented at subscribe time, binding
  `credential:<name>` principals; its parse errors redact the token (name-only
  reporting). Both routes may coexist during migration; recipients move to the
  bearer route by presenting the SDK bearer (then no legacy fallback is
  required) — nothing is removed without that migration path.
- Ownership hardening: legacy unsubscribe by `subscription_id` re-proves
  ownership (owning credential or verified principal; anonymous → `-32015`,
  mismatch → `-32024`); cross-principal refresh stays a new deterministic
  identity, so no principal can refresh or revoke another's subscription.
- Diagnostics: `events/list` `view: "diagnostics"` returns redacted
  per-subscription categories (owner kind, lifecycle state, delivery health,
  challenge verification, store counters) with no URLs, secrets or auth values.
- Trust model: only app-side bearer verification grants a principal. The Access
  JWT is not parsed; no caller-supplied identity header is trusted. Cloudflare
  Access gates the edge; the bearer gate is the app principal (established
  separately, per the P30 directive). Per-user identity (JWT validation) is
  deferred and explicitly out of scope.
- LAN compatibility: auth enabled → LAN clients must send the bearer explicitly
  (non-tunnel peers are never injected; fail closed); auth disabled → nothing
  changes.
- Negative matrix (`tests/test_mcp_auth.py`): missing/wrong bearer `401` on
  initialize; valid bearer `200` + events surface; principal != `credential:*`;
  ownership isolation; legacy fail-closed; auth-disabled regression
  byte-identical; token never in stderr. Proxy-side injection probes belong to
  the staging card (t_3124cffc), not this change.


## 12. Consolidated dev-baseline correction (Vera t_6803e80b, findings N1–N4)

Bounded correction on the consolidated dev branch at baseline
`c5eb1f6b67eadea950ba3bbd48ccde3ee4026d46`; synthetic local events, mocked
services and regression tests only (`tests/test_events_baseline_regressions.py`,
each RED on the baseline). No provider integration, no live-system change.

- **N1 subscription transaction isolation.** `events/subscribe` stages the
  intended grant in a memory-only provisional area (`SubscriberStore.
  stage_upsert`/`commit_staged`/`discard_staged`) instead of opening a
  store-wide batch across the awaited HTTPS challenge. Concurrent independent
  writes (other grants, revokes, ingest batches, drains) commit immediately
  and are never rolled back by a failed refresh. One reservation per subscription
  identity permits an exact-attempt commit/discard; an overlapping refresh returns
  a retryable subscription-in-progress error instead of replacing the reservation. A rejected or cancelled
  verification discards only the staged copy: no active record, the previous
  good grant/secret intact, the prospective credential never exposed.
  Documented revoke ordering: an unsubscribe landing during verification marks
  the staged copy revoked and the committed record stays revoked (no
  unverified delivery). The verified grant and its bounded replay commit in
  ONE atomic batch, so a commit failure propagates before the RPC reports
  success and nothing lands half-way.
- **N2 source reset evidence.** The production probe reads the retained-row
  maximum from `GET /board`, not an allocation high-water. A maximum below the
  saved event cursor flags reconciliation without mutating the cursor or generation.
  A decline relative only to the previous probe is not itself a reset signal.
  Missing or invalid values stay unknown absent a prior reconciliation flag. Only an authoritative injected allocation provider can
  trigger automatic rebaseline. See §5.4 for reconciliation.
- **N3 client generation recovery.** Save and pass the returned `generation`
  with `next_cursor`. A generation mismatch or dead-generation cursor above
  the current tail reports a gap and resumes the retained current-generation
  rows. A resync notice has a stable generation-specific event identity,
  a previous cursor and a new baseline, and never advances ordinary row
  pagination. Each poll can return up to the requested row limit plus one
  matching control notice. Legacy pollers that omit generation may see that
  notice repeatedly; deduplicate by `eventId`. Old stored resync records are
  recognized by their event type, not their obsolete numeric cursor.
- **N4 native bounded replay.** The retained-window replay enqueues within
  the finite remaining outbox capacity (existing pending rows, retry state
  and acknowledged deliveries accounted for; deduplicated) and reports an
  explicit `replay` summary `{queued, remaining, complete, resumeCursor}`.
  An over-capacity replay is never claimed complete; `resumeCursor` is a
  bounded continuation when capacity is drainable. The finite live outbox
  bound (`OUTBOX_MAX` drop-and-audit backstop) is preserved. Terminal records
  keep their physical slots until eviction or authorized revocation; replay
  neither evicts active items nor resets terminal retry budgets automatically.
  Retained terminal losses anywhere in the subscription add `terminalSlots`
  and `reconciliationRequired: true`, even before the requested continuation.
  A dropped match within the requested page also counts toward `remaining`
  and `unrecoverable`, blocking cursor advancement past that gap.
  `terminalCapacityBlocked: true` identifies a full terminal-only queue with
  unresolved matches; waiting cannot free slots. Repair the receiver, reconcile
  canonical task state and retain the last confirmed cursor. The authorized
  owner can then explicitly unsubscribe/re-subscribe from that checkpoint
  (revocation discards queued items, so account for any active deliveries).
  A retention gap must be reconciled against current state. `complete` describes
  the requested replay window, not confirmed delivery or absence of earlier
  loss. The top-level `cursor` is the current source tail for a single-board grant,
  not the continuation; it is null for a multi-board grant. Terminal loss accounting
  covers the entire subscription, whereas `remaining`, `unrecoverable`, `complete`
  and `resumeCursor` describe the requested board's replay. After accounting for
  losses and active deliveries, keep a confirmed checkpoint per affected board
  and replay each board separately on the same authorized grant.

Known limitations (unchanged scope): single-server-process store (no
multi-writer coordination, no crash-fsync proof across machine loss);
overlapping same-identity refreshes receive an explicit retryable conflict;
the current upstream adapter cannot prove board recreation from a retained-row
maximum (no upstream identity marker); at-least-once delivery within retention, not exactly-once.

### Event store recovery and delivery boundaries

Only a missing state file starts a fresh event store. If an existing store is unreadable,
malformed or incompatible, events-enabled startup fails without replacing it. Stop the
service, retain the original file and restore a verified compatible backup before restarting.
The current writer uses store format 2 and accepts version 1. On migration, a v1
reset board's coverage markers may be from an older generation, so the committed
tail remains unchanged and earlier coverage becomes unknown; retained history,
events, grants and queues remain intact. A successful later mutation persists
the migrated format atomically. Back up before upgrading; to downgrade to a writer
that only supports format 1, stop the service and use the appropriate pre-upgrade
backup (reconcile any work since that backup). Genuine invalid fields still fail
without replacing the original file. The decoder rejects duplicate object members
at any nesting level, nonstandard numeric constants and overflowing floats before
migration or validation; the writer refuses non-finite numbers before replacement.
Do not substitute an empty store unless you deliberately accept loss of subscriptions,
cursors and pending deliveries and reconcile all affected clients. Single-writer storage
does not claim power-loss durability. Callback contexts use their own SQLite database.

Webhook traffic uses separate TLS connections per request, bounded total request time,
and bounded challenge response reads. Up to eight recipients may progress at once;
each recipient retains delivery ordering. New grants are limited to 256 live or retained
records, the global pending outbox to 4096 entries (terminal entries remain individually bounded), and verification proofs to 512 cache entries.
Expired/revoked records are retired after seven days. Capacity failures remain visible in
counters and audit; reconcile from the canonical board when delivery is incomplete.

Legacy registration returns a signing key for bootstrap and an explicit
`verificationStatus: pending` until proof exists. It does not guarantee an endpoint is ready;
the first queued send requires verification before event data leaves. Legacy TTL is positive,
finite, and at most 30 days. Prefer the native verified-before-acceptance route.
Native age filtering (`max_age_ms`) is unsupported; replay uses cursors.

On first connection the hub checkpoints a source baseline before opening the stream.
A retained maximum is only an initial observation, never proof of a board reset. If it
cannot establish a baseline, the hub reports initialization unknown and retries.
While uninitialized, subscriptions report an uncertain checkpoint; reconcile canonical
task state. Poll coverage distinguishes contiguous observed history, a confirmed gap,
and unknown coverage before the baseline; `truncated` remains a conservative recovery signal.
The static service identity and redacted subscription diagnostics are intended for trusted
operators, not tenant isolation.
