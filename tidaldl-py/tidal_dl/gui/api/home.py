"""Home view API — play tracking and stats aggregation."""
from __future__ import annotations

import threading
import time

from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel

from tidal_dl.gui.services.db import library_db

router = APIRouter()

# First-call latency on /home is dominated by the NAS probe in
# _scan_directories() (stat() on a cold-mounted remote volume). Cache the
# boolean outcome for a short window so navigating away and back — or the
# Tauri webview's race between initial /home and a second navigate() —
# doesn't pay the probe cost twice. 2s is short enough that legitimate
# mount/unmount events surface quickly.
_VOLUME_CACHE_TTL_S = 2.0
_volume_cache = {"ts": 0.0, "ok": False}
_volume_cache_lock = threading.Lock()


def _volume_available_cached() -> bool:
    """Return whether any scan directory exists, cached for _VOLUME_CACHE_TTL_S."""
    from tidal_dl.helper.library_index import _scan_directories

    now = time.monotonic()
    with _volume_cache_lock:
        if now - _volume_cache["ts"] < _VOLUME_CACHE_TTL_S:
            return _volume_cache["ok"]
    ok = len(_scan_directories()) > 0
    with _volume_cache_lock:
        _volume_cache["ts"] = now
        _volume_cache["ok"] = ok
    return ok




class PlayEvent(BaseModel):
    path: str | None = None
    artist: str | None = None
    genre: str | None = None
    duration: int | None = None
    play_key: str | None = None
    title: str | None = None
    album: str | None = None
    tidal_id: int | None = None
    played_at: int | None = None
    heard_seconds: int | None = None
    source: str | None = None
    shuffled: int | None = None


class SkipEvent(BaseModel):
    path: str | None = None
    tidal_id: int | None = None
    artist: str | None = None
    title: str | None = None
    heard_seconds: int | None = None
    source: str | None = None


@router.post("/home/play", status_code=204)
def record_play(event: PlayEvent):
    """Record a play event. Increments scanned.play_count if path matches.

    A play with a play_key is stored once. Sending the same play_key again with
    heard_seconds updates that row. Without a play_key, rejects the same path
    within 60s.
    """
    db = library_db()

    # --- Dedup guard: same path within 60 seconds is rejected silently ---
    # Only for legacy requests without a play_key; keyed plays use the unique index.
    stored_path = event.path
    if not event.play_key and event.path:
        from tidal_dl.helper.library_db.utils import library_path_lookup_keys

        row = db.get(event.path)
        if row and row.get("path"):
            stored_path = row["path"]
        keys = library_path_lookup_keys(stored_path or event.path)
        last_played = db.latest_played_at(keys)
        if last_played is not None and (time.time() - last_played) < 60:
            return Response(status_code=204)

    if (
        event.play_key
        and event.heard_seconds is not None
        and db.set_play_heard_seconds(event.play_key, event.heard_seconds)
    ):
        db.commit()
        return Response(status_code=204)

    genre = event.genre
    # If genre missing but we have a file path, read it from the file
    if not genre and event.path:
        row = db.get(event.path)
        if row and row.get("path"):
            stored_path = row["path"]
        if row and row.get("genre"):
            genre = row["genre"]
        else:
            # Try reading genre from the stored on-disk path.
            try:
                from mutagen import File as MutagenFile

                from tidal_dl.helper.library_scanner import normalize_genre

                audio = MutagenFile(stored_path, easy=True)
                if audio and audio.tags:
                    raw = audio.tags.get("genre")
                    if raw and isinstance(raw, list):
                        genre = normalize_genre(str(raw[0]))
                    elif raw:
                        genre = normalize_genre(str(raw))
                    # Update the scanned table so future plays have it
                    if genre and stored_path:
                        db.set_genre_if_missing(stored_path, genre)
            except Exception:  # noqa: BLE001, S110 - best-effort, failure is non-fatal
                pass
    # Fallback: infer genre from the artist's other tracks in the library
    if not genre and event.artist:
        try:
            inferred_genre = db.artist_genre(event.artist)
            if inferred_genre:
                genre = inferred_genre
        except Exception:  # noqa: BLE001, S110 - best-effort, failure is non-fatal
            pass
    stored = db.log_play_event(
        path=event.path,
        artist=event.artist,
        genre=genre,
        duration=event.duration,
        played_at=event.played_at,
        play_key=event.play_key,
        title=event.title,
        album=event.album,
        tidal_id=event.tidal_id,
        heard_seconds=event.heard_seconds,
        source=event.source,
        shuffled=event.shuffled,
    )
    if stored and event.path:
        db.increment_play(event.path)
    db.commit()
    return Response(status_code=204)


@router.post("/home/skip", status_code=204)
def record_skip(event: SkipEvent):
    """Record a skip (moving on before 30 seconds) outside play_events."""
    db = library_db()
    db.log_skip_event(
        path=event.path,
        tidal_id=event.tidal_id,
        artist=event.artist,
        title=event.title,
        heard_seconds=event.heard_seconds,
        source=event.source,
    )
    db.commit()
    return Response(status_code=204)


@router.get("/home/recent")
def recent_plays(limit: int = Query(50, ge=1, le=100)):
    """Return persisted recently played local tracks."""
    db = library_db()
    tracks = db.recent_plays(limit=limit)

    from tidal_dl.gui.api.library import _local_cover_url
    from tidal_dl.helper.library_reconcile import present_playable_path

    for track in tracks:
        served, playable = present_playable_path(track.get("path"), db)
        track["is_local"] = playable
        track["playable"] = playable
        if playable:
            track["path"] = served
            track["local_path"] = served
            track["missing_since"] = None
            track["cover_url"] = _local_cover_url(served, track.get("art_available"))
        else:
            track["local_path"] = None
            track["cover_url"] = ""
    return {"tracks": tracks}


