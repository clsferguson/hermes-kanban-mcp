# Version-1 reset fixtures

Generated offline using the actual v2027.01.04-dev.1 source at
`ca24f4a7ec65fc4f6088dfa88b9797cf80c9b5be`, not a hand-assembled approximation.
The generator used a disposable store with a fixture-only webhook record
(no signing secret or real receiver), initialized cursor 10, retention cap 2,
rows 11, 12, 21 and 30, then the normal EventHub.emit_resync path with tails
0, 3 and 20. Each output was reopened by that same previous writer. All retain
the stale floor 10 and eviction marker 12, old history, current reset notice,
grant and outbox. Tail 20 tests numerically plausible but stale metadata.
No production rows, endpoints or credentials are in these fixtures.
