"""library_scanner.py

Scans a directory tree for audio files and extracts ISRC identifiers from
their metadata tags.  The results are fed into an :class:`~tidal_dl.helper.isrc_index.IsrcIndex`
so that music-dl can skip re-downloading tracks that already exist on disk,
even if they were not originally downloaded through music-dl.

Supported formats and tag locations (mirrors the write logic in metadata.py):
    - FLAC  → Vorbis Comment ``ISRC``
    - MP3   → ID3 ``TSRC`` frame
    - MP4 / M4A → iTunes atom ``isrc``
    - OGG   → Vorbis Comment ``ISRC``
"""

from __future__ import annotations

import asyncio
import functools
import os
import pathlib
import re
import threading
import time
import unicodedata
import weakref
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import mutagen.flac
import mutagen.mp3
import mutagen.mp4
import mutagen.oggvorbis
from mutagen import File as MutagenFile
from mutagen._file import File as mutagen_file
from mutagen.easyid3 import EasyID3FileType
from mutagen.easymp4 import EasyMP4
from mutagen.mp3 import EasyMP3
from mutagen.trueaudio import EasyTrueAudio

if TYPE_CHECKING:
    from tidal_dl.helper.library_db import LibraryDB


# Audio file extensions to consider during ISRC / CLI scanning.
SCAN_EXTENSIONS: frozenset[str] = frozenset({".flac", ".mp3", ".m4a", ".mp4", ".ogg"})

# Audio file extensions indexed by the GUI library and post-download scans.
LIBRARY_AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".flac", ".mp3", ".m4a", ".ogg", ".wav", ".aac"}
)

# Directory names that are never music. Match the whole component, case-insensitive.
# `#recycle` is NAS recycle/trash (UGreen, Synology, and any NAS that uses that name).
_SKIPPED_SCAN_DIR_NAMES = frozenset({
    "#recycle",
    "@eadir",
    "@tmp",
    "#snapshot",
    "$recycle.bin",
    "recycle.bin",
    ".trash",
    ".trashes",
    "lost+found",
})


def is_skipped_scan_dir(name: str) -> bool:
    """Return True if *name* is a trash or filesystem-metadata directory."""
    return name.casefold() in _SKIPPED_SCAN_DIR_NAMES


@functools.lru_cache(maxsize=32768)
def path_has_skipped_scan_dir(path: str | pathlib.Path) -> bool:
    """Return True if any parent directory of *path* is a skipped scan dir.

    The filename itself is not checked, so a track titled ``recycle.bin``
    or ``08 Menu Groove Edit`` under a real album stays eligible.
    """
    return any(is_skipped_scan_dir(part) for part in pathlib.Path(path).parts[:-1])


_SQL_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")


def visible_scanned_path_sql(column: str = "path") -> str:
    """SQL predicate: *column* has no skipped directory component.

    ``/#recycle/`` (after slash normalization) is NAS recycle/trash
    (UGreen, Synology, and any NAS that uses that path component).
    A title or folder that merely contains Recycle is not.
    """
    if not _SQL_IDENT.fullmatch(column):
        raise ValueError(f"invalid SQL identifier: {column}")
    names = sorted(_SKIPPED_SCAN_DIR_NAMES)
    # Cheap raw-string prefilter first: a skipped component can only appear when
    # the name is somewhere in the path (LIKE folds ASCII case like lower()).
    # Most rows stop here, so the slash/lower normalization below runs only on
    # the few candidates instead of once per name on every row.
    prefilter = " AND ".join(
        f"{column} NOT LIKE '%{_sql_like_literal(name)}%' ESCAPE '\\'" for name in names
    )
    norm = f"'/' || trim(lower(replace({column}, char(92), '/')), '/') || '/'"
    clauses = [f"instr({norm}, '/{name}/') = 0" for name in names]
    return f"(({prefilter}) OR (" + " AND ".join(clauses) + "))"


