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
import re
import sqlite3
import threading
import time
from base64 import b64decode
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query
from mutagen import File as MutagenFile
from pydantic import BaseModel

from tidal_dl.config import Settings
from tidal_dl.helper.library_db import LibraryDB, is_sqlite_lock_error
from tidal_dl.helper.library_db.utils import (
    _album_track_key,
    _album_track_preference,
    canonical_library_path,
    library_path_forms,
    local_quality_label,
    prefer_listed_spelling,
    sqlite_int64,
)
from tidal_dl.helper.library_scanner import (
    drop_skipped_scan_paths,
    drop_stale_library_rows,
    is_skipped_scan_dir,
    path_has_skipped_scan_dir,
    purge_skipped_library_rows,
    visible_scanned_path_sql,
)
from tidal_dl.helper.path import path_config_base

logger = logging.getLogger("music-dl.library")

router = APIRouter()

_AUDIO_EXTENSIONS = {".flac", ".mp3", ".m4a", ".ogg", ".wav", ".aac"}
_COVER_NAMES = [
    "cover.jpg", "cover.png", "folder.jpg", "folder.png",
    "front.jpg", "front.png", "album.jpg", "album.png",
]
_NO_ART_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScL9"
    "9wAAAABJRU5ErkJggg=="
)

_GENRE_MAP = {
    "electronica/dance": "Electronic",
    "electronica": "Electronic",
    "electronic/dance": "Electronic",
    "hip-hop/rap": "Hip-Hop",
    "hip hop": "Hip-Hop",
    "r&b/soul": "R&B",
    "alternative rock": "Alt Rock",
    "alt-rock": "Alt Rock",
    "indie rock": "Alt Rock",
}


