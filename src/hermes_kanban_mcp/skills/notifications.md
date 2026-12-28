# Notification behavior

Getting durable updates about tasks without polling. Tools: `kanban_home_channels`,
`kanban_home_subscribe`, `kanban_home_unsubscribe`, and — when the operator enables the
optional event subsystem — `kanban_events_list` / `kanban_events_poll`.

## Home-channel subscriptions

- `kanban_home_channels(task_id=...)`: messaging platforms with a configured home channel;
  with a task id, it also reports whether that task is subscribed.
- `kanban_home_subscribe` / `kanban_home_unsubscribe` (both idempotent): send or stop a
  task's updates to a platform's home channel.

These are **passive** notifications: state changes appear in the channel; they do not wake
a running session.

## Hermes-side subscriptions (context)

A task created from a gateway, TUI or Desktop chat is subscribed to its completion and
block events by default — the create result's `subscribed` flag says which. Classic CLI,
cron and scripted creates are not subscribed; subscribe afterwards with the home-channel
tools (or `hermes kanban notify-subscribe`, whose `--notifier-profile` selects the agent
that delivers the notification). Dashboard/HTTP creates have no calling session, so
nothing subscribes automatically.

## Events (optional event subsystem)

`kanban_show` returns a task's events — the durable transition log (`promoted`, `claimed`,
`completed`, `blocked`, `review_requested`, `changes_requested`, `reclaimed`, `crashed`,
`timed_out`, `gave_up`, ...).

When the event subsystem is enabled (`HERMES_KANBAN_EVENTS=1`), the live `/events` stream
is also exposed through two read-only tools:

- `kanban_events_list`: catalog of normalized event types plus feed state — configured
  boards, tail cursor, redacted subscriptions, delivery stats.
- `kanban_events_poll`: cursor-based polling for clients without native MCP events. Same
  envelopes as webhook delivery; dedup on `eventId`; advance with `next_cursor`;
  `truncated: true` means the cursor fell outside the retained window.

Clients that speak the MCP `events/*` extension can subscribe directly
(`events/subscribe` with an HTTPS callback URL); webhook registration is fail-closed — it
needs a verified authenticated principal or an operator-configured recipient credential.
Disabled mode is the default: no sockets, no outbound requests, no state writes.