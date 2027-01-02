# Technical reference

For an introduction and quick start, see the [README](../README.md). This page contains the full tool catalog, configuration, event protocol and development details.

A few routes are intentionally not exposed as ordinary tools:

- **Admin writes:** creating, updating, deleting, switching, exporting and importing boards;
  editing or auto-generating profile descriptions; changing orchestration settings. These are
  Hermes administration, not agent work, and some do a lot of damage, such as hard-deleting a
  whole board or rewriting `config.yaml`. Use the dashboard or the `hermes` CLI for them. Their
  read-only counterparts (`kanban_list_boards`, `kanban_list_profiles`,
  `kanban_get_orchestration`) are included for debugging.
- **The `/events` WebSocket:** MCP tools are request/response, and `kanban_show` already
  returns a task's events. The optional event subsystem consumes the stream internally.

The full list with reasons is `EXCLUDED_ROUTES` in `src/hermes_kanban_mcp/server.py`.

## Choosing which tools are on

Agents get only the tools you enable. Each tool is one capability: status changes are split one
per verb (complete, request review, reopen review, block, schedule, move, reopen, archive), with no
generic "set status" tool. So you can, for example, allow filing and commenting but never
completion. Tools can be restricted at the client or at the server. MCP annotations describe read-only,
destructive and idempotent operations for clients that support annotation-based filtering.

The server supports `HERMES_KANBAN_TOOLS` (allowlist) and
`HERMES_KANBAN_EXCLUDE_TOOLS` (denylist), both comma-separated names, globs or presets:
   - `@core`: the original five (list, show, create-to-triage, comment, unblock);
   - `@readonly`: every tool that changes nothing;
   - `@all`.

   A tool removed here doesn't exist for any client, so it's the strongest of the three. For
   example, `HERMES_KANBAN_TOOLS=@core` restores the v0.1.0 behavior exactly, and
   `HERMES_KANBAN_EXCLUDE_TOOLS=kanban_delete*,kanban_bulk_update,kanban_terminate_run`
   keeps everything except those.

`kanban_bulk_update` can set any status on many tasks at once, which gets around per-verb
toggles. Only enable it for agents you'd also trust with `kanban_complete` and `kanban_archive`.

## Discovery mode (optional)

`HERMES_KANBAN_META_TOOLS=true` (or `--meta-tools`) collapses the 49-tool default (51 with events, 55 with callback contexts) typed surface to two meta
tools, for clients that struggle with a large tool list:

- `kanban_discover(query, category)` — searches the tool catalog: names, descriptions, input
  schemas and annotation hints. An empty query returns a per-category index; results are
  capped (`total_matching`/`truncated` report what was cut). It never touches the board.
- `kanban_call(tool, args)` — runs a catalogued tool. Args are validated against that tool's
  own schema before dispatch — the same handler and validation as typed mode. Unknown names
  return close matches, and `kanban_call` cannot call itself.

With events and callback contexts enabled, the four context tools below also appear in discovery mode.

The full typed surface stays the compatibility default; nothing changes unless you opt in.
`HERMES_KANBAN_TOOLS`/`HERMES_KANBAN_EXCLUDE_TOOLS` (names, globs, `@core`, `@readonly`,
`@all`) apply to the catalog too: disabled tools are invisible to `kanban_discover` and
rejected by `kanban_call`. Only an explicit deny removes a meta tool itself.

One tightening applies in discovery mode: `kanban_call` enforces the bulk policy, so a
`kanban_bulk_update` whose verbs map to disabled tools (e.g. `status=done` while
`kanban_complete` is off) is refused with a `bulk_policy` error — the bulk path cannot bypass
per-verb toggles. The check is state-sensitive and fails closed: the bulk endpoint carries no
per-id status guard, so a target status requires ALL the per-verb tools the core dispatch can
invoke for it (e.g. `ready` needs move, reopen, reopen_review, reclaim and unblock enabled);
`result`/`summary`/`metadata` are required only of the verb that consumes them for the
payload's status. Typed `kanban_bulk_update` keeps its documented bypass.

Meta annotations are conservative: `kanban_discover` is read-only and idempotent (catalog
lookup only); `kanban_call` is non-read-only and potentially destructive, because it can run
any catalogued tool.

## Tools

"Kind" is the tool's MCP annotation. **destructive** tools decide outcomes, stop workers, or
delete things. LLM tools call Hermes' auxiliary model and take a while (see `HERMES_LLM_TIMEOUT`).

#### Core (the v0.1 set, `@core`)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_list` | `GET /board` | read-only | List Kanban task summaries (id, title, status, assignee, priority, link/comment counts) so you can discover task ids. Client-side `skip`/`search` (title substring) page and filter large boards. |
| `kanban_show` | `GET /tasks/{task_id}` | read-only | Read a task's state: title, body, status, assignee, latest summary, comments, recent events, attachments, runs, links and child results. Bulky sections are compact by default (50 items each, `<section>_truncated` counts); pass `expand` to return them uncapped. |
| `kanban_create` | `POST /tasks` | write | File a new task into the Triage column. |
| `kanban_comment` | `POST /tasks/{task_id}/comments` | write | Append a durable comment to a task's thread (questions, findings, rationale). |
| `kanban_unblock` | `PATCH /tasks/{task_id}` | write | Unblock a blocked (or scheduled) task. |