def _normalize_genre(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    g = raw.strip()
    return _GENRE_MAP.get(g.lower(), g)


_db: LibraryDB | None = None  # Compatibility alias for tests/debugging.
_db_opened_at: float = 0  # Compatibility alias for tests/debugging.
_DB_MAX_AGE = 300  # Force reconnect every 5 min to catch stale NAS handles
_stale_purge_key: tuple | None = None
_scan_lock = threading.Lock()
_scan_running = False
_scan_progress = {
    "scanned": 0,
    "total": 0,
    "done": True,
    "phase": "idle",
    "error": None,
}
_reconcile_running = False
_reconcile_last_at = 0.0
_reconcile_progress = {
    "migrated": 0,
    "indexed": 0,
    "missing": 0,
    "vanished": 0,
    "appeared": 0,
    "total": 0,
    "scanned": 0,
    "directory_moves": 0,
    "done": True,
    "phase": "idle",
    "error": None,
}
_playback_migration_cache: dict[str, str] = {}
_db_local = threading.local()
_db_generation = 0
_db_generation_lock = threading.Lock()
_musicbrainz_rate_lock = threading.Lock()
_album_enrichment_lock = threading.Lock()


def _close_thread_db() -> None:
    db = getattr(_db_local, "db", None)
    if db is not None:
        try:
            db.close()
        except Exception:  # noqa: BLE001, S110
            pass
    _db_local.db = None
    _db_local.opened_at = 0.0
    _db_local.generation = -1


def _invalidate_db_cache() -> None:
    global _db, _db_opened_at, _db_generation
    _close_thread_db()
    _db = None
    _db_opened_at = 0
    with _db_generation_lock:
        _db_generation += 1


def _get_db() -> LibraryDB:
    global _db, _db_opened_at
    now = time.time()
    db_path = Path(path_config_base()) / "library.db"
    db = getattr(_db_local, "db", None)
    opened_at = getattr(_db_local, "opened_at", 0.0)
    generation = getattr(_db_local, "generation", -1)

    if db is not None:
        expired = (now - opened_at) > _DB_MAX_AGE
        stale_generation = generation != _db_generation
        stale_path = db._path != db_path
        if expired or stale_generation or stale_path:
            _close_thread_db()
            db = None

    if db is None:
        db = LibraryDB(db_path)
        db.open()
        _db_local.db = db
        _db_local.opened_at = now
        _db_local.generation = _db_generation
    else:
        # Validate the connection is still alive (NAS mounts can drop)
        try:
            db._conn.execute("SELECT 1")
        except Exception:  # noqa: BLE001
            _close_thread_db()
            db = LibraryDB(db_path)
            db.open()
            _db_local.db = db
            _db_local.opened_at = now
            _db_local.generation = _db_generation

    purge_skipped_library_rows(db)
    _db = db
    _db_opened_at = getattr(_db_local, "opened_at", now)
    return db


_real_get_db = _get_db


def _configured_music_roots() -> list[Path]:
    """Configured download + scan roots, even if a volume is currently unmounted."""
    settings = Settings()
    roots: list[Path] = []
    seen: set[str] = set()
    raw_scan = settings.data.scan_paths or ""
    for raw in (settings.data.download_base_path, *raw_scan.split(",")):
        text = (raw or "").strip()
        if not text:
            continue
        path = Path(text).expanduser()
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        roots.append(path)
    return roots


def _purge_stale_library_rows(db: LibraryDB) -> None:
    """Drop leftover out-of-root indexer rows once per DB path + roots."""
    global _stale_purge_key
    roots = _configured_music_roots()
    key = (str(db._path), tuple(str(root) for root in roots))
    if _stale_purge_key == key:
        return
    try:
        drop_stale_library_rows(db, roots)
    except OSError:
        return
    _stale_purge_key = key


def _library_db() -> LibraryDB:
    """Open the library DB and drop leftover out-of-root rows first."""
    db = _get_db()
    # Tests replace _get_db with a fixture lambda; don't rewrite those rows.
    if _get_db is not _real_get_db:
        return db
    _purge_stale_library_rows(db)
    return db


def get_download_path() -> str:
    settings = Settings()
    return settings.data.download_base_path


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
    normalized = os.path.normpath(lowered)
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
        root_norm = os.path.normpath(str(root).replace("\\", "/"))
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
        row = _get_db().get(path)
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


def playback_resolved_path(path: str) -> str | None:
    """Return a cached post-reconcile path for playback retries."""
    nfc, nfd = library_path_forms(path)
    with _scan_lock:
        for key in (path, nfc, nfd):
            hit = _playback_migration_cache.get(key)
            if hit is not None:
                return hit
        return None


def _remember_playback_migrations(migrations: list[tuple[str, str]]) -> None:
    with _scan_lock:
        for old_path, new_path in migrations:
            nfc, nfd = library_path_forms(old_path)
            for key in dict.fromkeys((old_path, nfc, nfd)):
                _playback_migration_cache[key] = new_path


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

    db = LibraryDB(Path(path_config_base()) / "library.db")
    try:
        db.open()
        healed = heal_artist_album_layout_path(db, stored, exists=exists)
    except sqlite3.OperationalError as exc:
        if not is_sqlite_lock_error(exc):
            raise
        logger.warning("playback layout heal skipped; library db locked for %s", stored)
        _remember_locked_layout_migration(path, stored, exists)
        return None
    finally:
        db.close()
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
    return request_path_reconcile(force=False)


def _codec_family(info: object | None) -> str:
    if info is None:
        return "unknown"
    codec = " ".join(
        str(value).casefold()
        for value in (
            getattr(info, "codec", None),
            getattr(info, "codec_description", None),
        )
        if value
    )
    for family, markers in (
        ("flac", ("flac",)),
        ("alac", ("alac", "apple lossless")),
        ("aac", ("aac", "mp4a")),
        ("mp3", ("mp3", "mpeg layer iii", "mpeg-1 layer 3")),
        ("opus", ("opus",)),
        ("vorbis", ("vorbis",)),
        ("pcm", ("pcm", "wave")),
    ):
        if any(marker in codec for marker in markers):
            return family
    return "unknown"


def _native_codec_from_extension(file_path: Path) -> str | None:
    return {
        ".flac": "flac",
        ".mp3": "mp3",
        ".aac": "aac",
        ".ogg": "ogg",
        ".wav": "pcm",
    }.get(file_path.suffix.casefold())


_GENERIC_TRACK = re.compile(r"^track\s*\d+$", re.IGNORECASE)


def _meaningful(value: str | None, unknown: str) -> bool:
    cleaned = (value or "").strip()
    return bool(cleaned and cleaned.casefold() != unknown.casefold())


def _meaningful_title(value: str | None) -> bool:
    cleaned = (value or "").strip()
    return bool(cleaned and not _GENERIC_TRACK.fullmatch(cleaned))


def _structured_path_metadata(file_path: Path, scan_dirs: list[Path]) -> tuple[str, str] | None:
    if path_has_skipped_scan_dir(file_path):
        return None
    resolved_file = file_path.resolve(strict=False)
    roots = sorted(
        (root.resolve(strict=False) for root in scan_dirs),
        key=lambda root: len(root.parts),
        reverse=True,
    )
    for root in roots:
        try:
            relative = resolved_file.relative_to(root)
        except ValueError:
            continue
        if len(relative.parts) >= 3:
            artist = relative.parts[0].strip()
            album = relative.parts[-2].strip()
            if is_skipped_scan_dir(artist) or is_skipped_scan_dir(album):
                return None
            return artist, album
    return None


def _resolve_local_metadata(
    file_path: Path,
    scan_dirs: list[Path],
    *,
    title: str = "",
    artist: str = "",
    album: str = "",
) -> dict:
    structured = _structured_path_metadata(file_path, scan_dirs)
    path_artist, path_album = structured or ("", "")
    if is_skipped_scan_dir(path_artist):
        path_artist = ""
    if is_skipped_scan_dir(path_album):
        path_album = ""
    resolved_artist = artist.strip() if _meaningful(artist, "Unknown Artist") else path_artist
    resolved_artist = resolved_artist or "Unknown Artist"

    resolved_album = album.strip() if _meaningful(album, "Unknown Album") else path_album
    if path_artist and resolved_album == path_album:
        for separator in (" - ", " – ", " — "):
            prefix = path_artist + separator
            if resolved_album.casefold().startswith(prefix.casefold()):
                resolved_album = resolved_album[len(prefix):].strip()
                break
    resolved_album = resolved_album or "Unknown Album"

    filename_title = re.sub(r"^\d{1,3}[\s._-]+", "", file_path.stem).strip()
    if _meaningful_title(title):
        resolved_title = title.strip()
    elif _meaningful_title(filename_title):
        resolved_title = filename_title
    else:
        resolved_title = title.strip() or file_path.stem

    return {
        "name": resolved_title,
        "artist": resolved_artist,
        "album": resolved_album,
    }


def _tag_key_forms(name: object) -> set[str]:
    raw = str(name).casefold()
    collapsed = raw.replace(" ", "").replace("_", "")
    return {raw, collapsed} if collapsed else {raw}


def _raw_tag(tags: object, *names: str) -> object | None:
    if not tags or not hasattr(tags, "items"):
        return None
    wanted: set[str] = set()
    for name in names:
        wanted.update(_tag_key_forms(name))
    for key, value in tags.items():
        if _tag_key_forms(key) & wanted:
            return value
    return None


def _tag_scalar(value: object | None) -> str | None:
    if value is None:
        return None
    if hasattr(value, "text"):
        value = value.text
    if isinstance(value, (list, tuple)):
        if not value:
            return None
        value = value[0]
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    cleaned = str(value).strip()
    return cleaned or None


def _tag_join(value: object | None, *, sep: str = "; ") -> str | None:
    """Join multi-value tags so every album-artist credit is stored."""
    if value is None:
        return None
    if hasattr(value, "text"):
        value = value.text
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        seen: set[str] = set()
        for item in value:
            scalar = _tag_scalar(item)
            if scalar and scalar not in seen:
                parts.append(scalar)
                seen.add(scalar)
        return sep.join(parts) if parts else None
    return _tag_scalar(value)


def _tag_position(value: object | None, total: object | None = None) -> tuple[int | None, int | None]:
    if hasattr(value, "text"):
        value = value.text
    if isinstance(value, list) and value:
        value = value[0]
    if isinstance(value, tuple):
        first = value[0] if value else None
        second = value[1] if len(value) > 1 else None
    else:
        parts = (_tag_scalar(value) or "").split("/", 1)
        first = parts[0] or None
        second = parts[1] if len(parts) > 1 else None
    total_value = _tag_scalar(total) or second

    def positive_int(raw: object | None) -> int | None:
        try:
            number = int(str(raw))
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    return positive_int(first), positive_int(total_value)


def _extract_release_metadata(easy_tags: object, raw_tags: object) -> dict:
    """Normalize release identity fields from Vorbis, ID3, and MP4 tag shapes."""
    def value(*names: str) -> object | None:
        return _raw_tag(easy_tags, *names) or _raw_tag(raw_tags, *names)

    track_number, track_total = _tag_position(
        value("tracknumber", "TRCK", "trkn"),
        value("tracktotal", "totaltracks", "TRACKTOTAL"),
    )
    disc_number, disc_total = _tag_position(
        value("discnumber", "TPOS", "disk"),
        value("disctotal", "totaldiscs", "DISCTOTAL"),
    )
    tidal_album_id = _tag_scalar(value(
        "tidal_album_id",
        "TXXX:TIDAL_ALBUM_ID",
        "----:com.apple.iTunes:TIDAL_ALBUM_ID",
    ))
    provider_namespace = _tag_scalar(value("provider_namespace", "PROVIDER_NAMESPACE"))
    provider_album_id = _tag_scalar(value("provider_album_id", "PROVIDER_ALBUM_ID"))
    if tidal_album_id:
        provider_namespace = "tidal"
        provider_album_id = tidal_album_id

    return {
        "album_artist": _tag_join(value(
            "albumartist",
            "ALBUMARTIST",
            "ALBUM ARTIST",
            "album artist",
            "album_artist",
            "ALBUM_ARTIST",
            "TPE2",
            "aART",
        )),
        "release_date": _tag_scalar(value("date", "DATE", "TDRC", "\xa9day")),
        "track_number": track_number,
        "track_total": track_total,
        "disc_number": disc_number,
        "disc_total": disc_total,
        "musicbrainz_release_id": _tag_scalar(value(
            "musicbrainz_albumid",
            "MUSICBRAINZ_ALBUMID",
            "TXXX:MusicBrainz Album Id",
            "----:com.apple.iTunes:MusicBrainz Album Id",
        )),
        "musicbrainz_release_group_id": _tag_scalar(value(
            "musicbrainz_releasegroupid",
            "MUSICBRAINZ_RELEASEGROUPID",
            "TXXX:MusicBrainz Release Group Id",
            "----:com.apple.iTunes:MusicBrainz Release Group Id",
        )),
        "provider_namespace": provider_namespace,
        "provider_album_id": provider_album_id,
        "barcode": _tag_scalar(value(
            "barcode", "upc", "ean", "TXXX:BARCODE", "TXXX:UPC", "TXXX:EAN",
            "----:com.apple.iTunes:BARCODE", "----:com.apple.iTunes:UPC",
            "----:com.apple.iTunes:EAN",
        )),
    }


def _read_metadata(file_path: Path, scan_dirs: list[Path] | None = None) -> dict | None:
    try:
        # easy=True gives uniform tag keys across ID3, MP4, Vorbis, etc.
        audio = MutagenFile(file_path, easy=True)
        if audio is None:
            return None

        def _tag(key: str, fallback: str = "") -> str:
            val = audio.get(key)
            if val and isinstance(val, list):
                return str(val[0])
            return str(val) if val else fallback

        # ISRC and release identities may require raw MP4 or ID3 tags.
        raw = MutagenFile(file_path)
        isrc = _tag("isrc")
        if not isrc and raw and raw.tags:
                # MP4: stored as freeform atom or direct key
                for key in ("isrc", "----:com.apple.iTunes:isrc", "TSRC"):
                    val = raw.tags.get(key)
                    if val:
                        if isinstance(val, list):
                            isrc = str(val[0])
                        else:
                            isrc = str(val)
                        break

        release_metadata = _extract_release_metadata(audio, raw.tags if raw else {})

        resolved = _resolve_local_metadata(
            file_path,
            scan_dirs or [],
            title=_tag("title"),
            artist=_tag("artist"),
            album=_tag("album"),
        )
        codec = _codec_family(audio.info)
        if codec == "unknown":
            codec = _native_codec_from_extension(file_path) or "unknown"

        fmt = file_path.suffix[1:].upper()
        quality = fmt
        if audio.info and getattr(audio.info, "bits_per_sample", None):
            quality = f"{audio.info.sample_rate}Hz/{audio.info.bits_per_sample}bit"
        quality = local_quality_label(quality, fmt, codec)

        return {
            "path": str(file_path),
            **resolved,
            **release_metadata,
            "duration": round(audio.info.length) if audio.info else 0,
            "isrc": isrc,
            "genre": _normalize_genre(_tag("genre")),
            "quality": quality,
            "format": fmt,
            "codec": codec,
            "metadata_complete": True,
            "is_local": True,
        }
    except Exception:  # noqa: BLE001
        return None


def _has_local_art(file_path: Path) -> bool:
    """Return whether an audio file has embedded or sibling cover art."""
    try:
        audio = MutagenFile(str(file_path))
        if audio is not None:
            if hasattr(audio, "pictures") and audio.pictures:
                return True
            tags = audio.tags or {}
            if any(str(key).startswith("APIC") for key in tags):
                return True
            if tags.get("covr"):
                return True
    except Exception:  # noqa: BLE001, S110
        pass
    return any((file_path.parent / name).is_file() for name in _COVER_NAMES)


def _read_local_art_bytes(file_path: Path) -> tuple[bytes | None, str]:
    """Read embedded or sibling artwork without mutating the audio file."""
    try:
        audio = MutagenFile(str(file_path))
        if audio is not None:
            if hasattr(audio, "pictures") and audio.pictures:
                picture = audio.pictures[0]
                return picture.data, picture.mime or "image/jpeg"
            tags = audio.tags or {}
            for key in tags:
                if str(key).startswith("APIC"):
                    picture = tags[key]
                    return picture.data, picture.mime or "image/jpeg"
            if tags.get("covr"):
                return bytes(tags["covr"][0]), "image/jpeg"
    except Exception:  # noqa: BLE001, S110
        pass
    for name in _COVER_NAMES:
        image_path = file_path.parent / name
        if image_path.is_file():
            try:
                return image_path.read_bytes(), "image/png" if name.endswith(".png") else "image/jpeg"
            except OSError:
                return None, "image/jpeg"
    return None, "image/jpeg"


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
        db = _get_db()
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


def _surface_cover_url(path: str | None, art_available: bool | int | None) -> str:
    if not path:
        return ""
    from tidal_dl.helper.library_reconcile import artist_album_layout_candidate

    if not artist_album_layout_candidate(path):
        return _local_cover_url(path, art_available)
    presented, playable = _present_library_path({"path": path, "art_available": art_available})
    if not playable:
        return ""
    return _local_cover_url(presented.get("path"), presented.get("art_available", art_available))


def _db_row_to_track(row: dict) -> dict:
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


def _assessment_payload(assessment, titles: dict[str, str]) -> dict:
    return {
        "left_signature": assessment.left_signature,
        "right_signature": assessment.right_signature,
        "left_title": titles.get(assessment.left_signature, ""),
        "right_title": titles.get(assessment.right_signature, ""),
        "score": assessment.score,
        "outcome": assessment.outcome,
        "family_scores": assessment.family_scores,
        "diversity_bonus": assessment.diversity_bonus,
        "coverage": assessment.coverage,
        "evidence": [
            {
                "code": item.code,
                "family": item.family,
                "points": item.points,
                "sources": sorted(item.sources),
                "explanation": item.explanation,
            }
            for item in assessment.evidence
        ],
        "vetoes": [
            {"code": veto.code, "explanation": veto.explanation}
            for veto in assessment.vetoes
        ],
        "contradictions": assessment.contradictions,
        "user_decision": assessment.user_decision,
        "user_decision_superseded": assessment.user_decision_superseded,
    }


def _stored_assessment_payload(stored: dict, titles: dict[str, str]) -> dict:
    evidence = stored.get("evidence") or []
    caps = {"identity": 100, "recording": 55, "metadata": 25, "catalog": 20, "weak": 5}
    family_scores = {
        family: min(
            cap,
            sum(int(item.get("points") or 0) for item in evidence if item.get("family") == family),
        )
        for family, cap in caps.items()
    }
    sources = {
        source
        for item in evidence
        if item.get("family") != "weak" and int(item.get("points") or 0) > 0
        for source in item.get("sources") or []
        if source != "filesystem"
    }
    vetoes = stored.get("vetoes") or []
    user_decision = stored.get("user_decision")
    return {
        "left_signature": stored["left_signature"],
        "right_signature": stored["right_signature"],
        "left_title": titles.get(stored["left_signature"], ""),
        "right_title": titles.get(stored["right_signature"], ""),
        "score": stored["score"],
        "outcome": stored["outcome"],
        "family_scores": family_scores,
        "diversity_bonus": min(15, max(0, len(sources) - 1) * 5),
        "coverage": 0.0,
        "evidence": evidence,
        "vetoes": vetoes,
        "contradictions": stored.get("contradictions") or [],
        "user_decision": user_decision,
        "user_decision_superseded": bool(vetoes and user_decision == "group_together"),
    }


def _stamped_album_cards(db: LibraryDB) -> list[dict]:
    """Gallery cards from stamped release ids plus stored assessments."""
    from tidal_dl.helper.album_grouping import release_id_for_signatures

    cards = db.stamped_album_gallery()
    by_id = {card["id"]: card for card in cards}
    titles: dict[str, str] = {}
    attached: dict[str, list[dict]] = defaultdict(list)
    stored_by_card: dict[str, list[dict]] = defaultdict(list)
    pending: list[tuple[dict, str, str, str]] = []
    for stored in db.list_grouping_assessments():
        left = stored["left_signature"]
        right = stored["right_signature"]
        left_id = release_id_for_signatures((left,))
        right_id = release_id_for_signatures((right,))
        combined_id = release_id_for_signatures((left, right))
        if left_id in by_id and len(by_id[left_id]["members"]) == 1:
            titles[left] = by_id[left_id]["members"][0]
        if right_id in by_id and len(by_id[right_id]["members"]) == 1:
            titles[right] = by_id[right_id]["members"][0]
        pending.append((stored, left_id, right_id, combined_id))
    for stored, left_id, right_id, combined_id in pending:
        payload = _stored_assessment_payload(stored, titles)
        for card_id in (left_id, right_id, combined_id):
            if card_id in by_id:
                attached[card_id].append(payload)
                stored_by_card[card_id].append(stored)
    result = []
    for card in cards:
        members = card["members"]
        matching = stored_by_card.get(card["id"], [])
        name = members[0] if len(members) == 1 else min(members, key=str.casefold)
        for stored in matching:
            title = stored.get("canonical_title")
            if title in members:
                name = title
                break
        assessments = attached.get(card["id"], [])
        result.append({
            "id": card["id"],
            "name": name,
            "artist": card["artist"],
            "track_count": card["track_count"],
            "cover_path": card["cover_path"],
            "cover_art_available": card["cover_art_available"],
            "best_quality": card.get("best_quality") or "",
            "members": members,
            "possible_duplicate": any(
                item["outcome"] == "review" or item["user_decision_superseded"]
                for item in assessments
            ),
            "assessments": assessments,
        })
    return sorted(result, key=lambda card: (card["name"].casefold(), card["artist"].casefold()))


def _gallery_album_cards(db: LibraryDB) -> list[dict]:
    """Full gallery: stamps when complete, otherwise one regroup that writes them."""
    if db.release_stamps_complete():
        return _stamped_album_cards(db)
    return _album_cards(db)


def _catalog_source_eligible(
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


def _musicbrainz_json(
    url: str,
    *,
    request_get=None,
    clock=time.monotonic,
    sleeper=time.sleep,
) -> dict:
    import requests

    request_get = request_get or requests.get
    with _musicbrainz_rate_lock:
        now = clock()
        wait = max(0.0, float(getattr(_musicbrainz_json, "_last_request", 0.0)) + 1.0 - now)
        if wait:
            sleeper(wait)
        response = request_get(
            url,
            headers={"User-Agent": "music-dl/1.7.2 (https://github.com/alfdav/music-dl)"},
            timeout=10,
        )
        _musicbrainz_json._last_request = clock()
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise TypeError("MusicBrainz returned malformed JSON")
    return payload


_musicbrainz_json._last_request = 0.0


def _catalog_group_matches(group, album_artist: str, track_titles: list[str]) -> bool:
    from tidal_dl.helper.album_grouping import normalize_text

    if not group.album_artist or group.album_artist != normalize_text(album_artist):
        return False
    source_titles = Counter(normalize_text(title) for title in track_titles if normalize_text(title))
    matches = 0
    for slot in group.slots:
        title = slot.key[1]
        if source_titles[title] > 0:
            source_titles[title] -= 1
            matches += 1
    required = min(3, len(group.slots))
    return bool(group.slots) and matches >= required and matches / len(group.slots) >= 0.9


def _tidal_catalog_lookup(left, right, session) -> dict:
    from tidalapi.album import Album

    result = session.search(f"{left.album_artist} {left.title}", models=[Album], limit=10)
    albums = result.get("albums", result) if isinstance(result, dict) else result
    for album in albums or []:
        artist = getattr(getattr(album, "artist", None), "name", "")
        tracks = album.tracks() if hasattr(album, "tracks") else []
        titles = [str(getattr(track, "name", "")) for track in tracks or []]
        if _catalog_group_matches(left, artist, titles) and _catalog_group_matches(right, artist, titles):
            return {
                "status": "matched",
                "same_release": True,
                "release_id": str(getattr(album, "id", "")),
                "title": str(getattr(album, "name", "") or getattr(album, "title", "")),
            }
    return {"status": "no_match", "same_release": False}


def _musicbrainz_catalog_lookup(left, right) -> dict:
    query = urlencode({
        "query": f'artist:"{left.album_artist}" AND release:"{left.title}"',
        "fmt": "json",
        "limit": 3,
    })
    search = _musicbrainz_json("https://musicbrainz.org/ws/2/release/?" + query)
    for release in search.get("releases", [])[:3]:
        release_id = release.get("id")
        if not release_id:
            continue
        detail = _musicbrainz_json(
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
        if _catalog_group_matches(left, artist, titles) and _catalog_group_matches(right, artist, titles):
            return {
                "status": "matched",
                "same_release": True,
                "release_id": str(release_id),
                "title": str(detail.get("title") or release.get("title") or ""),
            }
    return {"status": "no_match", "same_release": False}


def _album_cards(
    db: LibraryDB,
    rows: list[dict] | None = None,
    *,
    include_artwork: bool = False,
) -> list[dict]:
    """Build current release cards from cached rows without network access."""
    from tidal_dl.helper.album_grouping import (
        accepted_components,
        assess_pair,
        base_title,
        build_local_album_groups,
        canonical_title,
        card_id,
        find_candidates,
    )

    tracks = db.all_tracks() if rows is None else list(rows)
    groups = build_local_album_groups(tracks)
    titles = {group.signature: group.title for group in groups}
    assessments = {}
    stored_rows = {}
    pending_saves: list[tuple] = []
    for left, right in find_candidates(groups):
        stored = db.get_grouping_assessment(left.signature, right.signature)
        stored_rows[frozenset({left.signature, right.signature})] = stored
        cached_artwork = bool(stored and any(
            item.get("code") == "artwork" for item in stored.get("evidence", [])
        ))
        artwork_digests = None
        if include_artwork:
            from tidal_dl.helper.album_grouping import weak_evidence_sets

            artwork_digests = (
                set(weak_evidence_sets(left.rows, lambda path: _read_local_art_bytes(Path(path))[0])[0]),
                set(weak_evidence_sets(right.rows, lambda path: _read_local_art_bytes(Path(path))[0])[0]),
            )
        elif cached_artwork:
            artwork_digests = ({"cached"}, {"cached"})
        assessment = assess_pair(
            left,
            right,
            user_decision=stored.get("user_decision") if stored else None,
            catalog_results=stored.get("catalog") if stored else None,
            artwork_digests=artwork_digests,
            directory_names=(
                {base_title(Path(row["path"]).parent.name) for row in left.rows},
                {base_title(Path(row["path"]).parent.name) for row in right.rows},
            ),
        )
        pair = frozenset({left.signature, right.signature})
        assessments[pair] = assessment
        payload = _assessment_payload(assessment, titles)
        pending_saves.append((left, right, assessment, stored, payload))
    components, clique_review = accepted_components(groups, assessments)
    cards: list[dict] = []
    stamp_cards: list[dict] = []
    for component in components:
        signatures = {group.signature for group in component}
        component_assessments = [
            assessment
            for pair, assessment in assessments.items()
            if pair & signatures
        ]
        selected_titles = [
            stored["canonical_title"]
            for pair, stored in stored_rows.items()
            if stored and stored.get("canonical_title") and pair <= signatures
        ]
        tracks = [row for group in component for row in group.rows]
        ordered = sorted(tracks, key=_album_track_preference)
        distinct: dict[tuple[str, str], dict] = {}
        for row in ordered:
            distinct.setdefault(_album_track_key(row), row)
        presented = sorted(distinct.values(), key=lambda row: (
            row.get("disc_number") or 0,
            row.get("track_number") or 0,
            row.get("path") or "",
        ))
        artists = {str(row.get("artist")) for row in tracks if row.get("artist")}
        cover = min(tracks, key=lambda row: (not bool(row.get("art_available")), row.get("path") or ""))
        possible_duplicate = bool(
            signatures & clique_review
            or any(assessment.outcome == "review" for assessment in component_assessments)
            or any(assessment.user_decision_superseded for assessment in component_assessments)
        )
        cards.append({
            "id": card_id(component),
            "name": canonical_title(component, user_titles=selected_titles),
            "artist": next(iter(artists)) if len(artists) == 1 else "Various Artists",
            "track_count": len(presented),
            "cover_path": cover.get("path"),
            "cover_art_available": cover.get("art_available"),
            "best_quality": max((str(row.get("quality") or "") for row in tracks), default=""),
            "members": sorted(group.title for group in component),
            "possible_duplicate": possible_duplicate,
            "assessments": [_assessment_payload(assessment, titles) for assessment in component_assessments],
            "tracks": presented,
            "recent_at": max((int(row.get("scanned_at") or 0) for row in tracks), default=0),
            "recent_source": "scan",
        })
        stamp_cards.append({"id": cards[-1]["id"], "tracks": tracks})
    if assessments or cards or rows is None:
        with db.write_transaction(immediate=True):
            if rows is None:
                db.clear_release_ids()
            for left, right, assessment, stored, payload in pending_saves:
                db.save_grouping_assessment(
                    left_signature=left.signature,
                    right_signature=right.signature,
                    score=assessment.score,
                    outcome=assessment.outcome,
                    evidence=payload["evidence"],
                    vetoes=payload["vetoes"],
                    contradictions=assessment.contradictions,
                    catalog=stored.get("catalog") if stored else None,
                )
            db.stamp_release_ids(stamp_cards)
    return sorted(cards, key=lambda card: (card["name"].casefold(), card["artist"].casefold()))


def _enrich_album_candidates(db: LibraryDB) -> None:
    """Run optional catalog work after scanning, never during rendering."""
    from tidal_dl.config import Tidal
    from tidal_dl.gui.api.settings import _local_auth_status
    from tidal_dl.helper.album_grouping import build_local_album_groups, find_candidates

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
            if _local_auth_status(tidal)["logged_in"] and _catalog_source_eligible(
                stored, "tidal", now=now, direct_identity=same_provider,
            ):
                sources.append((
                    "tidal",
                    lambda left=left, right=right, session=tidal.session: _tidal_catalog_lookup(left, right, session),
                ))
            if _catalog_source_eligible(
                stored, "musicbrainz", now=now, direct_identity=same_musicbrainz,
            ):
                sources.append((
                    "musicbrainz",
                    lambda left=left, right=right: _musicbrainz_catalog_lookup(left, right),
                ))

            for source, lookup in sources:
                attempted_at = time.time()
                result = _safe_catalog_lookup(lookup)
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
                    )
                updated = True
    finally:
        if updated:
            _album_cards(db)


def _safe_catalog_lookup(lookup: Callable[[], dict]) -> dict:
    try:
        return lookup()
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "error": type(exc).__name__}


def _background_album_enrichment() -> None:
    """Enrich the latest local assessments without extending scan busy state."""
    if not _album_enrichment_lock.acquire(blocking=False):
        return
    db = None
    try:
        db = LibraryDB(Path(path_config_base()) / "library.db")
        db.open()
        _album_cards(db, include_artwork=True)
        _enrich_album_candidates(db)
    finally:
        if db is not None:
            db.close()
        _invalidate_db_cache()
        _album_enrichment_lock.release()


def _schedule_album_enrichment() -> None:
    threading.Thread(target=_background_album_enrichment, daemon=True).start()


def _finish_album_scan(db: LibraryDB) -> None:
    """Release scan resources, then score and enrich off the scan thread."""
    db.close()
    _invalidate_db_cache()
    _schedule_album_enrichment()


def _new_scan_progress(**overrides) -> dict:
    progress = {
        "scanned": 0,
        "total": 0,
        "done": False,
        "phase": "preparing",
        "error": None,
    }
    progress.update(overrides)
    return progress


def _update_scan_progress(**overrides) -> None:
    global _scan_progress
    with _scan_lock:
        _scan_progress = {**_scan_progress, **overrides}


def _flush_scan_records(db: LibraryDB, records: list[dict]) -> None:
    """Write a short batch so FS work never sits in a writer txn."""
    _flush_record_batch(db, records)
    records.clear()


def _scan_directories() -> list[Path]:
    """Return all directories to scan: download_base_path + scan_paths."""
    settings = Settings()
    dirs: list[Path] = []
    dl = Path(settings.data.download_base_path).expanduser()
    if dl.is_dir():
        dirs.append(dl)
    if settings.data.scan_paths:
        for p in settings.data.scan_paths.split(","):
            p = p.strip()
            if p:
                expanded = Path(p).expanduser()
                if expanded.is_dir() and expanded not in dirs:
                    dirs.append(expanded)
    return dirs


def _file_identity_fields(file_path: Path, *, allowed_dirs: list[str]) -> dict:
    from tidal_dl.gui.security import validate_audio_path

    try:
        validated = validate_audio_path(str(file_path), allowed_dirs)
        if validated is None:
            return {}
        st = validated.stat()
        return {
            "file_size": st.st_size,
            "file_mtime": int(st.st_mtime),
            "file_inode": sqlite_int64(st.st_ino),
            "file_device": sqlite_int64(st.st_dev),
        }
    except OSError:
        return {}
    except (OverflowError, ValueError) as exc:
        print(f"[library] Skipping file: {type(exc).__name__}")
        return {}


def _backfill_file_identity(
    db: LibraryDB,
    disk_paths: set[str] | None,
    scan_dirs: list[Path],
    on_disk_by_key: dict[str, str] | None = None,
) -> int:
    """Stat live rows written before file identity existed.

    ``disk_paths`` limits the update to files the walk just saw. ``None`` is
    the signature fast path: stat each NULL row whose stored path is still a
    regular file. When ``on_disk_by_key`` is set, stat that walk spelling.
    The stored NFC key is not a path to open. One pass per legacy row.
    """
    assert db._conn
    rows = db._conn.execute(
        "SELECT path FROM scanned WHERE file_size IS NULL AND missing_since IS NULL"
    ).fetchall()
    db.commit()
    allowed = [str(directory) for directory in scan_dirs]
    listing = on_disk_by_key or {}
    updates: list[tuple] = []
    for row in rows:
        path = row["path"]
        key = canonical_library_path(path)
        if path_has_skipped_scan_dir(path):
            continue
        if disk_paths is not None and key not in disk_paths:
            continue
        actual = listing.get(key)
        try:
            if actual is None:
                if disk_paths is not None or not Path(path).is_file():
                    continue
                actual = path
            fields = _file_identity_fields(Path(actual), allowed_dirs=allowed)
        except (OSError, OverflowError, ValueError) as exc:
            print(f"[library] Skipping file: {type(exc).__name__}")
            continue
        if not fields or fields.get("file_size") is None:
            continue
        updates.append((
            fields["file_size"],
            fields["file_mtime"],
            fields["file_inode"],
            fields["file_device"],
            path,
        ))
    if not updates:
        return 0
    return db.backfill_file_identity(updates)


def _new_reconcile_progress(**overrides) -> dict:
    progress = {
        "migrated": 0,
        "indexed": 0,
        "missing": 0,
        "vanished": 0,
        "appeared": 0,
        "total": 0,
        "scanned": 0,
        "directory_moves": 0,
        "done": False,
        "phase": "preparing",
        "error": None,
    }
    progress.update(overrides)
    return progress


def _update_reconcile_progress(**overrides) -> None:
    global _reconcile_progress
    with _scan_lock:
        _reconcile_progress = {**_reconcile_progress, **overrides}


def _index_reconciled_file(db: LibraryDB, file_path: Path, identity, meta: dict | None) -> None:
    from tidal_dl.helper.waveform import extract_both, peaks_to_json

    payload = meta or {}
    waveform_json = None
    hires_json = None
    both = extract_both(file_path)
    if both:
        waveform_json = peaks_to_json(both[0])
        hires_json = peaks_to_json(both[1])
    db.record(
        str(file_path),
        status="tagged" if payload.get("isrc") else "needs_isrc",
        isrc=payload.get("isrc") or None,
        artist=payload.get("artist") or identity.artist,
        title=payload.get("name") or payload.get("title") or identity.title,
        album=payload.get("album") or identity.album,
        album_artist=payload.get("album_artist"),
        release_date=payload.get("release_date"),
        track_number=payload.get("track_number"),
        track_total=payload.get("track_total"),
        disc_number=payload.get("disc_number"),
        disc_total=payload.get("disc_total"),
        musicbrainz_release_id=payload.get("musicbrainz_release_id"),
        musicbrainz_release_group_id=payload.get("musicbrainz_release_group_id"),
        provider_namespace=payload.get("provider_namespace"),
        provider_album_id=payload.get("provider_album_id"),
        barcode=payload.get("barcode"),
        duration=payload.get("duration") if payload.get("duration") is not None else identity.duration,
        genre=payload.get("genre"),
        quality=payload.get("quality"),
        fmt=payload.get("format") or payload.get("fmt"),
        codec=payload.get("codec") or identity.codec or "unknown",
        metadata_complete=True,
        waveform=waveform_json,
        waveform_hires=hires_json,
        art_available=_has_local_art(file_path),
        file_size=identity.size,
        file_mtime=identity.mtime,
        file_inode=sqlite_int64(identity.inode),
        file_device=sqlite_int64(identity.device),
    )


def _path_reconciler(db: LibraryDB, scan_dirs: list[Path]):
    from tidal_dl.helper.library_reconcile import PathReconciler

    def read_metadata(file_path: Path) -> dict | None:
        return _read_metadata(file_path, scan_dirs)

    def index_file(file_path: Path, identity, meta: dict | None) -> None:
        _index_reconciled_file(db, file_path, identity, meta)

    return PathReconciler(
        db,
        scan_dirs,
        read_metadata=read_metadata,
        index_file=index_file,
    )


def _dir_signatures_unchanged(db: LibraryDB, scan_dirs: list[Path]) -> bool:
    """True when every walked directory matches its stored signature.

    A match still heals stored spellings from the listing this walk already
    produced. Unreadable roots fall through to the full scan.
    """
    rec = _path_reconciler(db, scan_dirs)
    current, unreadable = rec.walk_dirs()
    if unreadable:
        return False
    stored = db.dir_signatures()
    if not stored or set(stored) != set(current):
        return False
    if not all(stored[path] == info.signature for path, info in current.items()):
        return False
    rec._align_listed_files(current)
    return True


def _run_path_reconcile(db: LibraryDB, scan_dirs: list[Path], on_progress=None):
    """Heal moved/missing paths. Distinct from ``_reconcile_library_rows`` (metadata)."""
    from tidal_dl.helper.library_reconcile import PathReconcileResult

    if not scan_dirs:
        return PathReconcileResult(unchanged=True)
    return _path_reconciler(db, scan_dirs).reconcile(force=True, on_progress=on_progress)


def _migrate_moved_scan_paths(
    db: LibraryDB,
    known: set[str],
    disk_paths: set[str],
    scan_dirs: list[Path],
    skip_paths: set[str] | None = None,
    on_disk_by_key: dict[str, str] | None = None,
) -> set[str]:
    """Identity-migrate rows before the scan indexes new paths or prunes old ones.

    Returns the canonical old paths that moved, so a rescan does not count
    them as vanished when it applies the mass-prune guard. Stats and metadata
    use the walk spelling from ``on_disk_by_key``.
    """
    from tidal_dl.helper.library_reconcile import (
        FileIdentity,
        apply_path_migrations,
        identity_from_stat,
        plan_path_reconcile,
    )

    blocked = skip_paths or set()
    stale = [
        path for path in known - disk_paths
        if not path_has_skipped_scan_dir(path) and not _under_any_dir(path, blocked)
    ]
    appeared_paths = disk_paths - known
    if not stale or not appeared_paths:
        return set()

    vanished: list[FileIdentity] = []
    for path in stale:
        row = db.get(path)
        if row:
            vanished.append(FileIdentity(
                path=row["path"],
                size=row.get("file_size"),
                mtime=row.get("file_mtime"),
                inode=sqlite_int64(row.get("file_inode")),
                device=sqlite_int64(row.get("file_device")),
                duration=row.get("duration"),
                codec=row.get("codec"),
                title=row.get("title"),
                artist=row.get("artist"),
                album=row.get("album"),
                isrc=row.get("isrc"),
            ))

    listing = on_disk_by_key or {}
    appeared = []
    appeared_by_path: dict[str, FileIdentity] = {}
    for path in appeared_paths:
        file_path = Path(listing.get(path, path))
        try:
            st = file_path.stat()
            meta = _read_metadata(file_path, scan_dirs)
            identity = identity_from_stat(file_path, st, meta)
        except OSError:
            continue
        except (OverflowError, ValueError) as exc:
            print(f"[library] Skipping file: {type(exc).__name__}")
            continue
        appeared.append(identity)
        appeared_by_path[identity.path] = identity

    plan = plan_path_reconcile(vanished, appeared)
    if not plan.migrations:
        return set()
    kept, _failed = apply_path_migrations(
        db,
        plan.migrations,
        appeared_by_path,
        directory_moves=plan.directory_moves,
    )
    _remember_playback_migrations(kept)
    return {canonical_library_path(old) for old, _new in kept}


def request_path_reconcile(*, force: bool = False) -> dict:
    """Debounced incremental path heal. Never runs two jobs concurrently."""
    global _reconcile_running, _reconcile_progress
    now = time.time()
    with _scan_lock:
        if _scan_running or _reconcile_running:
            return {"status": "already_running", **_reconcile_progress}
        if not force and _reconcile_last_at and (now - _reconcile_last_at) < 60:
            return {"status": "debounced", **_reconcile_progress}
        _reconcile_running = True
        _reconcile_progress = _new_reconcile_progress(phase="preparing")

    thread = threading.Thread(target=_background_path_reconcile, daemon=True)
    thread.start()
    return {"status": "started"}


_UNREADABLE_ROOT_ERROR = "Library folder is not readable — library kept"


def _unreadable_roots(scan_dirs: list[Path], unreadable: Iterable[str]) -> list[Path]:
    """Configured roots that exist but could not be listed."""
    from tidal_dl.helper.library_reconcile import canon_path

    bad = {canon_path(path) for path in unreadable}
    return [root for root in scan_dirs if canon_path(root) in bad]


def _under_any_dir(path: str, directories: set[str]) -> bool:
    """True when *path* is one of *directories* or a file inside one.

    Both sides are canonicalised, so ``Album 10`` is not inside ``Album 1``
    and a Windows backslash listing matches a slash row.
    """
    from tidal_dl.helper.library_reconcile import _is_under

    if not path or not directories:
        return False
    return _is_under(path, directories)


def _scan_root_unlistable(root: Path) -> bool:
    """True when a configured directory cannot be listed.

    Same failure ``os.walk`` reports through ``onerror`` and ``walk_dirs``
    records as an unreadable root: ``stat`` or ``scandir`` raises ``OSError``.
    """
    actual = os.path.normpath(os.fspath(root))
    try:
        os.stat(actual)
        with os.scandir(actual):
            return False
    except OSError:
        return True


def _background_path_reconcile() -> None:
    global _reconcile_running, _reconcile_last_at
    db = None
    _update_reconcile_progress(phase="walking")
    try:
        scan_dirs = _scan_directories()
        # Before any reconcile write. One unlistable root used to migrate and
        # backfill the readable roots, then report that the reconcile was skipped.
        if any(_scan_root_unlistable(root) for root in scan_dirs):
            print("[library] Library folder is not readable — skipping reconcile to preserve cache")
            _update_reconcile_progress(phase="error", done=True, error=_UNREADABLE_ROOT_ERROR)
            _reconcile_last_at = time.time()
            return
        db = LibraryDB(Path(path_config_base()) / "library.db")
        db.open()
        if scan_dirs:
            _migrate_volume_prefixes(db, scan_dirs)
        result = _run_path_reconcile(db, scan_dirs, on_progress=_update_reconcile_progress)
        # Backstop only. reconcile() returns before writing when a configured
        # root is unlistable, so this cannot follow a partial update.
        unreadable_roots = _unreadable_roots(scan_dirs, result.skipped_dirs)
        if not result.unchanged:
            dropped = drop_skipped_scan_paths(db)
            if dropped:
                print(f"[library] Dropped {dropped} rows under skipped directories")
        if unreadable_roots:
            print("[library] Library folder is not readable — skipping reconcile to preserve cache")
        _update_reconcile_progress(
            phase="error" if unreadable_roots else "done",
            done=True,
            migrated=len(result.migrations),
            indexed=len(result.indexed),
            missing=len(result.marked_missing),
            directory_moves=len(result.directory_moves),
            error=_UNREADABLE_ROOT_ERROR if unreadable_roots else None,
        )
        _remember_playback_migrations(result.migrations)
        if not result.unchanged:
            _finish_album_scan(db)
            db = None
        else:
            db.close()
            db = None
        _reconcile_last_at = time.time()
    except Exception as exc:  # noqa: BLE001
        print(f"[library] Path reconcile failed: {exc}")
        _update_reconcile_progress(phase="error", done=True, error=str(exc))
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001, S110
                pass
        with _scan_lock:
            _reconcile_running = False


def _backup_library_db(db_path: Path) -> Path:
    """Create a consistent rolling SQLite backup, including committed WAL pages."""
    backup_path = Path(str(db_path) + ".bak")
    if not db_path.is_file():
        return backup_path

    source = sqlite3.connect(str(db_path))
    try:
        source.execute("PRAGMA busy_timeout=5000")
        target = sqlite3.connect(str(backup_path))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return backup_path


def _stored_under_prefix(path: str, prefix: str) -> bool:
    """True when *path* is under *prefix* in NFC, whatever spelling is stored."""
    path_key = canonical_library_path(path)
    prefix_key = canonical_library_path(prefix)
    return path_key.startswith((prefix_key + os.sep, prefix_key + "/"))


def _align_scan_spellings(
    db: LibraryDB,
    on_disk_by_key: dict[str, str],
    scan_dirs: list[Path],
) -> None:
    """Retarget rows onto the walk path and stat that path for empty identity."""
    if not on_disk_by_key:
        return
    rows = [
        (row["path"], row.get("file_size"), row.get("file_inode"))
        for row in db.identity_rows()
    ]
    db.commit()
    allowed = [str(directory) for directory in scan_dirs]
    identities: dict[str, dict] = {}
    needs = False
    for path, file_size, file_inode in rows:
        actual = on_disk_by_key.get(canonical_library_path(path))
        if actual is None:
            continue
        if path == actual and file_size is not None and file_inode is not None:
            continue
        needs = True
        try:
            identities[actual] = _file_identity_fields(Path(actual), allowed_dirs=allowed)
        except OSError:
            identities[actual] = {}
    if needs:
        db.align_stored_paths(on_disk_by_key, identities, canonical_library_path)


def _identityless_keys(db: LibraryDB) -> set[str]:
    """Rows stored before the identity columns existed.

    ``_align_scan_spellings`` stamps size/mtime on those rows, after which a
    rescan would see a matching identity and skip the file forever. Capture
    them before that happens so the selective rescan still re-tags them once.
    """
    db.commit()
    return {
        canonical_library_path(row["path"])
        for row in db.identity_rows()
        if row.get("file_size") is None or row.get("file_mtime") is None
    }


def _paths_changed_since_scan(
    db: LibraryDB,
    path_keys: set[str],
    on_disk_by_key: dict[str, str],
    legacy_keys: set[str] | None = None,
) -> set[str]:
    """Rescan: re-read only files whose stored identity no longer matches disk.

    ``rescan=true`` used to treat every file as new, re-tagging and fully
    decoding the library through ffmpeg over the network. One stat per known
    file is enough to tell a changed file from an untouched one.
    """
    if not path_keys:
        return set()
    legacy = legacy_keys or set()
    stored = {
        canonical_library_path(row["path"]): row
        for row in db.identity_rows()
    }
    db.commit()
    changed: set[str] = set()
    for key in path_keys:
        row = stored.get(key)
        if row is None or row.get("missing_since") is not None:
            changed.add(key)
            continue
        if key in legacy:
            # Identity was stamped during this scan's spelling alignment; the
            # row was still identity-less when the scan began.
            changed.add(key)
            continue
        size, mtime = row.get("file_size"), row.get("file_mtime")
        if size is None or mtime is None:
            # Legacy row: re-read so identity gets written.
            changed.add(key)
            continue
        try:
            current = os.stat(on_disk_by_key.get(key, key))
        except OSError:
            continue
        if current.st_size != size or int(current.st_mtime) != mtime:
            changed.add(key)
            continue
        inode = row.get("file_inode")
        if inode is not None and sqlite_int64(current.st_ino) != inode:
            changed.add(key)
    return changed


def _migrate_volume_prefixes(db: LibraryDB, scan_dirs: list[Path]) -> None:
    """Rewrite stored path prefixes when a volume remounts under a different name.

    macOS can remount e.g. /Volumes/Music as /Volumes/Music 1.  All paths in
    the DB become stale.  We detect this by sampling stored paths and comparing
    their prefix against the current scan directories.  If they diverge, we
    batch-UPDATE every table that stores file paths.
    """
    assert db._conn
    conn = db._conn

    # Sample a few stored paths to discover what prefix the DB currently holds
    sample_rows = conn.execute(
        "SELECT path FROM scanned LIMIT 10"
    ).fetchall()
    if not sample_rows:
        return  # empty DB, nothing to migrate

    stored_paths = [r["path"] for r in sample_rows]

    for scan_dir in scan_dirs:
        current_prefix = str(scan_dir)
        # Check if any stored path already starts with this scan dir — no migration needed
        if any(_stored_under_prefix(p, current_prefix) for p in stored_paths):
            continue

        # Try to find a stored prefix that looks like a variant of this scan dir.
        # e.g. current = /Volumes/Music, stored = /Volumes/Music 1/Artist/...
        # Strategy: walk up from the scan dir to find the mount point, then look
        # for stored paths sharing the same parent but with a different leaf name.
        scan_parent = str(Path(current_prefix).parent)  # e.g. /Volumes
        scan_leaf = Path(current_prefix).name            # e.g. Music

        # Find stored prefixes that share the same parent directory
        old_prefix = None
        for sp in stored_paths:
            if not sp.startswith(scan_parent + "/"):
                continue
            # Extract the leaf directory name from the stored path
            remainder = sp[len(scan_parent) + 1:]  # e.g. "Music 1/Artist/track.flac"
            stored_leaf = remainder.split("/")[0]    # e.g. "Music 1"
            if stored_leaf != scan_leaf:
                candidate = scan_parent + "/" + stored_leaf
                old_prefix = candidate
                break

        if not old_prefix:
            continue

        # Verify this old prefix is actually prevalent (not just one rogue row)
        count = conn.execute(
            "SELECT COUNT(*) FROM scanned WHERE path LIKE ? || '/%'",
            (old_prefix,),
        ).fetchone()[0]
        if count == 0:
            continue

        new_prefix = current_prefix
        print(f"[library] Volume remount detected: rewriting {count} paths")
        print(f"[library]   old prefix: {old_prefix}")
        print(f"[library]   new prefix: {new_prefix}")

        # Batch rewrite all tables that store file paths
        conn.execute(
            "UPDATE scanned SET path = replace(path, ?, ?) WHERE path LIKE ? || '/%'",
            (old_prefix, new_prefix, old_prefix),
        )
        conn.execute(
            "UPDATE play_events SET path = replace(path, ?, ?) WHERE path LIKE ? || '/%'",
            (old_prefix, new_prefix, old_prefix),
        )
        conn.execute(
            "UPDATE favorites SET path = replace(path, ?, ?) WHERE path IS NOT NULL AND path LIKE ? || '/%'",
            (old_prefix, new_prefix, old_prefix),
        )
        conn.commit()
        print(f"[library] Volume prefix migration complete — {count} paths updated")


def _flush_record_batch(db: LibraryDB, batch: list[dict]) -> None:
    """Persist already-prepared scan rows without doing more I/O."""
    if not batch:
        return
    with db.write_transaction():
        for item in batch:
            path = item["path"]
            fields = {key: value for key, value in item.items() if key != "path"}
            db.record(path, **fields)


def _reconcile_library_rows(db: LibraryDB, *, scan_dirs: list[Path]) -> int:
    """Resolve leftover placeholder rows. Complete tagged rows stay untouched."""
    db.stamp_complete_identity_rows()
    worklist = db.metadata_repair_worklist()
    db.commit()
    pending: list[dict] = []
    repaired = 0
    eligible = [
        row for row in worklist
        if not path_has_skipped_scan_dir(row["path"])
    ]
    total = len(eligible)
    if total:
        _update_scan_progress(phase="repairing", scanned=0, total=total, done=False)
    for row in eligible:
        try:
            file_path = Path(row["path"])
            if not file_path.is_file():
                continue
            meta = _read_metadata(file_path, scan_dirs)
        except (OSError, OverflowError, ValueError) as exc:
            print(f"[library] Skipping file: {type(exc).__name__}")
            continue
        if meta:
            pending.append({
                "path": row["path"],
                "status": "tagged" if meta["isrc"] else "needs_isrc",
                "isrc": meta["isrc"] or None,
                "artist": meta["artist"],
                "title": meta["name"],
                "album": meta["album"],
                "album_artist": meta.get("album_artist"),
                "release_date": meta.get("release_date"),
                "track_number": meta.get("track_number"),
                "track_total": meta.get("track_total"),
                "disc_number": meta.get("disc_number"),
                "disc_total": meta.get("disc_total"),
                "musicbrainz_release_id": meta.get("musicbrainz_release_id"),
                "musicbrainz_release_group_id": meta.get("musicbrainz_release_group_id"),
                "provider_namespace": meta.get("provider_namespace"),
                "provider_album_id": meta.get("provider_album_id"),
                "barcode": meta.get("barcode"),
                "duration": meta["duration"],
                "genre": meta.get("genre"),
                "quality": meta["quality"],
                "fmt": meta["format"],
                "codec": meta["codec"],
                "metadata_complete": True,
            })
        else:
            pending.append({
                "path": row["path"],
                "status": row["status"],
                "isrc": row.get("isrc"),
                "artist": row.get("artist"),
                "title": row.get("title"),
                "album": row.get("album"),
                "duration": row.get("duration"),
                "genre": row.get("genre"),
                "quality": row.get("quality"),
                "fmt": row.get("format"),
                "codec": row.get("codec") or "unknown",
                "metadata_complete": True,
            })
        repaired += 1
        _update_scan_progress(phase="repairing", scanned=repaired, total=total, done=False)
        if len(pending) >= 50:
            _flush_scan_records(db, pending)
    _flush_scan_records(db, pending)
    return repaired


def _background_scan(rescan: bool, force: bool = False) -> None:
    """Walk all configured dirs, read tags for unknown files, prune deleted ones."""
    global _scan_running
    # force re-reads every file; rescan only re-reads files whose identity moved.
    # Both need a real walk, so never let the directory-signature fast path or
    # the cached-known rebuild swallow a forced scan.
    full_walk = rescan or force
    db = None
    _update_scan_progress(**_new_scan_progress(phase="preparing"))
    try:
        scan_dirs = _scan_directories()

        # Backup DB before scan — single rolling .bak for disaster recovery.
        # Use SQLite backup API so committed WAL pages are included.
        _backup_library_db(Path(path_config_base()) / "library.db")

        # Own connection for the background thread — SQLite doesn't share across threads
        db = LibraryDB(Path(path_config_base()) / "library.db")
        db.open()

        # --- Volume remount prefix migration ---
        # macOS sometimes remounts /Volumes/Music as /Volumes/Music 1 (or back).
        # Stored absolute paths become stale, causing full rescans and data loss.
        # Detect and batch-rewrite prefixes before anything else touches the DB.
        if scan_dirs:
            _migrate_volume_prefixes(db, scan_dirs)

        db.collapse_unicode_path_twins()
        db.commit()

        # Leftover rows from another profile / old download root can be dropped
        # before the walk. This is prefix-only — not missing-file prune — so an
        # interrupted scan cannot empty an in-root cache.
        dropped_unrooted = drop_stale_library_rows(db, _configured_music_roots())
        if dropped_unrooted:
            print(f"[library] Dropped {dropped_unrooted} rows outside music roots")

        # If no scan directories are reachable, skip scan entirely to preserve
        # the cached library data.  Without this guard the prune logic would
        # delete every row because disk_paths would be empty.
        if not scan_dirs:
            print("[library] No scan directories reachable — skipping scan to preserve cache")
            _update_scan_progress(phase="done", scanned=0, total=0, done=True, error=None)
            return

        prior_known = {canonical_library_path(path) for path in db.known_paths()}
        known = set() if force else set(prior_known)
        # Capture before _align_scan_spellings stamps identity on legacy rows.
        legacy_keys = _identityless_keys(db) if rescan and not force else set()
        db.commit()

        # Per-directory signatures replace the root-only scan_fingerprint skip.
        # Nested moves change subdirectory mtimes, not the configured root.
        if not full_walk and _dir_signatures_unchanged(db, scan_dirs):
            print("[library] Directory signatures unchanged — skipping walk")
            db.stamp_complete_identity_rows()
            # This return never reaches the walk backfill. Fill NULL identity
            # here so a later sync still upgrades legacy rows.
            backfilled = _backfill_file_identity(db, None, scan_dirs)
            if backfilled:
                print(f"[library] Backfilled file identity for {backfilled} rows")
            dropped = drop_skipped_scan_paths(db)
            if dropped:
                print(f"[library] Dropped {dropped} rows under skipped directories")
            _update_scan_progress(phase="done", scanned=0, total=0, done=True, error=None)
            _finish_album_scan(db)
            db = None
            return

        _update_scan_progress(phase="discovering", scanned=0, total=0, done=False, error=None)
        on_disk_by_key: dict[str, str] = {}
        walk_errors: set[str] = set()
        discovery_failures: set[str] = set()

        def _on_walk_error(exc: OSError) -> None:
            # os.walk() drops unlistable directories by default. An unreadable
            # album must not look like a deleted album.
            if exc.filename:
                walk_errors.add(canonical_library_path(os.path.normpath(str(exc.filename))))

        # Phase 1: Walk filesystem — no DB writes. Skip trash trees without descent.
        # The canonical key is for set math. open/stat/store use the walk string.
        for scan_dir in scan_dirs:
            for walk_root, dirs, files in os.walk(scan_dir, onerror=_on_walk_error):
                dirs[:] = [name for name in dirs if not is_skipped_scan_dir(name)]
                for fname in files:
                    f = Path(walk_root) / fname
                    try:
                        if path_has_skipped_scan_dir(f):
                            continue
                        if f.is_symlink():  # symlink → arbitrary target recorded as trusted path (DB poisoning)
                            continue
                        if f.suffix.lower() not in _AUDIO_EXTENSIONS:
                            continue
                        listed = str(f)
                        key = canonical_library_path(listed)
                        on_disk_by_key[key] = prefer_listed_spelling(on_disk_by_key.get(key), listed)
                    except (OSError, OverflowError, ValueError) as exc:
                        print(f"[library] Skipping file: {type(exc).__name__}")
                        # A stat failure is not proof the file vanished. Keep the
                        # existing row, and do not index this path as new.
                        discovery_failures.add(canonical_library_path(os.path.normpath(str(f))))
                        continue
                    _update_scan_progress(
                        phase="discovering",
                        scanned=len(on_disk_by_key),
                        total=0,
                        done=False,
                    )

        disk_paths = set(on_disk_by_key)
        unreadable_roots = [
            root for root in scan_dirs
            if canonical_library_path(os.path.normpath(str(root))) in walk_errors
        ]
        if unreadable_roots:
            print(
                f"[library] {len(unreadable_roots)} library folder(s) not readable"
                " — skipping scan to preserve cache"
            )
            _update_scan_progress(phase="error", done=True, error=_UNREADABLE_ROOT_ERROR)
            return

        _align_scan_spellings(db, on_disk_by_key, scan_dirs)

        # Phase 2: Heal renames before indexing. Rescan still re-reads every
        # file afterwards; the moved row keeps plays and favourites.
        # Vanished = prior rows not on disk. Appeared = on-disk paths not in
        # those rows. Discovery failures stay out of both sets.
        from tidal_dl.helper.waveform import extract_both, peaks_to_json

        protected = walk_errors | discovery_failures
        migrated_old = _migrate_moved_scan_paths(
            db,
            prior_known,
            disk_paths,
            scan_dirs,
            skip_paths=protected,
            on_disk_by_key=on_disk_by_key,
        )
        if not full_walk:
            known = {canonical_library_path(path) for path in db.known_paths()}
        db.commit()

        new_paths = disk_paths - known
        if rescan and not force:
            new_paths |= _paths_changed_since_scan(
                db,
                disk_paths & prior_known,
                on_disk_by_key,
                legacy_keys=legacy_keys,
            )
        pending: list[dict] = []
        indexed = 0
        _update_scan_progress(
            phase="indexing",
            scanned=0,
            total=len(new_paths),
            done=False,
        )
        for path_str in new_paths:
            listed = on_disk_by_key.get(path_str, path_str)
            try:
                file_path = Path(listed)
                art_available = _has_local_art(file_path)
                meta = _read_metadata(file_path, scan_dirs)
                allowed = [str(directory) for directory in scan_dirs]
                identity_fields = _file_identity_fields(file_path, allowed_dirs=allowed)
            except (OSError, OverflowError, ValueError) as exc:
                print(f"[library] Skipping file: {type(exc).__name__}")
                continue
            if meta:
                waveform_json = None
                hires_json = None
                both = extract_both(file_path)
                if both:
                    waveform_json = peaks_to_json(both[0])
                    hires_json = peaks_to_json(both[1])
                pending.append({
                    "path": listed,
                    "status": "tagged" if meta["isrc"] else "needs_isrc",
                    "isrc": meta["isrc"] or None,
                    "artist": meta["artist"],
                    "title": meta["name"],
                    "album": meta["album"],
                    "album_artist": meta.get("album_artist"),
                    "release_date": meta.get("release_date"),
                    "track_number": meta.get("track_number"),
                    "track_total": meta.get("track_total"),
                    "disc_number": meta.get("disc_number"),
                    "disc_total": meta.get("disc_total"),
                    "musicbrainz_release_id": meta.get("musicbrainz_release_id"),
                    "musicbrainz_release_group_id": meta.get("musicbrainz_release_group_id"),
                    "provider_namespace": meta.get("provider_namespace"),
                    "provider_album_id": meta.get("provider_album_id"),
                    "barcode": meta.get("barcode"),
                    "duration": meta["duration"],
                    "genre": meta.get("genre"),
                    "quality": meta["quality"],
                    "fmt": meta["format"],
                    "codec": meta["codec"],
                    "metadata_complete": True,
                    "waveform": waveform_json,
                    "waveform_hires": hires_json,
                    "art_available": art_available,
                    **identity_fields,
                })
            else:
                pending.append({
                    "path": listed,
                    "status": "unreadable",
                    "art_available": art_available,
                    "codec": "unknown",
                    "metadata_complete": True,
                    **identity_fields,
                })
            indexed += 1
            if len(pending) >= 50:
                _flush_scan_records(db, pending)
            _update_scan_progress(
                phase="indexing",
                scanned=indexed,
                total=len(new_paths),
                done=False,
            )
        _flush_scan_records(db, pending)
        if not full_walk:
            backfilled = _backfill_file_identity(
                db, disk_paths, scan_dirs, on_disk_by_key,
            )
            if backfilled:
                print(f"[library] Backfilled file identity for {backfilled} rows")

        # Cheap leftover repair after discovery so first progress is the walk,
        # not a multi-minute NAS mutagen pass over already-tagged rows. A forced
        # scan just re-read every file, so there is nothing left to repair; a
        # selective rescan still needs this, because it no longer re-reads the
        # unchanged files that may hold placeholder tags.
        if not force:
            repaired = _reconcile_library_rows(db, scan_dirs=scan_dirs)
            if repaired:
                print(f"[library] Repaired metadata for {repaired} cached rows")

        # Sweep only after a successful traversal. Skipped trash rows and
        # deleted files stay until this point so an interrupted scan cannot
        # leave a partially emptied cache.
        _update_scan_progress(phase="sweeping", done=False)
        dropped = drop_skipped_scan_paths(db)
        if dropped:
            print(f"[library] Dropped {dropped} rows under skipped directories")
        prune_base = prior_known if full_walk else known
        stale = prune_base - disk_paths
        skipped_stale = {path for path in stale if path_has_skipped_scan_dir(path)}
        unreadable_stale = {path for path in stale if _under_any_dir(path, protected)}
        prune = stale - skipped_stale - unreadable_stale - migrated_old
        if len(prune) > 0.5 * len(prune_base) and len(prune_base) > 100:
            print(
                f"[library] Skipping prune: {len(prune)}/{len(prune_base)} paths would be removed"
                " — possible volume remount"
            )
        elif prune:
            now = int(time.time())
            with db.write_transaction():
                for path in prune:
                    db.mark_missing(path, since=now)

        restored = [
            row["path"] for row in db.missing_rows()
            if canonical_library_path(row["path"]) in disk_paths
        ]
        if restored:
            with db.write_transaction():
                for path in restored:
                    db.clear_missing(path)

        _update_scan_progress(phase="finalizing", done=False)

        try:
            rec = _path_reconciler(db, scan_dirs)
            current, unreadable = rec.walk_dirs()
            with db.write_transaction():
                db.replace_dir_signatures(
                    {path: info.signature for path, info in current.items()},
                    checked_at=int(time.time()),
                    keep_dirs=unreadable,
                )
        except OSError:
            pass

        # Genre backfill is only for leftover incomplete rows. Do not open
        # already-tagged or skipped-directory files for a tag re-read.
        missing = [
            row for row in db.metadata_repair_worklist()
            if not row.get("genre")
        ][:200]
        db.commit()
        genre_updates: list[tuple[str, str]] = []
        if missing:
            for row in missing:
                path_str = row["path"]
                p = Path(path_str)
                try:
                    if not p.exists():
                        continue
                    audio = MutagenFile(str(p), easy=True)
                    if audio and audio.tags:
                        raw = audio.tags.get("genre")
                        if raw and isinstance(raw, list):
                            genre = _normalize_genre(str(raw[0]))
                        elif raw:
                            genre = _normalize_genre(str(raw))
                        else:
                            genre = None
                        if genre:
                            genre_updates.append((genre, path_str))
                except Exception:  # noqa: BLE001, S110
                    pass
            if genre_updates:
                with db.write_transaction():
                    db._conn.executemany(
                        "UPDATE scanned SET genre = ? WHERE path = ?",
                        genre_updates,
                    )

        _update_scan_progress(
            phase="done",
            done=True,
            scanned=indexed,
            total=len(new_paths),
            error=None,
        )
        _finish_album_scan(db)
        db = None
    except Exception as exc:  # noqa: BLE001
        print(f"[library] Scan failed: {exc}")
        _update_scan_progress(phase="error", done=True, error=str(exc))
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001, S110
                pass
        with _scan_lock:
            _scan_running = False


@router.get("/library/artists")
def library_artists(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: str = Query("", description="Search filter"),
) -> dict:
    """Return paginated artists with track/album counts."""
    db = _get_db()
    rows, total = db.artists_page(limit=limit, offset=offset, query=q.strip())
    artists = [
        {
            "name": r["artist"],
            "track_count": r["track_count"],
            "album_count": r["album_count"],
            "cover_url": _surface_cover_url(r.get("cover_path"), r.get("cover_art_available")),
        }
        for r in rows
    ]
    return {"artists": artists, "total": total}


@router.get("/library/albums")
def all_albums(q: str = Query("", description="Search filter")):
    """Return all albums in the local library as a gallery."""
    db = _get_db()
    albums = _gallery_album_cards(db)
    query = q.strip().casefold()
    if query:
        albums = [
            album for album in albums
            if query in album["name"].casefold()
            or query in album["artist"].casefold()
            or any(query in member.casefold() for member in album["members"])
        ]
    return {
        "albums": [
            {
                "id": a["id"],
                "name": a["name"],
                "artist": a["artist"],
                "track_count": a["track_count"],
                "cover_url": _surface_cover_url(a.get("cover_path"), a.get("cover_art_available")),
                "best_quality": a.get("best_quality") or "",
                "members": a["members"],
                "possible_duplicate": a["possible_duplicate"],
                "assessments": a["assessments"],
            }
            for a in albums
        ],
        "total": len(albums),
    }


@router.get("/library/recent-albums")
def library_recent_albums(
    limit: int = Query(12, ge=1, le=50),
    offset: int = Query(0, ge=0),
) -> dict:
    db = _library_db()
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
    cards = _album_cards(db, list(rows_by_path.values())) if rows_by_path else []
    by_title = {card["name"]: card for card in cards}
    for card in cards:
        for member in card["members"]:
            by_title.setdefault(member, card)
    albums = []
    seen: set[str] = set()
    for row in page:
        card = by_title.get(row["album"])
        if card is None or card["id"] in seen:
            continue
        seen.add(card["id"])
        albums.append({
            "id": card["id"],
            "name": card["name"],
            "artist": card["artist"],
            "track_count": card["track_count"],
            "cover_url": _surface_cover_url(card.get("cover_path"), card.get("cover_art_available")),
            "recent_at": row["recent_at"],
            "recent_source": row["recent_source"],
            "possible_duplicate": card["possible_duplicate"],
        })
    return {"albums": albums, "total": total, "limit": limit, "offset": offset}


@router.get("/library/artist/{artist_name}/albums")
def artist_albums(artist_name: str):
    """Return all albums by an artist from the local library."""
    db = _get_db()
    from tidal_dl.helper.local_identity import artists_compatible

    albums = [album for album in _album_cards(db, db.tracks_for_artist(artist_name)) if any(
        artists_compatible(row.get("artist"), artist_name)
        for row in album["tracks"]
    )]
    return {
        "artist": artist_name,
        "albums": [
            {
                "id": a["id"],
                "name": a["name"],
                "track_count": a["track_count"],
                "cover_url": _surface_cover_url(a.get("cover_path"), a.get("cover_art_available")),
                "genres": ",".join(sorted({
                    str(row.get("genre")) for row in a["tracks"] if row.get("genre")
                })),
                "best_quality": a.get("best_quality") or "",
                "possible_duplicate": a["possible_duplicate"],
            }
            for a in albums
        ],
        "total": len(albums),
    }


@router.get("/library/artist/{artist_name}/album/{album_name}/tracks")
def artist_album_tracks(artist_name: str, album_name: str):
    """Return all tracks for a specific album by an artist."""
    db = _get_db()
    card = next((
        card for card in _album_cards(db, db.tracks_for_artist(artist_name))
        if album_name in card["members"]
        and (card["artist"] == artist_name or artist_name == "Various Artists")
    ), None)
    tracks = card["tracks"] if card else db.album_tracks(artist_name, album_name)
    return {
        "artist": artist_name,
        "album": album_name,
        "tracks": [_db_row_to_track(t) for t in tracks],
        "total": len(tracks),
    }


@router.get("/library/releases/{release_hash}/tracks")
def release_tracks(release_hash: str):
    db = _get_db()
    release_id = "release:" + release_hash
    rows = db.tracks_for_release(release_id)
    if not rows:
        if db.release_stamps_complete():
            raise HTTPException(status_code=404, detail="Release not found")
        # Cold or partial index after v9 migrate / one-artist stamp.
        # One full regroup writes every release_id; later hits and 404s stay cheap.
        _album_cards(db)
        rows = db.tracks_for_release(release_id)
        if not rows:
            raise HTTPException(status_code=404, detail="Release not found")
    card = next((card for card in _album_cards(db, rows) if card["id"] == release_id), None)
    if card is None:
        raise HTTPException(status_code=404, detail="Release not found")
    return {
        "id": card["id"],
        "artist": card["artist"],
        "album": card["name"],
        "cover_url": _surface_cover_url(card.get("cover_path"), card.get("cover_art_available")),
        "tracks": [_db_row_to_track(track) for track in card["tracks"]],
        "total": card["track_count"],
    }


class GroupingDecisionRequest(BaseModel):
    left_signature: str
    right_signature: str
    decision: str
    canonical_title: str | None = None


@router.post("/library/grouping/decision")
def save_grouping_decision(body: GroupingDecisionRequest):
    from tidal_dl.helper.album_grouping import build_local_album_groups

    if body.decision not in {"group_together", "keep_separate"}:
        raise HTTPException(status_code=422, detail="Invalid grouping decision")
    db = _get_db()
    groups = {group.signature: group for group in build_local_album_groups(db.all_tracks())}
    left = groups.get(body.left_signature)
    right = groups.get(body.right_signature)
    if left is None or right is None:
        raise HTTPException(status_code=409, detail="Grouping assessment is stale")
    if body.decision == "group_together" and body.canonical_title not in {left.title, right.title}:
        raise HTTPException(status_code=422, detail="Canonical title must be a current member title")
    if not db.set_grouping_decision(
        body.left_signature,
        body.right_signature,
        decision=body.decision,
        canonical_title=body.canonical_title,
    ):
        raise HTTPException(status_code=409, detail="Grouping assessment is stale")
    db.commit()
    _album_cards(db, [*left.rows, *right.rows])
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


@router.get("/library/art")
def library_art(path: str = Query(..., description="Absolute path to audio file")):
    """Extract and serve embedded album art from a local audio file. Disk-cached."""
    from fastapi import HTTPException
    from fastapi.responses import FileResponse, Response

    from tidal_dl.gui.security import resolve_local_audio_path

    settings = Settings()
    allowed = [str(Path(settings.data.download_base_path).expanduser())]
    if settings.data.scan_paths:
        allowed.extend(str(Path(p.strip()).expanduser()) for p in settings.data.scan_paths.split(",") if p.strip())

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

    # Check disk cache only after the requested audio path is authorized.
    cache_dir = _art_cache_dir()
    cache_file = cache_dir / _art_cache_key(path)
    if cache_file.is_file():
        db = _get_db()
        row = db.get(path)
        if row and row.get("art_available") is None:
            db._conn.execute("UPDATE scanned SET art_available = 1 WHERE path = ?", (row["path"],))
            db.commit()
        return FileResponse(
            cache_file, media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    art_data, art_mime = _read_local_art_bytes(validated)

    # Write to disk cache and return
    if art_data:
        cache_file.write_bytes(art_data)
        db = _get_db()
        row = db.get(path)
        if row and row.get("art_available") is None:
            db._conn.execute("UPDATE scanned SET art_available = 1 WHERE path = ?", (row["path"],))
            db.commit()
        return Response(
            content=art_data, media_type=art_mime,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    db = _get_db()
    row = db.get(path)
    if row and row.get("art_available") is None:
        db._conn.execute("UPDATE scanned SET art_available = 0 WHERE path = ?", (row["path"],))
        db.commit()
    return Response(content=_NO_ART_PNG, media_type="image/png")


@router.get("/library")
def library(
    sort: str = Query("recent", description="Sort: recent, artist, album, title"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    q: str = Query("", description="Search query (matches title, artist, album)"),
) -> dict:
    """Return a page of cached library from DB. Instant, no disk I/O."""
    db = _library_db()
    rows, total = db.tracks_page(sort=sort, limit=limit, offset=offset, query=q.strip())
    tracks = [_db_row_to_track(row) for row in rows]
    return {"tracks": tracks, "total": total, "scanning": _scan_running}


@router.get("/library/search")
def library_search(
    q: str = Query(..., min_length=1, description="Search query"),
    type: str = Query("tracks", description="Search type: tracks, albums, artists"),
    limit: int = Query(20, ge=1, le=50),
) -> dict:
    """Search the local library by title, artist, or album."""
    db = _library_db()

    if type == "tracks":
        rows, total = db.tracks_page(sort="artist", limit=limit, offset=0, query=q.strip())
        return {"tracks": [_db_row_to_track(r) for r in rows], "total": total}

    if type == "albums":
        # SQL GROUP BY only — never _album_cards() on the whole library (26s).
        rows = db.all_albums(q.strip())[:limit]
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

    if type == "artists":
        assert db._conn
        like = f"%{q.strip()}%"
        rows = db._conn.execute(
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

    return {"error": "Unknown type", "total": 0}


@router.post("/library/scan")
def scan_library(
    rescan: bool = Query(False, description="Re-check every file against its stored identity"),
    force: bool = Query(False, description="Re-read all files, ignoring cache and identity"),
) -> dict:
    """Kick off a background scan. Returns immediately."""
    global _scan_running, _scan_progress
    with _scan_lock:
        if _scan_running or _reconcile_running:
            return {"status": "already_running", **_scan_progress}
        _scan_running = True
        _scan_progress = _new_scan_progress(phase="preparing")

    thread = threading.Thread(target=_background_scan, args=(rescan, force), daemon=True)
    thread.start()
    return {"status": "started"}


@router.get("/library/scan/status")
def scan_status() -> dict:
    """Check background scan progress."""
    with _scan_lock:
        return {"scanning": _scan_running, **_scan_progress}


@router.post("/library/reconcile")
def reconcile_library_paths(force: bool = False) -> dict:
    """Heal moved folders without a full rescan. Returns immediately.

    ``force=true`` is for the Refresh button. Startup, window-focus, and
    library-view paint omit it so they keep the 60s debounce.
    """
    return request_path_reconcile(force=force)


@router.get("/library/reconcile/status")
def reconcile_status() -> dict:
    """Check incremental path-reconcile progress."""
    with _scan_lock:
        return {"reconciling": _reconcile_running, **_reconcile_progress}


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
    db = _get_db()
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
    db = _get_db()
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
    db = _get_db()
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
