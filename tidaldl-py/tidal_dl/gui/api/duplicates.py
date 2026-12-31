"""Duplicate detection, cleanup, and undo for the local music library."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel

from tidal_dl.gui.api.upgrade import _tier_rank_for_quality
from tidal_dl.gui.services.db import library_db, library_revision
from tidal_dl.helper.cache import TTLCache
from tidal_dl.gui.services.edition_advice import advice_for_posted, preview_group, score_group
from tidal_dl.gui.services.edition_advice_policy import resolve_delete_paths
from tidal_dl.helper.audio_digest import (
    AudioMatch,
    _stream_digest_value,
    compare_digests,
    stream_blake2b,
)
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_scanner import is_skipped_scan_dir
from tidal_dl.helper.path import path_config_base
from tidal_dl.helper.release_identity import edition_tokens, fold

router = APIRouter()
logger = logging.getLogger("music-dl.duplicates")

_TIER_NAMES = {4: "Legendary", 3: "Epic", 2: "Rare", 1: "Uncommon", 0: "Common"}
_LOCK_FILENAME = "cleanup.lock"
_MANIFEST_FILENAME = "manifest.json"
_PREVIEW_GROUP_LIMIT = 80
_LOSSLESS_CODECS = frozenset({"flac", "alac", "pcm", "wav", "aiff"})
_LOSSY_CODECS = frozenset({"aac", "mp3", "ogg", "opus", "vorbis"})
_LOSSLESS_EXTS = frozenset({".flac", ".wav", ".aiff", ".alac"})
_VERIFY_WRITE_BATCH = 16
_VERIFY_PATHS_MAX = 32
_VERIFY_GROUP_MEMBERS_MAX = 256


def _edition_advice_enabled() -> bool:
    try:
        from tidal_dl.config import Settings

        return bool(getattr(Settings().data, "edition_advice_enabled", False))
    except Exception:  # noqa: BLE001
        return False


def _staging_base() -> Path:
    return Path(path_config_base()) / "undo-staging"


def _lock_path() -> Path:
    return Path(path_config_base()) / _LOCK_FILENAME


def _is_cleanup_running() -> bool:
    """Check file-based lock. Stale locks (>10 min) are auto-cleared."""
    lp = _lock_path()
    if not lp.exists():
        return False
    try:
        age = time.time() - lp.stat().st_mtime
        if age > 600:  # 10 min = definitely stale
            lp.unlink(missing_ok=True)
            logger.warning("Cleared stale cleanup lock (age %.0fs)", age)
            return False
        return True
    except OSError:
        return False


def _acquire_lock() -> None:
    _lock_path().write_text(str(os.getpid()))


def _release_lock() -> None:
    _lock_path().unlink(missing_ok=True)


def _write_manifest(staging_dir: Path, moved_files: list[dict], expires_at: float) -> None:
    """Persist undo manifest to disk alongside staged files."""
    manifest = {
        "staging_path": str(staging_dir),
        "moved_files": moved_files,
        "expires_at": expires_at,
    }
    (staging_dir / _MANIFEST_FILENAME).write_text(json.dumps(manifest, indent=2))


def _read_manifest(staging_dir: Path) -> dict | None:
    """Read manifest from a staging dir. Returns None if missing/corrupt."""
    mf = staging_dir / _MANIFEST_FILENAME
    if not mf.exists():
        return None
    try:
        return json.loads(mf.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def _find_active_manifest() -> dict | None:
    """Find the most recent non-expired staging manifest (survives crash)."""
    base = _staging_base()
    if not base.exists():
        return None
    best: dict | None = None
    best_ts = 0
    for d in base.iterdir():
        if not d.is_dir():
            continue
        try:
            ts = int(d.name)
        except ValueError:
            continue
        manifest = _read_manifest(d)
        if manifest and manifest.get("expires_at", 0) > time.time() and ts > best_ts:
            best = manifest
            best_ts = ts
    return best


@lru_cache(maxsize=32768)
def _is_recycle_path(path: str) -> bool:
    """True when ``#recycle`` is a directory component (NAS trash, any vendor)."""
    return any(part.casefold() == "#recycle" for part in Path(path).parts[:-1])


def _path_score(path: str) -> int:
    """Lower score = more canonical. Higher = more likely duplicate."""
    score = 0
    p = path.lower()
    if "#recycle" in p:
        score += 100
    if _is_playlist_path(p):
        score += 50
    if re.search(r'_\d{2}\.\w+$', p):
        score += 30
    score += p.count("/")
    return score


def _is_playlist_path(path: str) -> bool:
    lowered = path.lower()
    return "- playlists" in lowered or "/playlists/" in lowered


def _track_edition_tokens(track: dict) -> frozenset[str]:
    return edition_tokens(
        track.get("path") or "",
        track.get("title") or "",
        track.get("album") or "",
    )


