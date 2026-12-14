"""Shared LibraryDB accessor for GUI API routes."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.path import path_config_base

_logger = logging.getLogger(__name__)

_db: LibraryDB | None = None  # Compatibility alias for tests/debugging.
_local = threading.local()
_generation = 0
_lock = threading.Lock()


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


def invalidate_db_cache() -> None:
    """Bump the shared DB generation so HTTP routes open fresh handles on next read."""
    global _db, _generation
    _close_thread_db()
    _db = None
    with _lock:
        _generation += 1


_invalidate_db_cache = invalidate_db_cache


def shutdown_db_cache() -> None:
    """Best-effort WAL checkpoint and close on app shutdown."""
    db = getattr(_local, "db", None)
    if db is not None and getattr(db, "_conn", None) is not None:
        try:
            db.release_transaction()
            db._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception as exc:  # noqa: BLE001
            _logger.debug("Ignoring shutdown WAL checkpoint error: %s", exc)
    invalidate_db_cache()


def get_library_db(
    db_path: Path | None = None,
    *,
    check_alive: bool = True,
    max_age: float | None = None,
) -> LibraryDB:
    global _db
    now = time.time()
    target_path = db_path or (Path(path_config_base()) / "library.db")
    db = getattr(_local, "db", None)
    opened_at = getattr(_local, "opened_at", 0.0)
    generation = getattr(_local, "generation", -1)

    expired = max_age is not None and (now - opened_at) > max_age
    if db is not None and (expired or generation != _generation or db._path != target_path):
        _close_thread_db()
        db = None

    if db is not None and check_alive:
        try:
            db._conn.execute("SELECT 1")
        except Exception:  # noqa: BLE001
            _close_thread_db()
            db = None

    if db is None:
        db = LibraryDB(target_path)
        db.open()
        db.import_legacy_isrc_index(target_path.parent / "isrc_index.json")
        _local.db = db
        _local.opened_at = now
        _local.generation = _generation
        _db = db

    from tidal_dl.helper.library_scanner import purge_skipped_library_rows

    purge_skipped_library_rows(db)
    return db