#### Create, edit, assign, delete

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_create_task` | `POST /tasks` | write | Create a task with every option Hermes supports (assignee, parents, workspace, model overrides, `completion_contract`, `initial_status`, `max_retries`, `branch_name`). The last four require a Hermes whose `CreateTaskBody` accepts them; unsupported options are refused before creation. |
| `kanban_edit` | `PATCH /tasks/{task_id}` | write | Edit a task's content and settings (title, body, priority, model/reasoning overrides). |
| `kanban_assign` | `POST /tasks/{task_id}/reassign` | write | Assign (or unassign) a task's profile. |
| `kanban_delete` | `DELETE /tasks/{task_id}` | **destructive** | Permanently delete a task (no undo). |

#### Status changes (one tool per verb)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_complete` | `PATCH /tasks/{task_id}` | **destructive** | Mark a task done (also how a review is approved). |
| `kanban_request_review` | `PATCH /tasks/{task_id}` | write | Send a 'ready' task to the Review column (optionally to a specific reviewer profile). |
| `kanban_reopen_review` | `PATCH /tasks/{task_id}` | **destructive** | Reject a review: send a task in 'review' back for more work (ready, or todo while a parent is open). |
| `kanban_block` | `PATCH /tasks/{task_id}` | write | Block a 'ready' task (Hermes allows nothing else here). |
| `kanban_schedule` | `PATCH /tasks/{task_id}` | write | Park a todo/ready/blocked task in 'scheduled' (waiting on time or an external event). |
| `kanban_move` | `PATCH /tasks/{task_id}` | write | Move an open task between triage, todo and ready. |
| `kanban_reopen` | `PATCH /tasks/{task_id}` | **destructive** | Reopen finished (done or archived) work. |
| `kanban_archive` | `PATCH /tasks/{task_id}` | **destructive** | Archive a task (hidden from the board, kept in history). |
| `kanban_bulk_update` | `POST /tasks/bulk` | **destructive** | Apply one change to many tasks; returns a per-id ok/error list (not atomic — a failed id does not abort its siblings). With `HERMES_KANBAN_BULK_STRICT`, operations whose per-verb tool is disabled are rejected instead of bypassing it. |

#### Dependencies

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_link` | `POST /links` | write | Make child_id depend on parent_id. |
| `kanban_unlink` | `DELETE /links` | **destructive** | Remove a dependency. |

#### Workers, runs, dispatch

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_reclaim` | `POST /tasks/{task_id}/reclaim` | **destructive** | Stop a running task's worker now (SIGTERM, then SIGKILL) and return the task to the queue. |
| `kanban_active_workers` | `GET /workers/active` | read-only | Every running worker: run id, task, profile, pid, heartbeat and claim expiry. |
| `kanban_get_run` | `GET /runs/{run_id}` | read-only | Read one run (attempt) of a task: status, outcome, summary, timings. |
| `kanban_inspect_run` | `GET /runs/{run_id}/inspect` | read-only | Live process stats for a run's worker (alive, cpu, memory, threads, command line). |
| `kanban_terminate_run` | `POST /runs/{run_id}/terminate` | **destructive** | Kill an in-flight run's worker (same effect as kanban_reclaim on its task). |
| `kanban_task_log` | `GET /tasks/{task_id}/log` | read-only | Worker stdout/stderr log for a task (the last `tail` bytes; default 20000). |
| `kanban_dispatch` | `POST /dispatch` | write | Run one dispatcher pass now (instead of waiting for the ~60 s tick): spawns workers for ready, assigned tasks. |

#### Board-level reads

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_stats` | `GET /stats` | read-only | Counts per status and per assignee, plus the age of the oldest ready task. |
| `kanban_assignees` | `GET /assignees` | read-only | Profiles that tasks can be assigned to (configured profiles plus any in use on the board). |
| `kanban_diagnostics` | `GET /diagnostics` | read-only | Tasks showing distress signals (stuck, crash loops, stale claims...), worst first. |
| `kanban_workflow` | `GET /workflow` | read-only | The board workflow: columns in order and which manual moves are allowed. |
| `kanban_config` | `GET /config` | read-only | Kanban dashboard preferences (default tenant, lane-by-profile, archived default, markdown). |
| `kanban_model_options` | `GET /model-options` | read-only | Providers and models valid for model_override. |
| `kanban_projects` | `GET /projects` | read-only | Projects a board can be scoped to (id, slug, name, primary path). `all_agents=true` returns every agent's projects (id, name, owner profile). |

#### Auxiliary-LLM helpers (slow)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_specify` | `POST /tasks/{task_id}/specify` | write, LLM | Have Hermes' specifier model rewrite a triage task into a full spec (title + body). |
| `kanban_decompose` | `POST /tasks/{task_id}/decompose` | write, LLM | Have Hermes' decomposer fan a triage task out into child tasks (returns child_ids). |
| `kanban_estimate` | `POST /tasks/{task_id}/estimate`<br>`POST /estimate` | read-only, LLM | Rough effort estimate (tokens, S/M/L complexity, rationale) from Hermes' auxiliary model. |

