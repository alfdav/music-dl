# Performance Audit — Evidence Base (2026-11-29)

> Status: implemented — archived 2026-12-23. Historical measurements; the live rules derived from this audit are enforced by `tests/test_qa_performance.py` and `scripts/qa_performance.py`. This file is historical reference only.

Companion to `docs/plans/archive/2026-11-29-performance-release-plan.md`.

Provenance is marked per item:

- **[measured]** — executed on this machine against real or fixture data; numbers reproducible.
- **[reported]** — produced by a read-only subsystem audit with file:line citations; mechanism
  verified by spot-check, projected timings not independently re-measured.

## Test environment

- macOS 27.0.1, Apple silicon. Python 3.13.13 (`tidaldl-py/.venv`).
- Real library snapshot: `~/.config/music-dl/library.db` → 8,006 live rows, 1,549 album
  groups, 1,464 artists, 896 play events, 158 stored assessments.
- Media: `/Volumes/Music` from `10.0.1.6` over SMB 3.1.1 (guest, read-only mount).
- Method: `sqlite3 -readonly ... ".backup"` into scratch. The live DB was never written.

---

## 1. The finding that matters: quadratic album regroup

**[measured]** `tidal_dl/helper/album_grouping.py:271` `find_candidates` enumerates
`itertools.combinations(all_groups, 2)` and rebuilds per-group projections **inside** the
inner loop (`left.values(...)`, `_provider_values(left)`, `normalize_text` ×2 per pair).

```
real library, 1,549 groups
  original   21.2354 s   -> 63 pairs
  patched     0.0192 s   -> 63 pairs        1,108x
  pair list identical in content and order: True

GET /api/library/albums, cold regroup (real)
  original   22.03 s     -> 1,549 cards
  patched     0.502 s    -> 1,549 cards     44x
  warm        0.047 s

CI fixture (scripts/qa_performance.build_fixture, 10,000 tracks / 1,000 albums)
  cold regroup original   8.497 s   (find_candidates = 8.152 s, 96%)
  cold regroup patched    0.386 s
```

**[measured]** cProfile at 400 groups / 4,800 rows: 37,506,002 function calls;
`normalize_text` 2,234,400 calls (5.69 s cum), `compatible_title` 79,800 (3.52 s),
`_provider_values` 159,600 (3.11 s). Scaling 100→200→400 groups = 0.089 / 0.347 / 1.511 s
(3.9x, 4.4x) — clean quadratic.

**Trigger:** the fast `_stamped_album_cards` path only runs when `release_stamps_complete()`.
Any added or changed scan row leaves `release_id` NULL, so the next gallery read takes the
quadratic path. Production precedent: `MISTAKES.md:879` (~26 s skeleton).

**Why CI never caught it:** `scripts/qa_performance.py` measures only `pagination`,
`search`, `artists` (ceilings 150/250/280 ms). The gallery is not measured, so 8.27 s is
invisible. Incidentally, the probe is also non-blocking (`continue-on-error: true`), has no
committed baseline, and `main()` exits non-zero only on `"fail"` — never on `"regression"`.

**Fix validation:** indexed candidate generation (bucket by `musicbrainz_release_id`,
`(namespace, provider_album_id)`, `(album_artist, normalised title)`, `(album_artist, base
title)`, `(album_artist, isrc)`; verify only bucketed pairs). Predicate unchanged.
281 existing tests pass against the patched file. Patch:
`~/.hermes/cache/scratch/find_candidates-optimization.patch`.

---

## 2. Claims that did NOT survive real hardware

**[measured]** Recorded so they are not resurrected as facts.

- **Per-row filesystem probes are not a demonstrated problem here.** `/library?limit=200`
  performs 400 `os.path.isfile` probes plus 400 extra `db.get` lookups — real, per
  `_db_row_to_track` → `present_playable_path` (`library.py:791`, `library_reconcile.py:1234`)
  — but cost **0.043 s total** on this SMB share. An earlier projection of 0.4–1.6 s assumed
  1–3 ms per stat and was wrong for this mount. Keep as a code-smell, not a measured win.
