"""Duplicate release queries: ISRC grouping candidates and ISRC-less rows."""

from tidal_dl.helper.library_db._common import *


class DuplicatesMixin:
    def isrc_album_group_keys(self) -> list[dict]:
        """ISRC+album keys shared by more than one readable row."""
        assert self._conn
        rows = self._conn.execute(
            """SELECT isrc, COALESCE(album, '') as album_key, COUNT(*) as cnt
               FROM scanned
               WHERE isrc IS NOT NULL AND isrc != '' AND status != 'unreadable'
               GROUP BY isrc, album_key HAVING cnt > 1"""
        ).fetchall()
        return [dict(row) for row in rows]

    def tracks_by_isrc_album(self, isrc: str, album_key: str) -> list[dict]:
        """Readable rows sharing one ISRC and album tag."""
        assert self._conn
        rows = self._conn.execute(
            """SELECT * FROM scanned
               WHERE isrc = ? AND COALESCE(album, '') = ? AND status != 'unreadable'""",
            (isrc, album_key),
        ).fetchall()
        return [dict(row) for row in rows]

    def tracks_without_isrc(self) -> list[dict]:
        """Readable rows carrying no ISRC, for title+artist fallback grouping."""
        assert self._conn
        rows = self._conn.execute(
            """SELECT * FROM scanned
               WHERE (isrc IS NULL OR isrc = '') AND status != 'unreadable'"""
        ).fetchall()
        return [dict(row) for row in rows]
