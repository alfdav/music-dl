# Two-tier lazy Audio Digest; never hash on GET or full-library scan

Audio Digest verification uses two read-only tiers: Tier 0 captures any non-zero FLAC `STREAMINFO` PCM MD5 (`flac_md5`) directly from the metadata header during normal scans at zero extra disk I/O cost, while Tier 1 computes a tag-stripped audio-payload BLAKE2b (`stream_blake2b`) lazily only behind explicit `POST` actions (`/duplicates/verify` and `/duplicates/score`). Only digests of the same `audio_digest_kind` are ever compared, and cached digests are invalidated automatically whenever `file_size` or `file_mtime` changes on rescan or path reconciliation.

## Considered Options

- **Compute full-file or payload hashes upfront during library scans and schema migration.** Would force full-library reads across NAS shares, stall upgrades on pre-existing rows, and (for whole-file hashes) falsely treat embedded tag or cover-art edits as different audio.
- **Compute missing digests lazily inside `GET` preview or gallery routes.** Violates read-isolation invariants (ADR 0004 / 0005), stalls HTTP reads on NAS I/O, and mutates SQLite during `GET` requests.
- **Require external `fpcalc` / Chromaprint perceptual fingerprinting or full PCM decoding.** Introduces an external binary setup barrier, adds decode overhead, and measures perceptual similarity rather than proving bit-identical audio streams.

## Consequences

- `GET` preview and library browse paths stay strictly read-only and read only cached `audio_digest` and `audio_digest_kind` columns.
- Schema migration is additive and never triggers a full-library re-read or backfill of existing rows; zero-MD5 FLACs and non-FLAC tracks remain `NULL` until explicitly verified in colliding pairs.
- Audio files on disk are never modified and their modification timestamps stay untouched; editing tags or cover art preserves `stream_blake2b` while changing audio payload or file stats clears stale cached digests.

Enforced by: [`tidaldl-py/tests/test_adr_invariants.py`](../../tidaldl-py/tests/test_adr_invariants.py) (`TestAdr0006TwoTierLazyAudioDigest`).
