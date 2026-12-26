"""Play events and home dashboard stats."""

from tidal_dl.helper.library_db._common import *
from tidal_dl.helper.library_scanner import visible_scanned_path_sql


def _play_seconds(heard_seconds, duration, gap_seconds) -> float:
    """Seconds credited to one play: heard_seconds, else min(track length, gap to next play)."""
    if heard_seconds is not None:
        return max(0, heard_seconds)
    length = duration if duration and duration > 0 else 0
    if gap_seconds is None:
        return length
    return min(length, max(0, gap_seconds))


def _track_name(title, path) -> str:
    """Stored title first, then the file stem, then Unknown."""
    if title:
        return title
    if path:
        return pathlib.Path(path).stem
    return "Unknown"


class PlaybackMixin:
    def _insights_since_ts(self) -> int | None:
        """Local-midnight timestamp for the insights_since date, or None when unset."""
        raw = (self.get_meta("insights_since") or "").strip()
        if not raw:
            return None
        try:
            day = datetime.date.fromisoformat(raw)
        except ValueError:
            return None
        return int(datetime.datetime.combine(day, datetime.time.min).timestamp())

    def _artist_cover_path(self, artist: str | None, since: int) -> str | None:
        """Cover path for an artist: most-played file still in scanned, else any scanned track."""
        assert self._conn
        row = self._conn.execute(
            """SELECT pe.path FROM play_events pe
               JOIN scanned s ON s.path = pe.path AND s.missing_since IS NULL
               WHERE pe.artist = ? AND pe.path IS NOT NULL AND pe.played_at >= ?
               GROUP BY pe.path ORDER BY COUNT(*) DESC LIMIT 1""",
            (artist, since),
        ).fetchone()
        if not row:
            row = self._conn.execute(
                "SELECT path FROM scanned WHERE artist = ? AND missing_since IS NULL LIMIT 1",
                (artist,),
            ).fetchone()
        return row["path"] if row else None

    def increment_play(self, path: str) -> None:
        """Bump play_count and set last_played for a scanned track."""
        assert self._conn
        now = int(time.time())
        nfc, nfd = library_path_forms(path)
        # The stored row can carry the on-disk walk spelling (possibly mixed
        # NFC/NFD), so include whatever spelling get() resolves to.
        stored = nfc
        row = self.get(path)
        if row and row.get("path"):
            stored = row["path"]
        self._conn.execute(
            "UPDATE scanned SET play_count = play_count + 1, last_played = ? WHERE path IN (?, ?, ?)",
            (now, nfc, nfd, stored),
        )

    def latest_played_at(self, paths: list[str]) -> float | None:
        """Most recent play timestamp across path spellings, or None."""
        assert self._conn
        if not paths:
            return None
        placeholders = ", ".join("?" * len(paths))
        row = self._conn.execute(
            f"SELECT MAX(played_at) FROM play_events WHERE path IN ({placeholders})",
            paths,
        ).fetchone()
        return row[0] if row and row[0] else None

    def set_waveform(self, path: str, display_json: str, hires_json: str) -> None:
        """Cache extracted waveform peaks for one stored path."""
        assert self._conn
        self._conn.execute(
            "UPDATE scanned SET waveform = ?, waveform_hires = ? WHERE path = ?",
            (display_json, hires_json, path),
        )
        self.commit()

    def log_play_event(
        self,
        path: str | None = None,
        *,
        artist: str | None = None,
        genre: str | None = None,
        duration: int | None = None,
        played_at: int | None = None,
        play_key: str | None = None,
        title: str | None = None,
        album: str | None = None,
        tidal_id: int | None = None,
        heard_seconds: int | None = None,
        source: str | None = None,
        shuffled: int | None = None,
        ) -> bool:
        """Insert a play event for activity charts; return False if play_key is already stored."""
        assert self._conn
        ts = played_at if played_at is not None else int(time.time())
        event_path = path
        if path:
            row = self.get(path)
            if row and row.get("path"):
                event_path = row["path"]
        cur = self._conn.execute(
            """INSERT OR IGNORE INTO play_events
               (path, artist, genre, duration, played_at, play_key, title, album, tidal_id,
                heard_seconds, source, shuffled)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (event_path, artist, genre, duration, ts, play_key, title, album, tidal_id,
             heard_seconds, source, shuffled),
        )
        return cur.rowcount > 0

    def set_play_heard_seconds(self, play_key: str, heard_seconds: int) -> bool:
        """Update heard_seconds on an existing play; return False if no row has that play_key."""
        assert self._conn
        cur = self._conn.execute(
            "UPDATE play_events SET heard_seconds = ? WHERE play_key = ?",
            (heard_seconds, play_key),
        )
        return cur.rowcount > 0

    def log_skip_event(
        self,
        *,
        path: str | None = None,
        tidal_id: int | None = None,
        artist: str | None = None,
        title: str | None = None,
        heard_seconds: int | None = None,
        source: str | None = None,
        skipped_at: int | None = None,
    ) -> None:
        """Insert a skip event. Skips stay out of play_events."""
        assert self._conn
        ts = skipped_at if skipped_at is not None else int(time.time())
        event_path = path
        if path:
            row = self.get(path)
            if row and row.get("path"):
                event_path = row["path"]
        self._conn.execute(
            """INSERT INTO skip_events
               (path, tidal_id, artist, title, heard_seconds, source, skipped_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (event_path, tidal_id, artist, title, heard_seconds, source, ts),
        )

    def recent_plays(self, limit: int = 50, offset: int = 0) -> list[dict]:
        """Return latest unique local tracks from persisted play_events."""
        assert self._conn
        safe_limit = max(1, min(int(limit), 100))
        safe_offset = max(0, int(offset))
        rows = self._conn.execute(
            f"""SELECT s.path, s.isrc, s.artist, s.title, s.album, s.duration,
                      s.quality, s.format, s.codec, s.genre, s.play_count, s.last_played,
                      s.art_available,
                      latest.played_at
               FROM (
                   SELECT path, MAX(played_at) AS played_at
                   FROM play_events
                   WHERE path IS NOT NULL AND path != ''
                   GROUP BY path
               ) latest
               JOIN scanned s ON s.path = latest.path
               WHERE s.status != 'unreadable' AND s.missing_since IS NULL
                 AND {visible_scanned_path_sql("s.path")}
               ORDER BY latest.played_at DESC
               LIMIT ? OFFSET ?""",
            (safe_limit, safe_offset),
        ).fetchall()

        tracks: list[dict] = []
        for row in rows:
            d = dict(row)
            path = d["path"]
            d["name"] = d.pop("title") or pathlib.Path(path).stem
            d["local_path"] = path
            d["is_local"] = True
            tracks.append(d)
        return tracks

    def _windowed_stats(self, since: int) -> dict:
        """Return play stats for play_events with played_at >= since."""
        assert self._conn
        c = self._conn
        cutoff = self._insights_since_ts()
        start = max(since, cutoff) if cutoff is not None else since

        total_plays = c.execute(
            "SELECT COUNT(*) FROM play_events WHERE played_at >= ?", (start,)
        ).fetchone()[0]

        top_artists_rows = c.execute(
            """SELECT artist, COUNT(*) as total
               FROM play_events
               WHERE artist IS NOT NULL AND played_at >= ?
               GROUP BY artist ORDER BY total DESC LIMIT 5""",
            (start,),
        ).fetchall()

        top_artist = None
        top_artists = []
        for r in top_artists_rows:
            best_path = self._artist_cover_path(r["artist"], start)
            artist_tracks = c.execute(
                "SELECT COUNT(*) FROM scanned WHERE artist = ? AND missing_since IS NULL",
                (r["artist"],),
            ).fetchone()[0]
            artist_albums = c.execute(
                "SELECT COUNT(DISTINCT album) FROM scanned WHERE artist = ? AND missing_since IS NULL",
                (r["artist"],),
            ).fetchone()[0]
            artist_genre_row = c.execute(
                "SELECT genre FROM scanned WHERE artist = ? AND missing_since IS NULL "
                "AND genre IS NOT NULL AND genre != '' GROUP BY genre ORDER BY COUNT(*) DESC LIMIT 1",
                (r["artist"],),
            ).fetchone()
            entry = {
                "name": r["artist"],
                "play_count": r["total"],
                "cover_path": best_path,
                "track_count": artist_tracks,
                "album_count": artist_albums,
                "genre": artist_genre_row["genre"] if artist_genre_row else None,
            }
            top_artists.append(entry)
            if top_artist is None:
                top_artist = entry

        most_replayed = None
        mr = c.execute(
            """SELECT pe.path, COALESCE(s.title, pe.title) AS title, pe.artist,
                      COALESCE(s.album, pe.album) AS album, s.path AS cover_path,
                      COUNT(*) as play_count
               FROM play_events pe
               LEFT JOIN scanned s ON s.path = pe.path AND s.missing_since IS NULL
               WHERE pe.played_at >= ?
                 AND (pe.path IS NOT NULL OR pe.tidal_id IS NOT NULL OR pe.title IS NOT NULL)
               GROUP BY CASE
                   WHEN pe.path IS NOT NULL THEN pe.path
                   WHEN pe.tidal_id IS NOT NULL THEN 'tidal:' || pe.tidal_id
                   ELSE 'title:' || COALESCE(pe.artist, '') || '|' || COALESCE(pe.title, '')
                 END
               ORDER BY play_count DESC LIMIT 1""",
            (start,),
        ).fetchone()
        if mr:
            cover_path = mr["cover_path"] or self._artist_cover_path(mr["artist"], start)
            most_replayed = {
                "name": _track_name(mr["title"], mr["path"]),
                "artist": mr["artist"],
                "album": mr["album"],
                "play_count": mr["play_count"],
                "cover_path": cover_path,
                "path": mr["path"],
            }

        genre_breakdown = [
            {"genre": r["genre"], "count": r["cnt"]}
            for r in c.execute(
                """SELECT genre, COUNT(*) as cnt FROM play_events
                   WHERE genre IS NOT NULL AND played_at >= ?
                   GROUP BY genre ORDER BY cnt DESC LIMIT 8""",
                (start,),
            ).fetchall()
        ]

        return {
            "total_plays": total_plays,
            "top_artist": top_artist,
            "top_artists": top_artists,
            "most_replayed": most_replayed,
            "genre_breakdown": genre_breakdown,
        }

    def home_stats(self, *, extras: bool = True) -> dict:
        """Aggregate data for the Home view.

        First-paint tiles use extras=False so /api/home stays off NAS probes and
        unused completionist / peak-hour / streak / format work.
        """
        assert self._conn
        c = self._conn
        # Plays before insights_since are left out of every listening stat.
        play_since = self._insights_since_ts() or 0

        # Total plays (from play_events — authoritative source, survives cache prune)
        total_plays = c.execute(
            "SELECT COUNT(*) FROM play_events WHERE played_at >= ?", (play_since,)
        ).fetchone()[0]

        # Top artist (from play_events — authoritative play counts)
        top_artists_rows = c.execute(
            """SELECT artist, COUNT(*) as total
               FROM play_events
               WHERE artist IS NOT NULL AND played_at >= ?
               GROUP BY artist ORDER BY total DESC LIMIT 5""",
            (play_since,),
        ).fetchall()

        top_artist = None
        top_artists = []
        for r in top_artists_rows:
            best_path = self._artist_cover_path(r["artist"], play_since)
            # Per-artist stats: track count, album count, top genre
            artist_tracks = c.execute(
                "SELECT COUNT(*) FROM scanned WHERE artist = ? AND missing_since IS NULL",
                (r["artist"],),
            ).fetchone()[0]
            artist_albums = c.execute(
                "SELECT COUNT(DISTINCT album) FROM scanned WHERE artist = ? AND missing_since IS NULL",
                (r["artist"],),
            ).fetchone()[0]
            artist_genre_row = c.execute(
                "SELECT genre FROM scanned WHERE artist = ? AND missing_since IS NULL "
                "AND genre IS NOT NULL AND genre != '' GROUP BY genre ORDER BY COUNT(*) DESC LIMIT 1",
                (r["artist"],),
            ).fetchone()
            entry = {
                "name": r["artist"],
                "play_count": r["total"],
                "cover_path": best_path,
                "track_count": artist_tracks,
                "album_count": artist_albums,
                "genre": artist_genre_row["genre"] if artist_genre_row else None,
            }
            top_artists.append(entry)
            if top_artist is None:
                top_artist = entry

        # Most replayed track (from play_events — authoritative)
        most_replayed = None
        mr = c.execute(
            """SELECT pe.path, COALESCE(s.title, pe.title) AS title, pe.artist,
                      COALESCE(s.album, pe.album) AS album, s.path AS cover_path,
                      COUNT(*) as play_count
               FROM play_events pe
               LEFT JOIN scanned s ON s.path = pe.path AND s.missing_since IS NULL
               WHERE pe.played_at >= ?
                 AND (pe.path IS NOT NULL OR pe.tidal_id IS NOT NULL OR pe.title IS NOT NULL)
               GROUP BY CASE
                   WHEN pe.path IS NOT NULL THEN pe.path
                   WHEN pe.tidal_id IS NOT NULL THEN 'tidal:' || pe.tidal_id
                   ELSE 'title:' || COALESCE(pe.artist, '') || '|' || COALESCE(pe.title, '')
                 END
               ORDER BY play_count DESC LIMIT 1""",
            (play_since,),
        ).fetchone()
        if mr:
            cover_path = mr["cover_path"] or self._artist_cover_path(mr["artist"], play_since)
            most_replayed = {
                "name": _track_name(mr["title"], mr["path"]),
                "artist": mr["artist"],
                "album": mr["album"],
                "play_count": mr["play_count"],
                "cover_path": cover_path,
                "path": mr["path"],
            }

        # Genre breakdown (from play_events — reflects listening behavior)
        genre_breakdown = [
            {"genre": r["genre"], "count": r["cnt"]}
            for r in c.execute(
                """SELECT genre, COUNT(*) as cnt FROM play_events
                   WHERE genre IS NOT NULL AND played_at >= ?
                   GROUP BY genre ORDER BY cnt DESC LIMIT 8""",
                (play_since,),
            ).fetchall()
        ]

        top_genre = genre_breakdown[0]["genre"] if genre_breakdown else None

        # Weekly activity — hours per day for current calendar week (Mon=0..Sun=6)
        today = datetime.date.today()
        monday = today - datetime.timedelta(days=today.weekday())
        week_start = int(datetime.datetime.combine(monday, datetime.time.min).timestamp())
        week_end = week_start + 7 * 86400

        # Listening time and weekly activity share one rule: heard_seconds when
        # present, else the smaller of the track length and the gap before the next play.
        weekly_activity = [0.0] * 7
        total_seconds = 0.0
        for row in c.execute(
            """SELECT played_at, duration, heard_seconds,
                      LEAD(played_at) OVER (ORDER BY played_at) AS next_played_at
               FROM play_events WHERE played_at >= ?
               ORDER BY played_at""",
            (play_since,),
        ).fetchall():
            gap = (
                row["next_played_at"] - row["played_at"]
                if row["next_played_at"] is not None
                else None
            )
            seconds = _play_seconds(row["heard_seconds"], row["duration"], gap)
            total_seconds += seconds
            if week_start <= row["played_at"] < week_end:
                day_idx = (row["played_at"] - week_start) // 86400
                if 0 <= day_idx < 7:
                    weekly_activity[day_idx] += seconds / 3600

        listening_time_hours = round(total_seconds / 3600, 1)
        weekly_activity = [round(h, 1) for h in weekly_activity]

        # Track count + genre breakdown by track count
        track_count = c.execute(
            "SELECT COUNT(*) FROM scanned WHERE status != 'unreadable' AND missing_since IS NULL"
        ).fetchone()[0]

        track_genres = [
            {"genre": r["genre"], "count": r["cnt"]}
            for r in c.execute(
                """SELECT genre, COUNT(*) as cnt FROM scanned
                   WHERE genre IS NOT NULL AND status != 'unreadable' AND missing_since IS NULL
                   GROUP BY genre ORDER BY cnt DESC LIMIT 4"""
            ).fetchall()
        ]

        # Album count + top artists by album count
        album_count = c.execute(
            "SELECT COUNT(DISTINCT album) FROM scanned WHERE album IS NOT NULL "
            "AND status != 'unreadable' AND missing_since IS NULL"
        ).fetchone()[0]

        album_artists = [
            {"artist": r["artist"], "count": r["cnt"]}
            for r in c.execute(
                """SELECT artist, COUNT(DISTINCT album) as cnt FROM scanned
                   WHERE artist IS NOT NULL AND album IS NOT NULL
                     AND status != 'unreadable' AND missing_since IS NULL
                   GROUP BY artist ORDER BY cnt DESC LIMIT 4"""
            ).fetchall()
        ]

        # Listening streak — consecutive days ending today with at least one play
        streak_rows = c.execute(
            """SELECT DISTINCT date(played_at, 'unixepoch', 'localtime') as d
               FROM play_events WHERE played_at >= ? ORDER BY d DESC""",
            (play_since,),
        ).fetchall()
        streak = 0
        if streak_rows:
            check = datetime.date.today()
            for row in streak_rows:
                d = datetime.date.fromisoformat(row["d"])
                if d == check:
                    streak += 1
                    check -= datetime.timedelta(days=1)
                elif d < check:
                    break

        peak_hours = [0] * 24
        peak_hour = None
        this_week_plays = 0
        last_week_plays = 0
        unplayed_count = 0
        format_breakdown: list[dict] = []
        if extras:
            # Peak hours — 24-element list, play count per hour of day
            for row in c.execute(
                "SELECT played_at FROM play_events WHERE played_at >= ?", (play_since,)
            ).fetchall():
                hour = datetime.datetime.fromtimestamp(row["played_at"]).hour
                peak_hours[hour] += 1

            peak_hour = peak_hours.index(max(peak_hours)) if any(h > 0 for h in peak_hours) else None

            # This week vs last week play counts
            this_week_plays = c.execute(
                "SELECT COUNT(*) FROM play_events WHERE played_at >= ?",
                (max(week_start, play_since),),
            ).fetchone()[0]

            last_week_start = week_start - 7 * 86400
            last_week_plays = c.execute(
                "SELECT COUNT(*) FROM play_events WHERE played_at >= ? AND played_at < ?",
                (max(last_week_start, play_since), week_start),
            ).fetchone()[0]

            # Tracks never played since insights_since
            unplayed_count = c.execute(
                "SELECT COUNT(*) FROM scanned s WHERE status != 'unreadable' AND missing_since IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM play_events pe "
                "WHERE pe.path = s.path AND pe.played_at >= ?)",
                (play_since,),
            ).fetchone()[0]

            # Track count by audio format
            format_breakdown = [
                {"format": r["format"], "count": r["cnt"]}
                for r in c.execute(
                    """SELECT format, COUNT(*) as cnt FROM scanned
                       WHERE format IS NOT NULL AND status != 'unreadable' AND missing_since IS NULL
                       GROUP BY format ORDER BY cnt DESC"""
                ).fetchall()
            ]

        # Album with most combined plays (from play_events — authoritative source)
        top_album = None
        ta = c.execute(
            """SELECT COALESCE(s.album, pe.album) AS album, pe.artist, COUNT(*) as total,
                      MIN(s.path) as cover_path
               FROM play_events pe
               LEFT JOIN scanned s ON s.path = pe.path AND s.missing_since IS NULL
               WHERE COALESCE(s.album, pe.album) IS NOT NULL AND pe.played_at >= ?
               GROUP BY COALESCE(s.album, pe.album), pe.artist
               ORDER BY total DESC LIMIT 1""",
            (play_since,),
        ).fetchone()
        if ta and ta["album"]:
            cover_path = ta["cover_path"]
            if not cover_path:
                row = c.execute(
                    "SELECT path FROM scanned WHERE artist = ? AND album = ? "
                    "AND missing_since IS NULL LIMIT 1",
                    (ta["artist"], ta["album"]),
                ).fetchone()
                cover_path = row["path"] if row else None
            top_album = {
                "album": ta["album"],
                "artist": ta["artist"],
                "play_count": ta["total"],
                "cover_path": cover_path,
            }

        # Rolling 7-day windowed stats
        seven_days_ago = int(time.time()) - 7 * 86400
        this_week = self._windowed_stats(seven_days_ago)

        # Tracks added in last 30 days
        thirty_days_ago = int(time.time()) - 30 * 86400
        collection_growth = c.execute(
            "SELECT COUNT(*) FROM scanned WHERE scanned_at >= ? AND status != 'unreadable' "
            "AND missing_since IS NULL",
            (thirty_days_ago,),
        ).fetchone()[0]

        # Total favorites (table may not exist if migration hasn't run)
        try:
            favorites_count = c.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
        except sqlite3.OperationalError:
            favorites_count = 0

        best_streak = 0
        completionist_total = 0
        completionist_complete = 0
        recent_albums: list[dict] = []
        if extras:
            # Best-ever listening streak (longest consecutive-day run)
            streak_days = [
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT date(played_at, 'unixepoch', 'localtime') as d "
                    "FROM play_events WHERE played_at >= ? ORDER BY d",
                    (play_since,),
                ).fetchall()
            ]
            if streak_days:
                current_run = 1
                for i in range(1, len(streak_days)):
                    prev = datetime.datetime.strptime(streak_days[i - 1], "%Y-%m-%d")
                    curr = datetime.datetime.strptime(streak_days[i], "%Y-%m-%d")
                    if (curr - prev).days == 1:
                        current_run += 1
                    else:
                        best_streak = max(best_streak, current_run)
                        current_run = 1
                best_streak = max(best_streak, current_run)

            # Completionist albums: albums where every scanned track has been played
            completionist_row = c.execute(
                """SELECT
                     COUNT(*) as total,
                     SUM(CASE WHEN played_count >= track_count THEN 1 ELSE 0 END) as complete
                   FROM (
                     SELECT s.album, s.artist, COUNT(*) as track_count,
                            COUNT(DISTINCT pe.path) as played_count
                     FROM scanned s
                     LEFT JOIN play_events pe ON pe.path = s.path AND pe.played_at >= ?
                     WHERE s.album IS NOT NULL AND s.status != 'unreadable' AND s.missing_since IS NULL
                     GROUP BY s.album, s.artist
                   )""",
                (play_since,),
            ).fetchone()
            completionist_total = completionist_row["total"] if completionist_row else 0
            completionist_complete = completionist_row["complete"] if completionist_row else 0

            recent_albums = [
                {"album": r["album"], "artist": r["artist"], "cover_path": r["cover_path"]}
                for r in c.execute(
                    """SELECT album, artist, MAX(rowid) as latest, MIN(path) as cover_path
                       FROM scanned
                       WHERE album IS NOT NULL AND status != 'unreadable' AND missing_since IS NULL
                       GROUP BY album, artist
                       ORDER BY latest DESC LIMIT 3"""
                ).fetchall()
            ]

        stats = {
            "top_artist": top_artist,
            "top_artists": top_artists,
            "most_replayed": most_replayed,
            "top_genre": top_genre,
            "genre_breakdown": genre_breakdown,
            "listening_time_hours": listening_time_hours,
            "weekly_activity": weekly_activity,
            "track_count": track_count,
            "track_genres": track_genres,
            "album_count": album_count,
            "album_artists": album_artists,
            "total_plays": total_plays,
            "streak": streak,
            "top_album": top_album,
            "collection_growth": collection_growth,
            "favorites_count": favorites_count,
            "this_week": this_week,
        }
        if extras:
            stats.update(
                {
                    "peak_hours": peak_hours,
                    "peak_hour": peak_hour,
                    "week_vs_last": {"this_week": this_week_plays, "last_week": last_week_plays},
                    "unplayed_count": unplayed_count,
                    "format_breakdown": format_breakdown,
                    "best_streak": best_streak,
                    "completionist_albums": {
                        "complete": completionist_complete,
                        "total": completionist_total,
                    },
                    "recent_albums": recent_albums,
                }
            )
        return stats
