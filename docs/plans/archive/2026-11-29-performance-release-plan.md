# Performance Release (1.8.1) Implementation Plan

> Status: implemented — archived 2026-12-23. Live rules are enforced by `tests/test_qa_performance.py` and `scripts/qa_performance.py`. This file is historical reference only.

> **For agentic workers:** Work task-by-task, checkbox by checkbox. Each task is one
> TDD cycle. Do not batch phases into one PR.

**Goal:** Remove the quadratic album-regroup stall that freezes the library gallery for
~22 s on a real 1,549-album library, make CI able to catch that class of regression, and
take a small set of measured single-site wins into the next tagged binary release.

**Architecture:** The grouping hot path stays a pure helper. `find_candidates` changes
from an all-pairs scan to key-bucketed candidate enumeration while keeping its predicate
byte-identical. The performance probe gains a `grouping` metric and becomes a real gate.
Nothing changes on-disk schema in this release.

**Tech Stack:** Python 3.12/3.13 FastAPI + SQLite (`LibraryDB`), vanilla JS GUI, uv,
PyInstaller sidecar + Tauri shell, GitHub Actions (`qa.yml`, `build-desktop.yml`).

**Spec / evidence:** `docs/plans/archive/2026-11-29-performance-audit-evidence.md` (measured
numbers, subsystem audits, and what was disproven).

## Evidence this plan is built on

Measured against a consistent snapshot of the real library (`~/.config/music-dl/library.db`:
8,006 live tracks, 1,549 album groups, 1,464 artists), paths on a live SMB mount.

| Measurement | Current | After fix |
| --- | --- | --- |
| `find_candidates`, 1,549 real groups | 21.24 s | 0.019 s |
| `GET /api/library/albums` cold regroup | 22.03 s | 0.502 s |
| `GET /api/library/albums` warm | 0.047 s | 0.047 s |
| CI fixture (1,000 albums), cold regroup | 8.27 s | 0.386 s |

The CI probe's existing ceilings are 150 / 250 / 280 ms and it does not measure the
gallery at all, so an 8.27 s cost passes CI today. `MISTAKES.md:879` records the same
class of stall at ~26 s in production.

## Release scope decision

This release ships **Phase 1 + Phase 2 only**. Phase 3 items change API shape and payload
contracts and belong in 1.9.0.

- Ship as **1.8.1** (patch; no API or schema change).
- `pyproject.toml` version and `src-tauri/tauri.conf.json` version must match.
- Tag `v1.8.1` triggers `.github/workflows/build-desktop.yml` (4 targets).

## Global Constraints

- `find_candidates` predicate semantics are frozen. Candidate **rules** must not change in
  Phase 1 — only how pairs are enumerated. Any behavioural change is a separate PR with
  its own evidence.
- Do not clear or rewrite release stamps on a GET in this release. Write-on-read is a known
  defect (deferred to 1.9.0) and Phase 1 must not widen it.
- Never benchmark against the live `~/.config/music-dl/library.db`. Always
  `sqlite3 -readonly ... ".backup"` a snapshot into scratch first.
- Do not touch `~/.config/music-dl/*` or `/Volumes/Music` in tests or probes.
- Keep `scripts/qa_performance.py` importable without FastAPI. The new metric must use
  `tidal_dl.helper.album_grouping` only.
- Base branch `master`. One PR per phase.
- YAGNI: no caching layers, no new indexes, no schema migrations in this release.

---

## File map

