"""Library DB helpers and constants."""

from __future__ import annotations

import datetime
import pathlib
import re
import sqlite3
import unicodedata
from functools import lru_cache

# Every `scanned` column except the waveform blobs (~15 KB per row). List,
# gallery, and search reads never use them; SELECT * made SQLite read the
# waveform text for every row. `get()` keeps SELECT * for the waveform route.
SCANNED_ROW_COLUMNS = (
    "path, isrc, status, artist, title, scanned_at, album, duration, quality, "
    "format, play_count, last_played, genre, art_available, codec, "
    "metadata_complete, album_artist, release_date, track_number, track_total, "
    "disc_number, disc_total, musicbrainz_release_id, "
    "musicbrainz_release_group_id, provider_namespace, provider_album_id, "
    "barcode, release_id, file_size, file_mtime, file_inode, file_device, "
    "missing_since, path_key, metadata_source, audio_digest, "
    "audio_digest_kind, stream_audio_digest"
)

_SQLITE_CORRUPTION_MESSAGES = (
    "file is not a database",
    "database disk image is malformed",
)

# SQLite INTEGER is signed int64. Filesystem ids are unsigned 64-bit.
_SQLITE_INT64_MOD = 1 << 64
_SQLITE_INT64_SIGN = 1 << 63


def sqlite_int64(n: int | None) -> int | None:
    """Fold a filesystem id into SQLite's signed 64-bit INTEGER.

    macOS SMB shares can report ``st_ino`` >= 2**63. Those values are stored
    as two's complement (``n - 2**64``). Numbers already in
    ``[-2**63, 2**63)`` are returned unchanged, so the conversion is
    idempotent and a stored id compares equal to a freshly stat'd one.

    Integers outside a single 64-bit window are folded modulo 2**64 (the low
    64 bits) and then reinterpreted. ``None`` and non-integers become
    ``None``. This function never raises.
    """
    if n is None or isinstance(n, bool) or not isinstance(n, int):
        return None
    unsigned = n % _SQLITE_INT64_MOD
    if unsigned >= _SQLITE_INT64_SIGN:
        return unsigned - _SQLITE_INT64_MOD
    return unsigned


def canonical_library_path(path: str) -> str:
    """NFC comparison key. Not the path to open or store."""
    return unicodedata.normalize("NFC", str(path))


def library_path_forms(path: str) -> tuple[str, str]:
    """Return (NFC, NFD) spellings of *path* for indexed twin lookups."""
    nfc = canonical_library_path(path)
    return nfc, unicodedata.normalize("NFD", nfc)


def library_path_lookup_keys(path: str) -> tuple[str, ...]:
    """Exact string, then NFC and NFD, for indexed path lookups."""
    nfc, nfd = library_path_forms(path)
    return tuple(dict.fromkeys(item for item in (path, nfc, nfd) if item))


def prefer_listed_spelling(current: str | None, candidate: str) -> str:
    """Keep an NFC spelling the walk listed; otherwise keep the earlier listing.

    Never invents a spelling. Both arguments must be strings the walk returned.
    """
    if not current:
        return candidate
    if unicodedata.is_normalized("NFC", candidate) and not unicodedata.is_normalized("NFC", current):
        return candidate
    return current


def _is_sqlite_corruption(exc: sqlite3.DatabaseError) -> bool:
    message = str(exc).casefold()
    return any(fragment in message for fragment in _SQLITE_CORRUPTION_MESSAGES)


def _corrupt_backup_path(path: pathlib.Path) -> pathlib.Path:
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.corrupt-{stamp}")
    index = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.corrupt-{stamp}-{index}")
        index += 1
    return candidate


def _quarantine_corrupt_db(path: pathlib.Path) -> None:
    if not path.exists():
        return

    backup = _corrupt_backup_path(path)
    path.replace(backup)
    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(f"{path.name}{suffix}")
        if sidecar.exists():
            sidecar.replace(backup.with_name(f"{backup.name}{suffix}"))


def _normalize_track_text(value: str | None) -> str:
    return (value or "").strip().casefold()