def _is_lossless(track: dict) -> bool:
    codec = (track.get("codec") or "").casefold()
    if codec in _LOSSLESS_CODECS:
        return True
    if codec in _LOSSY_CODECS:
        return False
    fmt = (track.get("format") or "").casefold()
    if fmt in {ext.lstrip(".") for ext in _LOSSLESS_EXTS}:
        return True
    suffix = Path(track.get("path") or "").suffix.casefold()
    return suffix in _LOSSLESS_EXTS


def _quality_class(track: dict) -> tuple[bool, int | None, int | None]:
    quality = track.get("quality") or ""
    match = re.match(r"(\d+)Hz/(\d+)bit", quality, re.IGNORECASE)
    sample_rate = int(match.group(1)) if match else None
    bit_depth = int(match.group(2)) if match else None
    return (_is_lossless(track), sample_rate, bit_depth)


def _folder_album_identity(path: str) -> tuple[str, str] | None:
    parts = [part for part in Path(path).parts if not is_skipped_scan_dir(part)]
    if len(parts) < 2:
        return None
    parent = parts[-2]
    if " - " in parent:
        artist, album = parent.split(" - ", 1)
        return (fold(artist), fold(album))
    if len(parts) >= 3:
        return (fold(parts[-3]), fold(parent))
    return None


def _layout_style(path: str) -> str:
    parts = [part for part in Path(path).parts if not is_skipped_scan_dir(part)]
    if len(parts) >= 2 and " - " in parts[-2]:
        return "flat"
    return "nested"


def _is_layout_twin(path_a: str, path_b: str) -> bool:
    identity_a = _folder_album_identity(path_a)
    identity_b = _folder_album_identity(path_b)
    if not identity_a or not identity_b or identity_a != identity_b:
        return False
    if _is_recycle_path(path_a) != _is_recycle_path(path_b):
        return True
    return _layout_style(path_a) != _layout_style(path_b)


def _is_auto_extra(keeper: dict, extra: dict) -> bool:
    """True only for same-edition folder-layout twins or recycle copies.

    Edition tokens are compared as sets. Matching remaster/deluxe twins can
    still be auto extras; a token on only one side is a different edition.
    Comparable Audio Digests that disagree always block auto cleanup.
    """
    if compare_digests(keeper, extra) == "different":
        return False
    if _is_playlist_path(keeper["path"]) or _is_playlist_path(extra["path"]):
        return False
    if fold(keeper.get("album") or "") != fold(extra.get("album") or ""):
        return False
    if _track_edition_tokens(keeper) != _track_edition_tokens(extra):
        return False
    if _quality_class(keeper) != _quality_class(extra):
        return False
    return _is_layout_twin(keeper["path"], extra["path"])


def _keeper_sort_key(track: dict) -> tuple:
    return (
        1 if _is_recycle_path(track["path"]) else 0,
        0 if _is_lossless(track) else 1,
        -_tier_rank_for_quality(
            track.get("quality"), track.get("format"), track.get("codec")
        ),
        _path_score(track["path"]),
        len(track["path"]),
    )


def _serialize_member(track: dict, *, audio_match: AudioMatch | None = None) -> dict:
    rank = _tier_rank_for_quality(
        track.get("quality"), track.get("format"), track.get("codec")
    )
    payload = {
        "path": track["path"],
        "quality": track.get("quality"),
        "format": track.get("format"),
        "tier": _TIER_NAMES.get(rank, "Common"),
    }
    if audio_match is not None:
        payload["audio_match"] = audio_match
    return payload


def _serialize_group(
    key: str,
    keeper: dict,
    extras: list[dict],
    status: str,
    *,
    match_by_path: dict[str, AudioMatch] | None = None,
) -> dict:
    matches = match_by_path or {}
    return {
        "key": key,
        "status": status,
        "keeper": _serialize_member(keeper),
        "duplicates": [
            _serialize_member(
                track,
                audio_match=matches.get(track["path"], compare_digests(keeper, track)),
            )
            for track in extras
        ],
    }


def _groups_from_tracks(
    key: str,
    tracks: list[dict],
    *,
    match_by_path: dict[str, AudioMatch] | None = None,
) -> list[dict]:
    if len(tracks) < 2:
        return []
    ranked = sorted(tracks, key=_keeper_sort_key)
    keeper = ranked[0]
    auto: list[dict] = []
    uncertain: list[dict] = []
    for extra in ranked[1:]:
        if _is_auto_extra(keeper, extra):
            auto.append(extra)
        else:
            uncertain.append(extra)
    groups: list[dict] = []
    if auto:
        groups.append(
            _serialize_group(key, keeper, auto, "auto", match_by_path=match_by_path)
        )
    if uncertain:
        groups.append(
            _serialize_group(
                key, keeper, uncertain, "uncertain", match_by_path=match_by_path
            )
        )
    return groups


