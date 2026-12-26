# Transient read errors never settle metadata

When scanning or reconciling local audio files, transient filesystem I/O errors — `OSError` and any `OSError` wrapped inside a `mutagen.MutagenError` — must never write a placeholder stub row, advance the directory's cached signature, or stamp `metadata_complete = 1`.

Any other metadata read failure that is not an I/O error — a Mutagen format parse failure, an extension-mismatched container, or another non-I/O exception — settles once as `status = 'unreadable'` with `metadata_complete = 1` and the current `file_size`/`file_mtime` when stat is available. Such a row remains skipped until `file_size`/`file_mtime` changes or a forced rescan runs.

## Considered Options

- **Record `needs_isrc` or `unreadable` with `metadata_complete = 1` on every `None` return.** Masks brief NAS/SMB hiccups as permanent missing-tag stubs or unreadable tracks, locking valid tagged albums out of repair and pushing `Unknown Artist` rows to the top of the library.
- **Re-open every `unreadable` file on every sync.** Avoids missed recoveries, but forces repeated Mutagen network reads over NAS shares for genuinely corrupt or extension-mismatched files on every sync.

## Consequences

Any error path that unwraps an `OSError` must abort indexing for that new file (and withhold its directory signature) or leave an existing row untouched with `metadata_complete = 0`. Every other metadata read failure settles once as `unreadable` and re-enters repair only on stat change, forced rescan, or an explicit schema migration.

Enforced by: [`tidaldl-py/tests/test_adr_invariants.py`](../../tidaldl-py/tests/test_adr_invariants.py) (`TestAdr0003TransientReadErrorsNeverSettleMetadata`).
