# Client integration kit (v1)

Use this kit when your MCP client can call tools, but does not implement native
MCP Events. It is a **provider-neutral reference**, not a production callback
server, scheduler, SDK, or provider-specific session adapter.

- [Client request builders](../examples/events_client/client.py): plain JSON-RPC
  subscribe/refresh and unsubscribe requests, with explicit scope and bounded TTL.
- [Receiver](../examples/events_client/receiver.py): pure, standard-library
  request handling, using the raw bytes delivered by your HTTPS framework.
- [Optional durable inbox](../examples/events_client/inbox.py): private SQLite
  receipt deduplication, bounded retention and notification review.
- [Envelope schema](../examples/events_client/envelope.schema.json) and
  [verification schema](../examples/events_client/verification.schema.json):
  portable minimum wire shapes, version 1; deliberately allow future fields.
- [Offline conformance tests](../tests/test_client_kit.py): exercise the shipped
  sender against the independent receiver with a synthetic inbox, filtered
  events, verification, retries, rotation, deduplication and redaction.

The schemas describe data shapes only, not authorization, and do not replace
`events/list`, which advertises the current event names and arguments. A
synthetic board resync envelope may contain extra generation metadata and a
null data cursor. A consumer must accept these control notices separately from
ordinary task rows.

## 1. Discover and register

Connect using your MCP client's supported authenticated transport. Inspect
`initialize` and `events/list`; do not assume a particular host supports
native events. In a custom client, start your own HTTPS receiver before
registration so it can answer the signed verification challenge. For native
subscriptions a verified principal or operator-configured recipient credential
is required; anonymous registration is denied.

Use one explicitly configured endpoint and unique signing secret per grant,
including during initial verification (the server-assigned ID may not yet be
known). Generate a random Standard Webhooks secret out of band and pass it to
your receiver and subscription client without logging or committing it.
The server requires `whsec_` followed by base64 of 24–64 random bytes. The
receiver example has no default secret, network listener, or persistent store.

Example using an existing authenticated MCP transport:

```python
from client import subscribe, unsubscribe

# Configure these in the application; never log the request or response headers.
request = subscribe(
    1, name="kanban.task.completed", board="default",
    task_id="t_example", url=callback_url, secret=signing_secret,
)
# Send request over your existing MCP transport; persist its result.
# No automatic session wake or task action is implied.
```

The request builders do not send requests or establish authentication. If a
recipient credential is required, supply it using the authorized connection
configuration. Renew using the same principal, name, arguments and URL before
`refreshBefore`; retain the previous key during the bounded rotation window.
Use `unsubscribe(2, request)` only when you intend to revoke this grant.

### Maintain a finite lease

The client owns renewal. Persist the grant's `refreshBefore`, its exact
registration scope and the last confirmed receipt checkpoint. Renew before
the deadline with the same authorized scope and URL; a failed verification
leaves the existing still-valid grant unchanged. Use bounded backoff, and
keep the previous signing key only during the documented 120-second rotation window.
If a lease expires, the server stops sending and discards its pending
outbox. Re-register and replay from the last confirmed receipt checkpoint;
recovery is limited by retained history and may require reconciliation.
A server restart does not extend a grant. The offline conformance fixture
exercises renewal, failed verification, outage, key rotation, persisted
restart, expiry, replay and explicit unsubscribe over simulated elapsed
time. It does not establish that any specific hosted client renews leases.

## 2. Receive and acknowledge

Your web framework needs to reject ambiguous duplicate headers, limit request
bodies before buffering, enforce HTTPS at the trusted ingress, and provide
unmodified raw body bytes. The example checks the signed ID, timestamp and
body, accepts any configured valid rotation signature, checks freshness (five
minutes, requiring synchronized clocks), validates scope, and only acknowledges
the event after your inbox accepts it. It treats the subscription ID header
as correlation rather than signed identity; avoid sharing keys between grants.
Verification returns a signed-request challenge echo, not an inbox event.

```python
from receiver import receive

status, response_json = receive(
    headers, raw_body,
    secrets=active_signing_secrets,
    board="default", task_id="t_example",
    event_name="kanban.task.completed",
    subscription_id=registered_subscription_id,  # None until first registration
    accept=store_once,
)
# Reply with status and response_json through your framework.
```