def _sql_like_literal(value: str) -> str:
    """Escape *value* for a SQL LIKE pattern with ESCAPE '\\' and single quotes."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped.replace("'", "''")


_PURGED_SKIPPED_LOCK = threading.Lock()
_PURGED_SKIPPED_DB_KEYS: set[tuple[str, int]] = set()


def _skipped_db_key(library_db: LibraryDB) -> tuple[str, int] | None:
    db_path = getattr(library_db, "_path", None)
    if db_path is None:
        return None
    resolved = pathlib.Path(db_path).resolve()
    try:
        return (str(resolved), int(resolved.stat().st_ino))
    except OSError:
        return (str(resolved), 0)


def reset_purged_skipped_cache() -> None:
    """Clear the process-wide skipped-row purge cache (tests only)."""
    with _PURGED_SKIPPED_LOCK:
        _PURGED_SKIPPED_DB_KEYS.clear()


def purge_skipped_library_rows(library_db: LibraryDB) -> int:
    """Drop leftover NAS recycle/trash rows on first API open, without walking disk."""
    if getattr(library_db, "_skipped_paths_purged", False):
        return 0
    db_key = _skipped_db_key(library_db)
    if db_key is not None:
        with _PURGED_SKIPPED_LOCK:
            if db_key in _PURGED_SKIPPED_DB_KEYS:
                library_db._skipped_paths_purged = True
                return 0
    dropped = drop_skipped_scan_paths(library_db)
    library_db._skipped_paths_purged = True
    if db_key is not None:
        with _PURGED_SKIPPED_LOCK:
            _PURGED_SKIPPED_DB_KEYS.add(db_key)
    if dropped:
        print(f"[library] Dropped {dropped} leftover rows under skipped directories")
    return dropped


def drop_skipped_scan_paths(library_db: LibraryDB) -> int:
    """Remove already-indexed rows whose path walks through a skipped directory."""
    stale = [
        path for path in library_db.known_paths() if path_has_skipped_scan_dir(path)
    ]
    if not stale:
        return 0
    with library_db.write_transaction():
        for path in stale:
            library_db.remove(path)
    return len(stale)


def _music_root_key(value: str | pathlib.Path) -> str:
    """NFC prefix key. The original string is what callers open."""
    return unicodedata.normalize("NFC", os.path.normpath(os.path.expanduser(str(value))))


def path_under_music_roots(path: str | pathlib.Path, roots: list[pathlib.Path]) -> bool:
    """Return True if *path* is the same as or inside one of *roots*.

    Prefix match only — no ``stat()`` / ``resolve()`` of the file, so Home
    can drop leftover QA rows without probing a NAS music volume. NFC is
    compared so an on-disk NFD spelling still counts as inside an NFC root.
    """
    raw = _music_root_key(path)
    for root in roots:
        root_raw = _music_root_key(root)
        if raw == root_raw or raw.startswith(root_raw + os.sep):
            return True
    return False


def music_root_offline(root: str | pathlib.Path, db=None) -> bool:
    """Return True when *root* is unreachable or an empty leftover mount point.

    A network share can drop while its mount directory stays behind empty. A
    directory with no entries while the library still holds rows under it
    counts as offline, not as a deleted library.
    """
    path = pathlib.Path(root).expanduser()
    try:
        if not path.is_dir():
            return True
        with os.scandir(path) as entries:
            if any(True for _ in entries):
                return False
    except OSError:
        return True
    if db is None:
        return False
    try:
        return db.count_paths_under_prefix(_music_root_key(path)) > 0
    except Exception:  # noqa: BLE001
        return False


# A hung share blocks file calls forever. Probe folder state on dedicated
# pools so a stuck call never occupies a request thread, and keep one probe
# per folder in flight so hung checks cannot pile up threads.
_STORAGE_PROBE_TIMEOUT_SEC = 2.0
_STORAGE_STATE_TTL_SEC = 5.0
_STORAGE_REQUEST_TIMEOUT_SEC = 3.0
_STORAGE_PROBE_WORKERS = 4
_STORAGE_IO_WORKERS = 4

_storage_probe_pool = ThreadPoolExecutor(
    max_workers=_STORAGE_PROBE_WORKERS, thread_name_prefix="music-probe"
)
_storage_io_pool = ThreadPoolExecutor(
    max_workers=_STORAGE_IO_WORKERS, thread_name_prefix="music-io"
)
# Row checks have their own pool so a hung file stat cannot starve the root
# heartbeat probes. Slots cap queued work: a timed-out call keeps its slot
# until the worker actually returns.
_STORAGE_ROW_PROBE_WORKERS = 8
_storage_row_probe_pool = ThreadPoolExecutor(
    max_workers=_STORAGE_ROW_PROBE_WORKERS, thread_name_prefix="music-row-probe"
)
_storage_row_probe_slots = threading.BoundedSemaphore(_STORAGE_ROW_PROBE_WORKERS)
_storage_lock = threading.Lock()
_storage_online: dict[str, tuple[float, bool]] = {}
_storage_probes: dict[str, tuple[Future[bool], float]] = {}


class StorageTimeoutError(Exception):
    """Music-folder file work did not finish inside the request time limit."""


def _probe_root_online(root: str, db_provider: Callable[[], Any] | None) -> bool:
    path = pathlib.Path(root).expanduser()
    try:
        if not path.is_dir():
            return False
        with os.scandir(path) as entries:
            if any(True for _ in entries):
                return True
    except OSError:
        return False
    try:
        db = db_provider() if db_provider is not None else None
    except Exception:  # noqa: BLE001
        db = None
    try:
        return not music_root_offline(root, db)
    except Exception:  # noqa: BLE001
        return False


def _finish_probe(key: str, future: Future[bool]) -> None:
    try:
        online = bool(future.result())
    except Exception:  # noqa: BLE001
        online = False
    with _storage_lock:
        _storage_online[key] = (time.monotonic() + _STORAGE_STATE_TTL_SEC, online)
        entry = _storage_probes.get(key)
        if entry is not None and entry[0] is future:
            _storage_probes.pop(key, None)


def music_root_online(root: str | pathlib.Path, db_provider: Callable[[], Any] | None = None) -> bool:
    """Return cached online state for *root*; probe in the background when stale.

    One probe per folder is in flight at a time; a probe that hangs is not
    started again until it returns. A probe that outlives the timeout is
    reported offline and remembered for a few seconds.
    """
    key = _music_root_key(root)
    now = time.monotonic()
    registered = False
    with _storage_lock:
        cached = _storage_online.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
        entry = _storage_probes.get(key)
        if entry is not None and not entry[0].done():
            future, started = entry
        else:
            future = _storage_probe_pool.submit(_probe_root_online, key, db_provider)
            started = now
            _storage_probes[key] = (future, started)
            registered = True
    if registered:
        # Register outside _storage_lock: a finished probe runs the callback inline.
        future.add_done_callback(lambda done, k=key: _finish_probe(k, done))
    if now - started >= _STORAGE_PROBE_TIMEOUT_SEC:
        with _storage_lock:
            _storage_online[key] = (time.monotonic() + _STORAGE_STATE_TTL_SEC, False)
        return False
    try:
        online = bool(future.result(timeout=_STORAGE_PROBE_TIMEOUT_SEC - (now - started)))
    except TimeoutError:
        with _storage_lock:
            _storage_online[key] = (time.monotonic() + _STORAGE_STATE_TTL_SEC, False)
        return False
    except Exception:  # noqa: BLE001
        return False
    with _storage_lock:
        _storage_online[key] = (time.monotonic() + _STORAGE_STATE_TTL_SEC, online)
    return online


_storage_slots_by_loop: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _storage_slots(loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
    slots = _storage_slots_by_loop.get(loop)
    if slots is None:
        slots = asyncio.Semaphore(_STORAGE_IO_WORKERS)
        _storage_slots_by_loop[loop] = slots
    return slots


def _run_holding_slot(loop, slots: asyncio.Semaphore, fn: Callable[..., Any], args: tuple[Any, ...]) -> Any:
    try:
        return fn(*args)
    finally:
        try:
            loop.call_soon_threadsafe(slots.release)
        except RuntimeError:
            pass


def _release_row_probe_slot(_future: Future[bool]) -> None:
    _storage_row_probe_slots.release()


def parallel_storage_probe(
    fn: Callable[[Any], bool], items: list[Any], timeout: float = 2.0
) -> list[bool | None]:
    """Run bounded filesystem checks within one overall deadline.

    Busy slots are waited for, not treated as hung. Unfinished checks return
    ``None`` (unknown) so callers do not hide existing files as missing. A hung
    call keeps its slot until it finishes, and root probes use a separate pool.
    """
    results: list[bool | None] = []
    index = 0
    deadline = time.monotonic() + timeout
    while index < len(items):
        futures: list[Future[bool]] = []
        while index < len(items) and len(futures) < _STORAGE_ROW_PROBE_WORKERS:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _storage_row_probe_slots.acquire(timeout=remaining):
                break
            future = _storage_row_probe_pool.submit(fn, items[index])
            future.add_done_callback(_release_row_probe_slot)
            futures.append(future)
            index += 1
        if not futures:
            results.extend([None] * (len(items) - index))
            break
        remaining = max(0.0, deadline - time.monotonic())
        done, _pending = wait(futures, timeout=remaining)
        for future in futures:
            if future in done:
                try:
                    results.append(bool(future.result()))
                except Exception:  # noqa: BLE001
                    results.append(False)
            else:
                results.append(None)
    return results


async def run_storage_io(fn: Callable[..., Any], *args: Any) -> Any:
    """Run music-folder file work on its own small pool with a request time limit."""
    loop = asyncio.get_running_loop()
    slots = _storage_slots(loop)
    try:
        async with asyncio.timeout(_STORAGE_REQUEST_TIMEOUT_SEC):
            await slots.acquire()
            try:
                future = loop.run_in_executor(
                    _storage_io_pool, _run_holding_slot, loop, slots, fn, args
                )
            except BaseException:
                slots.release()
                raise
            return await future
    except TimeoutError as exc:
        raise StorageTimeoutError from exc


_MASS_DROP_MIN_KNOWN = 100
_MASS_DROP_FRACTION = 0.5


def drop_stale_library_rows(
    library_db: LibraryDB,
    roots: list[pathlib.Path],
) -> int:
    """Drop scanned rows whose path is outside configured *roots*.

    Prefix match only. Vanished in-root files stay in the ledger so
    reconcile can migrate identity via ``missing_since`` — this helper
    never deletes those rows. ``OSError`` on ``is_dir()`` treats that
    root as unmounted and does not abort. A remount that would remove
    more than half of a library larger than 100 rows is skipped. Rows
    are deleted from the DB only — never from disk. Skipped-directory
    (``#recycle``) policy is unchanged.
    """
    if not roots:
        return 0
    known = list(library_db.known_paths())
    if not known:
        return 0
    unrooted = [path for path in known if not path_under_music_roots(path, roots)]
    if not unrooted or _is_mass_drop(len(unrooted), len(known)):
        return 0
    with library_db.write_transaction():
        for path in unrooted:
            library_db.remove(path)
    return len(unrooted)


def _is_mass_drop(count: int, known_n: int) -> bool:
    return known_n > _MASS_DROP_MIN_KNOWN and count > _MASS_DROP_FRACTION * known_n


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------


@dataclass
class ScanResult:
    """Summary returned after a scan run.

    Attributes:
        files_scanned (int): Total audio files examined.
        isrcs_found (int): New ISRCs successfully extracted and added to the index.
        already_indexed (int): Files whose ISRC was already present in the index.
        no_isrc (int): Files that had no ISRC tag at all.
        errors (int): Files that could not be read (permission error, corrupt tag, etc.).
        elapsed_sec (float): Wall-clock seconds the scan took.
        error_paths (list[str]): Paths of files that raised errors (capped at 50).
    """

    files_scanned: int = 0
    isrcs_found: int = 0
    already_indexed: int = 0
    no_isrc: int = 0
    errors: int = 0
    elapsed_sec: float = 0.0
    error_paths: list[str] = field(default_factory=list)

    # Maximum error paths stored to avoid unbounded memory use.
    _ERROR_PATH_CAP: int = field(default=50, init=False, repr=False)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _extract_isrc(path: pathlib.Path) -> str | None:
    """Return the ISRC from *path*, cached per (path, mtime_ns, size).

    Download skip logic re-reads every sibling file in an album folder on
    each track; the mtime/size key invalidates when the file changes.
    """
    try:
        st = os.stat(path)
    except OSError:
        return _read_isrc(path)
    return _read_isrc_cached(str(path), st.st_mtime_ns, st.st_size)


@functools.lru_cache(maxsize=4096)
def _read_isrc_cached(path_str: str, mtime_ns: int, size: int) -> str | None:
    return _read_isrc(pathlib.Path(path_str))


def _read_isrc(path: pathlib.Path) -> str | None:
    """Return the ISRC string from *path*'s audio metadata, or None if absent.

    Mirrors the tag keys written by :class:`~tidal_dl.metadata.Metadata`:
        - FLAC  → Vorbis Comment ``ISRC``
        - MP3   → ID3 ``TSRC``
        - MP4/M4A → ``isrc`` atom
        - OGG   → Vorbis Comment ``ISRC``

    Args:
        path (pathlib.Path): Path to the audio file.

    Returns:
        str | None: Upper-cased ISRC string, or None if not found / not readable.
    """
    try:
        audio = mutagen_file(str(path), easy=False)
    except Exception:  # noqa: BLE001 - best-effort, failure is non-fatal
        return None

    if audio is None or audio.tags is None:
        return None

    isrc: str | None = None

    if isinstance(audio, mutagen.flac.FLAC):
        # Vorbis Comment: value is a list of strings
        tags = cast(dict[str, Any], audio.tags)
        values = tags.get("ISRC") or tags.get("isrc")
        if values:
            isrc = values[0] if isinstance(values, list) else str(values)

    elif isinstance(audio, mutagen.mp3.MP3):
        # ID3: TSRC frame, .text is a list
        frames = audio.tags.getall("TSRC")
        for frame in frames:
            text = getattr(frame, "text", [])
            if text:
                isrc = text[0]
                break

    elif isinstance(audio, mutagen.mp4.MP4):
        # iTunes atom: value may be str or bytes
        raw = audio.tags.get("isrc")
        if raw is not None:
            if isinstance(raw, list):
                raw = raw[0] if raw else None
            if isinstance(raw, bytes):
                isrc = raw.decode("utf-8", errors="ignore")
            elif isinstance(raw, mutagen.mp4.MP4FreeForm):
                isrc = bytes(raw).decode("utf-8", errors="ignore")
            elif isinstance(raw, str):
                isrc = raw

    elif isinstance(audio, mutagen.oggvorbis.OggVorbis):
        # Vorbis Comment: same as FLAC
        tags = cast(dict[str, Any], audio.tags)
        values = tags.get("ISRC") or tags.get("isrc")
        if values:
            isrc = values[0] if isinstance(values, list) else str(values)

    if isrc:
        isrc = isrc.strip().upper()
        return isrc if isrc else None

    return None


# ---------------------------------------------------------------------------
# Public scanner
# ---------------------------------------------------------------------------


def flush_record_batch(db: LibraryDB, batch: list[dict]) -> None:
    """Persist already-prepared scan rows atomically without doing more I/O."""
    if not batch:
        return
    with db.write_transaction():
        for item in batch:
            path = item["path"]
            fields = {key: value for key, value in item.items() if key != "path"}
            db.record(path, **fields)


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


def normalize_genre(raw: str | None) -> str | None:
    """Normalize common genre variants to concise display labels."""
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip()
    return _GENRE_MAP.get(cleaned.lower(), cleaned)


def codec_family(info: object | None) -> str:
    """Map a Mutagen stream info object to a normalized codec family string."""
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


def native_codec_from_extension(file_path: pathlib.Path) -> str | None:
    """Infer fallback codec family from extension when Mutagen lacks stream codec info."""
    return {
        ".flac": "flac",
        ".mp3": "mp3",
        ".aac": "aac",
        ".ogg": "ogg",
        ".wav": "pcm",
    }.get(file_path.suffix.casefold())


_GENERIC_TRACK = re.compile(r"^track\s*\d+$", re.IGNORECASE)
_SCENE_RELEASE_TOKENS = frozenset({
    "repack",
    "remastered",
    "remaster",
    "web",
    "cd",
    "vinyl",
    "flac",
    "mp3",
    "proper",
    "internal",
    "retail",
    "readnfo",
})
_SCENE_HEX_HASH = re.compile(r"(?=.*[0-9])(?=.*[a-f])[0-9a-f]{5,8}")
# Identical to album_grouping._DISC_SUBFOLDER (duplicated to avoid an import cycle).
_DISC_FOLDER = re.compile(
    r"(?i)^(?:cd|disc|disk)[\s._-]*\d+$",
)


def _extract_os_error(exc: BaseException) -> OSError | None:
    """Return an OSError from *exc*, explicit ``__cause__``, or exception args.

    Does not follow suppressed ``__context__``: a Mutagen parse failure that
    happens to have an unrelated OSError in context is not treated as transient I/O.
    """
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OSError):
            return current
        for arg in getattr(current, "args", ()):
            if isinstance(arg, BaseException):
                stack.append(arg)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
    return None


def _meaningful(value: str | None, unknown: str) -> bool:
    cleaned = (value or "").strip()
    return bool(cleaned and cleaned.casefold() != unknown.casefold())


def _meaningful_title(value: str | None) -> bool:
    cleaned = (value or "").strip()
    return bool(cleaned and not _GENERIC_TRACK.fullmatch(cleaned))


def structured_path_metadata(
    file_path: pathlib.Path,
    scan_dirs: list[pathlib.Path],
) -> tuple[str, str] | None:
    """Extract (artist, album) from 3-level or 2-level folder layouts under a scan root."""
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
            # parts: artist / [album /] [disc… /] file — fold all trailing disc folders.
            dirs = relative.parts[:-1]
            artist = dirs[0].strip()
            if not artist or is_skipped_scan_dir(artist):
                return None
            idx = len(dirs) - 1
            while idx >= 1 and _DISC_FOLDER.fullmatch(dirs[idx].strip().rstrip(" .")):
                idx -= 1
            if idx < 1:
                # Disc-only layout under the artist (no album folder).
                return artist, ""
            album = dirs[idx].strip()
            if not album:
                return None
            if is_skipped_scan_dir(album):
                return None
            # Keep self-titled 3-level layouts (Artist/Artist/…); blank album only
            # when every intermediate folder was a disc folder (idx < 1 above).
            return artist, album
        if len(relative.parts) == 2:
            folder = relative.parts[0].strip()
            if not folder or is_skipped_scan_dir(folder):
                return None
            for separator in (" - ", " – ", " — "):
                if separator in folder:
                    left, right = folder.split(separator, 1)
                    left = left.strip()
                    right = right.strip()
                    if left and right:
                        return left, right
            return "", folder
    return None


def _clean_scene_segment(segment: str) -> str:
    spaced = re.sub(r"\s{2,}", " ", segment.replace("_", " ")).strip()
    if spaced and (spaced == spaced.lower() or spaced == spaced.upper()):
        return re.sub(
            r"(^|[\s(\[/\-])([a-zA-Z])",
            lambda match: match.group(1) + match.group(2).upper(),
            spaced.lower(),
        )
    return spaced


def _parse_untagged_filename(stem: str) -> tuple[str, str, bool]:
    """Conservatively parse (artist, title, is_scene_slug) from an audio filename stem."""
    body = re.sub(r"^\d{1,3}[\s._-]+", "", stem).strip()
    if not body:
        return "", stem.strip(), False

    if not any(ch.isspace() for ch in body) and "_" in body and "-" in body:
        segments = body.split("-")
        popped_tail = False
        while len(segments) > 1:
            tail = segments[-1].strip()
            if tail.casefold() in _SCENE_RELEASE_TOKENS or _SCENE_HEX_HASH.fullmatch(
                tail.casefold()
            ):
                segments.pop()
                popped_tail = True
            else:
                break
        if popped_tail and len(segments) >= 2:
            artist_clean = _clean_scene_segment(segments[0])
            title_clean = _clean_scene_segment("-".join(segments[1:]))
            return artist_clean, title_clean, True
        if popped_tail:
            return "", _clean_scene_segment(segments[0]), True

    for separator in (" - ", " – ", " — "):
        if separator in body:
            left, right = body.split(separator, 1)
            left = left.strip()
            right = right.strip()
            if left and right:
                return left, right, False

    return "", body, False


def resolve_local_metadata_with_source(
    file_path: pathlib.Path,
    scan_dirs: list[pathlib.Path],
    *,
    title: str = "",
    artist: str = "",
    album: str = "",
) -> tuple[dict, str]:
    """Resolve missing tags using folder/filename conventions and return provenance."""
    embedded_title = title.strip() if _meaningful_title(title) else ""
    embedded_artist = artist.strip() if _meaningful(artist, "Unknown Artist") else ""
    embedded_album = album.strip() if _meaningful(album, "Unknown Album") else ""

    structured = structured_path_metadata(file_path, scan_dirs)
    path_artist, path_album = structured or ("", "")
    if is_skipped_scan_dir(path_artist):
        path_artist = ""
    if is_skipped_scan_dir(path_album):
        path_album = ""

    fn_artist = ""
    fn_title = ""
    is_scene_slug = False
    if not embedded_title or (not embedded_artist and not path_artist):
        fn_artist, fn_title, is_scene_slug = _parse_untagged_filename(file_path.stem)

    resolved_artist = embedded_artist or path_artist or fn_artist or "Unknown Artist"

    resolved_album = embedded_album or path_album
    if path_artist and resolved_album == path_album:
        for separator in (" - ", " – ", " — "):
            prefix = path_artist + separator
            if resolved_album.casefold().startswith(prefix.casefold()):
                resolved_album = resolved_album[len(prefix):].strip()
                break
    resolved_album = resolved_album or "Unknown Album"

    if embedded_title:
        resolved_title = embedded_title
    else:
        stripped_stem = re.sub(r"^\d{1,3}[\s._-]+", "", file_path.stem).strip()
        if fn_artist:
            if is_scene_slug or fn_artist.casefold() == resolved_artist.casefold():
                candidate_title = fn_title
            else:
                candidate_title = stripped_stem
        else:
            candidate_title = fn_title or stripped_stem
        if _meaningful_title(candidate_title):
            resolved_title = candidate_title
        else:
            resolved_title = title.strip() or file_path.stem

    if not _meaningful(resolved_artist, "Unknown Artist") or not _meaningful(
        resolved_album, "Unknown Album"
    ):
        metadata_source = "unresolved"
    elif embedded_artist and embedded_album and embedded_title:
        metadata_source = "embedded"
    else:
        metadata_source = "inferred"

    return {
        "name": resolved_title,
        "artist": resolved_artist,
        "album": resolved_album,
    }, metadata_source


def resolve_local_metadata(
    file_path: pathlib.Path,
    scan_dirs: list[pathlib.Path],
    *,
    title: str = "",
    artist: str = "",
    album: str = "",
) -> dict:
    """Resolve missing tags using folder hierarchy and track filename conventions."""
    resolved, _source = resolve_local_metadata_with_source(
        file_path,
        scan_dirs,
        title=title,
        artist=artist,
        album=album,
    )
    return resolved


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


def extract_release_metadata(easy_tags: object, raw_tags: object) -> dict:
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


_cover_cache_var: ContextVar[dict[str, bool] | None] = ContextVar(
    "cover_dir_cache", default=None
)


@contextmanager
def cover_cache_pass():
    """Scope sibling-cover caching to one scan/reconcile pass and its workers."""
    token = _cover_cache_var.set({})
    try:
        yield
    finally:
        _cover_cache_var.reset(token)


def _sibling_cover_available(parent: pathlib.Path) -> bool:
    """One directory listing per album instead of eight cover-name stats per track."""
    from tidal_dl.helper.release_gallery import COVER_NAMES

    key = str(parent)
    cache = _cover_cache_var.get()
    if cache is not None and key in cache:
        return cache[key]
    wanted = {name.casefold() for name in COVER_NAMES}
    found = False
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.name.casefold() in wanted and entry.is_file():
                    found = True
                    break
    except OSError:
        return False
    if cache is not None:
        cache[key] = found
    return found


def art_available_from_audio(file_path: pathlib.Path, audio: Any) -> bool:
    """Return whether *audio* (a Mutagen parse of *file_path*) or a sibling file has cover art."""
    try:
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
    return _sibling_cover_available(file_path.parent)


def read_metadata(file_path: pathlib.Path, scan_dirs: list[pathlib.Path] | None = None) -> dict | None:
    """Read normalized track, release, and audio-property metadata from *file_path*.

    May raise ``OSError`` for transient I/O failures (including Mutagen-wrapped
    ones). Callers must not settle or persist metadata when that happens.
    Returns ``None`` for non-transient parse/unreadable failures.
    """
    # Imported lazily outside try/except to avoid a module-load cycle with library_db.
    from tidal_dl.helper.library_db.utils import local_quality_label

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
        # easy=True only wraps ID3/MP4/TrueAudio files; other formats return
        # the raw parser, so reuse it instead of parsing the file twice.
        if isinstance(audio, (EasyID3FileType, EasyMP3, EasyMP4, EasyTrueAudio)):
            raw = MutagenFile(file_path)
        else:
            raw = audio
        raw_tags = raw.tags if raw and raw.tags is not None else {}
        isrc = _tag("isrc")
        if not isrc and raw_tags:
            # MP4: stored as freeform atom or direct key
            for key in ("isrc", "----:com.apple.iTunes:isrc", "TSRC"):
                val = raw_tags.get(key)
                if val:
                    if isinstance(val, list):
                        isrc = str(val[0])
                    else:
                        isrc = str(val)
                    break

        release_metadata = extract_release_metadata(audio, raw_tags)

        title_tag = _tag("title") or _tag_scalar(_raw_tag(raw_tags, "TIT2")) or ""
        artist_tag = _tag("artist") or _tag_scalar(_raw_tag(raw_tags, "TPE1")) or ""
        if not _meaningful(artist_tag, "Unknown Artist"):
            artist_tag = (
                release_metadata.get("album_artist")
                or _tag("albumartist")
                or _tag_scalar(_raw_tag(raw_tags, "TPE2"))
                or ""
            )
        album_tag = _tag("album") or _tag_scalar(_raw_tag(raw_tags, "TALB")) or ""

        resolved, metadata_source = resolve_local_metadata_with_source(
            file_path,
            scan_dirs or [],
            title=title_tag,
            artist=artist_tag,
            album=album_tag,
        )
        codec = codec_family(audio.info)
        if codec == "unknown":
            codec = native_codec_from_extension(file_path) or "unknown"

        fmt = file_path.suffix[1:].upper()
        quality = fmt
        if audio.info and getattr(audio.info, "bits_per_sample", None):
            quality = f"{audio.info.sample_rate}Hz/{audio.info.bits_per_sample}bit"
        quality = local_quality_label(quality, fmt, codec)

        audio_digest: str | None = None
        audio_digest_kind: str | None = None
        if isinstance(raw, mutagen.flac.FLAC) and getattr(raw, "info", None) is not None:
            sig = getattr(raw.info, "md5_signature", None)
            if isinstance(sig, int) and not isinstance(sig, bool) and sig > 0:
                audio_digest = f"{sig:032x}"
                audio_digest_kind = "flac_md5"

        return {
            "path": str(file_path),
            **resolved,
            **release_metadata,
            "duration": round(audio.info.length) if audio.info else 0,
            "isrc": isrc,
            "genre": normalize_genre(_tag("genre")),
            "quality": quality,
            "format": fmt,
            "codec": codec,
            "audio_digest": audio_digest,
            "audio_digest_kind": audio_digest_kind,
            "metadata_complete": True,
            "metadata_source": metadata_source,
            "is_local": True,
            "art_available": art_available_from_audio(file_path, raw),
        }
    except Exception as exc:
        os_err = _extract_os_error(exc)
        if os_err is not None:
            raise os_err from exc
        return None


def scan_directory(
    root: pathlib.Path,
    library_db: LibraryDB,
    *,
    dry_run: bool = False,
    on_file: Callable[[pathlib.Path], None] | None = None,
) -> ScanResult:
    """Walk *root* recursively, extract ISRCs, and populate *library_db*.

    Writes are flushed in short ``write_transaction`` batches so ISRC
    extraction never holds the reserved lock. Skipped-directory rows are
    removed only after the walk finishes successfully. A trailing caller
    ``commit()`` is harmless. ``dry_run`` performs no writes.

    Args:
        root (pathlib.Path): Directory to scan recursively.
        library_db (LibraryDB): Library DB to populate with discovered ISRCs.
        dry_run (bool): If True, discover ISRCs but do not mutate *isrc_index*.
        on_file (Callable | None): Optional callback invoked with each file
            path just before it is examined.  Useful for driving a progress bar.

    Returns:
        ScanResult: Summary of the scan.
    """
    result = ScanResult()
    start = time.monotonic()
    pending: list[tuple[str, pathlib.Path]] = []

    def flush_pending() -> None:
        if dry_run or not pending:
            return
        with library_db.write_transaction():
            for isrc, file_path in pending:
                library_db.register_isrc_path(isrc, file_path)
        pending.clear()

    for walk_root, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if not is_skipped_scan_dir(name)]
        for fname in files:
            file_path = pathlib.Path(walk_root) / fname
            if path_has_skipped_scan_dir(file_path):
                continue
            if not file_path.is_file():
                continue
            if file_path.suffix.lower() not in SCAN_EXTENSIONS:
                continue

            if on_file is not None:
                on_file(file_path)

            result.files_scanned += 1

            try:
                isrc = _extract_isrc(file_path)
            except Exception:  # noqa: BLE001 - best-effort, failure is non-fatal
                result.errors += 1
                if len(result.error_paths) < result._ERROR_PATH_CAP:
                    result.error_paths.append(str(file_path))
                continue

            if not isrc:
                result.no_isrc += 1
                continue

            if library_db.has_live_isrc(isrc):
                result.already_indexed += 1
                continue

            if not dry_run:
                pending.append((isrc, file_path))
                if len(pending) >= 50:
                    flush_pending()

            result.isrcs_found += 1

    flush_pending()
    if not dry_run:
        drop_skipped_scan_paths(library_db)
    result.elapsed_sec = time.monotonic() - start
    return result