#### Attachments

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_list_attachments` | `GET /tasks/{task_id}/attachments` | read-only | List a task's attachments (id, filename, content type, size, uploader). |
| `kanban_get_attachment` | `GET /attachments/{attachment_id}` | read-only | Download an attachment. |
| `kanban_upload_attachment` | `POST /tasks/{task_id}/attachments` | write | Attach a file to a task (workers can read it). |
| `kanban_delete_attachment` | `DELETE /attachments/{attachment_id}` | **destructive** | Delete an attachment (file and record). |

#### Notifications

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_home_channels` | `GET /home-channels` | read-only | Messaging platforms with a configured home channel (Telegram, Discord, ...). |
| `kanban_home_subscribe` | `POST /tasks/{task_id}/home-subscribe/{platform}` | write | Send a task's updates to a platform's home channel. |
| `kanban_home_unsubscribe` | `DELETE /tasks/{task_id}/home-subscribe/{platform}` | write | Stop sending a task's updates to a platform's home channel. |

#### Events (optional — only when the event subsystem is enabled)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_events_list` | `WS /events` (internal tail) | read-only | Catalog of normalized event types, board cursor, filtered/paginated redacted subscriptions and optional delivery diagnostics. |
| `kanban_events_poll` | `WS /events` (internal tail) | read-only | Cursor-based event polling for clients without native MCP events. Same envelopes as webhook delivery; dedup on `eventId`; advance with `next_cursor` and `generation`; `truncated: true` signals a history or generation gap. A resync notice does not advance row pagination. |

#### Callback context records (optional)

