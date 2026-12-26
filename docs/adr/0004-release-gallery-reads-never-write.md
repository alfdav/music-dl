# Release gallery reads never write; regroup is the commit point

The Release gallery module serves Release cards from stored assessments and release stamps without mutating the library database. `regroup` is the only operation that runs Grouping Assessment, writes assessments, and stamps release ids; read paths call it only through an explicit cold-regroup step, never as a side effect of `page`.

## Considered Options

- **Let `page` regroup and stamp on a cold miss.** Saves the caller one call, but turns a read into a write under a `read_transaction` snapshot and makes the commit point depend on whether stamps happened to be complete.
- **Return HTTP response dicts from the module.** Couples the gallery to one route's JSON shape; domain cards let routes serialize and tests assert on `ReleaseCard` values.

## Consequences

Tests that populate the library go through `regroup` explicitly and then read `page`. Catalog enrichment stays an adapter outside the module and calls `regroup` only after writing catalog results. A cold gallery route runs regroup once, then page.

Enforced by: [`tidaldl-py/tests/test_adr_invariants.py`](../../tidaldl-py/tests/test_adr_invariants.py) (`TestAdr0004ReleaseGalleryReadsNeverWrite`).