def _count_cleanable_duplicates(groups: list[dict]) -> int:
    return sum(
        len(group["duplicates"])
        for group in groups
        if group.get("status") != "uncertain"
    )


def _reachable_scan_dirs() -> list[Path]:
    from tidal_dl.helper.library_index import _scan_directories

    return [d for d in _scan_directories() if d.exists()]


def _configured_library_roots() -> list[Path]:
    from tidal_dl.helper.library_index import _scan_directories

    return list(_scan_directories())


def _path_under_library_roots(path: str, roots: list[Path]) -> bool:
    from tidal_dl.helper.library_reconcile import _is_under

    return _is_under(path, (str(root) for root in roots))


def _row_digest_stale(
    row: dict, *, file_size: int | None, file_mtime: int | None
) -> bool:
    """True when cached digest is unbound or no longer matches on-disk stats."""
    row_size = row.get("file_size")
    row_mtime = row.get("file_mtime")
    if row_size is None or row_mtime is None:
        return True
    if file_size is None or file_mtime is None:
        return True
    return int(row_size) != int(file_size) or int(row_mtime) != int(file_mtime)


def _row_has_usable_digest(row: dict | None) -> bool:
    if not row:
        return False
    if _stream_digest_value(row):
        return True
    digest = str(row.get("audio_digest") or "").strip()
    kind = str(row.get("audio_digest_kind") or "").strip()
    return bool(digest and kind)


# Missing-path errors from os.stat — clear cached digests. Other OSError is
# treated as transient (NAS blip, permission flap) and must not persist a clear.
_MISSING_STAT_ERRORS = (FileNotFoundError, NotADirectoryError)


def _stat_file(path: str) -> tuple[int, int]:
    """Return ``(size, mtime)`` for *path*.

    Propagates ``FileNotFoundError`` / ``NotADirectoryError`` when the path is
    gone, and other ``OSError`` subclasses for transient failures (permission,
    I/O, ESTALE, timeouts). Callers must distinguish missing vs transient.
    """
    st = os.stat(path, follow_symlinks=True)
    return (int(st.st_size), int(st.st_mtime))


def _mask_digest_fields(row: dict) -> dict:
    """Return a shallow copy with digest fields nulled (in-memory only)."""
    return {
        **row,
        "audio_digest": None,
        "audio_digest_kind": None,
        "stream_audio_digest": None,
    }


def _invalidate_stale_digests(
    db: LibraryDB,
    paths: list[str],
    *,
    strict: bool = True,
) -> dict[str, dict]:
    """Clear cached digests whose file_size/file_mtime no longer match disk.

    Returns path → current DB row (after invalidation). When ``strict`` is True
    (verify endpoint), paths outside configured library roots or missing from
    the index raise 400/404. Soft mode skips unusable paths.

    Missing files (and size/mtime drift) persist a digest clear. Transient
    ``OSError`` from ``stat`` only masks digests on the returned row so verify
    reports ``unknown``; cached DB values are left intact for a later pass.
    """
    roots = _configured_library_roots()
    rows: dict[str, dict] = {}
    stale_paths: list[str] = []
    for path in dict.fromkeys(paths):
        if not _path_under_library_roots(path, roots):
            if strict:
                raise HTTPException(
                    status_code=400, detail=f"Path outside library roots: {path}"
                )
            row = db.get(path)
            if row:
                rows[path] = row
            continue
        row = db.get(path)
        if not row:
            if strict:
                raise HTTPException(
                    status_code=404, detail=f"Path not in library index: {path}"
                )
            continue
        try:
            size, mtime = _stat_file(path)
        except _MISSING_STAT_ERRORS:
            size, mtime = None, None
            missing = True
        except OSError:
            # Transient: mask digests for this request only; keep DB cache.
            if _row_has_usable_digest(row):
                row = _mask_digest_fields(row)
            rows[path] = row
            continue
        else:
            missing = False
        if _row_has_usable_digest(row) and (
            missing
            or _row_digest_stale(row, file_size=size, file_mtime=mtime)
        ):
            stale_paths.append(path)
            row = _mask_digest_fields(row)
        rows[path] = row
    if stale_paths:
        with db.write_transaction(immediate=True):
            for path in stale_paths:
                db.clear_audio_digest(path)
    return rows


