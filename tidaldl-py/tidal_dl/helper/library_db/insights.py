"""Listening insight cards built from play history."""

from __future__ import annotations

import datetime
import time

from tidal_dl.helper.library_db._common import pathlib
from tidal_dl.helper.library_scanner import visible_scanned_path_sql

_MAX_ACTION_TRACKS = 50
_ERA_MIN_PLAYS = 20
_CLOCK_MIN_PLAYS = 50
_CLOCK_WINDOW_HOURS = 6
_REPEAT_MIN_PLAYS = 5
_REPEAT_WINDOW_DAYS = 90
_NEW_WINDOW_DAYS = 90
_HISTORY_MIN_DAYS = 30


def _card(card_id, title, headline, body, action_label, tracks, chart=None) -> dict:
    card = {
        "id": card_id,
        "title": title,
        "headline": headline,
        "body": body,
        "action": {"label": action_label, "tracks": tracks},
    }
    if chart:
        card["chart"] = chart
    return card


def _track_dict(row) -> dict:
    path = row["path"]
    return {
        "path": path,
        "name": row["title"] or pathlib.Path(path).stem,
        "artist": row["artist"],
        "album": row["album"],
        "duration": row["duration"] or 0,
        "is_local": True,
        "playable": True,
        "local_path": path,
    }


def _tracks_for_paths(db, paths: list[str]) -> list[dict]:
    """Readable scanned tracks for *paths*, in the given order."""
    if not paths:
        return []
    placeholders = ", ".join("?" * len(paths))
    rows = {
        row["path"]: row
        for row in db._conn.execute(
            f"""SELECT path, artist, title, album, duration FROM scanned
                WHERE path IN ({placeholders})
                  AND status != 'unreadable' AND missing_since IS NULL
                  AND {visible_scanned_path_sql("path")}""",
            paths,
        ).fetchall()
    }
    return [_track_dict(rows[path]) for path in paths if path in rows]


def _artist_tracks(db, artist: str) -> list[dict]:
    """Readable scanned tracks for one artist, album order, capped for the action."""
    rows = db._conn.execute(
        f"""SELECT path, artist, title, album, duration FROM scanned
            WHERE artist = ? AND status != 'unreadable' AND missing_since IS NULL
              AND {visible_scanned_path_sql("path")}
            ORDER BY album, disc_number, track_number, title, path
            LIMIT ?""",
        (artist, _MAX_ACTION_TRACKS),
    ).fetchall()
    return [_track_dict(row) for row in rows]


def _hour_label(hour: int) -> str:
    suffix = "am" if hour < 12 else "pm"
    h = hour % 12 or 12
    return f"{h} {suffix}"


def _month_label(month: str) -> str:
    year, mon = month.split("-")
    return datetime.date(int(year), int(mon), 1).strftime("%b '%y")


def _day_label(day: str) -> str:
    d = datetime.date.fromisoformat(day)
    return f"{d.day} {d.strftime('%B %Y')}"


def _clock_period(hour: int) -> str:
    if 5 <= hour <= 10:
        return "morning"
    if 11 <= hour <= 13:
        return "midday"
    if 14 <= hour <= 17:
        return "afternoon"
    if 18 <= hour <= 21:
        return "evening"
    return "night"


def eras_card(db, now: int | None = None) -> dict | None:
    """Your eras: top artist of each of the last 6 months, at least 2 with 20 plays."""
    now = int(now if now is not None else time.time())
    since = db._insights_since_ts() or 0
    today = datetime.datetime.fromtimestamp(now, tz=datetime.UTC).astimezone().date()
    months = []
    year, month = today.year, today.month
    for _ in range(6):
        months.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    months.reverse()

    rows = db._conn.execute(
        """SELECT strftime('%Y-%m', played_at, 'unixepoch', 'localtime') AS month,
                  artist, COUNT(*) AS plays
           FROM play_events
           WHERE artist IS NOT NULL AND artist != '' AND played_at >= ?
             AND strftime('%Y-%m', played_at, 'unixepoch', 'localtime') >= ?
           GROUP BY month, artist""",
        (since, months[0]),
    ).fetchall()
    by_month: dict[str, list[tuple[int, str]]] = {}
    for row in rows:
        by_month.setdefault(row["month"], []).append((row["plays"], row["artist"]))

    eras = []
    for key in months:
        artists = by_month.get(key, [])
        total = sum(plays for plays, _ in artists)
        if total < _ERA_MIN_PLAYS:
            continue
        _, top_artist = min(artists, key=lambda item: (-item[0], item[1].casefold()))
        eras.append({"month": key, "artist": top_artist, "plays": total})
    if len(eras) < 2:
        return None

    first, latest = eras[0], eras[-1]
    tracks = _artist_tracks(db, latest["artist"])
    if not tracks:
        return None
    artists_seq = [era["artist"] for era in eras]
    if len(set(artists_seq)) == 1:
        headline = f"Still {latest['artist']}, month after month"
    elif first["artist"] == latest["artist"]:
        headline = f"You came back to {latest['artist']}"
    else:
        headline = f"You moved from {first['artist']} to {latest['artist']}"
    body = "Top artist each month: " + ", ".join(
        f"{_month_label(era['month'])} {era['artist']}" for era in eras
    )
    chart = [{"label": _month_label(era["month"]), "value": era["plays"]} for era in eras]
    return _card(
        "your_eras", "Your eras", headline, body,
        f"Play {latest['artist']}", tracks, chart,
    )