- **Search is fine at this size.** `/library/search?type=tracks&q=love` = 0.094 s;
  `artists` = 0.117 s; artist albums = 0.020 s; recent-albums = 0.063 s.
- **`read_bytes()[:16]` is real** but its cost is per-download, not per-render — defer to
  the quick-wins batch, do not sell it as a UI fix.

---

## 3. Subsystem audits (reported, file:line cited)

### 3.1 Download pipeline

- **Retry loop driven by Rich progress** — `download/segments.py:60-69,109-145,310-331`.
  Exceptions advance progress by 1, so a 256 MiB single-URL target produced **256 attempts**
  in a mocked-failure run and still returned `result_segments=True`. Failure path only, but
  it multiplies failures. Highest priority on any error workload.
- **Pacing sleeps under lock, not across HTTP** — `download/api_pacing.py:54-66`,
  `streams.py:201-202,249-250`. ~396 s floor for 100 paced starts at default 3–5 s spacing;
  policy, not a bug. Do not "fix" by shortening spacing.
- **Album + artwork refetched per track** — `items.py:237-249` fetches each track
  `with_album=True`; `files.py:258-276` GETs the same cover per track. ~99 duplicate album
  fetches and ~99 duplicate artwork GETs for a 100-track single-cover album.
- **Sibling ISRC rescans** — `items.py:365-376`, `recording_identity.py:125-144`. Two passes
  per track over one folder; ~9,900 sibling tag parses for 100 tracks in one folder.
- **Fresh DB connection per registration** — `registry.py:38-41` opens a new `LibraryDB`
  even though the worker already holds one; every `open()` runs the Unicode twin sweep
  (`core.py:89-92`, `scanned.py:515-525`), which selects every path.
- **Native FLAC still goes through FFmpeg** — `streams.py:66-75`, `items.py:528-546`; codec
  copy, but a process launch plus full-file read/write.
- **`read_bytes()[:16]` twice** — `items.py:674,697`; 512 MiB logical read for a 256 MiB track.
- **One-segment tracks copied only to "merge"** — `segments.py:170-186`; then whole-file
  decrypt — `helper/decryption.py:49-56`.
- **No connection reuse across segments** — a fresh `requests.Session` per segment;
  defaults give 3 track workers × 20 segment workers = up to 60 CDN workers.
- **No per-chunk open/flush/fsync found**, and no global tag-write lock. Recorded negatives.

### 3.2 Library scan / reconcile

Measured on a 20-file / 4-album test library: initial scan **1,108 FS ops** (3 stat +
2 lstat + 3 open + 1 ffmpeg per file; ~6.3 art checks per file; 588 lstats from `resolve()`
above the root). No-change rescan: 33 ops (shortcut works). One new file in one album:
149 ops with **27 scandir = all 9 directories listed 3 times**.

- `rescan=True` sets `known = set()` (`library.py:1960`) → every file re-tagged and
  re-decoded by `extract_both` (`:2079`). Full-library audio read over the network.
- ~14 redundant stat sites; 9 confirmed by stack trace: `library.py:2002`, `security.py:168`,
  `library.py:443`, `waveform.py:42`, `library.py:718`, `os.walk` at `:1995`,
  `library_reconcile.py:709` via `:2181`, `library.py:1562`.
- 4 `realpath` calls per file (`security.py:168,178`; `library.py:443,445`) each lstat every
  path component.
- `_has_local_art` (`:718`) stats 8 cover names per track after `os.walk` already listed
  the folder.
- Any single change re-lists the whole tree 3 times (`:1965`, `:1995`, `:2002`, `:2181`).
- New files get tags read twice when any row is marked missing (`:1562` then `:2069`).
- Directory-signature shortcut is all-or-nothing; cannot skip an unchanged subtree.

### 3.3 SQLite and read endpoints

- **Classification:** `/library`, all three `/library/search` modes, `/library/artists`,
  `/library/albums`, `/library/recent-albums`, both artist routes, `/duplicates/preview`
  and `/home` are library-wide rather than page-sized.
