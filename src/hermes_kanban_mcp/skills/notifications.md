# Hermes home-channel notifications

Home-channel and native MCP event subscriptions are different mechanisms. Home-channel
updates go to configured Hermes messaging destinations; they are passive notifications,
not an instruction to wake a particular AI conversation.

- `kanban_home_channels` lists configured channels and, for a supplied task, whether
  it is subscribed.
- `kanban_home_subscribe` registers a permitted task/platform destination;
  `kanban_home_unsubscribe` removes that subscription. They are idempotent.
- Dashboard/HTTP creates have no inherent calling session subscription. Existing native
  Hermes chat subscriptions depend on the creation path and core configuration.
  Inspect actual state rather than assuming there is already a subscriber.
- If the native Hermes deployment supports a distinct notify-and-wake workflow,
  use its authorized configured mechanism; don't promise wake from a passive
  home-channel subscription.

Ask which destination is intended when unclear. Avoid duplicate notifications;
inspect the actual card with `kanban_show` after setting up delivery. A delivery receipt
does not prove a person or agent read the result. Use the optional MCP event guide
for supported conversation callbacks.