def _compute_and_cache_streams(
    db: LibraryDB,
    paths: list[str],
    *,
    persist: bool = True,
) -> dict[str, str | None]:
    """Hash audio payloads off any writer lock; optionally cache stream digests.

    Always persists to ``stream_audio_digest``; never clobbers a valid
    ``flac_md5`` primary digest. File reads happen outside write transactions;
    persists land in short batched ``write_transaction`` blocks.

    Missing paths and transient ``stat`` failures both skip persist (no verified
    digest). Pre/post ``stat`` TOCTOU still gates a successful cache write.
    """
    stream_by_path: dict[str, str | None] = {}
    persist_batch: list[tuple[str, str, int, int]] = []
    for path in dict.fromkeys(paths):
        try:
            pre = _stat_file(path)
        except OSError:
            # Missing or transient — never treat as a verified digest.
            stream_by_path[path] = None
            continue
        digest = stream_blake2b(path)
        try:
            post = _stat_file(path)
        except OSError:
            stream_by_path[path] = None
            continue
        # TOCTOU: only trust + persist when size/mtime were stable across the hash.
        if not digest or post != pre:
            stream_by_path[path] = None
            continue
        stream_by_path[path] = digest
        if persist:
            persist_batch.append((path, digest, pre[0], pre[1]))

    for start in range(0, len(persist_batch), _VERIFY_WRITE_BATCH):
        chunk = persist_batch[start : start + _VERIFY_WRITE_BATCH]
        with db.write_transaction(immediate=True):
            for path, digest, file_size, file_mtime in chunk:
                db.set_stream_blake2b(
                    path, digest, file_size=file_size, file_mtime=file_mtime
                )
    return stream_by_path


def _audio_match_with_streams(
    keeper: dict,
    extra: dict,
    stream_by_path: dict[str, str | None],
) -> AudioMatch:
    """Prefer cached compare; fall back to live stream digests from this pass."""
    # Overlay live stream hashes onto row copies so compare_digests can use them.
    keeper_view = dict(keeper)
    extra_view = dict(extra)
    live_k = stream_by_path.get(keeper["path"])
    live_e = stream_by_path.get(extra["path"])
    if live_k:
        keeper_view["stream_audio_digest"] = live_k
    if live_e:
        extra_view["stream_audio_digest"] = live_e
    return compare_digests(keeper_view, extra_view)


def _resolve_verify_tracks(
    db: LibraryDB,
    *,
    group_key: str | None,
    paths: list[str] | None,
) -> tuple[str, list[dict]]:
    """Return (group_key, full track rows) for a verify request.

    Path mode resolves posted rows directly (roots + DB membership) and never
    rebuilds the duplicate index. Group-key mode is the only caller of
    ``_find_duplicate_groups``.
    """
    if group_key:
        groups = _find_duplicate_groups(db, skip_recycle=True)
        matched = [g for g in groups if g.get("key") == group_key]
        if not matched:
            raise HTTPException(status_code=404, detail="Duplicate group not found")
        member_paths: set[str] = set()
        for group in matched:
            member_paths.add(group["keeper"]["path"])
            for dup in group.get("duplicates") or []:
                member_paths.add(dup["path"])
        if len(member_paths) > _VERIFY_GROUP_MEMBERS_MAX:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Group has too many members "
                    f"({len(member_paths)} > {_VERIFY_GROUP_MEMBERS_MAX})"
                ),
            )
        rows_by_path = db.get_many(list(member_paths))
        tracks = [row for path in member_paths if (row := rows_by_path.get(path))]
        if len(tracks) < 2:
            raise HTTPException(status_code=404, detail="Duplicate group not found")
        return group_key, tracks

    if not paths:
        raise HTTPException(status_code=400, detail="group_key or paths required")
    unique = list(dict.fromkeys(paths))
    if len(unique) < 2:
        raise HTTPException(status_code=400, detail="At least two paths required")
    if len(unique) > _VERIFY_PATHS_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"At most {_VERIFY_PATHS_MAX} paths allowed per verify request",
        )
    roots = _configured_library_roots()
    tracks: list[dict] = []
    for path in unique:
        if not _path_under_library_roots(path, roots):
            raise HTTPException(
                status_code=400, detail=f"Path outside library roots: {path}"
            )
        row = db.get(path)
        if not row:
            raise HTTPException(
                status_code=404, detail=f"Path not in library index: {path}"
            )
        tracks.append(row)
    path_set = {t["path"] for t in tracks}
    key = "verify:" + "|".join(sorted(path_set))
    return key, tracks