These four tools require both events and contexts to be enabled, and a verified transport principal. See the [shared callback inbox guide](client-integration.md#optional-shared-callback-inbox-and-fresh-session-handoff).

| Tool | Kind | What it does |
| --- | --- | --- |
| `kanban_callback_context_save` | write | Register a bounded, owner-scoped context for an exact task event and source checkpoint. |
| `kanban_callback_context_get` | read-only | Read an authorized context by its opaque ID. |
| `kanban_callback_context_list` | read-only | List the authenticated owner's context metadata. |
| `kanban_callback_context_revoke` | **destructive** | Revoke a context and prevent further context-only sends that are not already in flight. |

#### Boards, profiles & orchestration (read-only)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_list_boards` | `GET /boards` | read-only | Every board with task counts, its project, and which one is current. |
| `kanban_list_profiles` | `GET /profiles` | read-only | Installed Hermes profiles with their model, provider, description and skill count. |
| `kanban_get_orchestration` | `GET /orchestration` | read-only | Orchestration settings: orchestrator profile, default assignee, auto-decompose, auto-promote-children (explicit and resolved values). |

#### Workflow guides (callable fallback)

| Tool | Hermes route | Kind | What it does |
| --- | --- | --- | --- |
| `kanban_guide_list` | *(bundled content)* | read-only | List the bundled workflow guides (topic, domain, tools covered, resource uri). |
| `kanban_guide_get` | *(bundled content)* | read-only | Read one workflow guide (markdown) — the same content as the `kanban://guides/*` MCP resources. |

### Status guards

Hermes has no dedicated unblock, reopen or move routes. The dashboard does all of them with
`PATCH /tasks/{id}` and a target status, and that PATCH means different things depending on the
task's *current* status:

- `ready` from `blocked`/`scheduled` unblocks it;
- `ready` from `review` reopens the review, which is a verdict;
- `ready` from `running` reclaims the run and kills the worker.

- moving a `done`/`archived` task back re-gates its dependents and stops their workers.

Blocking, scheduling or requesting review on a `running` task also ends the live run.

So the tools that use it read the task first and refuse the wrong starting status, without
sending the PATCH. These checks describe intended use, not an atomic authorization boundary. A concurrent
state transition can change what the PATCH does; the server needs an upstream conditional
expected-status operation to guarantee that non-destructive calls cannot stop a worker.

- `kanban_unblock` accepts only `blocked`/`scheduled`.
- `kanban_reopen_review` accepts only `review`.
- `kanban_reopen` accepts only `done`/`archived`.
- `kanban_move` refuses `running`, `review`, `done` and `archived`.
- `kanban_block`, `kanban_schedule` and `kanban_request_review` refuse `running`. Use
  `kanban_reclaim` (destructive) first; it returns the task to `ready`.

A small race remains: the status could change between the read and the PATCH.

`kanban_bulk_update` bypasses these guards by design (it can complete, reopen, reclaim or
archive many tasks at once). Set `HERMES_KANBAN_BULK_STRICT=true` (or `--bulk-strict`) to make
it reject any operation whose per-verb tools are disabled — bulk still does not execute each standalone starting-state guard. The check is state-sensitive and fails closed: the bulk endpoint carries no per-id
status guard, so a target status requires ALL the per-verb tools the core dispatch can invoke
for it (e.g. `ready` needs move, reopen, reopen_review, reclaim and unblock enabled), and
`result`/`summary`/`metadata` are required only of the verb that consumes them for the
payload's status (`done` → complete, `review` → request_review). Default off preserves the
documented bypass.

`kanban_create` always files into Triage and has no assignee argument, so you can enable it
without allowing dispatch. `kanban_create_task` has every option; an assigned, ungated task
lands in `ready` and can be picked up by a worker immediately. Its four newer options
(`completion_contract`, `initial_status`, `max_retries`, `branch_name`) are refused before
creation unless a fresh Hermes OpenAPI probe at the configured mount establishes that
this core's `CreateTaskBody` accepts them. Plain creates do not probe. This is a preflight,
not an atomic guarantee across mixed-version backends or a backend changing between
requests; use a homogeneous Hermes deployment. Never create-then-detect.

## Workflow guides (bundled skills)

The guides ship in the installed package (`src/hermes_kanban_mcp/skills/`).
They cover task creation, delegation, reviews and handoffs, diagnostics, safe
state changes, Hermes notifications, attachments, optional event callbacks
and optional shared callback context records.

- **MCP resources:** `resources/list` exposes a versioned index at
  `kanban://guides/index` and one Markdown resource per relevant topic.
- **Callable fallback:** `kanban_guide_list` and `kanban_guide_get` expose
  the same versioned content for clients that only support tools. In discovery
  mode, invoke them through the catalog dispatcher.

The index and both access paths reflect the actual server's selected tools.
A topic is omitted when none of its workflow-specific tools are executable;
optional event and context guides appear when their related capabilities
are available. Partially applicable guides identify unavailable tool names
and instruct the assistant to skip disabled steps, not work around them.
The tool list in each manifest row contains available tools and
`unavailable_tools` identifies other references. Native events are a separate
protocol capability: the callback guide remains available when that protocol is
enabled even when both event polling tools are disabled. Filtering tools does
not disable the events extension itself.

The index remains readable as documentation even when the callable guide
tools are disabled. It is not an authorization mechanism or an alternate
path to disabled capabilities. Actual API tools enforce permissions and
tool selection.

## Configuration

| Env var             | Flag            | Default       | Purpose |
| ------------------- | --------------- | ------------- | ------- |
| `HERMES_URL`        | `--hermes-url`  | *(required)*  | Hermes gateway Webapp base URL (gateway Webapp default 9120; standalone `hermes serve`/`hermes dashboard` default 9119 — use whichever one you run), e.g. `http://hermes.lan:9120`. A path prefix (from a reverse proxy) is kept. |
| `HERMES_TOKEN`      | (env only)      | none          | Sent as `Authorization: Bearer …`. This is Hermes' `HERMES_DASHBOARD_SESSION_TOKEN`. |
| `HERMES_BOARD`      | `--board`       | active board  | Default board slug. Each tool also accepts `board` to override it. |
| `HERMES_KANBAN_MCP_AUTHOR` | `--author`      | `hermes-kanban-mcp`  | Default author for comments, uploads, specify and decompose. |
| `HERMES_TIMEOUT`    | `--timeout`     | `30`          | HTTP timeout in seconds. |
| `HERMES_LLM_TIMEOUT` | `--llm-timeout` | `180`        | Timeout for the auxiliary-LLM tools (specify, decompose, estimate). |
| `HERMES_KANBAN_TOOLS` | `--tools`     | all tools     | Allowlist: names, globs, `@core`, `@readonly`, `@all`. |
| `HERMES_KANBAN_EXCLUDE_TOOLS` | `--exclude-tools` | none | Denylist, same syntax. |
| `HERMES_KANBAN_BULK_STRICT` | `--bulk-strict` | off | Reject `kanban_bulk_update` operations whose per-verb tools are disabled (state-sensitive fail-closed union). |
| `HERMES_KANBAN_META_TOOLS` | `--meta-tools` / `--no-meta-tools` | off | Discovery mode: expose `kanban_discover` + `kanban_call` only (see above). |
| `MCP_TRANSPORT`     | `--transport`   | `stdio`       | `stdio`, `streamable-http` or `sse`. |
| `MCP_HOST`          | `--host`        | `127.0.0.1`   | Bind address for the HTTP transports. Use `0.0.0.0` in a container. |
| `MCP_PORT`          | `--port`        | `8000`        | Port for the HTTP transports. The MCP endpoint path is `/mcp`. |
| `HERMES_KANBAN_MCP_ACCESS_TOKEN` | (env only) | none | Optional NPM-style bearer gate for the HTTP transports (>=32 chars; a short value fails fast at startup). When set, every MCP request must carry `Authorization: Bearer <token>`; unset keeps the anonymous trusted-LAN default. |
| `HERMES_KANBAN_MCP_PUBLIC_URL` | (env only) | `http://<host>:<port>` | Public endpoint URL for the protected-resource metadata when the access token is set, e.g. `https://<your-host>`. |
| `HERMES_KANBAN_EVENTS_CONTEXTS` | (env only) | off | Enable owner-scoped callback contexts when events are enabled. See [deployment](deployment.md#optional-callback-context-records). |

### Hermes-side requirements

0. **Hermes ≥ 0.23.0** if Hermes listens on anything but loopback. The `session-token` sign-in
   provider first shipped in v0.23.0. On older versions with the sign-in gate on (any LAN bind),
   only browser-login sessions are accepted, so a static token gets `401` and `/api/status` never
   lists `session-token`. Check with `curl -s http://<host>:<port>/api/status | jq .version`.
1. **Auth token.** Hermes gates every `/api/` route. There is no UI or CLI that mints an API
   token; you provision one yourself as `HERMES_DASHBOARD_SESSION_TOKEN` in the environment of
   the Hermes gateway process, then give the same value to this server as `HERMES_TOKEN`:

   ```sh
   python3 -c 'import secrets; print(secrets.token_urlsafe(32))'   # >= 32 chars, or Hermes warns
   ```

   - Set it on the gateway's service (systemd `Environment=`, launchd plist, Docker/k8s env from a
     Secret), or as `HERMES_DASHBOARD_SESSION_TOKEN=file:/path/to/token` to read it from a secret
     file. A line in `~/.hermes/.env` works only if the launcher doesn't already inject its own
     value: an inherited value wins over `.env`.
   - Restart the gateway. If unset, Hermes mints a random per-process token you can't retrieve.
   - It can sit alongside a browser sign-in (password / OIDC / Nous); it's just one more accepted
     credential. Leave `dashboard.session_token_auth.enabled` at its default (true).
   - Verify:
     ```sh
     curl -s http://<host>:9120/api/status | jq '.auth_required, .auth_providers'   # should list "session-token"
     curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $TOKEN" \
       http://<host>:9120/api/plugins/kanban/board                                 # 200
     ```

   `API_SERVER_KEY` is **not** this token: it authenticates Hermes' separate OpenAI-compatible API
   server (port 8642), and the dashboard rejects it. Basic-auth / OIDC logins don't work either:
   they issue short-lived browser sessions, not a static credential a service can hold.

   The token is full, owner-level access to that Hermes (not just Kanban), with no per-user
   identity. Treat it like a password and keep it in a Secret.
2. **Host header.** Hermes checks the `Host` header:
   - On a specific-interface bind (e.g. `--host 192.168.1.50`), the hostname in `HERMES_URL`
     must be that bind address or the host from `dashboard.public_url`.
   - On a `0.0.0.0` bind, any host is accepted.
   - On a loopback bind, only `localhost` and `127.0.0.1` are accepted. That means a server in another container or pod cannot reach Hermes; bind Hermes to `0.0.0.0` or set
     `public_url`.
3. **Comment authors.** With a personal login (OIDC or basic auth) Hermes ignores the `author`
   you send and uses the signed-in identity. With the session token, it keeps your `author`.

## Optional event subscriptions (disabled by default)

When a client harness (e.g. a ChatGPT conversation) creates a Kanban card through this server,
the card's completion / review / blocked events can notify the subscribed client. The client controls conversation routing and whether a response is generated.
The subsystem consumes the existing authenticated Hermes dashboard `/events` WebSocket stream
(board-pinned, cursor replay) — it never reads Hermes' private SQLite and never patches the
gateway. Design and evidence: `docs/events-subsystem-design.md`; honest per-client capability
matrix: `src/hermes_kanban_mcp/events/manifest.json`.

Building a custom client? See the [provider-neutral client integration kit](client-integration.md) for SDK-free request/receiver examples and offline conformance fixtures.

**Disabled mode is the default and stays that way:** no WebSocket sockets, no outbound requests,
no state writes, no new runtime dependencies, and the tool surface is byte-identical to the base
set (the 47-tool v0.2.0 set plus the two bundled guide tools). `HERMES_KANBAN_TOOLS` /
`HERMES_KANBAN_EXCLUDE_TOOLS` govern event and context tools exactly like the rest.

### Enabling

```sh
export HERMES_KANBAN_EVENTS=1                      # opt in (1/true/yes/on)
export HERMES_KANBAN_EVENTS_BOARDS=default        # boards to tail (comma-separated; default HERMES_BOARD)
export HERMES_KANBAN_EVENTS_STATE_DIR=/data/hkbm  # persistent state (JSON store, 0600)
export HERMES_KANBAN_EVENTS_CREDENTIALS=ops:RECIPIENT_TOKEN   # operator-owned scoped bridge credentials
# optional tuning
export HERMES_KANBAN_EVENTS_TTL_SECONDS=3600      # webhook grant TTL
export HERMES_KANBAN_EVENTS_REFRESH_WINDOW=300    # refreshBefore lead time
export HERMES_KANBAN_EVENTS_DRAIN_INTERVAL=1      # outbox drain seconds
export HERMES_KANBAN_EVENTS_PAYLOAD_PREVIEW=0     # opt-in allowlisted summary preview (default: metadata-only kind)
```

Webhook tails need the optional extra: `uv sync --frozen --extra events` from a source checkout (pulls
`websockets`). Poll tools need nothing. The Docker runtime image installs the locked
`[events]` extra too, so a container only needs `HERMES_KANBAN_EVENTS=1` to enable tails —
the feature itself stays disabled by default. The dashboard WS gate accepts `?token=` on loopback /
`--insecure` deployments; ticket modes vary per deployment — verify against your Hermes
(acceptance-tested against the documented `_ws_auth_reason` semantics).

### Fail-closed identity (the critical rule)

Trusted-LAN deployments expose these tools anonymously, so webhook registration (card material
leaving the server) requires either (a) a verified authenticated principal — from the optional
MCP-level bearer auth below, or the deployment's MCP OAuth where present — or (b) an
operator-configured `name:token` recipient credential presented at `events/subscribe`
(constant-time matched, bound to the subscriber record). Anonymous + neither is rejected with
a categorized `-32015`-class error. Forwarded headers and caller-id arguments are data, never
identity. Poll subscriptions may remain anonymous (they reveal nothing the caller cannot
already read via tools). See `docs/events-subsystem-design.md` §11.4/§11.5 for the deployment
identity assessment and the implemented auth route.

### Optional MCP-level bearer auth

`HERMES_KANBAN_MCP_ACCESS_TOKEN` (>=32 chars; a short value fails fast at startup) turns on a
bearer gate for the HTTP transports: every MCP request — `initialize` included — must carry
`Authorization: Bearer <token>`, matched in constant time; missing or wrong tokens get a
structured `401`. The validated credential maps to one stable server-configured principal
(`bearer:kanban-mcp`), which the events extension binds as the subscribe/refresh/unsubscribe
owner with no additive `credential` parameter. Unset, the server stays byte-identical to the
anonymous trusted-LAN default and the `HERMES_KANBAN_EVENTS_CREDENTIALS` route is unchanged.

- The token is never logged (startup banner, errors and audit redact it); no forwarded-header
  identity is trusted; malformed configuration fails at startup.
- Proxy-agnostic: the gate only checks the `Authorization` header. Any trusted reverse proxy
  that terminates TLS and passes the header through — or injects a static bearer after
  validating the platform's own origin assertion (one worked example: Cloudflare Access →
  cloudflared origin JWT → NPM-injected bearer, `docs/events-subsystem-design.md` §11.5) —
  works unchanged. No dependency on a specific proxy, domain or vendor.
