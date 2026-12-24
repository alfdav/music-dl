# Getting a LibraryDB handle never purges; maintenance runs at named boundaries

The GUI library access seam yields a live `LibraryDB` handle and never mutates rows. Skipped-row purge and out-of-root stale-row drops are explicit maintenance run at startup and after scans, not side effects of obtaining a connection.

## Considered Options

- **Keep purge-on-get.** Every read path silently writes, so a preview or playback request can change the scan ledger and race the scanner's own writer lock.
- **Give each route module its own open/close.** Duplicates and album routes already diverge on caching, liveness checks, and purge frequency; one seam owns caching, generation invalidation, and lifetime.

## Consequences

GUI routes, duplicates, and cleanup call `library_db()` and do not close the returned handle; `invalidate_library_db()` and `shutdown_library_db()` own cache lifecycle. Download workers and playlist sync remain caller-owned handles with their own close discipline. Tests that need purge call the maintenance operation directly.

Enforced by: [`tidaldl-py/tests/test_adr_invariants.py`](../../tidaldl-py/tests/test_adr_invariants.py) (`TestAdr0005LibraryAccessNeverPurgesOnRead`).
