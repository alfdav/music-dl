"""GET /api/library — local file metadata backed by LibraryDB cache.

The library lives on a NAS (/Volumes/Music), so scanning is slow. Strategy:
- GET /api/library returns whatever is in the DB instantly.
- POST /api/library/scan kicks off a background thread that walks the disk,
  reads tags for new files, prunes deleted ones, and updates the DB.
- The frontend calls scan on first visit (if DB is empty) or on Sync click,
  then polls /api/library to pick up results as they stream in.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from base64 import b64decode
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from tidal_dl.config import Settings
from tidal_dl.gui.services.db import (
    configured_music_roots,
    library_data_version,
    library_db,
    library_revision,
)
from tidal_dl.helper.cache import TTLCache
from tidal_dl.helper.library_db import is_sqlite_lock_error
from tidal_dl.helper.library_db.utils import (
    canonical_library_path,
)
from tidal_dl.helper.library_index import (
    LibraryIndex,
    _scan_directories,
    default_index,
    playback_migrated_path,
    remember_playback_migrations,
)
from tidal_dl.helper.library_scanner import (
    LIBRARY_AUDIO_EXTENSIONS,
)
from tidal_dl.helper.path import path_config_base
from tidal_dl.helper.release_gallery import (
    InvalidCanonicalTitle,
    InvalidDecision,
    ReleaseGallery,
    StaleAssessment,
    read_local_art_bytes,
)

# Re-export private names tests and local call sites still use.
_remember_playback_migrations = remember_playback_migrations
_read_local_art_bytes = read_local_art_bytes

logger = logging.getLogger("music-dl.library")

router = APIRouter()

_AUDIO_EXTENSIONS = set(LIBRARY_AUDIO_EXTENSIONS)
_NO_ART_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScL9"
    "9wAAAABJRU5ErkJggg=="
)

def _index_for(request: Request | None) -> LibraryIndex:
    app = getattr(request, "app", None) if request is not None else None
    index = getattr(getattr(app, "state", None), "library_index", None) if app else None
    return index if index is not None else default_index


def _lexically_under_roots(path_str: str, allowed_dirs: list[str]) -> str | None:
    """Return *path_str* when it lexically sits under a configured root.

    String checks only: no ``Path``, ``resolve``, ``stat``, or ``open``.
    Encoded traversal, ``..``, NUL, and home-expansion are rejected before
    any filesystem API sees the value.
    """
    if not path_str or not path_str.strip() or "\x00" in path_str:
        return None
    lowered = path_str.replace("\\", "/")
    folded = lowered.casefold()
    if "%2e" in folded or "%2f" in folded or "%5c" in folded:
        return None
    if lowered.startswith("~"):
        return None
    normalized = os.path.normpath(lowered).replace("\\", "/")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if ".." in parts or normalized.startswith(".."):
        return None
    suffix = os.path.splitext(normalized)[1].casefold()
    if suffix not in _AUDIO_EXTENSIONS:
        return None
    normalized_key = canonical_library_path(normalized)
    for root in allowed_dirs:
        if not root or not str(root).strip():
            continue
        root_norm = os.path.normpath(str(root).replace("\\", "/")).replace("\\", "/")
        prefix = canonical_library_path(root_norm).rstrip("/") + "/"
        if normalized_key.startswith(prefix) and len(normalized_key) > len(prefix):
            return path_str
    return None


def _exact_scanned_path(path: str) -> str | None:
    """Return the allowlisted DB path that equals *path*.

    Indexed ``WHERE path = ?`` only. Never returns the request string, and
    never loads the full ``scanned`` table. NFC and NFD twins of a stored
    path are the same allowlist row; reconciler identity stays on ``canon_path``.
    """
    if not path or "\x00" in path:
        return None
    db_path = Path(path_config_base()) / "library.db"
    if not db_path.is_file():
        return None
    try:
        row = library_db().get(path)
    except Exception:  # noqa: BLE001
        return None
    stored = (row or {}).get("path")
    if not stored:
        return None
    if stored != path and canonical_library_path(stored) != canonical_library_path(path):
        return None
    return stored


def _path_in_library(path: str) -> bool:
    """Thread-safe check: is this path in our library DB?"""
    return _exact_scanned_path(path) is not None


def _trusted_library_path(path: str) -> Path | None:
    """Resolve a library file only after an exact DB/config match.

    Filesystem APIs run on the allowlisted DB string via ``validate_audio_path``.
    """
    from tidal_dl.gui.security import validate_audio_path

    stored = _exact_scanned_path(path)
    if stored is None:
        return None
    allowed = [str(directory) for directory in _scan_directories()]
    if _lexically_under_roots(stored, allowed) is None:
        return None
    return validate_audio_path(stored, allowed)


def _library_row_under_roots(path: str) -> bool:
    """True when an allowlisted scanned path lexically sits under configured roots."""
    stored = _exact_scanned_path(path)
    if stored is None:
        return False
    allowed = [str(directory) for directory in _scan_directories()]
    return _lexically_under_roots(stored, allowed) is not None


def _library_path_storage_offline(path: str, roots: list[str] | None = None) -> bool:
    """True when *path* is a library row whose configured folder is offline."""
    from tidal_dl.helper.library_scanner import music_root_online, path_under_music_roots

    stored = _exact_scanned_path(path)
    if stored is None:
        return False
    if roots is None:
        roots = [str(root) for root in configured_music_roots(Settings)]
    for root in roots:
        root_path = Path(root)
        if path_under_music_roots(stored, [root_path]):
            return not music_root_online(root_path, library_db)
    return False


@router.get("/library/storage")
async def library_storage() -> dict:
    """Return each configured music folder and whether it is reachable."""
    import asyncio

    from tidal_dl.helper.library_scanner import StorageTimeoutError, music_root_online, run_storage_io

    async def _folder(root: Path) -> dict:
        try:
            online = await run_storage_io(music_root_online, root, library_db)
        except StorageTimeoutError:
            online = False
        return {"path": str(root), "online": online}

    roots = configured_music_roots(Settings)
    return {"folders": list(await asyncio.gather(*(_folder(root) for root in roots)))}


def playback_resolved_path(path: str) -> str | None:
    """Return a cached post-reconcile path for playback retries."""
    return playback_migrated_path(path)


def apply_playback_layout_heal(path: str) -> str | None:
    """Rewrite one stale Artist/Artist - Album path if the nested file is live."""
    from tidal_dl.gui.security import validate_audio_path
    from tidal_dl.helper.library_reconcile import heal_artist_album_layout_path

    stored = _exact_scanned_path(path)
    if stored is None:
        return None
    allowed = [str(directory) for directory in _scan_directories()]
    if _lexically_under_roots(stored, allowed) is None:
        return None

    def exists(candidate: str) -> bool:
        if _lexically_under_roots(candidate, allowed) is None:
            return False
        return validate_audio_path(candidate, allowed) is not None

    db = library_db()
    try:
        healed = heal_artist_album_layout_path(db, stored, exists=exists)
    except sqlite3.OperationalError as exc:
        if not is_sqlite_lock_error(exc):
            raise
        logger.warning("playback layout heal skipped; library db locked for %s", stored)
        _remember_locked_layout_migration(path, stored, exists)
        return None
    finally:
        db.release_transaction()
    if not healed:
        return None
    _remember_playback_migrations([(path, healed)])
    return healed


def _remember_locked_layout_migration(path: str, stored: str, exists) -> None:
    """Cache the on-disk layout target when the best-effort DB write cannot lock."""
    from tidal_dl.helper.library_reconcile import artist_album_layout_candidate

    candidate = artist_album_layout_candidate(stored)
    if candidate and exists(candidate):
        _remember_playback_migrations([(path, candidate)])


def request_playback_path_heal(path: str) -> dict:
    """Queue guarded background reconcile for one known library row."""
    if not _library_row_under_roots(path):
        return {"status": "forbidden"}
    cheap = apply_playback_layout_heal(path)
    if cheap:
        return {"status": "healed", "path": cheap}
    return default_index.request_heal(force=False)


def _local_cover_url(path: str | None, art_available: bool | int | None) -> str:
    if not path or art_available == 0:
        return ""
    from urllib.parse import quote

    return "/api/library/art?path=" + quote(path, safe="")


def _present_library_path(row: dict) -> tuple[dict, bool]:
    """Heal a stale Artist - Album path. Do not mark_missing on GET."""
    from tidal_dl.helper.library_reconcile import present_playable_path

    path = row.get("path") or ""
    db = None
    try:
        db = library_db()
    except Exception:  # noqa: BLE001
        db = None
    served, playable = present_playable_path(path, db)
    if playable and served and served != path:
        _remember_playback_migrations([(path, served)])
        fresh = (db.get(served) if db is not None else None) or {
            **row,
            "path": served,
            "missing_since": None,
        }
        return fresh, True
    return row, playable


# Gallery cards each resolve a cover URL through layout-heal probes (a
# filesystem stat on NAS paths). The gallery is re-fetched on every view, so
# cache resolved URLs briefly; library DB invalidation clears it immediately.
_COVER_URL_CACHE = TTLCache(ttl_sec=30, max_entries=8192)


def clear_cover_url_cache() -> None:
    _COVER_URL_CACHE.clear()


def _surface_cover_url(path: str | None, art_available: bool | int | None) -> str:
    if not path:
        return ""
    from tidal_dl.helper.library_reconcile import artist_album_layout_candidate

    cache_key = f"{path}|{art_available!r}"
    cached = _COVER_URL_CACHE.get(cache_key)
    if cached is not None:
        return cached
    if not artist_album_layout_candidate(path):
        url = _local_cover_url(path, art_available)
    else:
        presented, playable = _present_library_path({"path": path, "art_available": art_available})
        url = (
            _local_cover_url(presented.get("path"), presented.get("art_available", art_available))
            if playable
            else ""
        )
    _COVER_URL_CACHE.set(cache_key, url)
    return url


# The full gallery is ~1 MB of JSON and ~40ms of SQL plus aggregation. Cache the
# encoded body keyed by the scanned/release-stamp/assessment revision counters
# (see library_revision), so play events do not bust it while any change to the
# tables it reads does.
_GALLERY_CACHE = TTLCache(ttl_sec=300, max_entries=64)


def clear_gallery_cache() -> None:
    _GALLERY_CACHE.clear()


def _rows_to_tracks(rows: list[dict]) -> list[dict]:
    """Convert DB rows without per-row NAS stats when scan identity proves the file.

    Rows with stored file identity and no pending layout heal are trusted from
    the DB; legacy rows without identity still check the file in parallel.
    """
    from tidal_dl.helper.library_reconcile import artist_album_layout_candidate, readable_audio_file

    if not rows:
        return []
    flags: list[bool | None] = []
    check_indexes: list[int] = []
    check_paths: list[str] = []
    needs_heal: list[bool] = []
    for index, row in enumerate(rows):
        path = row.get("path") or ""
        layout_candidate = artist_album_layout_candidate(path) is not None
        trusted = (
            (row.get("file_size") or 0) > 0
            and row.get("missing_since") is None
            and not layout_candidate
        )
        if trusted:
            flags.append(True)
            needs_heal.append(False)
        else:
            flags.append(None)
            needs_heal.append(layout_candidate)
            check_indexes.append(index)
            check_paths.append(path)
    if check_paths:
        from tidal_dl.helper.library_scanner import parallel_storage_probe

        results = parallel_storage_probe(readable_audio_file, check_paths)
        for index, result in zip(check_indexes, results):
            flags[index] = result

    def _prechecked_playable(index: int, flag: bool | None) -> bool | None:
        if flag is None:
            return rows[index].get("missing_since") is None
        return None if needs_heal[index] and not flag else bool(flag)

    return [
        _db_row_to_track(row, prechecked_playable=_prechecked_playable(index, flag))
        for index, (row, flag) in enumerate(zip(rows, flags))
    ]


def _db_row_to_track(row: dict, *, prechecked_playable: bool | None = None) -> dict:
    if prechecked_playable is not None:
        presented, playable = row, prechecked_playable
    else:
        presented, playable = _present_library_path(row)
    path = presented.get("path") or row.get("path") or ""
    p = Path(path)
    payload = {
        "path": path,
        "name": presented.get("title") or row.get("title") or p.stem,
        "artist": presented.get("artist") or row.get("artist") or "Unknown Artist",
        "album": presented.get("album") or row.get("album") or "Unknown Album",
        "duration": presented.get("duration") or row.get("duration") or 0,
        "isrc": presented.get("isrc") or row.get("isrc") or "",
        "genre": presented.get("genre") or row.get("genre") or "",
        "quality": presented.get("quality") or row.get("quality") or p.suffix[1:].upper(),
        "format": presented.get("format") or row.get("format") or p.suffix[1:].upper(),
        "codec": presented.get("codec") or row.get("codec") or "unknown",
        "play_count": presented.get("play_count") or row.get("play_count") or 0,
        "is_local": playable,
        "playable": playable,
        "local_path": path if playable else None,
        "cover_url": _local_cover_url(path, presented.get("art_available") or row.get("art_available")) if playable else "",
        "missing_since": None if playable else (presented.get("missing_since") or row.get("missing_since")),
    }
    return payload




_ARTISTS_CACHE = TTLCache(ttl_sec=300, max_entries=64)


def clear_artists_cache() -> None:
    _ARTISTS_CACHE.clear()


@router.get("/library/artists")
def library_artists(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: str = Query("", description="Search filter"),
) -> dict:
    """Return paginated artists with track/album counts."""
    db = library_db()
    query = q.strip()
    cache_key = f"{db.path}|{limit}|{offset}|{query}"
    version = library_revision(db, "rev_scanned")
    if version is not None:
        cached = _ARTISTS_CACHE.get(cache_key)
        if cached is not None and cached[0] == version:
            return cached[1]
    rows, total = db.artists_page(limit=limit, offset=offset, query=query)
    artists = [
        {
            "name": r["artist"],
            "track_count": r["track_count"],
            "album_count": r["album_count"],
            "cover_url": _surface_cover_url(r.get("cover_path"), r.get("cover_art_available")),
        }
        for r in rows
    ]
    payload = {"artists": artists, "total": total}
    post_version = library_revision(db, "rev_scanned")
    if version is not None and post_version == version:
        _ARTISTS_CACHE.set(cache_key, (version, payload))
    return payload


@router.get("/library/albums")
def all_albums(
    q: Annotated[str, Query(description="Search filter")] = "",
    limit: Annotated[int | None, Query(ge=1, le=500, description="Max albums to return")] = None,
    offset: Annotated[int | None, Query(ge=0, description="Number of albums to skip")] = None,
):
    """Return all albums or a paginated slice in the local library gallery."""
    db = library_db()
    query = q.strip().casefold()
    paged = limit is not None or offset is not None
    page_limit = (80 if limit is None else limit) if paged else None
    page_offset = 0 if offset is None else offset
    cache_key = f"{db.path}|{query}|{page_limit}|{page_offset}"
    version = library_revision(db, "rev_scanned", "rev_stamps", "rev_assessments")
    if version is not None:
        cached = _GALLERY_CACHE.get(cache_key)
        if cached is not None and cached[0] == version:
            from fastapi.responses import Response

            return Response(content=cached[1], media_type="application/json")
    gallery = ReleaseGallery(db)
    if not gallery.is_stamped():
        gallery.regroup()
    if gallery.is_stamped():
        page = gallery.page(q=query, limit=page_limit, offset=page_offset)
    else:
        from tidal_dl.helper.release_gallery import GalleryPage

        page = GalleryPage(cards=(), total=0)
    serialized = [
        {
            "id": a.id,
            "name": a.name,
            "artist": a.artist,
            "track_count": a.track_count,
            "cover_url": _surface_cover_url(a.cover_path, a.cover_art_available),
            "best_quality": a.best_quality or "",
            "members": list(a.members),
            "possible_duplicate": a.possible_duplicate,
            "assessments": list(a.assessments),
        }
        for a in page.cards
    ]
    payload: dict[str, Any] = {
        "albums": serialized,
        "total": page.total,
    }
    if paged:
        payload["limit"] = page_limit
        payload["offset"] = page_offset
        payload["has_more"] = bool(serialized) and (page_offset + len(serialized)) < page.total
    # The full gallery is ~1 MB; FastAPI's jsonable_encoder walk costs more than
    # the SQL and the JSON encode combined, and the payload is already plain JSON.
    from fastapi.responses import JSONResponse

    response = JSONResponse(payload)
    post_version = library_revision(db, "rev_scanned", "rev_stamps", "rev_assessments")
    if version is not None and post_version == version:
        _GALLERY_CACHE.set(cache_key, (version, response.body))
    return response


_RECENT_ALBUMS_CACHE = TTLCache(ttl_sec=300, max_entries=64)


def clear_recent_albums_cache() -> None:
    _RECENT_ALBUMS_CACHE.clear()


@router.get("/library/recent-albums")
def library_recent_albums(
    limit: int = Query(12, ge=1, le=50),
    offset: int = Query(0, ge=0),
) -> dict:
    db = library_db()
    cache_key = f"{db.path}|{limit}|{offset}"
    version = library_data_version(db)
    if version is not None:
        cached = _RECENT_ALBUMS_CACHE.get(cache_key)
        if cached is not None and cached[0] == version:
            return cached[1]
    page, total = db.recent_albums_page(limit=limit, offset=offset)
    titles = [row["album"] for row in page if row.get("album")]
    rows_by_path: dict[str, dict] = {}
    seen_releases: set[str] = set()
    for row in db.tracks_for_albums(titles):
        release_id = row.get("release_id")
        if release_id:
            if release_id in seen_releases:
                continue
            seen_releases.add(release_id)
            for member in db.tracks_for_release(release_id):
                rows_by_path[member["path"]] = member
        else:
            rows_by_path[row["path"]] = row
    cards = ReleaseGallery(db).cards(list(rows_by_path.values())) if rows_by_path else ()
    by_title = {card.name: card for card in cards}
    for card in cards:
        for member in card.members:
            by_title.setdefault(member, card)
    albums = []
    seen: set[str] = set()
    for row in page:
        card = by_title.get(row["album"])
        if card is None or card.id in seen:
            continue
        seen.add(card.id)
        albums.append({
            "id": card.id,
            "name": card.name,
            "artist": card.artist,
            "track_count": card.track_count,
            "cover_url": _surface_cover_url(card.cover_path, card.cover_art_available),
            "recent_at": row["recent_at"],
            "recent_source": row["recent_source"],
            "possible_duplicate": card.possible_duplicate,
        })
    payload = {"albums": albums, "total": total, "limit": limit, "offset": offset}
    post_version = library_data_version(db)
    if version is not None and post_version == version:
        _RECENT_ALBUMS_CACHE.set(cache_key, (version, payload))
    return payload


@router.get("/library/artist/{artist_name}/albums")
def artist_albums(artist_name: str):
    """Return all albums by an artist from the local library."""
    db = library_db()
    from tidal_dl.helper.local_identity import artists_compatible

    albums = [album for album in ReleaseGallery(db).cards(db.tracks_for_artist(artist_name)) if any(
        artists_compatible(row.get("artist"), artist_name)
        for row in album.tracks
    )]
    return {
        "artist": artist_name,
        "albums": [
            {
                "id": a.id,
                "name": a.name,
                "track_count": a.track_count,
                "cover_url": _surface_cover_url(a.cover_path, a.cover_art_available),
                "genres": ",".join(sorted({
                    str(row.get("genre")) for row in a.tracks if row.get("genre")
                })),
                "best_quality": a.best_quality or "",
                "possible_duplicate": a.possible_duplicate,
            }
            for a in albums
        ],
        "total": len(albums),
    }


@router.get("/library/artist/{artist_name}/album/{album_name}/tracks")
def artist_album_tracks(artist_name: str, album_name: str):
    """Return all tracks for a specific album by an artist."""
    db = library_db()
    card = next((
        card for card in ReleaseGallery(db).cards(db.tracks_for_artist(artist_name))
        if album_name in card.members
        and (card.artist == artist_name or artist_name == "Various Artists")
    ), None)
    tracks = list(card.tracks) if card else db.album_tracks(artist_name, album_name)
    return {
        "artist": artist_name,
        "album": album_name,
        "tracks": [_db_row_to_track(t) for t in tracks],
        "total": len(tracks),
    }


@router.get("/library/releases/{release_hash}/tracks")
def release_tracks(release_hash: str):
    db = library_db()
    gallery = ReleaseGallery(db)
    release_id = "release:" + release_hash
    rows = db.tracks_for_release(release_id)
    if not rows:
        if gallery.is_stamped():
            raise HTTPException(status_code=404, detail="Release not found")
        # Cold or partial index after v9 migrate / one-artist stamp.
        # One full regroup writes every release_id; later hits and 404s stay cheap.
        gallery.regroup()
        rows = db.tracks_for_release(release_id)
        if not rows:
            raise HTTPException(status_code=404, detail="Release not found")
    card = next((card for card in gallery.cards(rows) if card.id == release_id), None)
    if card is None:
        raise HTTPException(status_code=404, detail="Release not found")
    return {
        "id": card.id,
        "artist": card.artist,
        "album": card.name,
        "cover_url": _surface_cover_url(card.cover_path, card.cover_art_available),
        "tracks": [_db_row_to_track(track) for track in card.tracks],
        "total": card.track_count,
    }


class GroupingDecisionRequest(BaseModel):
    left_signature: str
    right_signature: str
    decision: str
    canonical_title: str | None = None


@router.post("/library/grouping/decision")
def save_grouping_decision(body: GroupingDecisionRequest):
    gallery = ReleaseGallery(library_db())
    try:
        gallery.decide(
            body.left_signature,
            body.right_signature,
            body.decision,
            body.canonical_title,
        )
    except InvalidDecision:
        raise HTTPException(status_code=422, detail="Invalid grouping decision")
    except InvalidCanonicalTitle:
        raise HTTPException(status_code=422, detail="Canonical title must be a current member title")
    except StaleAssessment:
        raise HTTPException(status_code=409, detail="Grouping assessment is stale")
    return {"status": "saved", "decision": body.decision}


def _art_cache_dir() -> Path:
    """Return (and create) the art cache directory."""
    d = Path(path_config_base()) / "art_cache"
    d.mkdir(exist_ok=True)
    return d


def _art_cache_key(path: str) -> str:
    """Stable cache filename from audio path."""
    import hashlib
    return hashlib.md5(path.encode()).hexdigest() + ".jpg"


def _sniff_image_mime(head: bytes) -> str:
    """Media type from the first bytes of an image, for cache hits."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def library_art(path: str = Query(..., description="Absolute path to audio file")):
    """Extract and serve embedded album art from a local audio file. Disk-cached."""
    from fastapi.responses import FileResponse, Response

    from tidal_dl.gui.security import resolve_local_audio_path

    allowed = [str(root) for root in configured_music_roots(Settings)]

    if _library_path_storage_offline(path, allowed):
        return Response(content=_NO_ART_PNG, media_type="image/png")

    healed = apply_playback_layout_heal(path)
    if healed:
        path = healed

    resolution = resolve_local_audio_path(
        path,
        allowed,
        library_trusts_raw_path=_path_in_library(path),
        library_resolved_path=_trusted_library_path(path),
    )
    if resolution.kind != "ok" or resolution.path is None:
        raise HTTPException(status_code=403, detail="Access denied")
    validated = resolution.path

    def _mark_art(available: bool) -> None:
        db = library_db()
        row = db.get(path)
        if row and row.get("art_available") is None:
            db.set_art_available(row["path"], available)

    # Check disk cache only after the requested audio path is authorized.
    cache_dir = _art_cache_dir()
    cache_file = cache_dir / _art_cache_key(path)
    if cache_file.is_file():
        _mark_art(True)
        with cache_file.open("rb") as cached:
            cache_mime = _sniff_image_mime(cached.read(16))
        return FileResponse(
            cache_file, media_type=cache_mime,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    art_data, art_mime = _read_local_art_bytes(validated)

    if art_data:
        cache_file.write_bytes(art_data)
        _mark_art(True)
        return Response(
            content=art_data, media_type=art_mime,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    _mark_art(False)
    return Response(content=_NO_ART_PNG, media_type="image/png")


@router.get("/library/art")
async def library_art_route(path: str = Query(..., description="Absolute path to audio file")):
    """Serve album art; a hung music folder yields no cover within the time limit."""
    from fastapi.responses import Response

    from tidal_dl.helper.library_scanner import StorageTimeoutError, run_storage_io

    try:
        return await run_storage_io(library_art, path)
    except StorageTimeoutError:
        return Response(content=_NO_ART_PNG, media_type="image/png")


_READ_CACHE = TTLCache(ttl_sec=300, max_entries=128)


def clear_read_cache() -> None:
    _READ_CACHE.clear()


def _cached_revision_payload(db, cache_key: str, build, *, play_sensitive: bool = False):
    """Cache a pure-DB read payload keyed on the scanned-content revision.

    Track payloads carry ``play_count`` and ``sort=plays`` order, which play
    events change without bumping ``rev_scanned``; include data_version there.
    """
    def _version() -> str | None:
        revision = library_revision(db, "rev_scanned")
        if revision is None or not play_sensitive:
            return revision
        data_version = library_data_version(db)
        return None if data_version is None else f"{revision}|{data_version}"

    version = _version()
    if version is not None:
        cached = _READ_CACHE.get(cache_key)
        if cached is not None and cached[0] == version:
            return cached[1]
    payload = build()
    post_version = _version()
    if version is not None and post_version == version:
        _READ_CACHE.set(cache_key, (version, payload))
    return payload


@router.get("/library")
def library(
    sort: str = Query("recent", description="Sort: recent, artist, album, title"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: str = Query("", description="Search query (matches title, artist, album)"),
) -> dict:
    """Return a page of cached library from DB. Instant, no disk I/O."""
    db = library_db()
    query = q.strip()

    def _tracks_payload() -> dict:
        rows, total = db.tracks_page(sort=sort, limit=limit, offset=offset, query=query)
        return {"tracks": _rows_to_tracks(rows), "total": total}

    payload = _cached_revision_payload(
        db, f"tracks|{db.path}|{sort}|{limit}|{offset}|{query}", _tracks_payload, play_sensitive=True
    )
    return {
        **payload,
        "scanning": bool(default_index.scan_status().get("scanning")),
    }


@router.get("/library/search")
def library_search(
    q: str = Query(..., min_length=1, description="Search query"),
    type: str = Query("tracks", description="Search type: tracks, albums, artists"),
    limit: int = Query(20, ge=1, le=50),
) -> dict:
    """Search the local library by title, artist, or album."""
    db = library_db()
    query = q.strip()

    if type == "tracks":
        def _search_tracks_payload() -> dict:
            rows, total = db.tracks_page(sort="artist", limit=limit, offset=0, query=query)
            return {"tracks": _rows_to_tracks(rows), "total": total}

        return _cached_revision_payload(
            db, f"search-tracks|{db.path}|{query}|{limit}", _search_tracks_payload, play_sensitive=True
        )

    if type == "albums":
        # SQL GROUP BY only — never _album_cards() on the whole library (26s).
        def _albums_payload() -> dict:
            rows = db.all_albums(query)[:limit]
            return {
                "albums": [
                    {
                        "id": "",
                        "name": r.get("album") or "",
                        "artist": r.get("artist") or "",
                        "track_count": r.get("track_count") or 0,
                        "cover_url": _surface_cover_url(r.get("cover_path"), r.get("cover_art_available")),
                        "is_local": True,
                        "possible_duplicate": False,
                    }
                    for r in rows
                ],
                "total": len(rows),
            }

        return _cached_revision_payload(
            db, f"search-albums|{db.path}|{query}|{limit}", _albums_payload
        )

    if type == "artists":
        def _artists_payload() -> dict:
            rows = db.artist_search_counts(query, limit)
            return {
                "artists": [
                    {
                        "name": r["artist"],
                        "track_count": r["track_count"],
                        "album_count": r["album_count"],
                        "cover_url": _surface_cover_url(r["cover_path"], r["cover_art_available"]),
                        "is_local": True,
                    }
                    for r in rows
                ],
                "total": len(rows),
            }

        return _cached_revision_payload(
            db, f"search-artists|{db.path}|{query}|{limit}", _artists_payload
        )

    return {"error": "Unknown type", "total": 0}


@router.post("/library/scan")
def scan_library(
    request: Request,
    rescan: bool = Query(False, description="Re-check every file against its stored identity"),
    force: bool = Query(False, description="Re-read all files, ignoring cache and identity"),
) -> dict:
    """Kick off a background scan. Returns immediately."""
    return _index_for(request).request_scan(rescan=rescan, force=force)


@router.get("/library/scan/status")
def scan_status(request: Request) -> dict:
    """Check background scan progress."""
    return _index_for(request).scan_status()


@router.post("/library/reconcile")
def reconcile_library_paths(request: Request, force: bool = False) -> dict:
    """Heal moved folders without a full rescan. Returns immediately.

    ``force=true`` is for the Refresh button. Startup, window-focus, and
    library-view paint omit it so they keep the 60s debounce.
    """
    return _index_for(request).request_heal(force=force)


@router.get("/library/reconcile/status")
def reconcile_status(request: Request) -> dict:
    """Check incremental path-reconcile progress."""
    return _index_for(request).reconcile_status()


class FavoriteToggleRequest(BaseModel):
    path: str | None = None
    tidal_id: int | None = None
    artist: str | None = None
    title: str | None = None
    album: str | None = None
    isrc: str | None = None
    cover_url: str | None = None


@router.get("/library/favorites")
def get_favorites():
    """Return all favorited tracks."""
    db = library_db()
    favs = db.all_favorites()
    total_duration = 0
    result = []
    for f in favs:
        quality = f.get("scanned_quality") or ""
        duration = f.get("scanned_duration") or 0
        if duration:
            total_duration += duration
        entry = {
            "id": f["id"],
            "path": f.get("path"),
            "local_path": f.get("path"),
            "tidal_id": f.get("tidal_id"),
            "artist": f.get("artist") or "Unknown Artist",
            "name": f.get("title") or "Unknown",
            "album": f.get("album") or "",
            "isrc": f.get("isrc") or "",
            "cover_url": f.get("cover_url") or "",
            "quality": quality,
            "format": f.get("scanned_format") or "",
            "codec": f.get("scanned_codec") or "unknown",
            "duration": duration,
            "favorited_at": f["favorited_at"],
            "is_local": False,
        }
        if entry["path"]:
            presented, playable = _present_library_path({
                "path": entry["path"],
                "art_available": f.get("scanned_art_available"),
            })
            if playable:
                entry["path"] = presented.get("path")
                entry["local_path"] = presented.get("path")
                entry["is_local"] = True
                entry["cover_url"] = _local_cover_url(
                    presented.get("path"), presented.get("art_available", f.get("scanned_art_available")),
                )
            else:
                entry["path"] = None
                entry["local_path"] = None
                entry["is_local"] = False
                entry["cover_url"] = ""
        result.append(entry)
    return {"favorites": result, "total": len(result), "total_duration": total_duration}


@router.get("/library/favorites/check")
def check_favorites(
    paths: str = Query("", description="Comma-separated paths"),
    tidal_ids: str = Query("", description="Comma-separated tidal IDs"),
):
    """Bulk check which items are favorited."""
    db = library_db()
    fav_paths = db.favorite_paths()
    fav_tids = db.favorite_tidal_ids()

    result = {}
    if paths:
        for p in paths.split(","):
            p = p.strip()
            if p:
                result[p] = p in fav_paths
    if tidal_ids:
        for tid in tidal_ids.split(","):
            tid = tid.strip()
            if tid:
                result["tidal:" + tid] = int(tid) in fav_tids
    return {"favorites": result}


@router.post("/library/favorites/toggle")
def toggle_favorite(req: FavoriteToggleRequest):
    """Toggle favorite status. Returns new state."""
    db = library_db()
    is_fav = db.is_favorite(path=req.path, tidal_id=req.tidal_id)

    if is_fav:
        db.remove_favorite(path=req.path, tidal_id=req.tidal_id)
    else:
        db.add_favorite(
            path=req.path,
            tidal_id=req.tidal_id,
            artist=req.artist,
            title=req.title,
            album=req.album,
            isrc=req.isrc,
            cover_url=req.cover_url,
        )
    db.commit()

    return {"favorited": not is_fav}
