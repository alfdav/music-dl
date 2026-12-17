# The ledger write is the commit point

A per-track exception rolls the report back (list lengths and counters are truncated to a snapshot) but ledger writes already made are **not** rolled back. That asymmetry is deliberate: the ledger is the durable record of what was attempted, and the pre-append status is written before the sink call (`_commit`) so a raised append leaves a retryable row; the settled status is written after the append settles (`_record`).

## Considered Options

- **Make the pair atomic** by batching ledger writes and applying them at end of track. Would erase "we tried and failed", which is what prevents the same track from being retried in a loop.
- **Drop report rollback** and write the report only after a track completes. The report would then need the same partial-failure cleanup moved elsewhere for no gain.

## Consequences

A track that errors after a ledger write leaves that write in place; the report shows the track as `needs_review` with a `track_error` reason while the ledger keeps its previous status. Do not "fix" this into a transaction without replacing the retry-safety the pre-append write provides.