- `_album_cards` is called with partial rows by recent-albums (`:2321`), both artist routes
  (`:2352`, `:2381`) and even a **stamped release hit** (`:2408`); it takes
  `BEGIN IMMEDIATE`, clears all stamps on a full rebuild, and rewrites them (`:1166-1181`).
- `fold_search(artist) = ?` (`browse.py:216`) is a Python UDF per row — measured 24,001 UDF
  calls for one artist page on a 24,000-row table (0.115 s), linear in library size.
- `tracks_page` runs `COUNT(*)` then `SELECT *` with no browse-order index (`scanned.py:330-363`).
- `recent-albums` joins download rows to tracks before grouping (`browse.py:145-202`).
- Missing indexes actually exercised: `scanned(artist,path)`, `scanned(album,path)`,
  `scanned(album,artist)`, `scanned(scanned_at DESC,path)`, `scanned(title,artist,album,path)`,
  `play_events(path,played_at DESC)`, `download_history(album,finished_at DESC)`.
- `LibraryDB.open()` does a full-path sweep on every open (`core.py:89-92`).
- Filesystem I/O under the process-wide writer lock: `library_scanner.py:327-332`
  (`register_isrc_path` → `Path.resolve()`).

### 3.4 GUI server and frontend

- **Asset cache-bust** — `gui/__init__.py:224` `v = str(int(time.time()))` rewrites five asset
  URLs on every `/` load, invalidating ~493 KB of JS/CSS and defeating StaticFiles ETags.
  `fonts.css` is not busted.
- **Gallery is unpaginated** — `views.js:3222` fetches `/library/albums` with no limit.
  Measured payload **[measured]**: 0.76 MiB for 1,549 cards; 0.69 MiB at 2,000.
- **Blocking pre-ready work** — `DownloadJobService` recovery runs on the event loop before
  lifespan `yield` (`__init__.py:64`, `download_job_service.py:191-205`); Tidal/bot/reconcile
  correctly start post-ready.
- **Token refresh middleware** on most `/api/*` GETs (`__init__.py:195-218`); `/api/library`
  and `/api/home` are not in `_SKIP_PREFIXES`.
- **`/library/art`** cold path loads full image bytes into memory and omits ETag on the
  miss and no-art branches (`library.py:2467-2528`).
- **PyInstaller onefile** with the whole `apps/discord-bot` tree in datas
  (`music-dl-server.spec:36-43,192-210`).
- Frontend re-fetch map: `_libRequestId` gallery Map cache until scan/reconcile clears;
  scan poll 2 s, reconcile 1.5 s; artist-grouped "load more" rebuilds all DOM
  (`views.js:4163-4239`); `renderQueue` wipes and re-renders without lazy images
  (`player.js:2066-2123`); `apiCache` at `api.js:446` is dead.

---

## 4. Environment defect (not a product issue)

`tidaldl-py/.venv` is inside `~/Documents`, which is iCloud-synced. Result on this machine:

```
venv Python files scanned:      4,120
unreadable (Errno 11 EDEADLK):  2,070
iCloud conflict copies:         1,005   ("module 2.py", "module 5.py")
tidal_dl/ source conflicts:         0   (112/112 readable)
```

`uvicorn/config.py` is flagged `dataless,compressed`; it copies as 0 bytes. The GUI cannot
start from this venv. `/Volumes/Music` also unmounted silently mid-audit and was remounted.
Procedure captured in skill `macos-dataless-file-errors`.

---

## 5. Reproducing these numbers

Scripts under `~/.hermes/cache/scratch/`:

| Script | Purpose |
| --- | --- |
| `bench_albums.py` | Synthetic album/row scales, `_gallery_album_cards` cold vs warm |
| `scale_candidates.py` | Reference vs indexed candidate generation at 2,000 albums |
| `proto_candidates.py` | Indexed `find_candidates` prototype |
| `real_bench.py` | Real-library snapshot benchmark, endpoint timings, NAS probe counts |
| `dump_pairs.py` | Emit candidate signatures for patched-vs-original diffing |
| `build_dupes.py` | Duplicate-rich fixture covering all four candidate rule branches |
| `endpoint_timing.py` | Per-endpoint timing on a fixture |
| `find_candidates-optimization.patch` | The Phase 1.2 patch |