@lru_cache(maxsize=65536)
def _fold_search_text_cached(text: str) -> str:
    # NFKD + combining strip is the identity on ASCII, and this runs per row.
    if text.isascii():
        return text.casefold()
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def fold_search_text(value: object | None) -> str:
    """ASCII-fold for accent-insensitive library search (`fría` ↔ `fria`)."""
    # Registered as a SQLite UDF and called once per row per search; the
    # library strings repeat across queries, so cache the fold.
    return _fold_search_text_cached(str(value or ""))


# Sort CASEs shared by the visible-row expression index and the queries that
# order by them; the SQL text must match the index expression exactly.
ARTIST_ORDER_CASE_SQL = (
    "CASE WHEN artist IS NULL OR trim(artist) = '' "
    "OR lower(trim(artist)) = 'unknown artist' THEN 1 ELSE 0 END"
)
ALBUM_ORDER_CASE_SQL = (
    "CASE WHEN album IS NULL OR trim(album) = '' "
    "OR lower(trim(album)) = 'unknown album' THEN 1 ELSE 0 END"
)
TITLE_ORDER_CASE_SQL = (
    "CASE WHEN title IS NULL OR trim(title) = '' "
    "OR lower(trim(title)) = 'unknown title' THEN 1 ELSE 0 END"
)


_LOSSY_CODECS = frozenset({"aac", "mp3", "ogg", "opus", "vorbis"})
_LOSSLESS_CODECS = frozenset({"flac", "alac", "pcm"})


def local_quality_label(
    quality: str | None,
    fmt: str | None = None,
    codec: str | None = None,
) -> str:
    """Hz/bit is a lossless fact. Lossy AAC/M4A must not look like CD 16/44.1."""
    family = (codec or "").casefold()
    container = (fmt or "").casefold()
    if family in _LOSSY_CODECS:
        return family.upper()
    if family in _LOSSLESS_CODECS:
        return quality or (fmt or "").upper()
    if container == "m4a":
        return "M4A"
    return quality or (fmt or "")


@lru_cache(maxsize=4096)
def _local_quality_rank(
    quality: str | None,
    fmt: str | None,
    codec: str | None = None,
) -> int:
    codec_family = (codec or "").casefold()
    if codec_family in _LOSSY_CODECS:
        return 1
    if codec_family not in _LOSSLESS_CODECS:
        return 0
    if not quality:
        return 2

    direct = {
        "LOW": 0,
        "HIGH": 1,
        "LOSSLESS": 2,
        "HI_RES": 3,
        "HI_RES_LOSSLESS": 4,
        "FLAC": 2,
    }.get(quality.upper())
    if direct is not None:
        return direct

    match = re.match(r"(\d+)Hz/(\d+)bit", quality, re.IGNORECASE)
    if not match:
        return 0

    sample_rate = int(match.group(1))
    bit_depth = int(match.group(2))
    if bit_depth >= 24 and sample_rate > 48000:
        return 4
    if bit_depth >= 24:
        return 3
    if bit_depth >= 16:
        return 2
    return 0


def _path_suffix_rank(path: str | None) -> int:
    stem = pathlib.Path(path or "").stem
    return 1 if re.search(r"_\d{2}$", stem) else 0


def _album_track_key(row: dict) -> tuple[str, str]:
    return (
        _normalize_track_text(row.get("title")),
        _normalize_track_text(row.get("artist")),
    )


def _album_track_preference(row: dict) -> tuple[int, int, int, int, str]:
    from tidal_dl.helper.library_scanner import path_has_skipped_scan_dir

    path = row.get("path") or ""
    return (
        1 if path_has_skipped_scan_dir(path) else 0,
        -_local_quality_rank(
            row.get("quality"), row.get("format"), row.get("codec")
        ),
        _path_suffix_rank(path),
        len(path),
        path,
    )


DOWNLOAD_JOB_FIELDS = {
    "kind",
    "status",
    "track_id",
    "name",
    "artist",
    "album",
    "cover_url",
    "quality",
    "progress",
    "error",
    "old_path",
    "new_path",
    "metadata_json",
    "created_at",
    "started_at",
    "finished_at",
}
