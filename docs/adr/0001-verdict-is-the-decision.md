# A Verdict is the decision; the entry dict is the record

Playlist sync decides what happens to one track as a frozen `Verdict` (action, outcome, confidence, evidence, provenance, ledger status) and a single writer turns it into a report entry. The entry stays a plain dict — it is the shape every report bucket and the JSON report share — so the Verdict is the type decisions are built and asserted on, and the dict is the record; `Verdict.to_entry()` keeps the two aligned.

## Considered Options

- **Make `Verdict` the stored record** with `to_dict()` projection and migrate every test to attribute access. Cleaner long term, but a large mechanical diff across hundreds of entry-key assertions for no production consumer (nothing reads `CycleReport.to_dict()` yet).
- **Keep `_keep` with a smaller argument list.** Still writes five side effects per branch and still routes buckets by call site; the decision would stay unnameable.

## Consequences

The decision's outcome (what the report says) and the ledger status (what the next cycle retries) are separate enums — see `playlist_sync/GLOSSARY.md`. Adding a new outcome means extending `Outcome` and the routing in `_route`.