| Responsibility | Path | Action |
| --- | --- | --- |
| Candidate enumeration | `tidaldl-py/tidal_dl/helper/album_grouping.py` | Modify `find_candidates` (line 271) |
| Grouping unit tests | `tidaldl-py/tests/test_album_grouping.py` | Extend |
| Perf probe | `scripts/qa_performance.py` | Add `grouping` metric + gate |
| Perf probe tests | `tests/test_qa_performance.py` | Extend, adjust exit-code cases |
| CI perf job | `.github/workflows/qa.yml` | Make the probe blocking |
| Baseline artifact | `scripts/qa_performance.baseline.json` | Create |
| Asset cache-bust | `tidaldl-py/tidal_dl/gui/__init__.py` (line ~224) | Modify |
| Header sniff | `tidaldl-py/tidal_dl/download/items.py` (lines 674, 697) | Modify |
| Rescan identity reuse | `tidaldl-py/tidal_dl/gui/api/library.py` (line 1960) | Modify |
| Rescan tests | `tidaldl-py/tests/test_library_path_reconcile.py` | Extend |
| Ready patch (do not apply blindly) | `~/.hermes/cache/scratch/find_candidates-optimization.patch` | Reference |

---

# Phase 0 — Prerequisites (not part of the release)

- [x] **P0.1 Restore a runnable environment.** `tidaldl-py/.venv` is damaged by iCloud
      sync: 2,070 of 4,120 Python files unreadable (`Errno 11`), 1,005 conflict copies.
      Decide and execute one: fresh venv at `~/Projects/music-dl-run`; rebuild `.venv` in
      place; or move the repo out of `~/Documents`. See skill `macos-dataless-file-errors`.
      **Do not** begin Phase 1 without a working `pytest` run in this repo.
      Verify: `cd tidaldl-py && .venv/bin/python -m pytest tests/test_album_grouping.py -q` → all pass.

- [x] **P0.2 Snapshot the real library for benchmarking.**
      ```bash
      mkdir -p ~/.hermes/cache/scratch/reallib
      sqlite3 -readonly ~/.config/music-dl/library.db \
        ".backup '${HOME}/.hermes/cache/scratch/reallib/real.db'"
      sqlite3 ~/.hermes/cache/scratch/reallib/real.db "PRAGMA integrity_check;"
      ```
      Verify: `ok` and `SELECT COUNT(*) FROM scanned;` → 8012.

---

# Phase 1 — Grouping stall (release blocker)

Branch: `perf/grouping-candidates`

### Task 1.1 — Add failing coverage that pins candidate rules

- [x] Add to `tidaldl-py/tests/test_album_grouping.py`: one test per rule branch, each
      asserting `find_candidates` returns the pair, plus one negative (same artist,
      unrelated albums, no shared key) asserting no pair.
- [x] Run: `pytest tests/test_album_grouping.py -q`
- [x] Expected: all pass against current code. **These are the freeze tests** — they must
      still pass unchanged after Task 1.2. If one fails after the rewrite, the rewrite is
      wrong, not the test.

### Task 1.2 — Replace enumeration, keep the predicate

- [x] Apply the prepared patch:
      ```bash
      cd /Users/hackbook/Documents/opt/music-dl
      git apply -p1 ~/.hermes/cache/scratch/find_candidates-optimization.patch
      ```
      It has already passed `git apply --check -p1` against this tree. Review the diff
      before committing; it is 3,941 bytes and touches only the function body at
      `album_grouping.py:271`.
- [x] Run: `.venv/bin/python -m pytest tests/test_album_grouping.py tests/test_album_grouping_catalogs.py tests/test_album_lookup_matching.py tests/test_album_enrichment_rebuild.py tests/test_duplicates.py -q`
- [ ] Expected: 87 passed (measured on the pre-patch tree).

### Task 1.3 — Prove equivalence on real data, not just tests

- [x] Dump candidate signatures from both trees and diff them (script pattern in
      `~/.hermes/cache/scratch/dump_pairs.py`). Use absolute paths — the tree changes under
      you when you stash:
      ```bash
      REPO=/Users/hackbook/Documents/opt/music-dl
      S=$HOME/.hermes/cache/scratch
      PY=$REPO/tidaldl-py/.venv/bin/python

      cd "$REPO" && git stash push -- tidaldl-py/tidal_dl/helper/album_grouping.py
      (cd "$REPO/tidaldl-py" && PYTHONPATH=. "$PY" "$S/dump_pairs.py" "$S/pairs_original.json" ORIGINAL)
      cd "$REPO" && git stash pop
      (cd "$REPO/tidaldl-py" && PYTHONPATH=. "$PY" "$S/dump_pairs.py" "$S/pairs_patched.json" PATCHED)
      ```