def clock_card(db, now: int | None = None) -> dict | None:
    """Your clock: the 6 hours in a row with the most plays, and their share."""
    since = db._insights_since_ts() or 0
    counts = [0] * 24
    for row in db._conn.execute(
        """SELECT CAST(strftime('%H', played_at, 'unixepoch', 'localtime') AS INTEGER) AS hour,
                  COUNT(*) AS plays
           FROM play_events WHERE played_at >= ?
           GROUP BY hour""",
        (since,),
    ).fetchall():
        counts[row["hour"]] += row["plays"]
    total = sum(counts)
    if total < _CLOCK_MIN_PLAYS:
        return None

    best_start, best = 0, -1
    for start in range(24):
        plays = sum(counts[(start + i) % 24] for i in range(_CLOCK_WINDOW_HOURS))
        if plays > best:
            best_start, best = start, plays
    share = best / total
    middle = (best_start + 3) % 24
    period = _clock_period(middle)
    window_end = (best_start + _CLOCK_WINDOW_HOURS) % 24
    window_hours = [(best_start + i) % 24 for i in range(_CLOCK_WINDOW_HOURS)]
    peak_hour = max(window_hours, key=lambda h: counts[h])
    pct = round(share * 100)

    if share < 0.40:
        headline = "You listen around the clock"
        body = f"Your busiest 6 hours hold {pct}% of your plays."
    else:
        headline = f"You are a {period} listener"
        body = (
            f"{pct}% of your plays start between {_hour_label(best_start)} and "
            f"{_hour_label(window_end)}. {_hour_label(peak_hour)} is your peak hour."
        )

    placeholders = ", ".join("?" * len(window_hours))
    played = db._conn.execute(
        f"""SELECT path FROM play_events
            WHERE played_at >= ? AND path IS NOT NULL
              AND CAST(strftime('%H', played_at, 'unixepoch', 'localtime') AS INTEGER)
                  IN ({placeholders})
            GROUP BY path ORDER BY COUNT(*) DESC, path
            LIMIT ?""",
        (since, *window_hours, _MAX_ACTION_TRACKS),
    ).fetchall()
    tracks = _tracks_for_paths(db, [row["path"] for row in played])
    if not tracks:
        return None
    chart = [{"label": _hour_label(h), "value": counts[h]} for h in range(24)]
    return _card(
        "your_clock", "Your clock", headline, body,
        f"Play your {period} mix", tracks, chart,
    )


def never_played_card(db, now: int | None = None) -> dict | None:
    """Never played: an owned artist with no recorded plays, plus two more."""
    now = int(now if now is not None else time.time())
    # Every play counts here, even those before insights_since.
    played: set[str] = set()
    for row in db._conn.execute(
        "SELECT DISTINCT artist FROM play_events WHERE artist IS NOT NULL AND artist != ''"
    ).fetchall():
        for name in row["artist"].split(","):
            name = name.strip().casefold()
            if name:
                played.add(name)

    candidates = []
    for row in db._conn.execute(
        f"""SELECT artist, COUNT(*) AS tracks, COUNT(DISTINCT album) AS albums
            FROM scanned INDEXED BY idx_scanned_visible_artist_album
            WHERE artist IS NOT NULL AND artist != ''
              AND status != 'unreadable' AND missing_since IS NULL
              AND {visible_scanned_path_sql("path")}
            GROUP BY artist"""
    ).fetchall():
        name = row["artist"].strip()
        parts = [part.strip().casefold() for part in name.split(",") if part.strip()]
        if name and not any(part in played for part in parts):
            candidates.append({"artist": name, "tracks": row["tracks"], "albums": row["albums"]})
    candidates.sort(key=lambda c: (-c["tracks"], c["artist"].casefold()))
    pool = [c for c in candidates if c["tracks"] >= 10][:10]
    if not pool:
        return None

    day = datetime.datetime.fromtimestamp(now, tz=datetime.UTC).astimezone().date().toordinal()
    start = day % len(pool)
    ordered = pool[start:] + pool[:start]
    primary = ordered[0]
    tracks = _artist_tracks(db, primary["artist"])
    if not tracks:
        return None

    body = (
        f"You own {primary['albums']} of their albums and have not played one here."
    )
    others = ordered[1:3]
    if others:
        body += "\nAlso waiting:\n" + "\n".join(
            f"{other['artist']}, {other['tracks']} tracks" for other in others
        )
    return _card(
        "never_played", "Never played",
        f"{primary['tracks']} tracks by {primary['artist']}, zero plays",
        body, f"Play {primary['artist']}", tracks,
    )