@router.get("/home")
def home_stats():
    """Return first-paint Home tiles. Skip NAS probes and unused extras."""
    db = library_db()
    stats = db.home_stats(extras=False)
    # Do not Path.is_dir()/stat the music volume on first paint. Missing
    # `false` would hide the offline banner; keep the field so existing
    # clients still see a boolean, defaulting to reachable until extras.
    stats["volume_available"] = True

    # Convert cover_path to cover_url for artist tiles.
    from tidal_dl.gui.api.library import _local_cover_url

    def cover_url(path):
        row = db.get(path) if path else None
        return _local_cover_url(path, row.get("art_available") if row else None)

    if stats["top_artist"] and stats["top_artist"].get("cover_path"):
        stats["top_artist"]["cover_url"] = cover_url(stats["top_artist"]["cover_path"])
    for a in stats.get("top_artists", []):
        if a.get("cover_path"):
            a["cover_url"] = cover_url(a["cover_path"])

    if stats["most_replayed"] and stats["most_replayed"].get("cover_path"):
        stats["most_replayed"]["cover_url"] = cover_url(stats["most_replayed"]["cover_path"])

    # Convert recent_albums cover paths
    for a in stats.get("recent_albums", []):
        if a.get("cover_path"):
            a["cover_url"] = cover_url(a["cover_path"])

    # Inject cached artist image URLs so frontend doesn't need a second fetch
    def _inject_artist_image(artist_dict):
        if not artist_dict or not artist_dict.get("name"):
            return
        cached = db.get_artist_image(artist_dict["name"])
        if cached:  # truthy = real URL (not empty-string miss)
            artist_dict["artist_image_url"] = cached

    if stats.get("top_artist"):
        _inject_artist_image(stats["top_artist"])
    for a in stats.get("top_artists", []):
        _inject_artist_image(a)

    # Remove internal cover_path from response — only expose cover_url
    if stats.get("top_artist"):
        stats["top_artist"].pop("cover_path", None)
    for a in stats.get("top_artists", []):
        a.pop("cover_path", None)
    if stats.get("most_replayed"):
        stats["most_replayed"].pop("cover_path", None)
    for a in stats.get("recent_albums", []):
        a.pop("cover_path", None)

    # Convert this_week cover paths to URLs
    tw = stats.get("this_week", {})
    if tw.get("top_artist") and tw["top_artist"].get("cover_path"):
        tw["top_artist"]["cover_url"] = cover_url(tw["top_artist"]["cover_path"])
    for a in tw.get("top_artists", []):
        if a.get("cover_path"):
            a["cover_url"] = cover_url(a["cover_path"])
    if tw.get("most_replayed") and tw["most_replayed"].get("cover_path"):
        tw["most_replayed"]["cover_url"] = cover_url(tw["most_replayed"]["cover_path"])
    # Inject cached artist images for this_week too
    if tw.get("top_artist"):
        _inject_artist_image(tw["top_artist"])
    for a in tw.get("top_artists", []):
        _inject_artist_image(a)

    # Strip internal cover_path from this_week
    if tw.get("top_artist"):
        tw["top_artist"].pop("cover_path", None)
    for a in tw.get("top_artists", []):
        a.pop("cover_path", None)
    if tw.get("most_replayed"):
        tw["most_replayed"].pop("cover_path", None)

    return stats


@router.get("/home/insights")
def home_insights():
    """Return up to five ready-to-show listening insight cards."""
    from tidal_dl.helper.library_db.insights import insight_cards

    return {"cards": insight_cards(library_db())}


@router.get("/home/artist-image")
def artist_image(name: str = Query(..., description="Artist name")):
    """Return a Tidal artist photo URL, with DB cache."""
    try:
        db = library_db()
    except Exception:  # noqa: BLE001 - best-effort, failure is non-fatal
        return {"image_url": None}

    cached = db.get_artist_image(name)
    if cached is not None:
        # Empty string = cached miss
        return {"image_url": cached or None}

    # Deezer first — no auth, fast, no session overhead
    try:
        import json
        import urllib.parse
        import urllib.request

        deezer_url = (
            "https://api.deezer.com/search/artist?q="
            + urllib.parse.quote(name)
            + "&limit=1"
        )
        resp = urllib.request.urlopen(deezer_url, timeout=3)
        data = json.loads(resp.read())
        if data.get("data"):
            url = data["data"][0].get("picture_xl") or data["data"][0].get("picture_big")
            if url:
                db.set_artist_image(name, url)
                db.commit()
                return {"image_url": url}
    except Exception:  # noqa: BLE001, S110 - best-effort, failure is non-fatal
        pass

    # Tidal fallback — only if session is already active (avoid cold-start)
    try:
        from tidalapi.artist import Artist as TidalArtist

        from tidal_dl.gui.api.search import get_tidal_session

        session = get_tidal_session()
        if session.check_login():
            results = session.search(name, models=[TidalArtist], limit=1)
            artists = results.get("artists", [])
            if artists:
                url = artists[0].image(480)
                db.set_artist_image(name, url)
                db.commit()
                return {"image_url": url}
    except Exception:  # noqa: BLE001, S110 - best-effort, failure is non-fatal
        pass

    # No image found — cache the miss so we don't retry
    try:
        db.set_artist_image(name, "")
        db.commit()
    except Exception:  # noqa: BLE001, S110 - best-effort, failure is non-fatal
        pass
    return {"image_url": None}