- [x] Verify: `original 63 pairs`, `patched 63 pairs`, `identical order and content: True`.
      Record both wall-clock numbers in the PR description.
- [x] Expected speedup: ~1,100x on 1,549 groups. **If the pair count differs, stop.**

### Task 1.4 — Full suite

- [x] Run: `cd tidaldl-py && .venv/bin/python -m pytest tests/ -q`
- [x] Expected: no new failures. Capture the baseline failure count **before** Task 1.2
      and compare; pre-existing failures are acceptable only if unchanged.

---

# Phase 1b — Make CI able to catch this class of regression

Branch: `perf/qa-gate` (separate PR — it must be reviewable on its own)

### Task 2.1 — Add a `grouping` metric to the probe

- [x] In `scripts/qa_performance.py`, import only
      `from tidal_dl.helper.album_grouping import build_local_album_groups, find_candidates`.
- [x] In `run_probe()`, build groups once inside the fixture and add:
      ```python
      groups = build_local_album_groups(db.all_tracks())
      "grouping": measure(lambda: find_candidates(groups)),
      ```
      Rebuilding groups per iteration would measure the wrong thing; build once.
- [x] Add `"grouping": 2000.0` to `ABSOLUTE_MS`. Ceiling rationale: post-fix cold regroup
      on the 1,000-album fixture is 0.386 s locally; 2,000 ms gives ~5x headroom for
      slower CI runners while failing the 8.27 s regression by 4x.
- [x] Run: `cd tidaldl-py && PYTHONPATH=. .venv/bin/python ../scripts/qa_performance.py --output /tmp/bh_qa.json`
- [x] Expected: `status: pass`, `grouping` reported well under 2,000 ms.

### Task 2.2 — Make the probe a real gate

Current state: the probe step is `continue-on-error: true`, `classify()` can return
`"regression"`, and `main()` exits non-zero only on `"fail"`. Net effect: nothing gates.

- [x] In `scripts/qa_performance.py` `main()`, change the exit contract to
      `return 1 if result.status in {"fail", "regression"} else 0`.
- [x] Update `tests/test_qa_performance.py` cases at lines ~126 and ~154 for the new
      exit contract. Add one case asserting a `"regression"` result exits 1.
- [x] In `.github/workflows/qa.yml` performance job, remove `continue-on-error: true`
      from the `Run LibraryDB performance probe` step.
- [x] Run: `pytest tests/test_qa_performance.py -q`
- [x] Expected: all pass.

### Task 2.3 — Activate relative regression detection

Today `--baseline` is never passed and no baseline file exists, so `relative_status` is
permanently `"calibrating"`.

- [x] On green `master` after Phase 1, capture and commit
      `scripts/qa_performance.baseline.json` (the `p95_ms` object only).
- [x] Pass `--baseline scripts/qa_performance.baseline.json` in the workflow.
- [~] Verify: a deliberate slowdown produces `status: regression` and a non-zero exit.
      Proven locally against the committed baseline (grouping forced to 1.0 -> exit 1);
      the CI-level red run on a scratch branch was not spent.

---

# Phase 2 — Measured single-site wins

Branch: `perf/quick-wins`

### Task 3.1 — Stop reading whole files to sniff 16 bytes

`tidaldl-py/tidal_dl/download/items.py:674` and `:697` both do
`path_media_src.read_bytes()[:16]` — two full-file reads per track.