def on_repeat_card(db, now: int | None = None) -> dict | None:
    """On repeat: most plays of one song in one day, last 90 days first."""
    now = int(now if now is not None else time.time())
    since = db._insights_since_ts() or 0
    song_key = """CASE
        WHEN pe.path IS NOT NULL THEN pe.path
        WHEN pe.tidal_id IS NOT NULL THEN 'tidal:' || pe.tidal_id
        ELSE 'title:' || COALESCE(pe.artist, '') || '|' || COALESCE(pe.title, '')
    END"""

    def best_day(cutoff: int):
        return db._conn.execute(
            f"""SELECT {song_key} AS song_key,
                       date(pe.played_at, 'unixepoch', 'localtime') AS day,
                       COUNT(*) AS plays, pe.path AS path, pe.tidal_id AS tidal_id,
                       COALESCE(s.title, pe.title) AS title, pe.artist AS artist,
                       COALESCE(s.album, pe.album) AS album, s.path AS scanned_path
                FROM play_events pe
                LEFT JOIN scanned s ON s.path = pe.path AND s.missing_since IS NULL
                     AND s.status != 'unreadable' AND {visible_scanned_path_sql("s.path")}
                WHERE pe.played_at >= ?
                  AND (pe.path IS NOT NULL OR pe.tidal_id IS NOT NULL OR pe.title IS NOT NULL)
                GROUP BY song_key, day
                ORDER BY plays DESC, day DESC, song_key
                LIMIT 1""",
            (cutoff,),
        ).fetchone()

    recent_cutoff = max(since, now - _REPEAT_WINDOW_DAYS * 86400)
    row = best_day(recent_cutoff)
    if row is None or row["plays"] < _REPEAT_MIN_PLAYS:
        row = best_day(since)
    if row is None or row["plays"] < _REPEAT_MIN_PLAYS:
        return None

    name = row["title"] or (pathlib.Path(row["path"]).stem if row["path"] else "Unknown")
    tracks = _tracks_for_paths(db, [row["path"]]) if row["scanned_path"] else []
    if not tracks and row["tidal_id"]:
        tracks = [{
            "id": row["tidal_id"],
            "name": name,
            "artist": row["artist"],
            "album": row["album"],
            "is_local": False,
            "playable": False,
        }]
    if not tracks:
        return None
    return _card(
        "on_repeat", "On repeat",
        f"{name} — {row['plays']} plays in one day",
        f"Your top repeat on {_day_label(row['day'])}.",
        f"Play {name}", tracks,
    )


def new_to_you_card(db, now: int | None = None) -> dict | None:
    """New to you: artists first heard in the last 90 days, after 30 days of history before that window."""
    now = int(now if now is not None else time.time())
    since = db._insights_since_ts() or 0
    rows = db._conn.execute(
        """SELECT artist, MIN(played_at) AS first_played
           FROM play_events
           WHERE artist IS NOT NULL AND artist != '' AND played_at >= ?
           GROUP BY artist ORDER BY first_played DESC, artist""",
        (since,),
    ).fetchall()
    if not rows:
        return None
    earliest = min(row["first_played"] for row in rows)
    if earliest > now - (_NEW_WINDOW_DAYS + _HISTORY_MIN_DAYS) * 86400:
        return None
    cutoff = now - _NEW_WINDOW_DAYS * 86400
    new_artists = [row["artist"] for row in rows if row["first_played"] >= cutoff]
    if len(new_artists) < 3:
        return None
    newest = new_artists[0]
    tracks = _artist_tracks(db, newest)
    if not tracks:
        return None

    names = new_artists[:3]
    body = "First heard in the last 90 days: " + ", ".join(names)
    if len(new_artists) > 3:
        body += f", and {len(new_artists) - 3} more"
    body += "."
    return _card(
        "new_to_you", "New to you",
        f"{len(new_artists)} artists are new to you",
        body, f"Play {newest}", tracks,
    )


def insight_cards(db, now: int | None = None) -> list[dict]:
    """Ready-to-show insight cards in display order; cards without enough data are left out."""
    now = int(now if now is not None else time.time())
    builders = (eras_card, clock_card, never_played_card, on_repeat_card, new_to_you_card)
    return [card for card in (build(db, now) for build in builders) if card]
