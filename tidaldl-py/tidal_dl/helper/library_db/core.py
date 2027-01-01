"""Connection lifecycle and schema migrations."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from tidal_dl.helper.library_db._common import *

_WRITE_LOCKS: dict[str, threading.Lock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()
_COLLAPSED_DB_KEYS: dict[tuple[str, int], tuple[int, int]] = {}
_SQLITE_LOCK_MARKERS = (
    "database is locked",
    "database is busy",
    "database table is locked",
)
_IMMEDIATE_ATTEMPTS = 4
_IMMEDIATE_RETRY_BASE_SEC = 0.02
_IMMEDIATE_RETRY_CAP_SEC = 0.25
_ACQUIRE_BUSY_MS = 50
_DEFAULT_BUSY_MS = 5000


def is_sqlite_lock_error(exc: BaseException) -> bool:
    """Return True for a transient SQLite writer-lock failure."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _SQLITE_LOCK_MARKERS)


def write_lock_for(db_path: pathlib.Path | str) -> threading.Lock:
    """Return the process-wide writer lock for one library database file."""
    key = str(pathlib.Path(db_path).resolve())
    with _WRITE_LOCKS_GUARD:
        return _WRITE_LOCKS.setdefault(key, threading.Lock())


def _db_identity_key(db_path: pathlib.Path) -> tuple[str, int]:
    """Return a stable `(resolved_path, inode)` key for one library DB file."""
    resolved = db_path.resolve()
    try:
        return (str(resolved), int(resolved.stat().st_ino))
    except OSError:
        return (str(resolved), 0)


def _scanned_fingerprint(conn: sqlite3.Connection) -> tuple[int, int]:
    """Cheap C-level `(row_count, max_rowid)` fingerprint of `scanned`."""
    row = conn.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM scanned").fetchone()
    return (int(row[0]), int(row[1]))


def reset_collapsed_db_cache() -> None:
    """Reset the per-process twin-collapse gate (tests only)."""
    with _WRITE_LOCKS_GUARD:
        _COLLAPSED_DB_KEYS.clear()

_LOCK_STATS_TEMPLATE: dict[str, float] = {
    "waiting": 0.0,
    "retries": 0.0,
    "exhausted": 0.0,
    "last_wait_ms": 0.0,
    "wait_ms_total": 0.0,
    "last_exhausted_at": 0.0,
    "writer_lock_blocks": 0.0,
    "writer_lock_wait_ms_total": 0.0,
}
_LOCK_STATS: dict[str, float] = dict(_LOCK_STATS_TEMPLATE)
_LOCK_STATS_GUARD = threading.Lock()


def read_lock_stats() -> dict[str, float]:
    """Return write-lock counters for this process, safe to read from any thread.

    Scope: bounded ``BEGIN IMMEDIATE`` acquisition and the process writer lock
    inside :meth:`LibraryDBCore.write_transaction`. Lock errors raised while a
    connection initializes, and any SQLite wait outside that context manager,
    are not counted.
    """
    with _LOCK_STATS_GUARD:
        return dict(_LOCK_STATS)


def reset_lock_stats_for_tests() -> None:
    """Clear the write-lock counters (tests only)."""
    with _LOCK_STATS_GUARD:
        _LOCK_STATS.clear()
        _LOCK_STATS.update(_LOCK_STATS_TEMPLATE)


def _path_key_or_none(path: object) -> str | None:
    return None if path is None else canonical_library_path(str(path))