def _verify_group_tracks(
    db: LibraryDB,
    tracks: list[dict],
    *,
    strict: bool = True,
) -> tuple[list[dict], dict[str, AudioMatch]]:
    """Hash missing digests for *tracks* and return refreshed rows + match map."""
    paths = [t["path"] for t in tracks]
    rows = _invalidate_stale_digests(db, paths, strict=strict)

    ranked_seed = sorted(rows.values(), key=_keeper_sort_key)
    if len(ranked_seed) < 2:
        return ranked_seed, {}
    keeper_seed = ranked_seed[0]

    need_hash: list[str] = []
    for path, row in rows.items():
        if _stream_digest_value(row):
            continue
        # Primary same-kind compare may already settle the pair; still hash when
        # any peer verdict is unknown so stream digests become durable on both.
        if path == keeper_seed["path"]:
            peers_unknown = any(
                compare_digests(keeper_seed, extra) == "unknown"
                for extra in ranked_seed[1:]
            )
            if peers_unknown or not _row_has_usable_digest(row):
                need_hash.append(path)
        elif (
            compare_digests(keeper_seed, row) == "unknown"
            or not _row_has_usable_digest(row)
        ):
            need_hash.append(path)

    stream_by_path = _compute_and_cache_streams(db, need_hash, persist=True)

    # Prefer invalidate's in-memory view so transient stat masks (and persisted
    # stale clears) are not overwritten by a fresh db.get of still-cached digests.
    # Only reload from DB when this pass successfully hashed a stream digest.
    refreshed: list[dict] = []
    for path in paths:
        mem = rows.get(path)
        if mem is None:
            continue
        live = stream_by_path.get(path)
        if live:
            db_row = db.get(path)
            refreshed.append(db_row if db_row is not None else {**mem, "stream_audio_digest": live})
        else:
            refreshed.append(mem)
    if len(refreshed) < 2:
        return refreshed, {}
    ranked = sorted(refreshed, key=_keeper_sort_key)
    keeper = ranked[0]
    match_by_path: dict[str, AudioMatch] = {
        extra["path"]: _audio_match_with_streams(keeper, extra, stream_by_path)
        for extra in ranked[1:]
    }
    return refreshed, match_by_path


def _prune_stale(db: LibraryDB, reachable_dirs: list[Path]) -> int:
    """Remove DB entries for files that no longer exist on disk."""
    if not reachable_dirs:
        return 0
    pruned = 0
    for p in db.non_unreadable_paths():
        under_reachable = any(
            p.startswith((str(d) + "/", str(d) + os.sep))
            for d in reachable_dirs
        )
        if not under_reachable:
            continue
        if not os.path.exists(p):
            db.remove(p)
            pruned += 1
    if pruned:
        db.commit()
    return pruned


def _find_duplicate_groups(
    db: LibraryDB, *, skip_recycle: bool = False
) -> list[dict]:
    """Two-phase duplicate grouping: ISRC+album, then title+artist fallback.

    ``skip_recycle`` drops ``#recycle`` path-component rows before grouping so
    preview can return live extras without changing Clean Up's default groups.
    """
    groups: list[dict] = []
    seen_paths: set[str] = set()

    # Phase 1: ISRC + album grouping (one batched row fetch, not one query per key)
    keys = db.isrc_album_group_keys()
    tracks_by_key: dict[tuple[str, str], list[dict]] = {}
    if keys:
        for t in db.duplicate_isrc_album_tracks():
            tracks_by_key.setdefault((t["isrc"], t.get("album") or ""), []).append(t)
    for g in keys:
        tracks = tracks_by_key.get((g["isrc"], g["album_key"]), [])
        if skip_recycle:
            tracks = [t for t in tracks if not _is_recycle_path(t["path"])]
        if len(tracks) < 2:
            continue

        groups.extend(_groups_from_tracks(f"isrc:{g['isrc']}|{g['album_key']}", tracks))
        for t in tracks:
            seen_paths.add(t["path"])

    # Phase 2: title+artist fallback for ISRC-less tracks
    # Group by normalized (title, artist)
    meta_groups: dict[tuple[str, str], list[dict]] = {}
    for d in db.tracks_without_isrc():
        if skip_recycle and _is_recycle_path(d["path"]):
            continue
        if d["path"] in seen_paths:
            continue
        title = fold(d.get("title") or "")
        artist = fold(d.get("artist") or "")
        if not title:
            continue
        key = (title, artist)
        meta_groups.setdefault(key, []).append(d)

    for (title, artist), tracks in meta_groups.items():
        if len(tracks) < 2:
            continue

        # Sub-group by duration with ±2s tolerance using sweep
        tracks.sort(key=lambda t: t.get("duration") or 0)
        duration_groups: list[list[dict]] = []
        current_group: list[dict] = [tracks[0]]

        for i in range(1, len(tracks)):
            cur_dur = tracks[i].get("duration") or 0
            group_dur = current_group[0].get("duration") or 0
            if cur_dur - group_dur <= 2:
                current_group.append(tracks[i])
            else:
                if len(current_group) >= 2:
                    duration_groups.append(current_group)
                current_group = [tracks[i]]
        if len(current_group) >= 2:
            duration_groups.append(current_group)

        for dg in duration_groups:
            groups.extend(_groups_from_tracks(f"meta:{title}|{artist}", dg))

    return groups