- LAN compatibility: with auth enabled, LAN clients that need the endpoint must send the
  bearer header explicitly (a proxy injects it only for tunnel peers carrying the Access JWT
  assertion — a staging concern, `docs/events-subsystem-design.md` §11.5); with auth disabled
  nothing changes.
- Ownership is fail-closed on both routes: cross-principal refresh creates a new identity,
  and unsubscribe (documented and legacy) requires the owning principal or credential.
- `HERMES_KANBAN_MCP_PUBLIC_URL` (optional) sets the public endpoint URL used for the
  protected-resource metadata; it defaults to `http://<host>:<port>` of the bind address.

### Delivery modes

- **Webhook (ChatGPT-compatible wire):** `events/list`, `events/subscribe`,
  `events/unsubscribe` as the `io.modelcontextprotocol/events` beta extension, with the
  documented OpenAI MCP Events contract: `capabilities.events` advertised in both legacy
  `initialize` and 2026-07-28 `server/discover` results; `events/list` returns event
  definitions (`name`/`description`/`delivery`/`inputSchema`/`payloadSchema`);
  `events/subscribe` takes `{name, arguments, delivery: {mode, url, secret}, ttlMs?,
  cursor?}` and returns `{id, refreshBefore, cursor, truncated}`; `events/unsubscribe` takes
  `{name, arguments, delivery: {mode, url}}` and returns `{}` (idempotent, authorized).
  Acceptance is transactional: the record commits only after the challenge verifies, so a
  rejected challenge leaves no active record and a failed refresh keeps the previous good
  grant/secret; ownership is checked against the correct principal (two principals may hold
  the same URL+scope; each stops its own). `ttlMs` zero/negative/oversized (>30 days) is an
  explicit `-32602`; `cursor` replays the retained window strictly newer than the position
  (deduplicated), returns the current tail, and sets `truncated: true` for any position
  outside the retained window. For single-board grants, the top-level `cursor` is
  the source tail, not proof of delivery; for multi-board grants it is null.
  Save a confirmed checkpoint per affected board and replay each board separately
  on the same grant. Terminal loss counts cover the grant; replay completion
  and continuation refer to the requested board. Use `replay.resumeCursor` for
  drainable partial replay; do not advance
  past unresolved losses. `replay.reconciliationRequired` flags retained terminal
  losses (including before the requested cursor); `terminalSlots` counts them,
  `unrecoverable` counts losses within the requested page, and
  `terminalCapacityBlocked` means draining cannot free the full terminal-only queue.
  `sharedCapacityBlocked` instead means shared active slots are full; retry the same continuation after deliveries drain.
  For that stall, repair the receiver, reconcile canonical card state, preserve the last
  confirmed cursor, and have the authorized owner explicitly unsubscribe/re-subscribe
  from that cursor. Revocation discards queued items; do not reset a subscription with
  still-active deliveries without accounting for them. Reconcile retention gaps directly.
  Delivery is webhook-only (ChatGPT supports no poll/stream control events): HTTPS-only
  callbacks, fresh single-use challenge verification (`msg_verification_*` webhook ids,
  `X-MCP-Subscription-Id` correlation header), Standard Webhooks HMAC-SHA256 signatures with
  `webhook-id == eventId`, secret rotation through a bounded dual-signature window,
  SSRF-safe dial-by-IP with TLS hostname preservation, no redirects, bounded retries with
  backoff + jitter, per-subscriber and global quotas, TTL expiry and unsubscribe revocation.
  The pre-contract generic shapes stay on an explicit compatibility route (subscribe by
  `callback_url`, unsubscribe by `subscription_id`, `events/list` with `view: "state"`).
  Legacy unsubscribe by `subscription_id` is ownership-checked (the owning credential or
  verified principal must be presented; anonymous and cross-principal attempts fail closed),
  and `events/list` with `view: "diagnostics"` returns redacted subscription diagnostic
  categories (owner kind, lifecycle state, delivery health, counters — no URLs, secrets or
  auth values).