- [x] Replace both with a bounded read:
      ```python
      with open(path_media_src, "rb") as handle:
          header = handle.read(16)
      ```
      Keep the existing `except OSError` handling and return values identical.
- [x] Run: `cd tidaldl-py && .venv/bin/python -m pytest tests/test_downloads.py -q`
- [x] Verify with an 8 MB file that `Path.read_bytes` is never called (bounded read pinned by test).

### Task 3.2 — Version the static assets instead of busting them every request

`tidaldl-py/tidal_dl/gui/__init__.py:224` uses `v = str(int(time.time()))`, invalidating
~493 KB of JS/CSS on every `/` load and defeating the StaticFiles ETag.

- [x] Replace with the module's existing version constant:
      ```python
      v = _APP_VERSION
      ```
- [x] Add a dev fallback so editing `views.js` without a version bump still refreshes:
      append the newest mtime among the five assets to `v`.
- [x] Verify: the token is stable across loads and changes only with the newest asset mtime.
      (`304` on `/views.js?v=...`), not a full 245 KB refetch.
- [x] Verify: `pytest tests/test_static_assets.py -q`

### Task 3.3 — Rescan must reuse file identity

`tidaldl-py/tidal_dl/gui/api/library.py:1960` sets `known = set()` when `rescan=True`, so
every file is treated as new: tag opens plus `extract_both()` (a full ffmpeg decode) per
file, over the NAS.

- [x] Keep `rescan=True` meaning "re-verify", but skip `_read_metadata` and `extract_both`
      when stored `file_size`/`file_mtime`/`file_inode` still match one `os.stat`.
- [x] Add an explicit force path (existing flag or a new `--force`) that preserves the old
      read-everything behaviour for taggers that keep mtime.
- [x] Run: `cd tidaldl-py && .venv/bin/python -m pytest tests/test_library_scan_regressions.py -q`
- [x] Verify with a counting stub: unchanged files make zero `_read_metadata` calls on rescan.; must drop to
      roughly the number of changed files. Record the number.

---

# Verification matrix (must all hold before tagging)

| Check | Command | Pass condition |
| --- | --- | --- |
| Grouping tests | `pytest tests/test_album_grouping.py -q` | all pass |
| Full suite | `pytest tests/ -q` | no new failures vs pre-change baseline |
| Real-data equivalence | `dump_pairs.py` both trees | 63 == 63, identical order |
| Real-data gallery | cold regroup on snapshot | < 1 s (was 22.03 s) |
| Probe gate | `scripts/qa_performance.py` | `status: pass`, `grouping` < 2000 ms |
| Gate actually bites | revert Task 1.2 on a scratch branch | CI perf job red |
| Payload unchanged | `GET /library/albums` | byte-identical JSON to pre-change for same DB |
| Desktop build | tag on a scratch remote | 4 artifacts produced |

## Release steps

1. Merge Phase 1 → `master`.
2. Merge Phase 1b → `master` (probe + gate).
3. Capture baseline artifact; merge.
4. Merge Phase 2 → `master`.
5. Set version `1.8.1` in `tidaldl-py/pyproject.toml` and
   `tidaldl-py/src-tauri/tauri.conf.json`; run `scripts/release_version.py` if it owns the
   sync.
6. `git tag v1.8.1 && git push origin v1.8.1` → `build-desktop.yml` builds 4 targets.
7. Verify the release notes state the gallery fix with the measured numbers, and that the
   probe gate is confirmed blocking.

---

## Out of scope — backlog for 1.9.0

Recorded so they are not lost, with the evidence that justifies deferring them.

