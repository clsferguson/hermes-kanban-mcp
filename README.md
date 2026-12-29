# hermes-kanban-mcp

An MCP server for a self-hosted [Hermes Agent](https://github.com/NousResearch/hermes-agent)
Kanban board, through the dashboard's HTTP API (`/api/plugins/kanban/*`).

> **Original project:** Hermes Kanban MCP by
> [Logan Johnson](https://github.com/ljohnson20/hermes-kanban-mcp) — thanks for the
> foundation. This repository is Cory's independently maintained continuation with its own
> event-subsystem and compatibility roadmap; it is not an official upstream release, and no
> upstream endorsement is claimed.

It wraps every **agent-facing** route of Hermes' Kanban plugin API in 49 tools (47 route
tools plus two bundled workflow-guide tools), enough for creating, working and debugging
tickets. `tests/test_coverage.py` checks this against Hermes v0.23.6. A few routes are left
out on purpose:

- **Admin writes:** creating, updating, deleting, switching, exporting and importing boards;
  editing or auto-generating profile descriptions; changing orchestration settings. These are
  Hermes administration, not agent work, and some do a lot of damage, such as hard-deleting a
  whole board or rewriting `config.yaml`. Use the dashboard or the `hermes` CLI for them. Their
  read-only counterparts (`kanban_list_boards`, `kanban_list_profiles`,
  `kanban_get_orchestration`) are included for debugging.
- **The `/events` WebSocket:** MCP tools are request/response, and `kanban_show` already
  returns a task's events.

The full list with reasons is `EXCLUDED_ROUTES` in `server.py`.

## Choosing which tools are on

Agents get only the tools you enable. Each tool is one capability: status changes are split one
per verb (complete, request review, reopen review, block, schedule, move, reopen, archive), with no
generic "set status" tool. So you can, for example, allow filing and commenting but never
completion. There are three places to switch tools off:

1. **MCPHub:** toggle tools on the server's Tools list, or pick them per group. Every tool
   carries MCP annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`), so MCPHub's
   group filters for read-only or destructive tools work.
2. **Claude / the agent's own MCP config:** allow or deny individual tool names.
3. **This server:** `HERMES_KANBAN_TOOLS` (allowlist) and `HERMES_KANBAN_EXCLUDE_TOOLS`
   (denylist). Both are comma-separated and take tool names, globs, or a preset:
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

`HERMES_KANBAN_META_TOOLS=true` (or `--meta-tools`) collapses the 49-tool typed surface to two meta
tools, for clients that struggle with a large tool list:

- `kanban_discover(query, category)` — searches the tool catalog: names, descriptions, input
  schemas and annotation hints. An empty query returns a per-category index; results are
  capped (`total_matching`/`truncated` report what was cut). It never touches the board.
- `kanban_call(tool, args)` — runs a catalogued tool. Args are validated against that tool's
  own schema before dispatch — the same handler and validation as typed mode. Unknown names
  return close matches, and `kanban_call` cannot call itself.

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
| `kanban_create_task` | `POST /tasks` | write | Create a task with every option Hermes supports (assignee, parents, workspace, model overrides, `completion_contract`, `initial_status`, `max_retries`, `branch_name`). The last four need a Hermes whose `CreateTaskBody` accepts them; older builds drop them and the task stays local-only. |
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
| `kanban_move` | `PATCH /tasks/{task_id}` | write | Move an open task between triage, todo and ready (e.g. |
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
| `kanban_events_list` | `WS /events` (internal tail) | read-only | Catalog of normalized event types plus feed state: configured boards, tail cursor, redacted subscriptions, delivery stats. |
| `kanban_events_poll` | `WS /events` (internal tail) | read-only | Cursor-based event polling for clients without native MCP events. Same envelopes as webhook delivery; dedup on `eventId`; advance with `next_cursor`; `truncated: true` means the cursor fell outside the retained window. |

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
sending the PATCH. That keeps each tool's annotation honest: only tools marked **destructive**
can stop a worker or reverse an outcome.

- `kanban_unblock` accepts only `blocked`/`scheduled`.
- `kanban_reopen_review` accepts only `review`.
- `kanban_reopen` accepts only `done`/`archived`.
- `kanban_move` refuses `running`, `review`, `done` and `archived`.
- `kanban_block`, `kanban_schedule` and `kanban_request_review` refuse `running`. Use
  `kanban_reclaim` (destructive) first; it returns the task to `ready`.

A small race remains: the status could change between the read and the PATCH.

`kanban_bulk_update` bypasses these guards by design (it can complete, reopen, reclaim or
archive many tasks at once). Set `HERMES_KANBAN_BULK_STRICT=true` (or `--bulk-strict`) to make
it reject any operation whose per-verb tools are disabled — the per-verb guards then apply to
bulk too. The check is state-sensitive and fails closed: the bulk endpoint carries no per-id
status guard, so a target status requires ALL the per-verb tools the core dispatch can invoke
for it (e.g. `ready` needs move, reopen, reopen_review, reclaim and unblock enabled), and
`result`/`summary`/`metadata` are required only of the verb that consumes them for the
payload's status (`done` → complete, `review` → request_review). Default off preserves the
documented bypass.

`kanban_create` always files into Triage and has no assignee argument, so you can enable it
without allowing dispatch. `kanban_create_task` has every option; an assigned, ungated task
lands in `ready` and can be picked up by a worker immediately. Its four newer options
(`completion_contract`, `initial_status`, `max_retries`, `branch_name`) are refused before
creation unless the Hermes OpenAPI probe positively establishes that this core's
`CreateTaskBody` accepts them — never create-then-detect, which would let the dispatcher race
a silently dropped field.

## Workflow guides (bundled skills)

The server ships six concise, platform-neutral workflow guides (task creation,
dependency-aware delegation, reviews/handoffs, diagnostics, safe state changes, notification
behavior) inside the package (`src/hermes_kanban_mcp/skills/`). They are exposed two ways, so
clients without MCP resources support are not left out:

- **MCP resources** — `resources/list` shows a versioned index (`kanban://guides/index`) plus
  one resource per topic (`kanban://guides/<topic>`, `text/markdown`). Read one with
  `resources/read`.
- **Callable fallback** — `kanban_guide_list` / `kanban_guide_get` return the same content for
  clients that only speak tools. They are ordinary tools: `HERMES_KANBAN_TOOLS` /
  `HERMES_KANBAN_EXCLUDE_TOOLS` (and MCPHub/Claude toggles) switch them off like anything else.

Resources are registered regardless of tool policy — they change nothing, and clients that do
not support resources ignore them. Guides are documentation only; no board state changes.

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
   - On a loopback bind, only `localhost` and `127.0.0.1` are accepted. That means MCPHub in
     another container or pod cannot reach Hermes; bind Hermes to `0.0.0.0` or set
     `public_url`.
3. **Comment authors.** With a personal login (OIDC or basic auth) Hermes ignores the `author`
   you send and uses the signed-in identity. With the session token, it keeps your `author`.

## Optional event subscriptions (disabled by default)

When a client harness (e.g. a ChatGPT conversation) creates a Kanban card through this server,
the card's completion / review / blocked events can wake that same subscribed conversation.
The subsystem consumes the existing authenticated Hermes dashboard `/events` WebSocket stream
(board-pinned, cursor replay) — it never reads Hermes' private SQLite and never patches the
gateway. Design and evidence: `docs/events-subsystem-design.md`; honest per-client capability
matrix: `src/hermes_kanban_mcp/events/manifest.json`.

**Disabled mode is the default and stays that way:** no WebSocket sockets, no outbound requests,
no state writes, no new runtime dependencies, and the tool surface is byte-identical to the base
set (the 47-tool v0.2.0 set plus the two bundled guide tools; 51 tools when events are
enabled). `HERMES_KANBAN_TOOLS` / `HERMES_KANBAN_EXCLUDE_TOOLS` govern the two event tools
exactly like the rest.

Verified 2026-12-27 (operator-run live test, redacted): a ChatGPT conversation that created a
Kanban card through this server received that card's webhook wake in the same conversation.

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

Webhook tails need the optional extra: `pip install "hermes-kanban-mcp[events]"` (pulls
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
  outside the retained window — nothing is silently lost.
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
  connectors, Qwen Code, generic MCP clients), with the same envelopes and cursor semantics.
- Bridges for Claude Code channels, Codex app-server, Grok/other compatible harnesses and
  local orchestrators are opt-in delivery adapters (next section; see the manifest); none
  is claimed as tested live compatibility yet.

Event payloads carry no secrets, no full comment/log bodies and no prompt instructions —
only a redacted <=200-char summary plus board/task/run/kind/category/cursor fields.
`heartbeat` and run-management events are suppressed by default; `commented` is off by
default (self-trigger loop risk). The server never acts on its own events: no auto-claim,
no auto-approve — a wake is a notification the harness decides on. When woken, fetch the
canonical card with `kanban_show` (the payload is a minimal wake notification, never the
source of truth).

### Which credential is which (three distinct values)

- `HERMES_TOKEN` — the plain Hermes dashboard session token (this server → Hermes API;
  `HERMES_DASHBOARD_SESSION_TOKEN` on the gateway side).
- `HERMES_KANBAN_MCP_ACCESS_TOKEN` — the optional MCP bearer gate (clients → this server;
  >=32 chars, see "Optional MCP-level bearer auth" above).
- `HERMES_KANBAN_EVENTS_CREDENTIALS` — legacy `name:token` recipient credentials presented
  at `events/subscribe` for fail-closed webhook identity (design §6.1). Unrelated to the
  two above; none of them is used for the other's hop.

### Reliability semantics

- **At-least-once with `eventId` dedup**: webhook delivery persists an outbox, retries with
  bounded exponential backoff + jitter and drops-and-audits past the retry bound — duplicates
  are possible, losses are not silent.
- **TTL**: `ttlMs` absent → server default grant; explicit `null` → no expiry; positive → the
  requested grant (never more). `refreshBefore` marks when to re-subscribe; expiry and
  `events/unsubscribe` stop delivery at the next delivery-time check.
- **Board reset**: delete+recreate restarts event ids; the tailer detects it, re-baselines the
  cursor and emits one `kanban.board.resynced` notice — the only reconciliation available
  through supported APIs (no upstream gap/reset control event exists).
- **Poll cursors** persist across restarts; a cursor older than the retained window returns
  `truncated: true`.

### Portable delivery adapters (opt-in, contract v1)

Third-party harness authors can plug their own callback connector into the event fan-out
through one small versioned interface (`events/adapters.py`, design §12). The operator
lists adapters explicitly — no plugin discovery, no automatic activation, no remote code:
each target is a dotted `module.path:callable` imported from the server's own environment,
and an unknown or unresolvable adapter fails startup closed:

```sh
# reference fake (records accepted envelopes; contract proof for tests)
export HERMES_KANBAN_EVENTS_ADAPTERS=demo=hermes_kanban_mcp.events.bridge:build_recording_adapter
# scoped example: entries are comma-separated; filters/bounds are a query string
# (?boards=a|b&task_id=t&events=glob|glob&categories=c&max_pending=N&timeout=S)
export HERMES_KANBAN_EVENTS_ADAPTERS=mypkg.adapter:build_adapter?task_id=t_x&events=kanban.task.completed
```

A factory receives an `AdapterContext` (name + operator scope) and returns an object with
`name: str` and `async push(envelope) -> bool` (True = accepted; False or raising =
refused, audited, not retried):

```python
from hermes_kanban_mcp.events.adapters import AdapterContext  # contract v1

def build_adapter(context: AdapterContext):
    class MyConnector:
        name = context.name

        async def push(self, envelope: dict) -> bool:
            ...  # deliver to your harness; return True on acceptance
    return MyConnector()
```

Delivery is independently bounded per adapter on a dedicated background lane: a pending
queue (`max_pending`, default 64; oldest dropped + audited on overflow), a per-push
`timeout` (default 5 s, clamped to the documented practical cap `MAX_PUSH_TIMEOUT` = 30 s —
an extreme finite value like `1e308` would otherwise leave `asyncio.wait_for` waiting
effectively forever) and a per-pass flush cap. The lane is its own hub task (spawned by
`EventHub.start()`, cancelled by `stop()`); `drain()` never awaits it, so a cooperative
slow or hung adapter cannot delay native webhook delivery across passes. Every outcome is
audited (`bridge_pushed`, `bridge_rejected`, `bridge_timeout`, `bridge_dropped`) — adapters
are explicitly best-effort in this first extension (no durable replay, no retry contract);
the webhook outbox keeps the at-least-once semantics. The `max_pending` bound counts
genuinely outstanding work: a push abandoned at its deadline stays counted until it
actually completes, so resistant pushes accumulate against the bound. Adapter `push`/`aclose`
calls run on a per-hub daemon executor thread and are abandoned at their shared shutdown
deadline, so even a cancellation-resistant adapter never holds shutdown or process exit
open. Adapter thread I/O (`asyncio.to_thread`) runs on daemon pool workers kept out of the
interpreter-exit join table — the daemon policy is local to the pool, so unrelated threads
keep their own daemon state — and cooperative shutdown retires the executor (including a
pool created without an adapter loop) inside the same budget. A v1 adapter awaiting a
future owned by the hub loop is delivered exactly once on
that loop: ownership is decided by a depth-bounded scan of the adapter's reachable state
before user code runs — the supported v1 ownership contract is that host-loop futures stay
reachable through instance attributes (`__dict__` and `__slots__`, single-string
declarations normalized and private names mangled per class) or the `push` closure's
nonlocals, one container level deep. An invocation that already ran is never retried: ANY
error is a refusal, so no pre-await side effect is ever repeated. Owner-first thread I/O
is routed to the hub's daemon pool through a task-scoped `run_in_executor` interception:
the host default executor is never replaced, so unrelated host thread work keeps the
configured host pool and is joined by `asyncio.run` at exit. The window is opened before
the push task is created, so owned work is scoped from its first submission — including
an eager-task-factory synchronous start — and covers owned descendants: ownership evidence
is the task creator chain only (window co-occurrence claims nothing, so an independent
host callback's task stays borrowed). An abandoned resistant owner task and every owned
descendant — including ones created in its `finally` during terminal cleanup, re-scanned
every force-finish round — are force-finished at their await points by moving their own
done-callbacks onto a fresh terminal future; a suspended owner task is never cancelled, so
the cancel travels no borrowed leaf, and borrowed awaitables keep their ordinary results
for other consumers. Push windows on a shared loop install ONE wrapper pair
per loop while any window is open; closing a window removes it from the open
stack and prunes its creator entries (a closed window immediately stops
participating in dispatch and creator tracking), and the last closer restores
the exact originals — order-independently (per-loop registry), so no stale
wrapper survives and `asyncio.run` teardown keeps standard method semantics.
Thread-I/O routing consults only OPEN windows via creator-chain
evidences: holder membership, the creation ancestry — recorded
TASK-LOCALLY in the per-loop registry keyed by the created task at
`create_task` time (never a Context value), so an explicit `context=`
task (and an eager-factory synchronous start) is routed from its FIRST
submission too, while a sibling task sharing the same Context keeps
host-default routing — and the central creator map; work surviving a
closed window takes the deterministic host-default disposition.
Force-finish rounds are completion-driven, not ceiling-driven (any
supported finite async cleanup composes within budget), bounded by the
shared ENFORCEABLE elapsed-time deadline plus one documented
finalization window, cancellation-resistant, and PRESERVE a concurrent
`stop()` cancellation: cleanup ownership is never abandoned mid-flight,
owned descendants are never left pending at exit, and a cancelled
`stop()` still retires the executor in the SAME call.
Private slot names are mangled
exactly as CPython does (leading underscores stripped from the class name). A push-originated `CancelledError` settles as an audited
`bridge_rejected` refusal and the shared lane survives; only `stop()` cancels the lane
itself. A trusted
in-process adapter: its `push` must be genuinely awaitable — blocking synchronous code
inside `push` stalls the adapter thread, not the server. Embedded servers keep the existing
`EventHub(bridges=[...])` injection API unchanged — raw bridges are normalized onto the
same bounded path, so no migration is required. Contract tests:
`tests/test_events_adapters.py`.

### Limitations and troubleshooting

- One JSON store under the state dir: no HA, no multi-process writers; treat it as a single
  volume (mode 0600, atomic writes, corrupt-store-safe).
- Webhook delivery requires a public HTTPS callback (SSRF-validated, no redirects);
  ChatGPT supports no poll/stream control events, so webhook is its only inbound mode.
- Events are notifications only — the server never claims, approves or runs tools on them.
- If the events cursor stays 0 with `HERMES_KANBAN_EVENTS=1`: the optional `[events]` extra
  (`pip install "hermes-kanban-mcp[events]"`, pulls `websockets`) is missing, or the state
  dir is unwritable. A `401`/`-32015` on subscribe means no verified principal and no
  recipient credential was presented. Per-subscription health: `kanban_events_list` stats
  and `events/list` with `view: "diagnostics"` (redacted). Full design, wire reconciliation
  and error taxonomy: `docs/events-subsystem-design.md`.

### Containers and observability

Mount one volume at `HERMES_KANBAN_EVENTS_STATE_DIR` (single JSON store, mode 0600, atomic
writes, corrupt-store-safe); run as any non-root UID that owns it. `kanban_events_list`
returns delivery stats; the store keeps an append-only redacted audit trail of every
delivery attempt (delivered / retry / dropped). Board resets (delete + recreate restarts
event ids) are detected and re-baselined with a `kanban.board.resynced` notice — there is
no upstream gap/reset control event, so this is the only reconciliation available through
supported APIs.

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
Two workflows and exactly two triggers between them — a push to `main` (CI, including its
gated publish job) and a strict-semver `v*` tag (Release); no pull-request, schedule or
dispatch triggers anywhere (`tests/test_release_workflow.py` pins this surface):

- **CI** (`.github/workflows/ci.yml`, push to `main`): runs the pytest suite in a frozen
  `uv` environment, builds the Docker image for `linux/amd64` and `linux/arm64` without
  pushing, and runs an MCP `initialize`/`tools/list` smoke test
  (`scripts/ci_mcp_smoke.py`, standard library only) against the built image. No secrets
  are required.
- **Publish** (same workflow, gated): only on a `main` push to the canonical fork, and only
  after the test suite and the image smoke pass for the same commit, logs in to GHCR with
  the workflow token and publishes `ghcr.io/<owner>/<repo>:latest` plus the immutable
  `:<commit-sha>` tag for both architectures, records the digest, then smokes the published
  image. The publish job is the only one holding `packages: write` (its `contents: read`
  covers the checkout); the CI jobs hold `contents: read` only. `:latest` tracks `main`.
- **Release** (`.github/workflows/release.yml`, strict-semver `v*` tags): the single
  documented tag-triggered publishing path, and the one behind "Option D" below. A tag is
  an immutable release point, so a versioned image is published from the tagged commit and
  from nothing else. It follows the same gate order: classify the tag, run the test suite,
  build and smoke the `sha-<commit>` candidate on BOTH architectures, then promote that
  exact tested digest to `:<version>` (plus `:latest` for a stable release, which is the
  only other way `:latest` moves). A failure anywhere leaves only the candidate tag behind,
  never an untested version or `:latest`. GITHUB_TOKEN is the only credential used.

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
  tools over both transports, and their policy behaviour (allowlist/denylist; resources
  survive).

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

## Getting it into MCPHub (without publishing to PyPI/npm)

MCPHub supports two kinds of server. A *stdio* server is a `command` plus `args` that MCPHub
spawns itself, the way you've used `npx`/`uvx`. A *remote* server is one MCPHub reaches by URL
(`type: streamable-http`). The official `samanhappy/mcphub` image already includes `uv`/`uvx`,
Python and git. Pick one of the four options below.

### Option A: `uvx` straight from a git repo (closest to what you already do)

`uvx` can install from any git URL, so nothing goes to PyPI. This repo is public at
<https://github.com/ljohnson20/hermes-kanban-mcp>, so MCPHub needs no credentials to fetch it.
Always pin a tag (`@v0.2.0`), not `main`: MCPHub runs whatever the ref points to, with your
Hermes token in its environment. (A private fork also works, but then MCPHub needs a GitHub
token in the URL.)

Add this to `mcp_settings.json`, or add it in the MCPHub UI as a stdio server:

```json
{
  "mcpServers": {
    "hermes-kanban": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ljohnson20/hermes-kanban-mcp@v0.2.0", "hermes-kanban-mcp"],
      "env": {
        "HERMES_URL": "http://hermes.lan:9120",
        "HERMES_TOKEN": "${HERMES_TOKEN}",
        "HERMES_BOARD": "eng-pipeline"
      }
    }
  }
}
```

`${HERMES_TOKEN}` is expanded from MCPHub's own environment, so set it on the MCPHub
container or pod (e.g. from a k8s Secret) instead of writing it into the JSON.

If you enable the LLM tools (`kanban_specify`, `kanban_decompose`, `kanban_estimate`), raise the server's **Timeout** in MCPHub (Runtime & Advanced;
default 60000 ms) to at least `HERMES_LLM_TIMEOUT` (180 s), e.g. `200000`. Otherwise MCPHub
gives up before Hermes answers. To limit tools at the source, add `HERMES_KANBAN_TOOLS` or
`HERMES_KANBAN_EXCLUDE_TOOLS` to the same `env` block.

**Upgrading:** change the tag in the `--from` argument (e.g. `@v0.1.0` → `@v0.2.0`) and save;
MCPHub restarts the server with the new version. **v0.2.0 adds 42 tools** (complete, delete,
reclaim, terminate, bulk update, ...). Every agent with a key for this server gets
them unless you restrict them in the same edit. Either add
`HERMES_KANBAN_TOOLS=@core` (plus whatever you want to add), or toggle the tools off in MCPHub
before agents reconnect.

For a **private** repo, the MCPHub container needs git credentials. Use
`git+https://<token>@github.com/...` with a read-only fine-grained PAT, or `git+ssh://` with a
mounted deploy key. Mount the uv cache (`/root/.cache/uv`) as a volume so restarts don't
reinstall the server.

### Option B: mount the source into the MCPHub container (no git remote at all)

Copy or bind-mount this folder into the MCPHub container, e.g. `-v /srv/hermes-kanban-mcp:/opt/hermes-kanban-mcp:ro`
or a k8s `hostPath`/PVC. Then:

```json
"hermes-kanban": {
  "command": "uvx",
  "args": ["--from", "/opt/hermes-kanban-mcp", "hermes-kanban-mcp"],
  "env": { "HERMES_URL": "http://hermes.lan:9120", "HERMES_TOKEN": "${HERMES_TOKEN}" }
}
```

This is the simplest option, but every update means re-copying files and restarting the server
in MCPHub. uv caches local-path installs, so add `"--reinstall"` to `args` (or clear the cache)
after changing the code.

### Option C: run it as its own service and register it by URL (recommended for k3s)

Build the image, push it to your registry, and run it next to MCPHub:

```sh
docker build -t registry.lan/hermes-kanban-mcp:0.1.0 .
docker push registry.lan/hermes-kanban-mcp:0.1.0
docker run -d --name hermes-kanban-mcp -p 8000:8000 \
  -e HERMES_URL=http://hermes.lan:9120 -e HERMES_TOKEN=... registry.lan/hermes-kanban-mcp:0.1.0
```

In k3s, use a Deployment with that image, `HERMES_TOKEN` from a Secret, and a ClusterIP Service
on port 8000. Then register it in MCPHub:

```json
"hermes-kanban": {
  "type": "streamable-http",
  "url": "http://hermes-kanban-mcp.<namespace>.svc.cluster.local:8000/mcp"
}
```

With this option the code and its dependencies live in an immutable, versioned image. MCPHub
doesn't need git credentials or a uv cache, and a crash in this server can't affect MCPHub's
process.

**Security note:** in streamable-http mode the server has no auth of its own by default: anyone
who can reach port 8000 can use every enabled tool, including destructive ones. Set
`HERMES_KANBAN_MCP_ACCESS_TOKEN` (see "Optional MCP-level bearer auth" above) to require a
bearer on every request. Otherwise keep it on a ClusterIP Service (or a
private Docker network), don't expose it through an ingress, and let agents connect through
MCPHub, which enforces bearer auth on `/mcp`.

### Option D: run the prebuilt image from GHCR (no build of your own)

Release tags publish a multi-arch image (`linux/amd64`, `linux/arm64`) to
`ghcr.io/clsferguson/hermes-kanban-mcp` — `:<version>` per tag and `:latest` for stable
releases. Pull it and run it next to MCPHub:

```sh
docker pull ghcr.io/clsferguson/hermes-kanban-mcp:latest
docker run -d --name hermes-kanban-mcp -p 8000:8000 \
  -e HERMES_URL=http://hermes.lan:9120 -e HERMES_TOKEN=... \
  ghcr.io/clsferguson/hermes-kanban-mcp:latest
```

The image already sets `MCP_TRANSPORT=streamable-http`, `MCP_HOST=0.0.0.0` and
`MCP_PORT=8000`, so no extra transport flags are needed. Pin a version tag instead of
`:latest` for reproducible upgrades. Then register it in MCPHub exactly as in Option C;
the security note above applies here too.

### Connecting agents

Agents connect to MCPHub, not to this server directly:

- `http://<mcphub>:3000/mcp/hermes-kanban` for just this server, or
- `/mcp/<group>` if you put it in a group,

using an MCPHub bearer key.