- **Poll (universal fallback):** `kanban_events_poll` for tool-only clients (Claude
  connectors, Qwen Code, generic MCP clients), with the same envelopes. Persist the
  returned `next_cursor` and `generation`; reconcile card state on a gap. Create responses
  targeting an explicitly selected or configured monitored board include a pre-POST
  `events_cursor`, `events_generation` and `events_board` so immediate completion can
  be replayed within the retained window. An implicit server-selected board is not
  guessed. The dashboard retained-row maximum cannot prove recreation; if event state
  reports `reset_probe_status: reconciliation_required`, verify affected cards directly
  through Kanban and have an administrator confirm the board identity before rebasing.
  Native replay with `reconciliationRequired: true` reports retained terminal
  undelivered rows, even if the current page is complete; reconcile those tasks
  directly rather than treating a cursor as proof of delivery.
- Provider-specific bridges are roadmap items, not bundled production adapters. The
  in-process bridge protocol has a recording implementation for tests; use the generic
  webhook or polling interface for interoperability today.

New envelopes default to a metadata-only summary (the event kind). Optional previews
include allowlisted scalar fields, normalized to one line and clipped to 200 characters;
the allowlist is not semantic redaction. Treat all event text as untrusted data. Existing
stored events and queued deliveries keep their original envelopes across restarts and
configuration changes; disabling previews is not a retrospective purge.
`heartbeat` and run-management events are suppressed by default; `commented` is off by
default (self-trigger loop risk). The server never acts on its own events: no auto-claim,
no auto-approve — a wake is a notification the harness decides on.