def _staging_dir(ts: int) -> Path:
    d = _staging_base() / str(ts)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cleanup_old_staging() -> None:
    """Delete staging dirs whose manifest has expired (or has no manifest)."""
    base = _staging_base()
    if not base.exists():
        return
    now = time.time()
    for d in base.iterdir():
        if not d.is_dir():
            continue
        try:
            ts = int(d.name)
        except ValueError:
            continue
        manifest = _read_manifest(d)
        # No manifest = orphaned from a crash with no recovery possible, or very old
        orphaned = manifest is None and now - ts > 300
        expired = bool(manifest and manifest.get("expires_at", 0) < now)
        if orphaned or expired:
            shutil.rmtree(d, ignore_errors=True)


def _index_for(request: Request | None = None):
    from tidal_dl.helper.library_index import default_index

    if request is None:
        return default_index
    app = getattr(request, "app", None)
    index = getattr(getattr(app, "state", None), "library_index", None) if app else None
    return index or default_index


_PREVIEW_CACHE = TTLCache(ttl_sec=300, max_entries=8)


def clear_preview_cache() -> None:
    _PREVIEW_CACHE.clear()


def _preview_sync(request: Request | None = None) -> dict:
    """Scan library for duplicate tracks and return grouped results."""
    if _index_for(request).writer_busy():
        raise HTTPException(status_code=409, detail="Library scan in progress")
    if _is_cleanup_running():
        raise HTTPException(status_code=409, detail="Cleanup already in progress")

    db = library_db()
    cache_key = f"{db.path}|{int(_edition_advice_enabled())}"
    version = library_revision(db, "rev_scanned", "rev_edition_advice")
    if version is not None:
        cached = _PREVIEW_CACHE.get(cache_key)
        if cached is not None and cached[0] == version:
            payload = dict(cached[1])
            payload["undo_available"] = _find_active_manifest() is not None
            return payload
    # Preview is a UI read. Do not exists() the library (NAS timeout)
    # and do not feed #recycle path-component rows into grouping.
    # Cleanable count still follows PR 161 edition-safe law.
    groups = _find_duplicate_groups(db, skip_recycle=True)
    total_duplicates = _count_cleanable_duplicates(groups)
    truncated = len(groups) > _PREVIEW_GROUP_LIMIT
    shown = groups[:_PREVIEW_GROUP_LIMIT]
    if _edition_advice_enabled():
        for group in shown:
            preview = preview_group(db, group)
            group["edition_chip"] = preview["chip"]
            for extra in group.get("duplicates") or []:
                extra["edition_advice"] = preview["advice"][extra["path"]]

    # Check if there's an active undo manifest (from this or a previous run)
    active_manifest = _find_active_manifest()

    payload = {
        "stale_count": 0,
        "groups": shown,
        "total_groups": len(groups),
        "total_duplicates": total_duplicates,
        "truncated": truncated,
        "undo_available": active_manifest is not None,
    }
    post_version = library_revision(db, "rev_scanned", "rev_edition_advice")
    if version is not None and post_version == version:
        _PREVIEW_CACHE.set(
            cache_key,
            (version, {k: v for k, v in payload.items() if k != "undo_available"}),
        )
    return payload


@router.get("/duplicates/preview")
async def preview_duplicates(request: Request) -> dict:
    return await asyncio.to_thread(_preview_sync, request)


def _extra_paths_by_group(groups: list[dict]) -> tuple[set[str], dict[str, dict]]:
    keepers: set[str] = set()
    extras: dict[str, dict] = {}
    for group in groups:
        keepers.add(group["keeper"]["path"])
        for dup in group["duplicates"]:
            extras[dup["path"]] = group
    return keepers, extras


def _delete_targets(
    db: LibraryDB,
    groups: list[dict],
    selected_paths: list[str] | None,
) -> set[str]:
    """Resolve extras to move. Flag off / omitted body = all auto extras."""
    keepers, extras = _extra_paths_by_group(groups)
    if not _edition_advice_enabled() or selected_paths is None:
        return {
            dup["path"]
            for group in groups
            if group.get("status") != "uncertain"
            for dup in group["duplicates"]
        }
    posted = set(selected_paths) - keepers
    posted &= set(extras)
    advice_by_path = advice_for_posted(db, extras, posted)
    return resolve_delete_paths(
        selected_paths=posted, advice_by_path=advice_by_path, honor_uncheck=True
    )


