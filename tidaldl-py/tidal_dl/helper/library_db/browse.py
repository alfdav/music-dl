"""Album and artist browsing queries."""

import json
from collections.abc import Sequence

from tidal_dl.helper.library_db._common import *
from tidal_dl.helper.library_scanner import visible_scanned_path_sql

_UNKNOWN_LAST = (
    "CASE WHEN {col} IS NULL OR trim({col}) = '' "
    "OR lower(trim({col})) = {unknown} "
    "THEN 1 ELSE 0 END ASC, {col} COLLATE NOCASE ASC, {col} ASC"
)


def _album_order() -> str:
    return _UNKNOWN_LAST.format(col="album", unknown="'unknown album'")


def _artist_order() -> str:
    return _UNKNOWN_LAST.format(col="artist", unknown="'unknown artist'")


class BrowseMixin:
    def artists_page(
        self,
        limit: int = 50,
        offset: int = 0,
        query: str = "",
        ) -> tuple[list[dict], int]:
        """Return paginated artists with track/album counts."""
        assert self._conn
        where = (
            f"status != 'unreadable' AND missing_since IS NULL "
            f"AND artist IS NOT NULL AND {visible_scanned_path_sql()}"
        )
        params: list = []
        if query:
            where += " AND artist LIKE ?"
            params.append(f"%{query}%")

        total = self._conn.execute(
            "SELECT COUNT(DISTINCT artist) FROM scanned "
            f"INDEXED BY idx_scanned_visible_artist_album WHERE {where}",
            params,
        ).fetchone()[0]

        rows = self._conn.execute(
            f"""SELECT s.artist, COUNT(*) as track_count,
                       COUNT(DISTINCT album) as album_count,
                       MIN(s.path) as cover_path,
                       (SELECT s2.art_available FROM scanned s2
                        INDEXED BY idx_scanned_visible_artist_album
                        WHERE s2.artist = s.artist AND s2.status != 'unreadable'
                          AND s2.missing_since IS NULL
                          AND {visible_scanned_path_sql("s2.path")}
                        ORDER BY s2.path ASC LIMIT 1) as cover_art_available
                FROM scanned s INDEXED BY idx_scanned_visible_artist_album
                WHERE {where}
                GROUP BY artist
                ORDER BY {_artist_order()}
                LIMIT ? OFFSET ?""",
            params + [limit, offset],
        ).fetchall()
        return [dict(r) for r in rows], total

    def artist_search_counts(self, query: str, limit: int) -> list[dict]:
        """Artist rows matching a substring, with track/album counts and a cover."""
        assert self._conn
        like = f"%{query.strip()}%"
        rows = self._conn.execute(
            f"""SELECT s.artist, COUNT(*) as track_count, COUNT(DISTINCT album) as album_count,
                      MIN(s.path) as cover_path,
                      (SELECT s2.art_available FROM scanned s2
                       WHERE s2.artist = s.artist AND s2.status != 'unreadable'
                         AND s2.missing_since IS NULL
                         AND {visible_scanned_path_sql("s2.path")}
                       ORDER BY s2.path ASC LIMIT 1) as cover_art_available
               FROM scanned s
               WHERE artist LIKE ? AND status != 'unreadable' AND missing_since IS NULL
                 AND {visible_scanned_path_sql("s.path")}
               GROUP BY artist ORDER BY track_count DESC LIMIT ?""",
            (like, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def stamped_album_summaries(self) -> list[dict]:
        """Return lightweight release summaries for stage-1 gallery filtering and sorting."""
        assert self._conn
        grouped: dict[str, dict] = {}
        rows = self._conn.execute(
            f"""SELECT DISTINCT s.release_id, s.album, s.artist, n.name AS release_name
               FROM scanned s
               LEFT JOIN release_stamps n ON n.release_id = s.release_id
               WHERE s.status != 'unreadable' AND +s.missing_since IS NULL
                 AND s.album IS NOT NULL
                 AND s.release_id IS NOT NULL
                 AND {visible_scanned_path_sql("s.path")}"""
        )
        for row in rows:
            entry = grouped.setdefault(row["release_id"], {
                "id": row["release_id"],
                "name": row["release_name"],
                "members": set(),
                "artists": set(),
            })
            album = (row["album"] or "").strip()
            if album:
                entry["members"].add(album)
            if row["artist"]:
                entry["artists"].add(row["artist"])
        return [
            {
                "id": entry["id"],
                "name": entry["name"],
                "members": sorted(entry["members"]),
                "artist": (
                    next(iter(entry["artists"]))
                    if len(entry["artists"]) == 1
                    else "Various Artists"
                ),
            }
            for entry in grouped.values()
        ]

    def stamped_album_index(
        self,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        """Return ``(signature -> title, signature -> release id, release id -> name)``.

        Signatures missing from the index belong to an older grouping, so stored
        assessments that mention them are stale and must not surface.
        """
        assert self._conn
        titles: dict[str, str] = {}
        releases: dict[str, str] = {}
        names: dict[str, str] = {}
        rows = self._conn.execute(
            "SELECT release_id, name, member_titles_json FROM release_stamps"
        )
        for row in rows:
            names[row["release_id"]] = row["name"]
            for signature, title in json.loads(row["member_titles_json"] or "{}").items():
                titles[signature] = title
                releases[signature] = row["release_id"]
        return titles, releases, names

    @staticmethod
    def _accumulate_stamped_rows(grouped: dict[str, dict], rows) -> None:
        """Aggregate scanned rows into per-release gallery state."""
        # Full-gallery reads run this over every scanned row (~8k); unpack the
        # row tuple and keep the loop allocation-free instead of building a
        # dict per row for _album_track_key.
        for release_id, album, artist, title, path, art, quality in rows:
            card = grouped.get(release_id)
            if card is None:
                card = {
                    "id": release_id,
                    "members": set(),
                    "artists": set(),
                    "track_keys": set(),
                    "cover_path": None,
                    "cover_art_available": None,
                    "best_quality": "",
                }
                grouped[release_id] = card
            album = (album or "").strip()
            if album:
                card["members"].add(album)
            if artist:
                card["artists"].add(artist)
            card["track_keys"].add((
                (title or "").strip().casefold(),
                (artist or "").strip().casefold(),
            ))
            path = path or ""
            current_path = card["cover_path"]
            if current_path is None or (
                not bool(art),
                path,
            ) < (
                not bool(card["cover_art_available"]),
                current_path or "",
            ):
                card["cover_path"] = path
                card["cover_art_available"] = art
            quality = str(quality or "")
            if quality > card["best_quality"]:
                card["best_quality"] = quality

    def stamped_album_gallery(self, release_ids: Sequence[str] | None = None) -> list[dict]:
        """Build gallery rows from stamped release ids without loading SELECT *."""
        assert self._conn
        grouped: dict[str, dict] = {}
        visible_sql = visible_scanned_path_sql()
        if release_ids is not None:
            unique_ids = list(dict.fromkeys(release_ids))
            if not unique_ids:
                return []
            # Prefix +missing_since keeps SQLite on idx_scanned_release_id instead of scanning missing_since.
            for start in range(0, len(unique_ids), 500):
                chunk = unique_ids[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""SELECT release_id, album, artist, title, path, art_available, quality
                       FROM scanned
                       WHERE release_id IN ({placeholders})
                         AND status != 'unreadable'
                         AND +missing_since IS NULL
                         AND album IS NOT NULL
                         AND {visible_sql}""",
                    chunk,
                )
                self._accumulate_stamped_rows(grouped, rows)
        else:
            rows = self._conn.execute(
                f"""SELECT release_id, album, artist, title, path, art_available, quality
                   FROM scanned INDEXED BY idx_scanned_visible_release
                   WHERE status != 'unreadable' AND missing_since IS NULL
                     AND album IS NOT NULL
                     AND release_id IS NOT NULL
                     AND {visible_sql}"""
            )
            self._accumulate_stamped_rows(grouped, rows)
        result = []
        for card in grouped.values():
            artists = card["artists"]
            result.append({
                "id": card["id"],
                "members": sorted(card["members"]),
                "artist": next(iter(artists)) if len(artists) == 1 else "Various Artists",
                "track_count": len(card["track_keys"]),
                "cover_path": card["cover_path"],
                "cover_art_available": card["cover_art_available"],
                "best_quality": card["best_quality"],
            })
        return result

    def all_albums(self, query: str = "") -> list[dict]:
        """Return all albums grouped by album name. Multi-artist albums show 'Various Artists'."""
        assert self._conn
        where = (
            f"album IS NOT NULL AND status != 'unreadable' "
            f"AND missing_since IS NULL AND {visible_scanned_path_sql()}"
        )
        params: list = []
        if query:
            where += " AND (album LIKE ? OR artist LIKE ?)"
            like = f"%{query}%"
            params.extend([like, like])
        rows = self._conn.execute(
            f"""SELECT s.album, COUNT(*) as track_count, MIN(s.path) as cover_path,
                       (SELECT s2.art_available FROM scanned s2
                        WHERE s2.album = s.album AND s2.status != 'unreadable'
                          AND s2.missing_since IS NULL
                          AND {visible_scanned_path_sql("s2.path")}
                        ORDER BY s2.path ASC LIMIT 1) as cover_art_available,
                       MAX(quality) as best_quality,
                       COUNT(DISTINCT artist) as artist_count,
                       MIN(artist) as first_artist
                FROM scanned s
                WHERE {where}
                GROUP BY album
                ORDER BY {_album_order()}""",
            params,
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["artist"] = d["first_artist"] if d["artist_count"] == 1 else "Various Artists"
            result.append(d)
        return result

    def recent_albums_page(self, limit: int = 12, offset: int = 0) -> tuple[list[dict], int]:
        """Return recent local albums, preferring download recency over scan recency.

        Albums are grouped by name only (not by artist) so compilations and
        greatest-hits collections appear as a single entry with the artist
        shown as "Various Artists" when multiple artists are present.
        """
        assert self._conn

        # Cover art is resolved later from the page's tracks.
        downloaded: dict[str, dict] = {}
        for row in self._conn.execute(
            f"""SELECT dh.album,
                      COUNT(DISTINCT s.path) AS track_count,
                      MAX(dh.finished_at) AS recent_at,
                      COUNT(DISTINCT dh.artist) AS artist_count,
                      MIN(dh.artist) AS first_artist
               FROM download_history dh
               JOIN scanned s
                 ON s.album = dh.album
               WHERE dh.status = 'done'
                 AND dh.finished_at IS NOT NULL
                 AND s.status != 'unreadable' AND s.missing_since IS NULL
                 AND {visible_scanned_path_sql("s.path")}
                 AND dh.album IS NOT NULL
               GROUP BY dh.album"""
        ).fetchall():
            artist = row["first_artist"] if row["artist_count"] == 1 else "Various Artists"
            downloaded[row["album"]] = {
                "album": row["album"],
                "artist": artist,
                "track_count": row["track_count"],
                "recent_at": int(row["recent_at"]),
                "recent_source": "download",
            }

        scanned: dict[str, dict] = {}
        for row in self._conn.execute(
            f"""SELECT album,
                      COUNT(*) AS track_count,
                      MAX(scanned_at) AS recent_at,
                      COUNT(DISTINCT artist) AS artist_count,
                      MIN(artist) AS first_artist
               FROM scanned s INDEXED BY idx_scanned_visible_album
               WHERE album IS NOT NULL
                 AND status != 'unreadable' AND missing_since IS NULL
                 AND {visible_scanned_path_sql()}
               GROUP BY album"""
        ).fetchall():
            artist = row["first_artist"] if row["artist_count"] == 1 else "Various Artists"
            scanned[row["album"]] = {
                "album": row["album"],
                "artist": artist,
                "track_count": row["track_count"],
                "recent_at": int(row["recent_at"]),
                "recent_source": "scan",
            }

        # Download recency wins over scan recency
        merged = dict(scanned)
        merged.update(downloaded)

        rows = sorted(
            merged.values(),
            key=lambda row: (-row["recent_at"], row["artist"].casefold(), row["album"].casefold()),
        )
        total = len(rows)
        return rows[offset:offset + limit], total

    def tracks_for_artist(self, artist: str) -> list[dict]:
        """Return readable rows for one artist without loading the whole library."""
        assert self._conn
        from tidal_dl.helper.library_db.utils import fold_search_text

        folded = fold_search_text(artist)
        if not folded:
            return []
        rows = self._conn.execute(
            f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned
               WHERE status != 'unreadable' AND missing_since IS NULL
                 AND {visible_scanned_path_sql()}
                 AND fold_search(artist) = ?""",
            (folded,),
        ).fetchall()
        return [dict(r) for r in rows]

    def tracks_for_album_artist(self, artist: str) -> list[dict]:
        """Rows tagged with this album artist, including guest-credit track artists."""
        assert self._conn
        if not artist:
            return []
        from tidal_dl.helper.library_db.utils import fold_search_text

        folded = fold_search_text(artist)
        if not folded:
            return []
        rows = self._conn.execute(
            f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned
               WHERE status != 'unreadable' AND missing_since IS NULL
                 AND {visible_scanned_path_sql()}
                 AND credit_includes(album_artist, ?)""",
            (artist,),
        ).fetchall()
        return [dict(r) for r in rows]

    def tracks_for_leftover_album_tags(self, artist: str, album: str) -> list[dict]:
        """Leftover ``Artist - Album`` / codec-bracket album tags for one release."""
        assert self._conn
        if not album:
            return []
        artist = (artist or "").strip()
        various = artist.casefold() == "various artists"
        clauses = ["album = ?"]
        params: list = [album]
        if artist:
            clauses.append("album LIKE ?")
            params.append(f"{artist} - {album}%")
            if not various:
                # Any leftover ``Someone - Album`` prefix; filter_album_rows
                # still requires host artist / album_artist.
                clauses.append("album LIKE ?")
                params.append(f"% - {album}%")
            # Bare ``Album [FLAC]`` must stay artist-scoped. An unscoped LIKE
            # lets another artist's leftover title enter a VA compilation.
            from tidal_dl.helper.library_db.utils import fold_search_text

            folded_artist = fold_search_text(artist)
            clauses.append(
                "(album LIKE ? AND (fold_search(artist) = ? "
                "OR credit_includes(album_artist, ?)))"
            )
            params.extend([f"{album} [%", folded_artist, artist])
        rows = self._conn.execute(
            f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned
               WHERE status != 'unreadable' AND missing_since IS NULL
                 AND {visible_scanned_path_sql()}
                 AND ({' OR '.join(clauses)})""",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def tracks_for_release(self, release_id: str) -> list[dict]:
        """Return readable rows already stamped with a grouped release id."""
        assert self._conn
        rows = self._conn.execute(
            f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned
               WHERE status != 'unreadable' AND missing_since IS NULL
                 AND {visible_scanned_path_sql()}
                 AND release_id = ?""",
            (release_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def tracks_for_albums(self, albums: list[str]) -> list[dict]:
        """Return readable rows for a small set of album titles."""
        assert self._conn
        titles = [album for album in albums if album]
        if not titles:
            return []
        placeholders = ",".join("?" * len(titles))
        rows = self._conn.execute(
            f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned INDEXED BY idx_scanned_visible_album
                WHERE status != 'unreadable' AND missing_since IS NULL
                  AND {visible_scanned_path_sql()}
                  AND album IN ({placeholders})""",
            titles,
        ).fetchall()
        return [dict(r) for r in rows]

    def release_stamps_complete(self) -> bool:
        """True when every readable album row is stamped with a titled release."""
        assert self._conn
        row = self._conn.execute(
            f"""SELECT COUNT(*) AS album_rows,
                      SUM(CASE WHEN s.release_id IS NOT NULL THEN 1 ELSE 0 END) AS stamped,
                      SUM(CASE WHEN n.release_id IS NOT NULL THEN 1 ELSE 0 END) AS titled
               FROM scanned s INDEXED BY idx_scanned_visible_release
               LEFT JOIN release_stamps n ON n.release_id = s.release_id
               WHERE s.status != 'unreadable' AND s.missing_since IS NULL
                 AND s.album IS NOT NULL
                 AND {visible_scanned_path_sql("s.path")}"""
        ).fetchone()
        album_rows = int(row["album_rows"] or 0)
        stamped = int(row["stamped"] or 0)
        titled = int(row["titled"] or 0)
        return album_rows > 0 and album_rows == stamped == titled

    def albums_by_artist(self, artist: str) -> list[dict]:
        """Return albums for an artist with track count and a representative path for art."""
        assert self._conn
        rows = self._conn.execute(
            f"""SELECT s.album, COUNT(*) as track_count, MIN(s.path) as cover_path,
                      (SELECT s2.art_available FROM scanned s2
                       WHERE s2.artist = s.artist AND s2.album = s.album
                         AND s2.status != 'unreadable' AND s2.missing_since IS NULL
                         AND {visible_scanned_path_sql("s2.path")}
                       ORDER BY s2.path ASC LIMIT 1) as cover_art_available,
                      GROUP_CONCAT(DISTINCT genre) as genres,
                      MAX(quality) as best_quality
               FROM scanned s
               WHERE artist = ? AND album IS NOT NULL AND status != 'unreadable'
                 AND missing_since IS NULL
                 AND {visible_scanned_path_sql()}
               GROUP BY album ORDER BY {_album_order()}""",
            (artist,),
        ).fetchall()
        return [dict(r) for r in rows]

    def album_tracks(self, artist: str, album: str) -> list[dict]:
        """Return album tracks deduplicated by normalized title+artist.

        Prefers the best-quality row for each song, then a canonical path without
        a uniquify suffix like ``_01``, then the shortest path.
        """
        assert self._conn
        if artist == "Various Artists":
            rows = self._conn.execute(
                f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned INDEXED BY idx_scanned_visible_album
                   WHERE album = ? AND status != 'unreadable'
                     AND missing_since IS NULL
                     AND {visible_scanned_path_sql()}""",
                (album,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned INDEXED BY idx_scanned_visible_album
                   WHERE artist = ? AND album = ? AND status != 'unreadable'
                     AND missing_since IS NULL
                     AND {visible_scanned_path_sql()}""",
                (artist, album),
            ).fetchall()

        ordered = sorted((dict(r) for r in rows), key=_album_track_preference)
        seen: set[tuple[str, str]] = set()
        result = []
        for row in ordered:
            key = _album_track_key(row)
            if key in seen:
                continue
            seen.add(key)
            result.append(row)

        result.sort(key=lambda t: t.get("path", ""))
        return result

    def tracks_for_identity(
        self,
        *,
        isrc: str = "",
        title: str = "",
        artist: str = "",
        album: str = "",
    ) -> list[dict]:
        """Bounded candidate set for catalog→library identity (not a full-library walk)."""
        seen: set[str] = set()
        rows: list[dict] = []

        def add(found: list[dict]) -> None:
            for row in found:
                path = row.get("path") or ""
                if not path or path in seen:
                    continue
                seen.add(path)
                rows.append(row)

        if isrc:
            add(self.tracks_by_isrc(isrc))
        if artist:
            from tidal_dl.helper.local_identity import artist_credit_queries

            for credit in artist_credit_queries(artist):
                add(self.tracks_for_artist(credit))
        if album:
            add(self.tracks_for_albums([album]))
        if title and not rows:
            assert self._conn
            from tidal_dl.helper.library_db.utils import fold_search_text

            folded = fold_search_text(title)
            if folded:
                add([
                    dict(row)
                    for row in self._conn.execute(
                        f"""SELECT {SCANNED_ROW_COLUMNS} FROM scanned
                           WHERE status != 'unreadable' AND missing_since IS NULL
                             AND {visible_scanned_path_sql()}
                             AND fold_search(title) LIKE ?""",
                        (f"%{folded}%",),
                    ).fetchall()
                ])
        return rows

    def tracks_for_album_identity(self, artist: str, album: str) -> list[dict]:
        """Album rows by identity, not an exact album-tag string."""
        from tidal_dl.helper.local_identity import filter_album_rows, fold_identity, folder_siblings_for_album

        exact = self.album_tracks(artist, album)
        pool = list(exact)
        if artist and artist != "Various Artists":
            pool.extend(self.tracks_for_artist(artist))
        # Guest credits are tagged with the host album_artist, often under a
        # leftover Artist - Album title that misses exact tracks_for_albums.
        if artist:
            pool.extend(self.tracks_for_album_artist(artist))
        pool.extend(self.tracks_for_albums([album]) or [])
        pool.extend(self.tracks_for_leftover_album_tags(artist, album))
        matched = filter_album_rows(pool, artist, album)
        if artist and fold_identity(artist) != "various artists" and matched:
            seen = {row.get("path") for row in matched}
            for row in folder_siblings_for_album(matched, pool, artist, album):
                path = row.get("path")
                if path and path not in seen:
                    matched.append(row)
                    seen.add(path)
        if matched:
            return matched
        if artist == "Various Artists":
            return filter_album_rows(self.tracks_for_albums([album]) or self.all_tracks(), artist, album)
        return []
