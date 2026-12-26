"""SQLite ledger for playlist sync. Not library.db. Writes stay short."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tidal_dl.playlist_sync.models import Track
from tidal_dl.playlist_sync.status import LEDGER_STATUS_VALUES, LedgerStatus
from tidal_dl.playlist_sync.unicode_norm import nfc_path

_TRACKS_DDL = """CREATE TABLE IF NOT EXISTS tracks (
    source TEXT NOT NULL,
    source_track_id TEXT NOT NULL,
    name_norm TEXT NOT NULL,
    isrc TEXT,
    title TEXT,
    artist TEXT,
    album TEXT,
    duration REAL,
    first_seen_at TEXT,
    status TEXT NOT NULL CHECK (status IN ({status_list})),
    last_failure_day TEXT,
    plex_rating_key TEXT,
    available INTEGER NOT NULL DEFAULT 1,
    version TEXT NOT NULL DEFAULT '',
    on_playlist INTEGER NOT NULL DEFAULT 1,
    local_path TEXT,
    PRIMARY KEY (source, source_track_id, name_norm)
)"""

_TRACK_COLUMNS = (
    "source, source_track_id, name_norm, isrc, title, artist, album, duration, "
    "first_seen_at, status, last_failure_day, plex_rating_key, available, version, "
    "on_playlist, local_path"
)


def default_ledger_path() -> Path:
    from tidal_dl.helper.path import path_config_base

    return Path(path_config_base()) / "playlist_sync.db"


class Ledger:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(nfc_path(path))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._create()

    def close(self) -> None:
        self._conn.close()

    def _create(self) -> None:
        status_list = ", ".join(f"'{status.value}'" for status in LedgerStatus)
        tracks_ddl = _TRACKS_DDL.format(status_list=status_list)

        def statements() -> None:
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS playlists (
                    source TEXT NOT NULL,
                    source_playlist_id TEXT NOT NULL,
                    name_norm TEXT NOT NULL,
                    last_updated_seen TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (source, source_playlist_id)
                )"""
            )
            self._conn.execute(tracks_ddl)
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(tracks)")}
            if "on_playlist" not in columns:
                self._conn.execute(
                    "ALTER TABLE tracks ADD COLUMN on_playlist INTEGER NOT NULL DEFAULT 1"
                )
            if "local_path" not in columns:
                self._conn.execute("ALTER TABLE tracks ADD COLUMN local_path TEXT")
            self._migrate_status_check(tracks_ddl, status_list)
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS daily_downloads (
                    day TEXT PRIMARY KEY,
                    count INTEGER NOT NULL
                )"""
            )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS plex_paths (
                    server_path TEXT PRIMARY KEY,
                    rating_key TEXT NOT NULL,
                    updated_at TEXT
                )"""
            )
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS plex_added (
                    name_norm TEXT NOT NULL,
                    rating_key TEXT NOT NULL,
                    added_at TEXT,
                    PRIMARY KEY (name_norm, rating_key)
                )"""
            )

        self._write(statements)

    def _migrate_status_check(self, tracks_ddl: str, status_list: str) -> None:
        """Rebuild a legacy tracks table so its status CHECK matches LedgerStatus."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tracks'"
        ).fetchone()
        sql = str(row["sql"] or "") if row else ""
        if f"CHECK (status IN ({status_list}))" in sql:
            return
        self._conn.execute("ALTER TABLE tracks RENAME TO tracks_pre_status_check")
        self._conn.execute(tracks_ddl)
        self._conn.execute(
            f"INSERT INTO tracks ({_TRACK_COLUMNS}) SELECT {_TRACK_COLUMNS} FROM tracks_pre_status_check"
        )
        self._conn.execute("DROP TABLE tracks_pre_status_check")

    def _write(self, fn: Callable[[], None]) -> None:
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            fn()
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def get_playlist(self, source: str, source_playlist_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """SELECT source, source_playlist_id, name_norm, last_updated_seen
               FROM playlists WHERE source = ? AND source_playlist_id = ?""",
            (source, source_playlist_id),
        ).fetchone()
        return dict(row) if row else None

    def upsert_playlist(self, source: str, source_playlist_id: str, name_norm: str, last_updated: str) -> None:
        def run() -> None:
            self._conn.execute(
                """INSERT INTO playlists (source, source_playlist_id, name_norm, last_updated_seen)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(source, source_playlist_id) DO UPDATE SET
                     name_norm = excluded.name_norm,
                     last_updated_seen = excluded.last_updated_seen""",
                (source, source_playlist_id, name_norm, last_updated),
            )

        self._write(run)

    def get_track(self, source: str, source_track_id: str, name_norm: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """SELECT * FROM tracks
               WHERE source = ? AND source_track_id = ? AND name_norm = ?""",
            (source, source_track_id, name_norm),
        ).fetchone()
        return dict(row) if row else None

    def tracks_for(self, source: str, name_norm: str) -> list[Track]:
        rows = self._conn.execute(
            """SELECT * FROM tracks WHERE source = ? AND name_norm = ? AND on_playlist = 1
               ORDER BY first_seen_at, source_track_id""",
            (source, name_norm),
        ).fetchall()
        return [_track_from_row(row) for row in rows]

    def retain_membership(self, source: str, name_norm: str, present_ids: set[str]) -> None:
        """Mark ledger rows that are no longer on this source playlist."""

        def run() -> None:
            self._conn.execute(
                "UPDATE tracks SET on_playlist = 0 WHERE source = ? AND name_norm = ?",
                (source, name_norm),
            )
            for track_id in present_ids:
                self._conn.execute(
                    """UPDATE tracks SET on_playlist = 1
                       WHERE source = ? AND name_norm = ? AND source_track_id = ?""",
                    (source, name_norm, track_id),
                )

        self._write(run)

    def remember_track(self, track: Track, name_norm: str, *, seen_at: str) -> None:
        """Insert a first sighting or refresh metadata without dropping status."""

        def run() -> None:
            current = self._conn.execute(
                """SELECT first_seen_at, status, last_failure_day, plex_rating_key
                   FROM tracks
                   WHERE source = ? AND source_track_id = ? AND name_norm = ?""",
                (track.source, track.source_track_id, name_norm),
            ).fetchone()
            if current is None:
                self._conn.execute(
                    """INSERT INTO tracks (
                        source, source_track_id, name_norm, isrc, title, artist, album,
                        duration, first_seen_at, status, last_failure_day, plex_rating_key,
                        available, version, on_playlist
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'seen', NULL, NULL, ?, ?, 1)""",
                    _track_values(track, name_norm, seen_at),
                )
                return
            self._conn.execute(
                """UPDATE tracks
                   SET isrc = ?, title = ?, artist = ?, album = ?, duration = ?,
                       available = ?, version = ?, on_playlist = 1
                   WHERE source = ? AND source_track_id = ? AND name_norm = ?""",
                (
                    track.isrc,
                    track.title,
                    track.artist,
                    track.album,
                    track.duration,
                    1 if track.available else 0,
                    track.version,
                    track.source,
                    track.source_track_id,
                    name_norm,
                ),
            )

        self._write(run)

    def set_status(
        self,
        track: Track,
        name_norm: str,
        status: LedgerStatus,
        *,
        seen_at: str,
        last_failure_day: str | None = None,
        plex_rating_key: str | None = None,
        local_path: str | None = None,
    ) -> None:
        if not isinstance(status, LedgerStatus) or status.value not in LEDGER_STATUS_VALUES:
            raise ValueError(f"unknown playlist sync status: {status}")

        def run() -> None:
            self._set_status_locked(
                track,
                name_norm,
                status,
                seen_at=seen_at,
                last_failure_day=last_failure_day,
                plex_rating_key=plex_rating_key,
                local_path=local_path,
            )

        self._write(run)

    def _set_status_locked(
        self,
        track: Track,
        name_norm: str,
        status: LedgerStatus,
        *,
        seen_at: str,
        last_failure_day: str | None = None,
        plex_rating_key: str | None = None,
        local_path: str | None = None,
    ) -> None:
        current = self._conn.execute(
            """SELECT first_seen_at, last_failure_day, plex_rating_key, local_path
               FROM tracks
               WHERE source = ? AND source_track_id = ? AND name_norm = ?""",
            (track.source, track.source_track_id, name_norm),
        ).fetchone()
        first_seen = seen_at if current is None else current["first_seen_at"]
        failure_day = last_failure_day
        if failure_day is None and current is not None:
            failure_day = current["last_failure_day"]
        rating_key = plex_rating_key
        if rating_key is None and current is not None:
            rating_key = current["plex_rating_key"]
        stored_path = nfc_path(local_path) if local_path else None
        if stored_path is None and current is not None:
            stored_path = current["local_path"]
        self._conn.execute(
            """INSERT INTO tracks (
                source, source_track_id, name_norm, isrc, title, artist, album,
                duration, first_seen_at, status, last_failure_day, plex_rating_key,
                available, version, local_path
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, source_track_id, name_norm) DO UPDATE SET
                isrc = excluded.isrc,
                title = excluded.title,
                artist = excluded.artist,
                album = excluded.album,
                duration = excluded.duration,
                status = excluded.status,
                last_failure_day = excluded.last_failure_day,
                plex_rating_key = excluded.plex_rating_key,
                available = excluded.available,
                version = excluded.version,
                local_path = excluded.local_path""",
            (
                track.source,
                track.source_track_id,
                name_norm,
                track.isrc,
                track.title,
                track.artist,
                track.album,
                track.duration,
                first_seen,
                status.value,
                failure_day,
                rating_key,
                1 if track.available else 0,
                track.version,
                stored_path,
            ),
        )

    def claim_queued(
        self,
        track: Track,
        name_norm: str,
        *,
        seen_at: str,
        expected_status: str | None = None,
    ) -> bool:
        """Write QUEUED only if the row's status is still what the cycle read."""
        expected = expected_status or LedgerStatus.SEEN.value
        claimed = False

        def claim() -> None:
            nonlocal claimed
            current = self._conn.execute(
                """SELECT status FROM tracks
                   WHERE source = ? AND source_track_id = ? AND name_norm = ?""",
                (track.source, track.source_track_id, name_norm),
            ).fetchone()
            current_status = str(current["status"]) if current is not None else LedgerStatus.SEEN.value
            if current_status != expected:
                return
            self._set_status_locked(track, name_norm, LedgerStatus.QUEUED, seen_at=seen_at)
            claimed = True

        self._write(claim)
        return claimed

    def set_plex_rating_key(self, track: Track, name_norm: str, rating_key: str) -> None:
        """Store a Plex rating key without changing the row's status."""

        def run() -> None:
            self._conn.execute(
                """UPDATE tracks SET plex_rating_key = ?
                   WHERE source = ? AND source_track_id = ? AND name_norm = ?""",
                (rating_key, track.source, track.source_track_id, name_norm),
            )

        self._write(run)

    def get_plex_rating_key(self, path: str) -> str | None:
        row = self._conn.execute(
            "SELECT rating_key FROM plex_paths WHERE server_path = ?",
            (nfc_path(path),),
        ).fetchone()
        if row is None:
            return None
        return str(row["rating_key"])

    def remember_plex_path(self, path: str, rating_key: str, at: str) -> None:
        server_path = nfc_path(path)
        if not server_path:
            return

        def run() -> None:
            self._conn.execute(
                """INSERT INTO plex_paths (server_path, rating_key, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(server_path) DO UPDATE SET
                     rating_key = excluded.rating_key,
                     updated_at = excluded.updated_at""",
                (server_path, rating_key, at),
            )

        self._write(run)

    def remember_plex_added(self, name_norm: str, rating_key: str, at: str) -> None:
        """Remember a rating key this sync wrote onto a playlist."""
        if not name_norm or not rating_key:
            return

        def run() -> None:
            self._conn.execute(
                """INSERT INTO plex_added (name_norm, rating_key, added_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(name_norm, rating_key) DO NOTHING""",
                (name_norm, rating_key, at),
            )

        self._write(run)

    def plex_added_keys(self, name_norm: str) -> set[str]:
        """Rating keys this sync itself added for one playlist."""
        rows = self._conn.execute(
            "SELECT rating_key FROM plex_added WHERE name_norm = ?",
            (name_norm,),
        ).fetchall()
        return {str(row["rating_key"]) for row in rows}

    def downloads_on(self, day: str) -> int:
        row = self._conn.execute(
            "SELECT count FROM daily_downloads WHERE day = ?",
            (day,),
        ).fetchone()
        return int(row["count"]) if row else 0

    def claim_download(self, day: str, max_per_day: int) -> bool:
        """Reserve one download slot for the day if it is under the cap."""
        claimed = False

        def run() -> None:
            nonlocal claimed
            row = self._conn.execute(
                "SELECT count FROM daily_downloads WHERE day = ?",
                (day,),
            ).fetchone()
            used = int(row["count"]) if row else 0
            if used >= max_per_day:
                return
            self._conn.execute(
                """INSERT INTO daily_downloads (day, count) VALUES (?, 1)
                   ON CONFLICT(day) DO UPDATE SET count = count + 1""",
                (day,),
            )
            claimed = True

        self._write(run)
        return claimed

    def increment_downloads(self, day: str) -> int:
        new_count = 0

        def run() -> None:
            nonlocal new_count
            self._conn.execute(
                """INSERT INTO daily_downloads (day, count) VALUES (?, 1)
                   ON CONFLICT(day) DO UPDATE SET count = count + 1""",
                (day,),
            )
            row = self._conn.execute(
                "SELECT count FROM daily_downloads WHERE day = ?",
                (day,),
            ).fetchone()
            new_count = int(row["count"])

        self._write(run)
        return new_count


def _track_values(track: Track, name_norm: str, seen_at: str) -> tuple[Any, ...]:
    return (
        track.source,
        track.source_track_id,
        name_norm,
        track.isrc,
        track.title,
        track.artist,
        track.album,
        track.duration,
        seen_at,
        1 if track.available else 0,
        track.version,
    )


def _track_from_row(row: sqlite3.Row) -> Track:
    isrc = row["isrc"]
    return Track(
        source=row["source"],
        source_track_id=row["source_track_id"],
        title=row["title"] or "",
        artist=row["artist"] or "",
        album=row["album"] or "",
        duration=row["duration"],
        isrc=(str(isrc).strip() or None) if isrc else None,
        available=bool(row["available"]),
        version=row["version"] or "",
        playlist_name=row["name_norm"],
    )