def _clean_sync(selected_paths: list[str] | None = None, request: Request | None = None) -> dict:
    """Move duplicate files to staging and remove from DB."""
    if _index_for(request).writer_busy():
        raise HTTPException(status_code=409, detail="Library scan in progress")
    if _is_cleanup_running():
        raise HTTPException(status_code=409, detail="Cleanup already in progress")

    _acquire_lock()
    db = library_db()
    try:
        _cleanup_old_staging()

        reachable = _reachable_scan_dirs()
        stale_pruned = _prune_stale(db, reachable)
        groups = _find_duplicate_groups(db)
        targets = _delete_targets(db, groups, selected_paths)

        ts = int(time.time())
        staging = _staging_dir(ts)
        moved_files: list[dict[str, Any]] = []
        groups_touched: set[str] = set()

        for group in groups:
            for dup in group["duplicates"]:
                original_path = dup["path"]
                if original_path not in targets:
                    continue
                if not os.path.exists(original_path):
                    continue
                # Store full DB row before removal
                row = db.get(original_path)
                if not row:
                    continue
                staged_name = (
                    hashlib.md5(original_path.encode()).hexdigest()
                    + Path(original_path).suffix
                )
                staged_path = str(staging / staged_name)
                try:
                    shutil.move(original_path, staged_path)
                except OSError as exc:
                    logger.warning("Failed to stage %s: %s", original_path, exc)
                    continue
                moved_files.append({
                    "original": original_path,
                    "staged": staged_path,
                    "db_row": dict(row),
                })
                db.remove(original_path)
                groups_touched.add(group["key"])

        # Persist the manifest BEFORE committing the DB. A crash between the two
        # then leaves a recoverable staging dir (manifest on disk) instead of an
        # orphaned one that `_cleanup_old_staging` would delete.
        expires_at = time.time() + 300
        _write_manifest(staging, moved_files, expires_at)

        db.commit()

        if not _edition_advice_enabled() or selected_paths is None:
            groups_cleaned = len(
                [group for group in groups if group.get("status") != "uncertain"]
            )
        else:
            groups_cleaned = len(groups_touched)

        return {
            "stale_pruned": stale_pruned,
            "groups_cleaned": groups_cleaned,
            "duplicates_moved": len(moved_files),
            "undo_available": len(moved_files) > 0,
            "undo_expires_at": expires_at,
        }
    finally:
        _release_lock()


class CleanRequest(BaseModel):
    paths: list[str] | None = None


class ScoreRequest(BaseModel):
    group_key: str
    force: bool = False


class VerifyRequest(BaseModel):
    group_key: str | None = None
    paths: list[str] | None = None


def _verify_sync(
    group_key: str | None = None,
    paths: list[str] | None = None,
    request: Request | None = None,
) -> dict:
    if _index_for(request).writer_busy():
        raise HTTPException(status_code=409, detail="Library scan in progress")
    if _is_cleanup_running():
        raise HTTPException(status_code=409, detail="Cleanup already in progress")
    db = library_db()
    key, tracks = _resolve_verify_tracks(db, group_key=group_key, paths=paths)
    refreshed, match_by_path = _verify_group_tracks(db, tracks)
    groups = _groups_from_tracks(key, refreshed, match_by_path=match_by_path)
    if not groups:
        # Still return a single synthetic group so the UI can update badges.
        ranked = sorted(refreshed, key=_keeper_sort_key)
        groups = [
            _serialize_group(
                key,
                ranked[0],
                ranked[1:],
                "uncertain",
                match_by_path=match_by_path,
            )
        ]
    return {
        "group_key": key,
        "groups": groups,
        "matches": [
            {"path": path, "audio_match": match}
            for path, match in sorted(match_by_path.items())
        ],
    }


def _score_sync(group_key: str, force: bool = False, request: Request | None = None) -> dict:
    if _index_for(request).writer_busy():
        raise HTTPException(status_code=409, detail="Library scan in progress")
    db = library_db()
    groups = _find_duplicate_groups(db, skip_recycle=True)
    matched = [group for group in groups if group.get("key") == group_key]
    if not matched:
        raise HTTPException(status_code=404, detail="Duplicate group not found")
    member_paths = {matched[0]["keeper"]["path"]}
    for group in matched:
        member_paths.add(group["keeper"]["path"])
        for dup in group.get("duplicates") or []:
            member_paths.add(dup["path"])
    rows_by_path = db.get_many(list(member_paths))
    tracks = [row for path in member_paths if (row := rows_by_path.get(path))]
    refreshed, match_by_path = _verify_group_tracks(db, tracks, strict=False)
    if len(refreshed) < 2:
        # Soft verify could not resolve members; fall back to preview rows.
        refreshed = tracks
        ranked_fallback = sorted(tracks, key=_keeper_sort_key)
        keeper_fallback = ranked_fallback[0]
        match_by_path = {
            extra["path"]: compare_digests(keeper_fallback, extra)
            for extra in ranked_fallback[1:]
        }
    ranked = sorted(refreshed, key=_keeper_sort_key)
    keeper = ranked[0]
    extras = ranked[1:]
    # Rebuild status after digest verification so different audio stays uncertain.
    rebuilt = _groups_from_tracks(group_key, refreshed, match_by_path=match_by_path)
    if rebuilt:
        # Most cautious rebuilt status wins (uncertain > auto).
        status = (
            "uncertain"
            if any(g.get("status") == "uncertain" for g in rebuilt)
            else "auto"
        )
    else:
        status = matched[0].get("status")
    merged = {
        "key": group_key,
        "status": status,
        "keeper": _serialize_member(keeper),
        "duplicates": [
            _serialize_member(
                extra,
                audio_match=match_by_path.get(
                    extra["path"], compare_digests(keeper, extra)
                ),
            )
            for extra in extras
        ],
    }
    result = score_group(db, merged, force=force)
    result["status"] = status
    for pair in result.get("pairs") or []:
        path_b = pair.get("path_b")
        if path_b in match_by_path:
            pair["audio_match"] = match_by_path[path_b]
        else:
            extra_row = db.get(path_b) if path_b else None
            pair["audio_match"] = compare_digests(keeper, extra_row)
    return result