### Containers and observability

Mount one volume at `HERMES_KANBAN_EVENTS_STATE_DIR` (single JSON store, mode 0600, atomic
writes, corrupt-store-safe); run as any non-root UID that owns it. `kanban_events_list`
returns server-wide delivery stats and board/task-scoped subscriptions (100 per page by
default, `skip`/`limit` with total and truncation). Set `include_revoked=false` to hide
revoked grants and `diagnostics=true` to see grant state, challenge status, last
acknowledged cursor and delivery/error timestamps, ready/deferred/terminal queue
counts, and totals from the retained 1,000-entry audit. Event/category filters
select grants that could cover known catalog events, including broader grants.
Per-grant counts cover the entire matching subscription, even when the query
selects one board, task, or event type. `last_cursor` is the last chronologically
acknowledged envelope cursor; retries may acknowledge out of sequence and
different boards have independent cursors. It is not a contiguous delivery
checkpoint or proof that all earlier events were received.
The historical challenge flag and stored proof expiry are distinct from
`verification_effective` and `verification_effective_until`, which reflect currently
valid cached endpoint proof shared by the same owner and URL. Cached acceptance
never extends the original expiry; grant lifecycle state is reported separately.
The legacy RPC `events/list` diagnostics view reports the same queue and audit evidence
with `skip`/`limit` pagination; the normal discovery and legacy state views are unchanged.
Registration and delivery re-challenge failures are server-lifetime aggregate
counters: a rejected registration creates no subscription record. No callback URL,
signing secret, credential, event body or audit detail is returned by diagnostics.

A 2xx acknowledgement confirms receipt at the webhook endpoint, not that the
receiving application completed or displayed a turn. Retained drop evidence is
historical, not proof an unresolved loss remains. Its absence is not proof of
no loss, because older audit entries are evicted. Inspect canonical card state,
repair the receiver and use the existing owner-checked unsubscribe/resubscribe
and bounded replay protocol when reconciliation is needed; diagnostics never
automatically replay or revoke anything. The production dashboard snapshot
reports the retained-row maximum, not an authoritative allocation cursor or board
identity. A retained maximum below the saved event cursor (including zero below
a positive cursor) sets `reset_probe_status: reconciliation_required` without changing
the cursor or generation, even if polling reports `truncated: false`. The comparison
is to the saved cursor, not to the previous probe's maximum.
Check canonical board/card state and have an administrator confirm recreation before
a controlled offline rebaseline; do not wait for an automatic resync notice.
Only authoritative evidence can trigger automatic rebaseline. A recreation that catches
up between probes may be undetectable; missing/invalid snapshots report unknown
unless reconciliation has already been flagged for the current tail.

### Shared callback inbox and context storage

