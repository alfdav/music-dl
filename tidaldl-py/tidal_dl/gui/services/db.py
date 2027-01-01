"""Sole GUI access seam for LibraryDB handles."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from tidal_dl.helper.cache import TTLCache
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.path import path_config_base

_logger = logging.getLogger(__name__)

_local = threading.local()
_generation = 0
_lock = threading.Lock()
_DB_MAX_AGE = 300
_VERSION_CONNS: dict[str, tuple[int, sqlite3.Connection]] = {}
_VERSION_LOCK = threading.Lock()
_VERSION_GENERATION = 0

T = TypeVar("T")
_ENDPOINT_CACHE = TTLCache(ttl_sec=300, max_entries=64)


def endpoint_cache_get(cache_key: str, version: str | None):
    """Return a cached endpoint value when the version token still matches."""
    if version is None:
        return None
    cached = _ENDPOINT_CACHE.get(cache_key)
    if cached is not None and cached[0] == version:
        return cached[1]
    return None


def endpoint_cache_set(cache_key: str, version: str | None, value) -> None:
    if version is not None:
        _ENDPOINT_CACHE.set(cache_key, (version, value))


def cached_db_read(cache_key: str, version_fn: Callable[[], str | None], build: Callable[[], T]) -> T:
    """Cache a pure-DB read keyed on a version token; skip caching mid-write."""
    version = version_fn()
    cached = endpoint_cache_get(cache_key, version)
    if cached is not None:
        return cached
    payload = build()
    post_version = version_fn()
    if version is not None and post_version == version:
        _ENDPOINT_CACHE.set(cache_key, (version, payload))
    return payload


def _close_version_conns() -> None:
    global _VERSION_GENERATION
    with _VERSION_LOCK:
        for _, conn in _VERSION_CONNS.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass
        _VERSION_CONNS.clear()
        _VERSION_GENERATION += 1


def library_revision(db: LibraryDB, *keys: str) -> str | None:
    """Revision token for the named ``library_meta`` counters, or None.

    The counters are bumped by triggers only when their tables change, so a
    cached view keyed on them survives unrelated commits (play events). The
    file inode is part of the token so a recreated DB file never matches.
    """
    try:
        ino = Path(db.path).stat().st_ino
    except OSError:
        return None
    try:
        values = db.get_metas(keys)
    except (sqlite3.Error, AttributeError):
        return None
    return f"{ino}|" + "|".join(values.get(key, "0") for key in keys)


def library_data_version(db: LibraryDB) -> str | None:
    """SQLite data_version for the library file, or None if unavailable.

    Read from a dedicated reader connection: data_version moves on every commit
    from any other connection (scan, download, play event, grouping decision,
    including writes on library_db()'s own handle), so endpoint caches keyed on
    it cannot serve stale rows.
    """
    path = Path(db.path)
    try:
        ino = path.stat().st_ino
    except OSError:
        return None
    key = str(path)
    with _VERSION_LOCK:
        entry = _VERSION_CONNS.get(key)
        if entry is not None and entry[0] != ino:
            try:
                entry[1].close()
            except sqlite3.Error:
                pass
            entry = None
        if entry is None:
            try:
                # Shared reader connection: requests run on different worker
                # threads; every use holds _VERSION_LOCK.
                conn = sqlite3.connect(path, check_same_thread=False)
            except sqlite3.Error:
                return None
            _VERSION_CONNS[key] = (ino, conn)
        else:
            conn = entry[1]
        try:
            data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
        except sqlite3.Error:
            return None
        return f"{ino}|{_VERSION_GENERATION}|{data_version}"


def _close_thread_db() -> None:
    db = getattr(_local, "db", None)
    if db is not None:
        try:
            db.close()
        except Exception as exc:  # noqa: BLE001
            _logger.debug("Ignoring thread DB close error: %s", exc)
    _local.db = None
    _local.opened_at = 0.0
    _local.generation = -1


def invalidate_library_db() -> None:
    """Bump the shared DB generation so HTTP routes open fresh handles on next read."""
    global _generation
    _close_thread_db()
    _close_version_conns()
    with _lock:
        _generation += 1
    _ENDPOINT_CACHE.clear()
    try:
        from tidal_dl.gui.api.library import clear_cover_url_cache

        clear_cover_url_cache()
    except Exception:  # noqa: BLE001, S110
        pass


def shutdown_library_db() -> None:
    """Best-effort WAL checkpoint and close on app shutdown."""
    db = getattr(_local, "db", None)
    if db is not None and db.check_alive():
        try:
            db.release_transaction()
            db.wal_checkpoint()
        except Exception as exc:  # noqa: BLE001
            _logger.debug("Ignoring shutdown WAL checkpoint error: %s", exc)
    invalidate_library_db()


def get_library_db(
    db_path: Path | None = None,
    *,
    check_alive: bool = True,
    max_age: float | None = None,
) -> LibraryDB:
    """Return the thread-cached handle. Never purges or mutates rows."""
    now = time.time()
    target_path = db_path or (Path(path_config_base()) / "library.db")
    db = getattr(_local, "db", None)
    opened_at = getattr(_local, "opened_at", 0.0)
    generation = getattr(_local, "generation", -1)

    expired = max_age is not None and (now - opened_at) > max_age
    if db is not None and (expired or generation != _generation or db.path != target_path):
        _close_thread_db()
        db = None

    if db is not None and check_alive and not db.check_alive():
        _close_thread_db()
        db = None

    if db is None:
        db = LibraryDB(target_path)
        db.open()
        db.import_legacy_isrc_index(target_path.parent / "isrc_index.json")
        _local.db = db
        _local.opened_at = now
        _local.generation = _generation
    return db


def library_db() -> LibraryDB:
    """The GUI request seam. Callers never close the returned handle."""
    return get_library_db(max_age=_DB_MAX_AGE)


def configured_music_roots(settings_cls=None) -> list[Path]:
    """Configured download and scan roots, even when a volume is unmounted."""
    if settings_cls is None:
        from tidal_dl.config import Settings as settings_cls

    settings = settings_cls()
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


def _root_kept_for_stale_drop(root: Path) -> bool:
    """Whether *root* stays in the drop_stale prefix set.

    Keep the root when it is a directory, when it is missing (unmounted volume:
    ``is_dir()`` is False with no exception), or when ``is_dir()``/``exists()``
    raises ``OSError`` (flaky NAS, permission blip). Only drop the root when the
    path exists and is confirmed not a directory — otherwise every row under an
    absent mount would look unrooted and get deleted.
    """
    try:
        if root.is_dir():
            return True
    except OSError:
        return True
    try:
        if not root.exists():
            return True
    except OSError:
        return True
    return False


def _root_is_live_directory(root: Path) -> bool:
    """True only when *root* is confirmed present as a directory right now."""
    try:
        return root.is_dir()
    except OSError:
        return False


def run_library_maintenance(db: LibraryDB | None = None, *, settings_cls=None) -> None:
    """Explicit ledger maintenance: skipped-row purge and out-of-root stale drop.

    Missing configured roots stay in the drop_stale prefix set so unmounted
    volumes do not look unrooted. Stale drop still requires at least one live
    directory root — otherwise a default path that was never created would
    become the sole prefix and purge every real library row on startup.
    """
    from tidal_dl.helper.library_scanner import drop_stale_library_rows, purge_skipped_library_rows

    handle = db if db is not None else library_db()
    purge_skipped_library_rows(handle)
    roots = [
        root for root in configured_music_roots(settings_cls)
        if _root_kept_for_stale_drop(root)
    ]
    if not roots:
        return
    if not any(_root_is_live_directory(root) for root in roots):
        return
    drop_stale_library_rows(handle, roots)
