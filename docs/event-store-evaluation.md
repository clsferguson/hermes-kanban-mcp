# Event-store evaluation

The callback context feature uses a separate private SQLite database for
owner-scoped records. Existing webhook grants, signing-key rotation, cursor
history and outboxes remain in the bounded single-process JSON store. This
does not read or migrate the Hermes Kanban database.

## Synthetic measurement

Run from an isolated source checkout: `uv run --extra events python
scripts/bench_event_store.py`. The script uses temporary synthetic events,
no live endpoint, no real grants or secrets, and deletes the temporary
database on exit. 100 source events arrive in batches of 10; each of one
or five grants receives every event and acknowledges it. The JSON baseline
uses the actual store and separate diagnostics/receipt/audit writes; the
batched variant commits all three in one batch. The SQLite prototype uses
WAL and FULL synchronization, one transaction per source batch and per
receipt, and reopens to verify the cursor, empty queue and receipt count.

One local measurement, seconds (illustrative, not a CI performance promise):

| Grants | JSON ingest | JSON separate ack | JSON batched ack | SQLite prototype ack |
| --- | ---: | ---: | ---: | ---: |
| 1 | 0.047 | 1.617 | 0.634 | 0.760 |
| 5 | 0.156 | 22.567 | 9.062 | 3.434 |

The prototype only models the hot write path, not all subscriber state,
bounded replay/terminal-loss semantics, concurrent registration, migration,
rollback, diagnostics or verification. The JSON store uses atomic replacement,
not an fsync-backed database transaction; this is not an equal durability
benchmark. The prototype therefore cannot be substituted for the production
store based on these timings. JSON final size was approximately 47 KB for
one subscriber and 121 KB for five; the example SQLite file was approximately
70 KB and 98 KB respectively, excluding transient journal size.

## Decision

Keep the existing JSON store for this release. It remains suitable for a
single server process at ordinary callback volumes. The benchmark identified
unnecessary repeated full-file persistence per delivery, so the sender now
commits receipt/cursor, health and audit together, using existing
rollback-capable batching. A failed write leaves the acknowledged event
queued for at-least-once replay; the receiver must deduplicate by event ID.

SQLite has a compelling scaling and crash-durability case for sustained
large bursts or a multi-process server. Do not migrate the production grant
store solely on this prototype. Before a future migration, require equivalent
tests for authorization, secret permissions, expiration, queue/replay
capacity, generation/reset, fault injection and real concurrent writers,
plus an explicit versioned migration with verified backup and rollback.
Current JSON is not a supported multi-writer store; do not run multiple
instances sharing the file. No live state, source database or production
configuration changed in this evaluation.
