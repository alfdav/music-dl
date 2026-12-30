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

    def duplicate_isrc_album_tracks(self) -> list[dict]:
        """Readable rows whose ISRC+album key is shared by more than one row."""
        assert self._conn
        cols = ", ".join(f"s.{col.strip()}" for col in SCANNED_ROW_COLUMNS.split(","))
        rows = self._conn.execute(
            f"""WITH dup AS MATERIALIZED (
                    SELECT isrc, COALESCE(album, '') AS album_key FROM scanned
                    WHERE isrc IS NOT NULL AND isrc != '' AND status != 'unreadable'
                    GROUP BY isrc, COALESCE(album, '')
                    HAVING COUNT(*) > 1
                )
                SELECT {cols} FROM scanned s JOIN dup
                  ON s.isrc = dup.isrc AND COALESCE(s.album, '') = dup.album_key
                WHERE s.status != 'unreadable'"""
        ).fetchall()
        return [dict(row) for row in rows]

    def tracks_without_isrc(self) -> list[dict]:
        """Readable rows carrying no ISRC, for title+artist fallback grouping."""
        assert self._conn
        rows = self._conn.execute(
            f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned
               WHERE (isrc IS NULL OR isrc = '') AND status != 'unreadable'"""
        ).fetchall()
        return [dict(row) for row in rows]