class LibraryDBCore:
    """Thin wrapper around a SQLite scan ledger."""

    _SCHEMA_VERSION = 23

    def __init__(self, db_path: pathlib.Path) -> None:
        self._path = db_path
        self._conn: sqlite3.Connection | None = None

    @property
    def path(self) -> pathlib.Path:
        """File this connection belongs to; used to identify a cached db."""
        return self._path

    def open(self) -> None:
        try:
            self._open_existing_or_new()
        except sqlite3.DatabaseError as exc:
            if not _is_sqlite_corruption(exc):
                raise
            self.close()
            _quarantine_corrupt_db(self._path)
            self._open_existing_or_new()

    def _open_existing_or_new(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path))
        try:
            self._conn.row_factory = sqlite3.Row
            from tidal_dl.helper.local_identity import credits_include

            self._conn.create_function("fold_search", 1, fold_search_text, deterministic=True)
            # Used by the path_key triggers; must be registered before any write.
            self._conn.create_function("library_path_key", 1, _path_key_or_none, deterministic=True)
            self._conn.create_function(
                "credit_includes",
                2,
                lambda haystack, needle: credits_include(haystack, needle, fold=fold_search_text),
                deterministic=True,
            )
            self._conn.execute(f"PRAGMA busy_timeout={_DEFAULT_BUSY_MS}")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            migrated = False
            if version < self._SCHEMA_VERSION:
                lock = write_lock_for(self._path)
                with lock:
                    version = self._conn.execute("PRAGMA user_version").fetchone()[0]
                    if version < self._SCHEMA_VERSION:
                        self._migrate()
                        self._conn.execute(f"PRAGMA user_version = {self._SCHEMA_VERSION}")
                        self._conn.commit()
                        migrated = True
            self._ensure_visible_indexes()
            self._ensure_revision_triggers()
            collapse = getattr(self, "collapse_unicode_path_twins", None)
            if collapse is not None:
                db_key = _db_identity_key(self._path)
                fp = _scanned_fingerprint(self._conn)
                with _WRITE_LOCKS_GUARD:
                    needs_collapse = migrated or (_COLLAPSED_DB_KEYS.get(db_key) != fp)
                if needs_collapse:
                    collapse()
                    if self._conn.in_transaction:
                        self._conn.commit()
                    post_fp = _scanned_fingerprint(self._conn)
                    with _WRITE_LOCKS_GUARD:
                        _COLLAPSED_DB_KEYS[db_key] = post_fp
        except Exception:
            self.close()
            raise

    def _migrate(self) -> None:
        assert self._conn
        prior_version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        # Check if table exists at all
        exists = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='scanned'"
        ).fetchone()

        if not exists:
            self._conn.execute(
                """CREATE TABLE scanned (
                    path       TEXT PRIMARY KEY,
                    isrc       TEXT,
                    status     TEXT NOT NULL,
                    artist     TEXT,
                    title      TEXT,
                    album      TEXT,
                    album_artist TEXT,
                    release_date TEXT,
                    track_number INTEGER,
                    track_total INTEGER,
                    disc_number INTEGER,
                    disc_total INTEGER,
                    musicbrainz_release_id TEXT,
                    musicbrainz_release_group_id TEXT,
                    provider_namespace TEXT,
                    provider_album_id TEXT,
                    barcode TEXT,
                    duration   INTEGER,
                    quality    TEXT,
                    format     TEXT,
                    codec      TEXT,
                    metadata_complete INTEGER,
                    metadata_source TEXT,
                    play_count INTEGER DEFAULT 0,
                    last_played INTEGER,
                    genre      TEXT,
                    waveform   TEXT,
                    waveform_hires TEXT,
                    art_available INTEGER,
                    release_id TEXT,
                    audio_digest TEXT,
                    audio_digest_kind TEXT,
                    stream_audio_digest TEXT,
                    scanned_at INTEGER NOT NULL
                )"""
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_scanned_status ON scanned(status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_scanned_release_id ON scanned(release_id)"
            )
        else:
            # Migrate v1 → v2: add missing columns
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(scanned)")}
            for col, coltype in [
                ("isrc", "TEXT"),
                ("artist", "TEXT"),
                ("title", "TEXT"),
                ("album", "TEXT"),
                ("duration", "INTEGER"),
                ("quality", "TEXT"),
                ("format", "TEXT"),
                ("scanned_at", "INTEGER DEFAULT 0"),
            ]:
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE scanned ADD COLUMN {col} {coltype}")

            # v2 → v3: play tracking + genre
            for col, coltype, default in [
                ("play_count", "INTEGER", "0"),
                ("last_played", "INTEGER", None),
                ("genre", "TEXT", None),
            ]:
                if col not in cols:
                    if default is not None:
                        self._conn.execute(
                            f"ALTER TABLE scanned ADD COLUMN {col} {coltype} DEFAULT {default}"
                        )
                    else:
                        self._conn.execute(
                            f"ALTER TABLE scanned ADD COLUMN {col} {coltype}"
                        )

            # v3 → v4: waveform peaks (JSON array of floats)
            if "waveform" not in cols:
                self._conn.execute("ALTER TABLE scanned ADD COLUMN waveform TEXT")
            if "waveform_hires" not in cols:
                self._conn.execute("ALTER TABLE scanned ADD COLUMN waveform_hires TEXT")

            # v4 -> v5: local embedded or sibling cover-art availability.
            # NULL preserves legacy rows until art is checked on demand.
            if "art_available" not in cols:
                self._conn.execute("ALTER TABLE scanned ADD COLUMN art_available INTEGER")

            # v5 -> v6: inspected codec and completed metadata resolution.
            if "codec" not in cols:
                self._conn.execute("ALTER TABLE scanned ADD COLUMN codec TEXT")
            if "metadata_complete" not in cols:
                self._conn.execute(
                    "ALTER TABLE scanned ADD COLUMN metadata_complete INTEGER"
                )

            # v6 -> v7: release identity fields used by album grouping.
            release_columns_added = False
            for col, coltype in [
                ("album_artist", "TEXT"),
                ("release_date", "TEXT"),
                ("track_number", "INTEGER"),
                ("track_total", "INTEGER"),
                ("disc_number", "INTEGER"),
                ("disc_total", "INTEGER"),
                ("musicbrainz_release_id", "TEXT"),
                ("musicbrainz_release_group_id", "TEXT"),
                ("provider_namespace", "TEXT"),
                ("provider_album_id", "TEXT"),
                ("barcode", "TEXT"),
            ]:
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE scanned ADD COLUMN {col} {coltype}")
                    release_columns_added = True
            if release_columns_added:
                self._conn.execute(
                    "UPDATE scanned SET metadata_complete = 0 WHERE status != 'unreadable'"
                )

        # v8 → v9: persist the current grouped release id so one-release reads
        # can load those rows without rebuilding every album card.
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(scanned)")}
        if "release_id" not in cols:
            self._conn.execute("ALTER TABLE scanned ADD COLUMN release_id TEXT")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_release_id ON scanned(release_id)"
        )

        # v9 → v10: file identity for cheap move detection + missing marker.
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(scanned)")}
        for col, coltype in [
            ("file_size", "INTEGER"),
            ("file_mtime", "INTEGER"),
            ("file_inode", "INTEGER"),
            ("file_device", "INTEGER"),
            ("missing_since", "INTEGER"),
        ]:
            if col not in cols:
                self._conn.execute(f"ALTER TABLE scanned ADD COLUMN {col} {coltype}")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS scanned_dirs (
                dir TEXT PRIMARY KEY,
                signature TEXT NOT NULL,
                checked_at INTEGER NOT NULL
            )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_inode ON scanned(file_device, file_inode)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_size_duration ON scanned(file_size, duration)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_missing ON scanned(missing_since)"
        )

        # Backfill codecs that are unambiguous from their native file type.
        self._conn.execute(
            """UPDATE scanned
               SET codec = CASE
                   WHEN lower(path) LIKE '%.flac' THEN 'flac'
                   WHEN lower(path) LIKE '%.mp3' THEN 'mp3'
                   WHEN lower(path) LIKE '%.aac' THEN 'aac'
                   WHEN lower(path) LIKE '%.ogg' THEN 'ogg'
                   WHEN lower(path) LIKE '%.wav' THEN 'pcm'
               END
               WHERE codec IS NULL
                 AND (lower(path) LIKE '%.flac'
                      OR lower(path) LIKE '%.mp3'
                      OR lower(path) LIKE '%.aac'
                      OR lower(path) LIKE '%.ogg'
                      OR lower(path) LIKE '%.wav')"""
        )
        self._conn.execute(
            """UPDATE scanned SET metadata_complete = 1
               WHERE metadata_complete IS NULL
                 AND NULLIF(TRIM(title), '') IS NOT NULL
                 AND NULLIF(TRIM(artist), '') IS NOT NULL
                 AND NULLIF(TRIM(album), '') IS NOT NULL
                 AND lower(TRIM(artist)) != 'unknown artist'
                 AND lower(TRIM(album)) != 'unknown album'
                 AND lower(TRIM(title)) NOT LIKE 'track %'"""
        )

        # play_events table (time-series for activity charts)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS play_events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                path       TEXT,
                artist     TEXT,
                genre      TEXT,
                duration   INTEGER,
                played_at  INTEGER NOT NULL
            )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_play_events_at ON play_events(played_at)"
        )

        # artist_images cache (Tidal artist photos)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS artist_images (
                artist    TEXT PRIMARY KEY,
                image_url TEXT,
                fetched_at INTEGER
            )"""
        )

        # playlist_covers cache (Tidal playlist cover URLs)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS playlist_covers (
                playlist_id TEXT PRIMARY KEY,
                cover_url   TEXT,
                fetched_at  INTEGER
            )"""
        )

        # quality_probes cache (Tidal quality lookup results)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS quality_probes (
                isrc           TEXT PRIMARY KEY,
                tidal_track_id INTEGER,
                max_quality    TEXT,
                probed_at      INTEGER
            )"""
        )

        # Index on scanned.isrc for upgrade lookups
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_isrc ON scanned(isrc)"
        )

        # library_meta table (scan fingerprints, etc.)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS library_meta (key TEXT PRIMARY KEY, value TEXT)"
        )

        # download_history table
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS download_history (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                track_id    INTEGER,
                name        TEXT,
                artist      TEXT,
                album       TEXT,
                status      TEXT NOT NULL,
                error       TEXT,
                started_at  REAL,
                finished_at REAL,
                cover_url   TEXT,
                quality     TEXT
            )"""
        )
        # Migrate: add cover_url and quality columns if missing
        for column in ("cover_url", "quality"):
            try:
                self._conn.execute(f"SELECT {column} FROM download_history LIMIT 1")
            except sqlite3.OperationalError:
                self._conn.execute(f"ALTER TABLE download_history ADD COLUMN {column} TEXT")

        # persisted download/upgrade job queue
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS download_jobs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                kind          TEXT NOT NULL,
                status        TEXT NOT NULL,
                track_id      INTEGER NOT NULL,
                name          TEXT,
                artist        TEXT,
                album         TEXT,
                cover_url     TEXT,
                quality       TEXT,
                progress      REAL DEFAULT 0,
                error         TEXT,
                old_path      TEXT,
                new_path      TEXT,
                metadata_json TEXT,
                created_at    REAL NOT NULL,
                started_at    REAL,
                finished_at   REAL
            )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_download_jobs_status_created ON download_jobs(status, created_at)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_download_jobs_track_id ON download_jobs(track_id)"
        )

        # favorites table
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS favorites (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                path        TEXT,
                tidal_id    INTEGER,
                artist      TEXT,
                title       TEXT,
                album       TEXT,
                isrc        TEXT,
                cover_url   TEXT,
                favorited_at INTEGER NOT NULL,
                UNIQUE(path),
                UNIQUE(tidal_id)
            )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_favorites_at ON favorites(favorited_at)"
        )

        # Explainable album-release assessments and current user choices.
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS album_grouping_assessments (
                pair_key TEXT PRIMARY KEY,
                left_signature TEXT NOT NULL,
                right_signature TEXT NOT NULL,
                score INTEGER NOT NULL,
                outcome TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                vetoes_json TEXT NOT NULL,
                contradictions_json TEXT NOT NULL,
                user_decision TEXT,
                canonical_title TEXT,
                catalog_json TEXT NOT NULL DEFAULT '{}',
                evaluated_at REAL NOT NULL
            )"""
        )
        self._conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_album_grouping_signatures
               ON album_grouping_assessments(left_signature, right_signature)"""
        )

        # v10 → v11: Jev edition-advice cache (advisory; never a grouping outcome).
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS edition_advice (
                path_a TEXT NOT NULL,
                path_b TEXT NOT NULL,
                fingerprint_a TEXT NOT NULL,
                fingerprint_b TEXT NOT NULL,
                relation TEXT,
                confidence REAL,
                probabilities_json TEXT,
                same_isrc_misleading INTEGER,
                model TEXT,
                usage_json TEXT,
                scored_at REAL,
                error TEXT,
                group_id TEXT,
                PRIMARY KEY (path_a, path_b)
            )"""
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_edition_advice_group ON edition_advice(group_id)"
        )

        # v11 → v12: indexed NFC key so any stored spelling (NFC, NFD or mixed
        # per segment) is found with one indexed lookup. Triggers keep it in
        # sync with every path write.
        for table in ("scanned", "favorites"):
            cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if "path_key" not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN path_key TEXT")
            self._conn.execute(f"UPDATE {table} SET path_key = library_path_key(path)")
            self._conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_path_key ON {table}(path_key)"
            )
            self._conn.execute(
                f"""CREATE TRIGGER IF NOT EXISTS trg_{table}_path_key_ins
                    AFTER INSERT ON {table} BEGIN
                        UPDATE {table} SET path_key = library_path_key(NEW.path)
                        WHERE rowid = NEW.rowid;
                    END"""
            )
            self._conn.execute(
                f"""CREATE TRIGGER IF NOT EXISTS trg_{table}_path_key_upd
                    AFTER UPDATE OF path ON {table} BEGIN
                        UPDATE {table} SET path_key = library_path_key(NEW.path)
                        WHERE rowid = NEW.rowid;
                    END"""
            )

        # v12 → v13: warm reads must reproduce the cold regroup exactly, so
        # stamp the canonical release title (and every member title) beside the
        # release id, and keep each assessment's measured track coverage.
        cols = {r["name"] for r in self._conn.execute(
            "PRAGMA table_info(album_grouping_assessments)"
        )}
        if "coverage" not in cols:
            self._conn.execute(
                "ALTER TABLE album_grouping_assessments ADD COLUMN coverage REAL"
            )
        # v16 → v18: which two albums a Grouping Decision is about, and when it was
        # made, so it survives a folder change. Regrouping keeps album_pair current.
        # 17 is skipped: unreleased builds used it for different columns.
        for col, coltype in (("album_pair", "TEXT"), ("decided_at", "REAL")):
            if col not in cols:
                self._conn.execute(
                    f"ALTER TABLE album_grouping_assessments ADD COLUMN {col} {coltype}"
                )
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS release_stamps (
                release_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                member_titles_json TEXT NOT NULL DEFAULT '{}'
            )"""
        )

        # v13 → v14: additive metadata_source + two-tier audio digest columns.
        # metadata_source self-heal: genuine upgrades through v13, plus ticket-249
        # lineage (shipped as v14 digests without stream_audio_digest / without heal).
        # digest columns stay nullable with no backfill (#249).
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(scanned)")}
        had_stream_audio_digest = "stream_audio_digest" in cols
        for col, coltype in [
            ("metadata_source", "TEXT"),
            ("audio_digest", "TEXT"),
            ("audio_digest_kind", "TEXT"),
        ]:
            if col not in cols:
                self._conn.execute(f"ALTER TABLE scanned ADD COLUMN {col} {coltype}")
        run_metadata_heal = prior_version < 14 or (
            prior_version == 14 and not had_stream_audio_digest
        )
        if run_metadata_heal:
            self._conn.execute(
                """UPDATE scanned
                   SET metadata_source = 'embedded'
                   WHERE metadata_source IS NULL
                     AND status != 'unreadable'
                     AND COALESCE(metadata_complete, 0) = 1
                     AND NULLIF(TRIM(title), '') IS NOT NULL
                     AND NULLIF(TRIM(artist), '') IS NOT NULL
                     AND NULLIF(TRIM(album), '') IS NOT NULL
                     AND lower(TRIM(artist)) != 'unknown artist'
                     AND lower(TRIM(album)) != 'unknown album'
                     AND lower(TRIM(title)) NOT LIKE 'track %'"""
            )
            self._conn.execute(
                """UPDATE scanned
                   SET metadata_complete = 0
                   WHERE NULLIF(TRIM(COALESCE(title, '')), '') IS NULL
                      OR NULLIF(TRIM(COALESCE(artist, '')), '') IS NULL
                      OR NULLIF(TRIM(COALESCE(album, '')), '') IS NULL
                      OR lower(TRIM(artist)) = 'unknown artist'
                      OR lower(TRIM(album)) = 'unknown album'
                      OR lower(TRIM(title)) LIKE 'track %'
                      OR (status = 'unreadable' AND format IS NULL)"""
            )

        # v14 → v15: additive stream_audio_digest cache so verify can retain
        # tag-stripped BLAKE2b beside a Tier-0 flac_md5 without clobbering it.
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(scanned)")}
        if "stream_audio_digest" not in cols:
            self._conn.execute(
                "ALTER TABLE scanned ADD COLUMN stream_audio_digest TEXT"
            )

        # v15 → v16: album-grouping signature version 3 changes every release id.
        # Drop warm release stamps and scanned.release_id so the next albums
        # read performs a one-time full regroup instead of serving stale v2 cards.
        # Also drop pre-domain-prefix stream digests (and legacy stream_blake2b
        # primary columns); flac_md5 and other primary kinds stay.
        if prior_version < 16:
            self._conn.execute("DELETE FROM release_stamps")
            self._conn.execute("UPDATE scanned SET release_id = NULL")
            self._conn.execute("UPDATE scanned SET stream_audio_digest = NULL")
            self._conn.execute(
                """UPDATE scanned
                   SET audio_digest = NULL, audio_digest_kind = NULL
                   WHERE audio_digest_kind = 'stream_blake2b'"""
            )

        # v16 → v18: older signatures ignore folders and need no album_pair.
        if prior_version in (16, 17):
            self._backfill_album_pairs()

        # v18 → v19: folders of one album now share a card, so regroup once.
        if prior_version < 19:
            self._conn.execute("DELETE FROM release_stamps")
            self._conn.execute("UPDATE scanned SET release_id = NULL")

        # v20 → v21: a play keeps its song, album, Tidal id and a client key
        # so the same play is stored once. Backfill song and album from
        # scanned once, matching on path; streamed plays keep NULL.
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(play_events)")}
        for col, coltype in [
            ("play_key", "TEXT"),
            ("title", "TEXT"),
            ("album", "TEXT"),
            ("tidal_id", "INTEGER"),
        ]:
            if col not in cols:
                self._conn.execute(f"ALTER TABLE play_events ADD COLUMN {col} {coltype}")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_play_events_play_key ON play_events(play_key)"
        )
        self._conn.execute(
            """UPDATE play_events
               SET title = (SELECT s.title FROM scanned s WHERE s.path = play_events.path),
                   album = (SELECT s.album FROM scanned s WHERE s.path = play_events.path)
               WHERE path IS NOT NULL
                 AND EXISTS (SELECT 1 FROM scanned s WHERE s.path = play_events.path)"""
        )

        # v21 → v22: record how long a play was heard, where it started and
        # whether the queue was shuffled. Skips live in their own table so
        # play counts stay unchanged.
        for col, coltype in [
            ("heard_seconds", "INTEGER"),
            ("source", "TEXT"),
            ("shuffled", "INTEGER"),
        ]:
            if col not in cols:
                self._conn.execute(f"ALTER TABLE play_events ADD COLUMN {col} {coltype}")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS skip_events (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                path          TEXT,
                tidal_id      INTEGER,
                artist        TEXT,
                title         TEXT,
                heard_seconds INTEGER,
                source        TEXT,
                skipped_at    INTEGER NOT NULL
            )"""
        )

        # v22 → v23: per-artist stats (Home) and download-history identity
        # lookups (title/artist/album) were full scans of `scanned` per query.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_artist ON scanned(artist)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_identity "
            "ON scanned(title, artist, album)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_album ON scanned(album)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanned_isrc_album ON scanned(isrc, album)"
        )

    def _ensure_visible_indexes(self) -> None:
        """Keep the v20 partial indexes in step with their predicate DDL.

        Queries use INDEXED BY these names, so a stale index whose stored sql no
        longer matches the current predicate would raise "no query solution".
        Compare sqlite_master against the desired DDL and rebuild on mismatch.
        """
        assert self._conn
        from tidal_dl.helper.library_scanner import visible_scanned_path_sql

        # v19 → v20: partial indexes over the readable, visible rows the library
        # browse/search queries scan. The predicate matches the queries' WHERE
        # (status != 'unreadable' AND missing_since IS NULL AND visible path), so
        # the planner can answer counts from the index and read ordered pages
        # without a temp sort.
        visible_where = (
            "WHERE status != 'unreadable' AND missing_since IS NULL "
            f"AND {visible_scanned_path_sql()}"
        )
        desired = {
            "idx_scanned_visible_artist_path": (
                f"CREATE INDEX idx_scanned_visible_artist_path "
                f"ON scanned(artist, path) {visible_where}"
            ),
            "idx_scanned_visible_artist_order": (
                f"CREATE INDEX idx_scanned_visible_artist_order "
                f"ON scanned({ARTIST_ORDER_CASE_SQL} ASC, artist COLLATE NOCASE ASC, "
                f"{ALBUM_ORDER_CASE_SQL} ASC, album COLLATE NOCASE ASC, "
                f"COALESCE(disc_number, 0) ASC, COALESCE(track_number, 0) ASC, "
                f"title COLLATE NOCASE ASC, path ASC) "
                f"{visible_where}"
            ),
            "idx_scanned_visible_title_order": (
                f"CREATE INDEX idx_scanned_visible_title_order "
                f"ON scanned({TITLE_ORDER_CASE_SQL} ASC, title COLLATE NOCASE ASC, "
                f"{ARTIST_ORDER_CASE_SQL} ASC, artist COLLATE NOCASE ASC, "
                f"{ALBUM_ORDER_CASE_SQL} ASC, album COLLATE NOCASE ASC, path ASC) "
                f"{visible_where}"
            ),
            # Gallery aggregate reads: covering so the gallery scan never hits
            # the table, and the visibility predicate is evaluated at write
            # time instead of per row per request.
            "idx_scanned_visible_release": (
                f"CREATE INDEX idx_scanned_visible_release "
                f"ON scanned(release_id, album, artist, title, path, art_available, quality) "
                f"{visible_where}"
            ),
            # Album lookups (recent albums, album tracks) seek by album among
            # visible rows instead of scanning every visible row.
            "idx_scanned_visible_album": (
                f"CREATE INDEX idx_scanned_visible_album "
                f"ON scanned(album) {visible_where}"
            ),
            # Covering artist/album counts: artists page, home tiles, insights.
            "idx_scanned_visible_artist_album": (
                f"CREATE INDEX idx_scanned_visible_artist_album "
                f"ON scanned(artist, album, path, art_available) {visible_where}"
            ),
            # Covering genre/artist counts for home and listening stats.
            "idx_scanned_visible_genre": (
                f"CREATE INDEX idx_scanned_visible_genre "
                f"ON scanned(genre, artist, album) {visible_where}"
            ),
            # Ordered pages: /api/library recent and plays sorts walk the index
            # backwards for LIMIT rows instead of sorting every visible track.
            "idx_scanned_visible_scanned_at": (
                f"CREATE INDEX idx_scanned_visible_scanned_at "
                f"ON scanned(scanned_at) {visible_where}"
            ),
            "idx_scanned_visible_play_count": (
                f"CREATE INDEX idx_scanned_visible_play_count "
                f"ON scanned(play_count DESC, last_played DESC) {visible_where}"
            ),
            # Home unplayed count probes play_events by path per scanned row.
            "idx_play_events_path_at": (
                "CREATE INDEX idx_play_events_path_at ON play_events(path, played_at)"
            ),
        }

        def stale() -> list[str]:
            placeholders = ",".join("?" for _ in desired)
            stored = {
                row["name"]: " ".join((row["sql"] or "").split())
                for row in self._conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
                    f"AND name IN ({placeholders})",
                    tuple(desired),
                )
            }
            return [
                name
                for name, ddl in desired.items()
                if stored.get(name) != " ".join(ddl.split())
            ]

        if not stale():
            return
        with write_lock_for(self._path):
            for name in stale():
                self._conn.execute(f"DROP INDEX IF EXISTS {name}")
                self._conn.execute(desired[name])
            self._conn.commit()

    def _ensure_revision_triggers(self) -> None:
        """Keep per-domain revision counters in step with their triggers.

        Endpoint caches key on these counters so a commit that touches only
        unrelated tables (play events) does not invalidate a cached gallery.
        """
        assert self._conn
        bump = (
            "INSERT INTO library_meta(key, value) VALUES ('{key}', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)"
        )
        # Play tracking rewrites only play_count/last_played; those do not feed
        # any revision-keyed view, so exclude them from the scanned UPDATE trigger.
        scanned_cols = [
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(scanned)").fetchall()
            if row["name"] not in ("play_count", "last_played")
        ]
        desired: dict[str, str] = {}
        for table, key in (
            ("scanned", "rev_scanned"),
            ("release_stamps", "rev_stamps"),
            ("album_grouping_assessments", "rev_assessments"),
            ("edition_advice", "rev_edition_advice"),
        ):
            for op in ("INSERT", "UPDATE", "DELETE"):
                event = (
                    f"UPDATE OF {', '.join(scanned_cols)}"
                    if table == "scanned" and op == "UPDATE"
                    else op
                )
                name = f"trg_{table}_{key[4:]}_{op.lower()}"
                desired[name] = (
                    f"CREATE TRIGGER {name} AFTER {event} ON {table} "
                    f"BEGIN {bump.format(key=key)}; END"
                )

        def stale() -> list[str]:
            placeholders = ",".join("?" for _ in desired)
            stored = {
                row["name"]: " ".join((row["sql"] or "").split())
                for row in self._conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
                    f"AND name IN ({placeholders})",
                    tuple(desired),
                )
            }
            return [
                name
                for name, ddl in desired.items()
                if stored.get(name) != " ".join(ddl.split())
            ]

        if not stale():
            return
        with write_lock_for(self._path):
            for name in stale():
                self._conn.execute(f"DROP TRIGGER IF EXISTS {name}")
                self._conn.execute(desired[name])
            self._conn.commit()

    def _backfill_album_pairs(self) -> None:
        """Name the albums of saved Grouping Decisions while their signatures still match."""
        decided = [row for row in self.list_grouping_assessments() if row["user_decision"]]
        if not decided:
            return
        from tidal_dl.helper import album_grouping

        pairs = album_grouping.AlbumPairs(album_grouping.build_local_album_groups(self.all_tracks()))
        for row in decided:
            left, right = row["left_signature"], row["right_signature"]
            if album_pair := pairs.key(left, right):
                self.set_grouping_album_pair(left, right, album_pair)

    def check_alive(self) -> bool:
        """Probe the connection without raising; False means reopen."""
        if self._conn is None:
            return False
        try:
            self._conn.execute("SELECT 1")
        except Exception:  # noqa: BLE001
            return False
        return True

    def wal_checkpoint(self) -> None:
        """Fold WAL pages back into the database file at shutdown."""
        assert self._conn
        self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")

    def count_paths_under_prefix(self, prefix: str) -> int:
        """Stored scanned rows whose path sits under a directory prefix."""
        assert self._conn
        row = self._conn.execute(
            "SELECT COUNT(*) FROM scanned WHERE path LIKE ? || '/%'",
            (prefix,),
        ).fetchone()
        return int(row[0]) if row else 0

    def rewrite_volume_prefix(self, old_prefix: str, new_prefix: str) -> None:
        """Rewrite a remounted volume's stored prefix across every path column.

        Only the LEADING prefix is rewritten — a plain ``replace()`` would also
        rewrite the same string buried deeper inside a path. The LIKE pattern
        is escaped so ``%``/``_`` in a volume name cannot widen the match.
        """
        assert self._conn
        like_prefix = old_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rewrite_sql = (
            "SET path = ? || substr(path, length(?) + 1) "
            "WHERE path LIKE ? || '/%' ESCAPE '\\'"
        )
        statements = [
            f"UPDATE scanned {rewrite_sql}",
            f"UPDATE play_events {rewrite_sql}",
            f"UPDATE skip_events {rewrite_sql}",
            (
                "UPDATE favorites SET path = ? || substr(path, length(?) + 1) "
                "WHERE path IS NOT NULL AND path LIKE ? || '/%' ESCAPE '\\'"
            ),
        ]
        for statement in statements:
            self._conn.execute(statement, (new_prefix, old_prefix, like_prefix))
        self.commit()

    def release_transaction(self) -> None:
        """End a leftover read or implicit transaction before slow work."""
        if self._conn is not None and self._conn.in_transaction:
            self._conn.rollback()

    @contextmanager
    def read_transaction(self) -> Iterator[None]:
        """Hold one SQLite read snapshot across several statements.

        WAL readers never block writers, and nothing written after ``BEGIN`` is
        visible to the statements inside, so a multi-stage read cannot mix two
        library states. Rolled back (never committed) because no write occurs.
        """
        assert self._conn
        if self._conn.in_transaction:
            yield
            return
        self._conn.execute("BEGIN")
        try:
            yield
        finally:
            if self._conn.in_transaction:
                self._conn.rollback()

    def begin_immediate(self) -> None:
        """Take a reserved lock with a short acquire wait; caller retries."""
        assert self._conn
        self._conn.execute(f"PRAGMA busy_timeout={_ACQUIRE_BUSY_MS}")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        finally:
            self._conn.execute(f"PRAGMA busy_timeout={_DEFAULT_BUSY_MS}")

    @contextmanager
    def write_transaction(self, *, immediate: bool = False) -> Iterator[None]:
        """Hold the per-db writer lock for one short SQL transaction.

        Lock retries happen *outside* the process lock so a foreign SQLite
        writer cannot pin every other writer behind a 5s busy timeout.
        """
        assert self._conn
        lock = write_lock_for(self._path)
        delay = _IMMEDIATE_RETRY_BASE_SEC
        last_error: sqlite3.OperationalError | None = None
        started = False
        acquire_started = time.monotonic()
        deferred = False
        for attempt in range(_IMMEDIATE_ATTEMPTS):
            lock_started = time.monotonic()
            lock.acquire()
            waited_ms = (time.monotonic() - lock_started) * 1000
            if waited_ms >= 1.0:
                with _LOCK_STATS_GUARD:
                    _LOCK_STATS["writer_lock_blocks"] += 1
                    _LOCK_STATS["writer_lock_wait_ms_total"] += waited_ms
            try:
                if self._conn.in_transaction:
                    self._conn.rollback()
                if immediate:
                    self.begin_immediate()
                started = True
                break
            except sqlite3.OperationalError as exc:
                lock.release()
                last_error = exc
                lock_lost = is_sqlite_lock_error(exc)
                if lock_lost and attempt == _IMMEDIATE_ATTEMPTS - 1:
                    with _LOCK_STATS_GUARD:
                        _LOCK_STATS["exhausted"] += 1
                        _LOCK_STATS["last_exhausted_at"] = time.time()
                if not lock_lost or attempt == _IMMEDIATE_ATTEMPTS - 1:
                    break
                with _LOCK_STATS_GUARD:
                    _LOCK_STATS["retries"] += 1
                    if not deferred:
                        deferred = True
                        _LOCK_STATS["waiting"] += 1
                time.sleep(delay)
                delay = min(delay * 2, _IMMEDIATE_RETRY_CAP_SEC)
        if deferred:
            # One measurement for the whole deferred acquisition, whether it
            # succeeded or exhausted, so last_wait_ms and wait_ms_total agree.
            elapsed_ms = (time.monotonic() - acquire_started) * 1000
            with _LOCK_STATS_GUARD:
                _LOCK_STATS["waiting"] = max(0.0, _LOCK_STATS["waiting"] - 1)
                _LOCK_STATS["last_wait_ms"] = elapsed_ms
                _LOCK_STATS["wait_ms_total"] += elapsed_ms
        if not started:
            if last_error is not None:
                raise last_error
            raise sqlite3.OperationalError("database is locked")

        try:
            yield
            if self._conn.in_transaction:
                self._conn.commit()
        except Exception:
            if self._conn is not None and self._conn.in_transaction:
                self._conn.rollback()
            raise
        finally:
            lock.release()

    def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None