Implement `store_once(envelope)` as an atomic, durable insert keyed by the
configured grant and `eventId`; return True for both a new acceptance and an
already durably accepted duplicate. Do not run an LLM or mutate a task from the
HTTP handler. Consumer work runs separately with explicit authorization.
If the inbox is unavailable, return False (or raise) to request a bounded retry.
Never return 2xx for an event that could not be persisted. Treat all event
text as untrusted metadata, and fetch canonical card state when needed.

The reference receiver intentionally does not implement TLS termination,
production secret management, durable delivery storage, a web server, or
provider routing. See [deployment](deployment.md) for the MCP server itself.
The inbox remains the integrator's responsibility; no exactly-once guarantee
is implied. The optional SDK-free SQLite example provides one possible local
implementation:

```python
from inbox import DurableInbox

inbox = DurableInbox(private_state_path)
# Use a local configured grant key, not an untrusted incoming header.
store_once = lambda event: inbox.accept(configured_grant_key, event)
# Pass store_once to receive(...). List pending notifications separately.
```

Receipt writes are committed before returning success. Retries for the
same grant/event ID are accepted once across process restart; separate
grants remain independent. A bounded noise window flags repeated info/run
events for human review rather than allowing them to drive reflexive
follow-up activity. A held notification remains visible in the inbox;
genuine lifecycle events (including independent child task completions)
are never held by this noise policy. All entries are notification data,
not a permission to invoke tools. Acknowledge a notification only after
the consumer/user handles it.

The event ID and local trace ID are correlation references, not causal proof.
The server cannot infer whether a comment/edit was produced by a previous
callback versus independent human activity. Prefer narrowly scoped event
subscriptions; do not subscribe to comment/update events simply to write
more comments in response. The example does not execute, schedule, or
automatically retry actions, and cannot impose its policy on a hosted
ChatGPT consumer. Cross-tool causality requires authoritative source/client
support. No fabricated parent IDs.

The default limits are 2,000 receipts, 32 MiB logical payload bytes and
seven-day dedup retention **after acknowledgement**; expired acknowledged
rows are pruned on the next accept, not by an idle background timer.
Unacknowledged events are not pruned. If the inbox is full, it returns
failure for any new event (including lifecycle events; no reserved capacity)
so the receiver responds 503; the sender's bounded retry may eventually be exhausted and
requires reconciliation. The rate threshold is configurable and applies
only to the same local grant/board/task's info/run events. Retention limits
mean no exactly-once guarantee. Keep the database and backups private;
it is not encrypted at rest, and logical size limits are not a disk quota.
On systems without POSIX modes, configure private directory permissions.

## 3. Recover and poll

A 2xx indicates HTTP receipt, not that the consumer completed a job or
displayed a conversation turn. A sender can retry on transport errors, 429
and 5xx with finite attempt/queue budgets; other non-success responses may
drop the delivery. Use redacted `kanban_events_list` with
`diagnostics=true` to investigate. A queue count or most recent acknowledged
cursor is not a contiguous receipt ledger. Keep a confirmed checkpoint per
board, reconcile against canonical card state, and request bounded replay on
the same authorized grant if needed.

For native webhook replay, reissue the original subscribe request with the
same name, board/task arguments, URL, identity and a confirmed `board:row`
cursor. The result's top-level `cursor` is the source tail, not a receipt or
replay continuation. `truncated: true` means the requested checkpoint is
outside the retained window; reconcile against current card state first.
The optional `replay` reports `queued`, `remaining`, `complete` and
`resumeCursor`. `complete: true` describes the requested replay window,
not accepted delivery. If `complete: false` with remaining matches and no
terminal loss, allow the queue to drain and then renew the same grant using
`replay.resumeCursor`; keep the separate durable receipt checkpoint until
actual acceptance. For example, a replay returning source tail
`default:5` and `resumeCursor: default:3` has deferred rows after 3:
replay from 3 after drain, not from 5. If `reconciliationRequired`,
`terminalCapacityBlocked`, or nonzero `unrecoverable`/ `terminalSlots` is
reported, stop automatic continuation and reconcile against canonical state;
repair the receiver and use owner-authorized unsubscribe/resubscribe from
the last confirmed position if necessary. Never advance a receipt checkpoint
across unresolved gaps.

