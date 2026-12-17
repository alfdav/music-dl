"""Album detail endpoint — tracks for a given album."""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from tidal_dl.config import Tidal
from tidal_dl.gui.api.search import _catalog_quality, _serialize_track
from tidal_dl.helper.album_grouping import base_title
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.local_identity import (
    filter_album_rows,
    finish_stamp,
    indexed_path_for_row,
    match_local_row,
    stamp_track,
)
from tidal_dl.helper.path import path_config_base

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_library_db() -> LibraryDB:
    """Open the library DB for album-scoped local match and layout heal."""
    db = LibraryDB(Path(path_config_base()) / "library.db")
    db.open()
    return db


def _normalize(s: str) -> str:
    """Accent-insensitive, token-friendly normalization for fuzzy comparison."""
    if not s:
        return ""
    folded = unicodedata.normalize("NFKD", s)
    stripped = "".join(ch for ch in folded if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^\w]+", " ", stripped.casefold())
    return " ".join(cleaned.split())



def _token_set(s: str) -> set[str]:
    return set(_normalize(s).split())



def _token_overlap(a: str, b: str) -> float:
    left = _token_set(a)
    right = _token_set(b)
    if not left or not right:
        return 0.0
    return len(left & right) / max(len(left), len(right))



def _album_metadata_score(candidate_album: str, candidate_artist: str, target_album: str, target_artist: str) -> float:
    score = 0.0

    cand_album = _normalize(candidate_album)
    cand_artist = _normalize(candidate_artist)
    want_album = _normalize(target_album)
    want_artist = _normalize(target_artist)

    if cand_album and want_album:
        if cand_album == want_album:
            score += 6.0
        elif want_album in cand_album or cand_album in want_album:
            score += 3.0
        else:
            score += 3.0 * _token_overlap(cand_album, want_album)

    if cand_artist and want_artist:
        if cand_artist == want_artist:
            score += 4.0
        elif want_artist in cand_artist or cand_artist in want_artist:
            score += 2.0
        else:
            score += 2.0 * _token_overlap(cand_artist, want_artist)

    return score



def _local_album_rows(artist: str, album: str, db=None) -> list[dict]:
    close = False
    if db is None:
        try:
            db = _get_library_db()
            close = True
        except Exception:  # noqa: BLE001
            return []
    try:
        if hasattr(db, "tracks_for_album_identity"):
            return db.tracks_for_album_identity(artist, album)
        rows = db.album_tracks(artist, album)
        if rows:
            return rows
        if hasattr(db, "tracks_for_artist"):
            return filter_album_rows(db.tracks_for_artist(artist), artist, album)
        return rows
    except Exception:  # noqa: BLE001
        return []
    finally:
        if close and db is not None:
            db.close()



def _track_title_variants(track: object) -> set[str]:
    names = [getattr(track, "name", ""), getattr(track, "full_name", "")]
    variants = {_normalize(name) for name in names if name}
    variants.update(base_title(name) for name in names if name)
    return {value for value in variants if value}



def _track_artist(track: object) -> str:
    artists = getattr(track, "artists", None) or []
    names = [getattr(artist, "name", "") for artist in artists if getattr(artist, "name", "")]
    return _normalize(", ".join(names))



def _track_match_keys(track: object) -> set[tuple[str, str]]:
    artist = _track_artist(track)
    if not artist:
        return set()
    return {(title, artist) for title in _track_title_variants(track) if title}


def _build_album_tracks_payload(
    album: object,
    tracks: list,
    *,
    cover_url: str = "",
    local_rows: list[dict] | None = None,
    serialize_track_fn=_serialize_track,
    catalog_quality_fn=_catalog_quality,
    account_quality: str | None = None,
) -> dict:
    """Serialize album tracks with album-scoped local identity and catalog quality hints."""
    album_name = getattr(album, "name", "")
    artist = getattr(album, "artist", None) and album.artist.name or ""
    rows = _local_album_rows(artist, album_name) if local_rows is None else local_rows
    serialized = []
    for track in tracks:
        data = serialize_track_fn(track)
        # Drop the catalog-wide ISRC / title+artist stamp from serialize_track_fn,
        # then restamp from this release's library rows so a shared ISRC or
        # title cannot steal a file from another album.
        local_row = match_local_row(
            data,
            rows,
            album_scoped=True,
            scope_artist=artist,
            scope_album=album_name,
        )
        finish_stamp(stamp_track(data, local_row))
        catalog_q = catalog_quality_fn(track)
        data["catalog_quality"] = catalog_q
        if not local_row:
            data["quality"] = catalog_q
        serialized.append(data)

    return {
        "album": {
            "id": album.id,
            "name": album_name,
            "artist": artist,
            "cover_url": cover_url,
            "num_tracks": getattr(album, "num_tracks", 0),
        },
        "tracks": serialized,
        "total": len(tracks),
        "account_quality": account_quality,
    }


@router.get("/albums/{album_id}/tracks")
def album_tracks(album_id: int) -> dict:
    """Get tracks for a specific album with local-match flags."""
    from tidal_dl.gui.api.settings import _local_auth_status, call_tidal

    tidal = Tidal()

    def _load_album():
        loaded = tidal.session.album(album_id)
        return loaded, loaded.tracks() or []

    try:
        album, tracks = call_tidal(tidal, _load_album)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"Album not found: {exc}") from exc

    cover_url = ""
    try:
        cover_url = album.image(320)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Album cover lookup failed: %s", exc)

    try:
        account_quality = _local_auth_status(tidal).get("account_quality")
    except (AttributeError, TypeError, ValueError, OSError, RuntimeError):
        account_quality = None

    return _build_album_tracks_payload(
        album,
        tracks,
        cover_url=cover_url,
        account_quality=account_quality,
    )