@router.post("/duplicates/verify")
async def verify_duplicates(req: VerifyRequest, request: Request) -> dict:
    return await asyncio.to_thread(_verify_sync, req.group_key, req.paths, request)


@router.post("/duplicates/score")
async def score_duplicates(req: ScoreRequest, request: Request) -> dict:
    if not _edition_advice_enabled():
        raise HTTPException(status_code=404, detail="Edition advice disabled")
    return await asyncio.to_thread(_score_sync, req.group_key, req.force, request)


@router.post("/duplicates/clean")
async def clean_duplicates(
    request: Request, req: CleanRequest | None = Body(default=None)  # noqa: B008
) -> dict:
    paths = None if req is None else req.paths
    return await asyncio.to_thread(_clean_sync, paths, request)


@router.post("/duplicates/undo")
def undo_cleanup() -> dict:
    """Restore files from the most recent cleanup (reads manifest from disk)."""
    manifest = _find_active_manifest()
    if not manifest:
        raise HTTPException(status_code=410, detail="No active undo — window expired or no cleanup found")
    if not manifest.get("moved_files"):
        raise HTTPException(status_code=404, detail="Nothing to undo")

    db = library_db()
    restored = 0
    failed = 0
    errors: list[str] = []

    for entry in manifest["moved_files"]:
        original_path = entry["original"]
        staged_path = entry["staged"]
        row = entry["db_row"]

        try:
            os.makedirs(os.path.dirname(original_path), exist_ok=True)
            shutil.move(staged_path, original_path)
            # Restore every column record() accepts. The manifest carries the
            # full DB row — a subset restore would silently drop identity,
            # digest, waveform, and file-stat state.
            db.record(
                path=row["path"],
                status=row.get("status"),
                isrc=row.get("isrc"),
                artist=row.get("artist"),
                title=row.get("title"),
                album=row.get("album"),
                album_artist=row.get("album_artist"),
                release_date=row.get("release_date"),
                track_number=row.get("track_number"),
                track_total=row.get("track_total"),
                disc_number=row.get("disc_number"),
                disc_total=row.get("disc_total"),
                musicbrainz_release_id=row.get("musicbrainz_release_id"),
                musicbrainz_release_group_id=row.get("musicbrainz_release_group_id"),
                provider_namespace=row.get("provider_namespace"),
                provider_album_id=row.get("provider_album_id"),
                barcode=row.get("barcode"),
                duration=row.get("duration"),
                quality=row.get("quality"),
                fmt=row.get("format"),
                codec=row.get("codec"),
                metadata_complete=row.get("metadata_complete"),
                metadata_source=row.get("metadata_source"),
                genre=row.get("genre"),
                waveform=row.get("waveform"),
                waveform_hires=row.get("waveform_hires"),
                art_available=row.get("art_available"),
                audio_digest=row.get("audio_digest"),
                audio_digest_kind=row.get("audio_digest_kind"),
                file_size=row.get("file_size"),
                file_mtime=row.get("file_mtime"),
                file_inode=row.get("file_inode"),
                file_device=row.get("file_device"),
            )
            restored += 1
        except Exception:
            failed += 1
            logger.exception("Failed to restore %s", original_path)
            errors.append(f"{original_path}: restore failed")

    db.commit()

    # Remove the staging dir only when every file made it back. Otherwise the
    # staged copies are the only remaining copy of the failed restores — keep
    # them (and refresh the manifest window) so the undo can be retried.
    staging_path = manifest.get("staging_path")
    if staging_path and failed == 0:
        shutil.rmtree(staging_path, ignore_errors=True)
    elif staging_path and failed > 0:
        _write_manifest(Path(staging_path), manifest["moved_files"], time.time() + 300)

    return {"restored": restored, "failed": failed, "errors": errors}
