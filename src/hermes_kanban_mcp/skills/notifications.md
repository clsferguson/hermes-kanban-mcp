# Notification behavior

Getting durable updates about tasks without polling. Tools: `kanban_home_channels`,
`kanban_home_subscribe`, `kanban_home_unsubscribe`, `kanban_notify_subs`.

## Home-channel subscriptions

- `kanban_home_channels(task_id=...)`: messaging platforms with a configured home channel;
  with a task id, it also reports whether that task is subscribed.
- `kanban_home_subscribe` / `kanban_home_unsubscribe` (both idempotent): send or stop a
  task's updates to a platform's home channel.

These are **passive** notifications: state changes appear in the channel; they do not wake
a running session.

## Inspecting every subscription (`kanban_notify_subs`)

`kanban_notify_subs(task_id=...)` lists **all** of a task's messaging subscriptions, not
just home channels: per subscription it reports `platform`, `delivery_mode` (stored value;
`null` = unknown), `chat_type`, `notifier_profile` (the agent that delivers; `null` =
unowned/legacy), `matches_home`, `has_thread` / `has_user_id`, `metadata_keys` (keys only),
`created_at` and `partial`. Raw destination ids (chat/thread/user) never cross the wire.
Top-level `count`, `truncated` and `info_partial` bound and qualify the answer; a task with
no subscriptions returns `count: 0` — absence is not an error.

**Older cores:** if the Hermes core has no per-task subscription route, the tool falls back
to home-channel booleans only and labels the answer `capability: "partial"` with
`info_partial: true`. Mode, profile, extra routes and task existence are then unknown —
never fabricated. On the full route a missing task reports `task ... not found`; the
fallback does not validate task existence (its note says so).

Read-only and safe to call any time. These are Hermes **messaging** subscriptions; they are
unrelated to the MCP event subsystem's webhook subscriptions (`kanban_events_list` reports
those separately).

## Hermes-side subscriptions (context)

A task created from a gateway, TUI or Desktop chat is subscribed to its completion and
block events by default — the create result's `subscribed` flag says which. Classic CLI,
cron and scripted creates are not subscribed; subscribe afterwards with the home-channel
tools (or `hermes kanban notify-subscribe`, whose `--notifier-profile` selects the agent
that delivers the notification). Dashboard/HTTP creates have no calling session, so
nothing subscribes automatically.

## Events

`kanban_show` returns a task's events — the durable transition log (`promoted`, `claimed`,
`completed`, `blocked`, `review_requested`, `changes_requested`, `reclaimed`, `crashed`,
`timed_out`, `gave_up`, ...). The live `/events` WebSocket is intentionally not wrapped:
MCP tools are request/response.