| Item | Why deferred | Evidence |
| --- | --- | --- |
| Write-on-read in `_album_cards` (`library.py:1166`) | Changes transaction behaviour; needs a generation guard | `BEGIN IMMEDIATE` + full stamp rewrite on a GET |
| Paginate `/library/albums` | API + UI contract change; 0.76 MiB payload measured | `views.js:3222` fetches with no limit |
| Persisted `fold_search` column + index | Schema migration; needs backfill ladder | `browse.py:216` runs a Python UDF per row |
| Per-row path probe budget on `/library` | Measured cheap on this SMB share (<0.1 s / 400 probes) | 400 probes per 200 rows |
| `LibraryDB.open()` Unicode twin sweep | Correctness-sensitive path | `core.py:89` scans all paths on every open |
| Download: shared album/artwork per collection | Separate subsystem, own PR | `items.py:237`, `files.py:258` |
| Download: single-segment copy + streaming decrypt | Risk to integrity checks | `segments.py:170`, `decryption.py:49` |
| Retry loop driven by Rich progress | Failure-path only | `segments.py:60-145` |
| PyInstaller onefile → onedir | Packaging change, affects Tauri layout | `music-dl-server.spec:192` |

## Open decisions for the Tetrarch

1. **Phase 0 path** — fresh venv at `~/Projects/music-dl-run`, rebuild `.venv` in place, or
   move the repo out of `~/Documents`. Phase 1 cannot be verified without one.
2. **Gate strictness** — make the probe hard-blocking now (Task 2.2), or run one release
   with it advisory-and-reported to calibrate CI variance first.
3. **Release number** — 1.8.1 as planned, or fold Phase 3 pagination into 1.9.0 next cycle.

---

## Execution log (2026-12-01/02)

| Item | Result |
| --- | --- |
| Phase 0.1 | Fresh uv venv at `~/Projects/music-dl-run/.venv` (outside iCloud), 1,410 `.py` files, 0 unreadable. The damaged in-repo venv still ran the unit tests, so TDD was not blocked; only the GUI server could not boot from it. |
| Phase 0.2 | Snapshot `~/.config/music-dl/library.db` -> `~/.hermes/cache/scratch/reallib/real.db`, `integrity_check: ok`, 8,012 rows. |
| Task 1.1 | Six freeze tests (four rule branches, one negative, one pair-order). 23 pass on the old code. |
| Task 1.2 | Prepared scratch patch was gone (scratch pruned 2026-11-30); enumeration re-derived from the bucketing design in the evidence doc. |
| Task 1.3 | `find_candidates` 20.6735 s -> 0.0190 s on 1,549 real groups, 63 pairs both ways, identical order and content, 1,087x. `_album_cards` cold regroup 0.557 s for 1,549 cards. |
| Task 1.4 | Full suite 6 failed / 1,557 passed; unmodified `master` fails the same six Unicode NFC/NFD tests (6 failed / 1,551 passed). No new failures. |
| Tasks 2.1-2.2 | `grouping` metric + 2,000 ms ceiling + non-zero exit on regression + blocking step. Local probe `status: pass`, grouping 11.694 ms. Original implementation on the same fixture: 8,737 ms, so the gate fails it by 4x. |
| Tasks 3.1-3.3 | Bounded header read; asset token = version + newest mtime; rescan re-reads only changed / missing / legacy rows, with `force=true` for the old behaviour. Full suite 6 failed / 1,558 passed. |
| Task 2.3 | Baseline captured from master run 46779177445 (pagination 21.863, search 74.197, artists 57.591, grouping 14.193 ms), committed as `scripts/qa_performance.baseline.json` with `--baseline` wired into the workflow ([#236](https://github.com/alfdav/music-dl/pull/236)). |

Deviations: Phase 2 shipped as one PR including task 3.3 (rescan), with its own scan-suite tests rather than deferring it. Task 2.3's relative check compares against `max(baseline * 1.25, RUNNER_ENVELOPE_MS[name])` rather than the bare percentage: the committed baseline is one fast sample (21.9/74.2/57.6/14.2 ms) while this probe's own history shows hosted runs at 64-120 / 95-188 / 89-229 ms, so a bare 1.25x rule would have failed the blocking job on ordinary variance. The envelope stays below every absolute ceiling.