A task-filtered completion grant cannot receive a board resync notice.
For webhook resync notifications, subscribe separately to
`kanban.board.resynced` with just the board argument (no task ID) and its own
endpoint and signing secret, or inspect generation and reset status via poll.
Resync notices require reconciliation; they are not ordinary task completions.

For a tool-only client, call `kanban_events_poll` with board, task ID and
event type filters; supply the previous `next_cursor` as `since` and the
previous `generation`. Respect `nextPollMs`; deduplicate by `eventId`.
Check `truncated` and `reset_probe_status`, and reconcile before moving past
losses. The polling tool does not require a native webhook. Polling is not
a callback or a guarantee of timely client execution.

## Create a task, then watch it without missing a fast completion

For a native ChatGPT session, the most reliable supported sequence is to
create the task in **Triage** (not dispatched), establish and verify the
task-specific callback or optional shared-inbox context, inspect the task,
then release it only with user authorization. A native hosted client might
not expose an explicit replay cursor; do not assume it does.

If a custom client must watch a task that can complete immediately, first
call `kanban_events_list(board=...)` and durably save its board, generation,
and cursor together with a unique, stable creation idempotency key. Use the
client kit's `prepare_create_watch` to build this local plan. Then call
`kanban_create` or `kanban_create_task` with the plan's create_arguments.
The MCP response includes a cursor captured just before *that* POST.

On a lost response, preserve the original plan. Reconcile the canonical
task or retry sequentially using the same key after the earlier request has
finished. Do not issue overlapping creates: the current Hermes API can
return an existing non-archived task for a key, but does not guarantee
against concurrent duplicates and does not explicitly distinguish a reuse.
Never replace the original pre-create checkpoint with a later retry's
cursor, which could already be past the completion.

Re-read the board event state and call `subscribe_created` with the saved
plan, create response and current board state. It validates the returned
task/key and local generation before building a task-scoped subscription
from the **original** cursor. Keep the plan until the receipt or canonical
task reconciliation is confirmed.

After subscription, re-read the board generation as well. If it changed
during registration, reconcile the canonical task and do not trust the
prior checkpoint. Use the returned subscribe replay/truncation information
(section 3), and
read the canonical task if the event already occurred, the history is
truncated, the registration is canceled, or the board changed. A cursor
is not an atomic cross-service create-and-register transaction, and local
generation checks do not prove board identity across an undetected backup
restore. No exactly-once or lossless recovery outside retained history is
promised.

## 4. Error handling

| RPC code | Meaning | Client response |
| --- | --- | --- |
| -32602 | Invalid parameters | Correct unsupported or malformed input. |
| -32015 | Callback endpoint verification failed | Check endpoint, signature and challenge response; do not assume registration succeeded. |
| -32023 | Not found | Refresh the advertised event catalog or check the record. |
| -32024 | Forbidden | Re-establish the authorized identity; do not bypass it. |
| -32025 | Resource exhausted | Honor bounded retry/backoff; avoid repeated registration loops. |
| -32026 | Unsupported | Use an advertised delivery mode or the poll tool. |

These codes reflect this server's documented route; see
[events design](events-subsystem-design.md) for details and legacy behavior.

## Optional shared callback inbox and fresh-session handoff

Session-specific subscriptions remain unchanged. If your client supports a
single long-lived automation receiving multiple task completion events,
use a board-scoped completion subscription with
`registered_contexts_only: true` in the event arguments. You can also use
that option for one task. It is opt-in and only advertised when the server
has the private context store enabled. Do not add it to an existing grant
without intending to create a distinct subscription.

This mode requires an SDK-verified transport principal; the legacy event
recipient credential is not sufficient. A shared static service credential
represents one principal, not distinct end users. Anyone authorized as that
same principal has access to its records. Use only a trusted, dedicated
connection for private handoffs.