@router.get("/albums/lookup")
def album_lookup(
    artist: str = Query(..., min_length=1),
    album: str = Query(..., min_length=1),
) -> dict:
    """Search Tidal for a matching album and return its full track listing.

    Each track is annotated with ``is_local`` and ``path`` / ``local_path``
    when this release already has a readable file. Matching is album-scoped
    title+artist (and ISRC only inside those rows) against the queried
    library album, with album-title normalization and layout-move-safe
    paths. Global ISRC is not used — it collides across albums. ``playable``
    is set only when the matched library file is readable on disk.
    """
    from tidalapi.album import Album as TidalAlbum

    from tidal_dl.gui.api.settings import call_tidal

    tidal = Tidal()

    # --- 1. Search Tidal for the album ---
    query = f"{artist} {album}"
    try:
        results = call_tidal(
            tidal,
            lambda: tidal.session.search(query, models=[TidalAlbum], limit=20),
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Tidal search failed: {exc}") from exc

    albums = results.get("albums", []) or []
    if not albums:
        raise HTTPException(status_code=404, detail="No matching album found on Tidal")

    # --- 2. Rank candidates by metadata, then verify with local track overlap ---
    db = None
    try:
        db = _get_library_db()
    except Exception:  # noqa: BLE001
        db = None
    try:
        return _album_lookup_with_db(artist, album, albums, db)
    finally:
        if db is not None:
            db.close()


def _album_lookup_with_db(artist: str, album: str, albums: list, db) -> dict:
    local_rows = _local_album_rows(artist, album, db)
    local_track_keys = {
        (title, artist_name)
        for row in local_rows
        for title in {
            _normalize(row.get("title") or ""),
            base_title(row.get("title") or ""),
        }
        for artist_name in [_normalize(row.get("artist") or "")]
        if title and artist_name
    }

    ranked = sorted(
        albums,
        key=lambda a: _album_metadata_score(
            getattr(a, "name", ""),
            getattr(getattr(a, "artist", None), "name", ""),
            album,
            artist,
        ),
        reverse=True,
    )

    best = None
    best_tracks = None
    best_score = float("-inf")
    best_overlap = 0

    for candidate in ranked[:5]:
        try:
            candidate_tracks = candidate.tracks() or []
        except Exception as exc:  # noqa: BLE001
            logger.debug("Candidate tracks lookup failed: %s", exc)
            continue

        metadata_score = _album_metadata_score(
            getattr(candidate, "name", ""),
            getattr(getattr(candidate, "artist", None), "name", ""),
            album,
            artist,
        )
        candidate_keys = {
            key
            for track in candidate_tracks
            for key in _track_match_keys(track)
        }
        overlap = len(candidate_keys & local_track_keys) if local_track_keys else 0
        overlap_score = (overlap / max(len(local_track_keys), 1)) * 8.0 if local_track_keys else 0.0
        total_score = metadata_score + overlap_score

        if local_track_keys and overlap == 0:
            total_score -= 100.0

        if total_score > best_score:
            best = candidate
            best_tracks = candidate_tracks
            best_score = total_score
            best_overlap = overlap

    if best is None or best_tracks is None:
        raise HTTPException(status_code=404, detail="No matching album found on Tidal")

    if local_track_keys and best_overlap == 0:
        raise HTTPException(status_code=404, detail="No confident album match found on Tidal")

    if not local_track_keys and best_score < 4.5:
        raise HTTPException(status_code=404, detail="No confident album match found on Tidal")

    tidal_tracks = best_tracks

    # --- 5. Serialize with album-scoped identity (ISRC only inside this release) ---
    from tidal_dl.helper.library_reconcile import present_playable_path

    serialized = []
    missing_count = 0
    for t in tidal_tracks:
        data = _serialize_track(t)
        # Drop the catalog-wide ISRC stamp from _serialize_track, then restamp
        # from this release's library rows so a shared ISRC cannot steal a file
        # from another album. Title+artist still win when ISRC is missing.
        data["is_local"] = False
        data.pop("playable", None)
        data.pop("local_path", None)
        data.pop("path", None)
        local_row = match_local_row(
            data,
            local_rows,
            album_scoped=True,
            scope_artist=artist,
            scope_album=album,
        )
        if local_row:
            served, ok = present_playable_path(indexed_path_for_row(local_row), db)
            if ok and served:
                local_row = {**local_row, "path": served}
            else:
                local_row = None
        finish_stamp(stamp_track(data, local_row))
        if not local_row:
            data["quality"] = _catalog_quality(t)
        if not data["is_local"]:
            missing_count += 1
        serialized.append(data)

    cover_url = ""
    try:
        cover_url = best.image(320)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Matched album cover lookup failed: %s", exc)

    return {
        "album": {
            "id": best.id,
            "name": getattr(best, "name", ""),
            "artist": getattr(best, "artist", None) and best.artist.name or "",
            "cover_url": cover_url,
            "num_tracks": getattr(best, "num_tracks", 0),
        },
        "tracks": serialized,
        "missing_count": missing_count,
    }