Enable `HERMES_KANBAN_EVENTS_CONTEXTS=1` alongside events to use optional owner-scoped contexts and the `registered_contexts_only` subscription argument. Context records are kept in `callback-contexts.sqlite3` in the persistent event-state directory, separately from the JSON event store. This is not a migration. A verified transport principal is required; a legacy recipient credential alone is insufficient. Protect the unencrypted database and use a trusted, dedicated identity. Ordinary event grants are unchanged. See the [client integration guide](client-integration.md#optional-shared-callback-inbox-and-fresh-session-handoff).

## Development

```sh
uv sync
uv run pytest            # unit + in-process MCP + real stdio/HTTP subprocess tests

# test the built container image (streamable-http, against the fake via host.docker.internal)
docker build -t hermes-kanban-mcp:test .
HERMES_KANBAN_MCP_DOCKER_IMAGE=hermes-kanban-mcp:test uv run pytest -k docker -v
```

### Continuous integration

GitHub Actions, GitHub-hosted runners only, all action revisions pinned by commit SHA.
The stable workflow runs on pushes to `main`; the independent dev workflow runs on pushes
to `dev` plus a dev-scoped manual dispatch
(`.github/workflows/dev-release.yml`, documented in `docs/release-channels.md`):

- **CI** (push to `main`): runs the pytest suite in a frozen `uv` environment, builds the
  Docker image for `linux/amd64` and `linux/arm64` without pushing, and runs an MCP
  `initialize`/`tools/list` smoke test (`scripts/ci_mcp_smoke.py`, standard library only)
  against the built image. No secrets are required.
- **Publish** (same workflow, gated): only on a `main` push to the canonical fork, and only
  after the test suite and the image smoke pass for the same commit, logs in to GHCR with
  the workflow token and publishes `ghcr.io/<owner>/<repo>:latest` plus the immutable
  `:<commit-sha>` tag for both architectures, records the digest, then smokes the published
  image. The publish job is the only one holding `packages: write` (its `contents: read`
  covers the checkout); the CI jobs hold `contents: read` only.
- **Dev release** (`.github/workflows/dev-release.yml`, push to `dev`): the optional
  development prerelease channel (release-channels.md). Same gate order — classify
  the next CalVer dev tag from remote tags and prepare a metadata-only stamp, run the suite plus the
  installed-wheel suite, build and smoke the `sha-<commit>` candidate on BOTH
  architectures (events contract plus a synthetic-data CRUD and bearer auth-gate smoke),
  then pin that tested commit and image digest to the version, verify the prerelease
  and advance `:dev`. It never moves
  `:latest` or publishes a stable tag. GITHUB_TOKEN is the only credential used.

The suite runs against a fake Hermes (`tests/fake_hermes.py`) whose routes, response shapes and
status codes are copied from `plugins/kanban/dashboard/plugin_api.py`. It covers:

- **The surface:** all 49 tools annotated, admin writes absent, outcome tools marked destructive, and
  `kanban_create` still unable to assign or skip triage.
- **Tool selection:** presets, globs, the denylist, and bad input.
- **Request shapes:** for every tool, the method, path, query string and body it sends. That
  includes sending `?board=` only on board-scoped routes and URL-encoding path segments.
- **Status guards:** one test per refused status for unblock, reopen-review, reopen, move, block,
  schedule and request-review, each checking that no PATCH is sent.
- **Attachments:** text and binary round trips, size caps, and upload validation.
- **Timeouts:** the LLM tools use `HERMES_LLM_TIMEOUT`.
- **Error mapping:** 401, 404 and 409 responses and transport failures become MCP tool errors
  that carry Hermes' `detail`.
- **Real transports:** the actual `hermes-kanban-mcp` entry point, run over stdio (with
  `HERMES_KANBAN_TOOLS=@core`) and streamable-http.
- **Discovery mode:** the collapsed two-tool surface, catalog search/category bounding,
  disabled-tool invisibility, the bulk-policy enforcement in `kanban_call`, typed/meta
  equivalence, and the stdio/streamable-http meta handshakes (`tests/test_meta.py`,
  `tests/test_transports.py`).
- **Workflow guides:** the versioned resource index and per-topic resources, the fallback
  tools over both transports, and their policy-aware index/resources (allowlist/denylist and optional feature coverage).

**Route coverage.** `tests/test_coverage.py` scans the real router source for `@router.*`
routes. It fails if a route has no tool and isn't listed in `EXCLUDED_ROUTES`, or if a tool
points at a route upstream removed. New upstream routes therefore surface as a decision: wrap
the route or exclude it. Run it after a Hermes upgrade:

```sh
HERMES_AGENT_SRC=/path/to/hermes-agent uv run pytest tests/test_coverage.py -v
```

**Before going live**, run the live tests against your real instance. They need an explicit
**scratch board** and never fall back to your active board, so an `auto_decompose` decomposer
can't fan test tasks out to your real profiles.

- `test_live_roundtrip` covers the core tools.
- `test_live_extended` covers the rest while keeping its tasks away from the dispatcher and the
  auto-decomposer:
  - it creates no triage tasks;
  - its gate task is scheduled the moment it's created;
  - every other task depends on that gate, so it stays in `todo`;
  - nothing is assigned.

Every task they create is deleted at the end.

```sh
hermes kanban boards create mcp-scratch --name "MCP scratch"
HERMES_LIVE_URL=http://hermes.lan:9120 HERMES_TOKEN=... HERMES_LIVE_BOARD=mcp-scratch \
  uv run pytest -m live -v
```

There is also an opt-in **contract test** (`tests/test_contract.py`). It sends `HermesClient`
through the *real* hermes-agent Kanban router (in-process, temp `HERMES_HOME`), which checks the
fake against the actual code. It needs hermes-agent installed in a **separate** venv, so this
project doesn't take on Hermes' dependencies:

```sh
git clone --depth 1 https://github.com/NousResearch/hermes-agent /tmp/hermes-agent
uv venv /tmp/contract-venv -p 3.12
VIRTUAL_ENV=/tmp/contract-venv uv pip install -e /tmp/hermes-agent -e . pytest anyio fastapi
HERMES_AGENT_SRC=/tmp/hermes-agent /tmp/contract-venv/bin/pytest tests/test_contract.py -v
```

Interactive poking: `npx @modelcontextprotocol/inspector uv run hermes-kanban-mcp` (with `HERMES_URL`
and `HERMES_TOKEN` exported).

## Deployment

See [deployment](deployment.md) for installation choices, container
configuration, version pinning and client setup.
