"""Catalog enrichment adapter for Grouping Assessments; calls ReleaseGallery to commit."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable
from urllib.parse import urlencode

from tidal_dl.helper.album_grouping import build_local_album_groups, find_candidates
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.release_gallery import ReleaseGallery
from tidal_dl.helper.release_identity import fold

_musicbrainz_rate_lock = threading.Lock()
_musicbrainz_last_request = 0.0
_album_enrichment_lock = threading.Lock()


def catalog_source_eligible(
    stored: dict | None,
    source: str,
    *,
    now: float,
    direct_identity: bool = False,
) -> bool:
    if direct_identity or (stored and (stored.get("user_decision") or stored.get("vetoes"))):
        return False
    state = (stored or {}).get("catalog", {}).get(source)
    if not state:
        return True
    if state.get("status") != "failed":
        return False
    return now - float(state.get("attempted_at") or 0) >= 86_400


def musicbrainz_json(
    url: str,
    *,
    request_get=None,
    clock=time.monotonic,
    sleeper=time.sleep,
) -> dict:
    import requests

    global _musicbrainz_last_request
    request_get = request_get or requests.get
    with _musicbrainz_rate_lock:
        now = clock()
        wait = max(0.0, _musicbrainz_last_request + 1.0 - now)
        if wait:
            sleeper(wait)
        response = request_get(
            url,
            headers={"User-Agent": "music-dl/1.7.2 (https://github.com/alfdav/music-dl)"},
            timeout=10,
        )
        _musicbrainz_last_request = clock()
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise TypeError("MusicBrainz returned malformed JSON")
    return payload


def catalog_group_matches(group, album_artist: str, track_titles: list[str]) -> bool:
    if not group.album_artist or group.album_artist != fold(album_artist):
        return False
    source_titles = Counter(fold(title) for title in track_titles if fold(title))
    matches = 0
    for slot in group.slots:
        title = slot.key[1]
        if source_titles[title] > 0:
            source_titles[title] -= 1
            matches += 1
    required = min(3, len(group.slots))
    return bool(group.slots) and matches >= required and matches / len(group.slots) >= 0.9


def tidal_catalog_lookup(left, right, session) -> dict:
    from tidalapi.album import Album

    result = session.search(f"{left.album_artist} {left.title}", models=[Album], limit=10)
    albums = result.get("albums", result) if isinstance(result, dict) else result
    for album in albums or []:
        artist = getattr(getattr(album, "artist", None), "name", "")
        tracks = album.tracks() if hasattr(album, "tracks") else []
        titles = [str(getattr(track, "name", "")) for track in tracks or []]
        if catalog_group_matches(left, artist, titles) and catalog_group_matches(right, artist, titles):
            return {
                "status": "matched",
                "same_release": True,
                "release_id": str(getattr(album, "id", "")),
                "title": str(getattr(album, "name", "") or getattr(album, "title", "")),
            }
    return {"status": "no_match", "same_release": False}


def musicbrainz_catalog_lookup(left, right) -> dict:
    query = urlencode({
        "query": f'artist:"{left.album_artist}" AND release:"{left.title}"',
        "fmt": "json",
        "limit": 3,
    })
    search = musicbrainz_json("https://musicbrainz.org/ws/2/release/?" + query)
    for release in search.get("releases", [])[:3]:
        release_id = release.get("id")
        if not release_id:
            continue
        detail = musicbrainz_json(
            f"https://musicbrainz.org/ws/2/release/{release_id}?inc=recordings+artist-credits&fmt=json"
        )
        artist_credit = detail.get("artist-credit") or []
        artist = "".join(
            str(item.get("name") or item.get("artist", {}).get("name") or "")
            for item in artist_credit if isinstance(item, dict)
        )
        titles = [
            str(track.get("recording", {}).get("title") or track.get("title") or "")
            for medium in detail.get("media", [])
            for track in medium.get("tracks", [])
        ]
        if catalog_group_matches(left, artist, titles) and catalog_group_matches(right, artist, titles):
            return {
                "status": "matched",
                "same_release": True,
                "release_id": str(release_id),
                "title": str(detail.get("title") or release.get("title") or ""),
            }
    return {"status": "no_match", "same_release": False}


def safe_catalog_lookup(lookup: Callable[[], dict]) -> dict:
    try:
        return lookup()
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "error": type(exc).__name__}


def enrich_candidates(db: LibraryDB) -> None:
    """Run optional catalog work after scanning, never during rendering."""
    from tidal_dl.config import Tidal
    from tidal_dl.gui.api.settings import _local_auth_status

    groups = build_local_album_groups(db.all_tracks())
    updated = False
    try:
        for left, right in find_candidates(groups):
            stored = db.get_grouping_assessment(left.signature, right.signature)
            if stored is None:
                continue
            catalog = dict(stored.get("catalog") or {})
            now = time.time()
            same_provider = bool(
                left.values("provider_album_id") & right.values("provider_album_id")
                and left.values("provider_namespace") & right.values("provider_namespace")
            )
            same_musicbrainz = bool(
                left.values("musicbrainz_release_id") & right.values("musicbrainz_release_id")
            )
            sources: list[tuple[str, Callable[[], dict]]] = []

            tidal = Tidal()
            if _local_auth_status(tidal)["logged_in"] and catalog_source_eligible(
                stored, "tidal", now=now, direct_identity=same_provider,
            ):
                sources.append((
                    "tidal",
                    lambda left=left, right=right, session=tidal.session: tidal_catalog_lookup(left, right, session),
                ))
            if catalog_source_eligible(
                stored, "musicbrainz", now=now, direct_identity=same_musicbrainz,
            ):
                sources.append((
                    "musicbrainz",
                    lambda left=left, right=right: musicbrainz_catalog_lookup(left, right),
                ))

            for source, lookup in sources:
                attempted_at = time.time()
                result = safe_catalog_lookup(lookup)
                catalog[source] = {**result, "attempted_at": attempted_at}
                with db.write_transaction():
                    db.save_grouping_assessment(
                        left_signature=left.signature,
                        right_signature=right.signature,
                        score=stored["score"],
                        outcome=stored["outcome"],
                        evidence=stored["evidence"],
                        vetoes=stored["vetoes"],
                        contradictions=stored["contradictions"],
                        catalog=catalog,
                        coverage=stored.get("coverage") or 0.0,
                    )
                updated = True
    finally:
        if updated:
            ReleaseGallery(db).regroup()


def background_album_enrichment() -> None:
    """Enrich the latest local assessments without extending scan busy state."""
    if not _album_enrichment_lock.acquire(blocking=False):
        return
    try:
        from tidal_dl.gui.services.db import invalidate_library_db, library_db

        db = library_db()
        ReleaseGallery(db).regroup(artwork=True)
        enrich_candidates(db)
        invalidate_library_db()
    finally:
        _album_enrichment_lock.release()


def schedule_album_enrichment() -> None:
    threading.Thread(target=background_album_enrichment, daemon=True).start()