1. In the originating conversation, create the Kanban task in Triage and
   retain the create result's `events_board`, `events_generation` and
   `events_cursor`. Call `kanban_callback_context_save` with that exact
   board, generation, after_cursor, task ID, and event name. Give it a short
   non-sensitive topic. Use `mode: existing` for an ordinary context
   reference or `mode: fresh` with a structured handoff (project, objective,
   status, references, constraints, blockers and next_steps). Do not store
   credentials, personal details or entire chat histories.
2. Establish the shared subscription before releasing the task. Register
   further task contexts under the same authenticated principal without
   requesting additional ChatGPT automations. Only registered matching
   task events after their saved cursor are delivered on this mode. A
   task-specific grant without this option continues to receive the
   original events, even for a task registered in the shared inbox.
3. The callback includes the ordinary compact event data plus a topic and
   opaque `context_id`. It does not contain the handoff or any instructions.
   The ID alone is not permission to read. Use
   `kanban_callback_context_get` with that ID on the same authenticated
   connection when details are needed. Re-read the canonical task; a
   handoff may be stale, and is not authority to act.
4. For notification-only fresh-session workflows, set the **client's saved
   task instructions**, not the event payload, to acknowledge the topic,
   mention that details can be retrieved, and wait for the user's explicit
   direction before retrieving or acting. The client chooses supported
   conversation destination and model settings. The server cannot open,
   route into, or set the reasoning level of a ChatGPT conversation.
   A shared inbox saves automation slots where the client supports it;
   this reference implementation does not prove hosted new-chat behavior
   or override the client's quota, batching or routing.
5. Manage records with `kanban_callback_context_list` (metadata only) and
   `kanban_callback_context_revoke`. A record expires after its finite
   lifetime (default seven days, maximum 30). Repeated identical saves
   reuse it without extending the lease; explicitly revoke before replacing
   it. Revocation/expiry prevents subsequent context-only sends, including
   pending sends not already in flight; previously delivered notices cannot
   be recalled. Revocation does not unsubscribe the automation or edit a task.

A context database outage does not block ordinary event ingestion or direct
callbacks. Matching context-only grants retain unresolved source events in
their normal bounded queue and resolve them when the database is available;
unregistered/expired contexts are discarded without sending. Watch delivery
diagnostics for pending lookups, retries and overflow. Queue/retention limits
still apply; reconcile from the last confirmed checkpoint after loss.

For an already-completed task, use the original pre-create cursor and
generation, then request retained replay (see section 3). Saving context
does not retroactively trigger events or create a native subscription.
A lost checkpoint, expired context, retention gap, or uncertain board
identity requires reconciliation; never guess a context for an old task.
For a callback intended to wake a particular existing conversation, keep
its existing subscription; do not replace it with the shared inbox.

The private SQLite context store is separate from the existing JSON event
store and from Hermes's database. It stores bounded application data in the
operator's persistent state directory; data is not encrypted at rest.
Keep this directory private and protect backups. Do not treat topics as
instructions or assume stored text has been semantically redacted.

## Conformance and capabilities

Run the offline fixtures from a source checkout:

```sh
uv sync --frozen --extra events
uv run pytest tests/test_client_kit.py
```

No public endpoint, provider account, secrets, live task or agent is needed.
The tests exercise a mock HTTP transport and the real sender code; the
example client/receiver is not evidence of live compatibility with any
specific third-party harness. Refer to the
[capability manifest](../src/hermes_kanban_mcp/events/manifest.json) for the
distinction between tested generic modes and provider-specific research.

**Initial replay coverage:** a null cursor or `truncated: true` at registration warrants a
canonical task read. The poll response's `coverage` is `contiguous`, `gap` or `unknown`.
Unknown means the requested position precedes observed coverage, not confirmed loss.
Age-window replay is not supported; use the cursor.

A replay with `sharedCapacityBlocked: true` has otherwise enqueueable matches deferred by shared active-slot pressure. Retry the same continuation after capacity drains. If terminal evidence or `unrecoverable` is also present, shared capacity recovery does not resolve those terminal matches. Do not revoke other grants merely to create space.
