"""Library index: scan and path-heal lifecycle, progress state, and exclusive busy state."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from mutagen import File as MutagenFile

from tidal_dl.config import Settings
from tidal_dl.constants import (
    NAS_HEARTBEAT_DEFAULT_SEC,
    NAS_HEARTBEAT_MIN_SEC,
    clamp_nas_heartbeat_interval,
)
from tidal_dl.helper import release_enrichment
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_db.utils import (
    canonical_library_path,
    library_path_forms,
    prefer_listed_spelling,
    sqlite_int64,
)
from tidal_dl.helper.library_reconcile import (
    RECONCILE_MIN_INTERVAL_SEC,
    _row_identity,
    canon_path,
    should_skip_mass_missing,
)
from tidal_dl.helper.library_scanner import (
    LIBRARY_AUDIO_EXTENSIONS,
    art_available_from_audio,
    clear_cover_cache,
    drop_skipped_scan_paths,
    drop_stale_library_rows,
    flush_record_batch,
    is_skipped_scan_dir,
    music_root_offline,
    music_root_online,
    normalize_genre,
    path_has_skipped_scan_dir,
    read_metadata,
)
from tidal_dl.helper.path import path_config_base

logger = logging.getLogger("music-dl.library_index")

_AUDIO_EXTENSIONS = set(LIBRARY_AUDIO_EXTENSIONS)
_read_metadata = read_metadata
_UNREADABLE_ROOT_ERROR = "Library folder is not readable — library kept"

_playback_migration_cache: dict[str, str] = {}
_playback_migration_lock = threading.Lock()


def playback_migrated_path(path: str) -> str | None:
    nfc, nfd = library_path_forms(path)
    with _playback_migration_lock:
        for key in (path, nfc, nfd):
            hit = _playback_migration_cache.get(key)
            if hit is not None:
                return hit
    return None


def remember_playback_migrations(migrations: list[tuple[str, str]]) -> None:
    with _playback_migration_lock:
        for old_path, new_path in migrations:
            nfc, nfd = library_path_forms(old_path)
            for key in dict.fromkeys((old_path, nfc, nfd)):
                _playback_migration_cache[key] = new_path


def _has_local_art(file_path: Path) -> bool:
    """Return whether an audio file has embedded or sibling cover art."""
    try:
        audio = MutagenFile(str(file_path))
    except Exception:  # noqa: BLE001
        audio = None
    return art_available_from_audio(file_path, audio)


def _meta_art(meta: dict | None, file_path: Path) -> bool:
    if meta and "art_available" in meta:
        return bool(meta["art_available"])
    return _has_local_art(file_path)


def library_db() -> LibraryDB:
    from tidal_dl.gui.services.db import library_db as open_db

    return open_db()


def invalidate_library_db() -> None:
    from tidal_dl.gui.services.db import invalidate_library_db as invalidate

    invalidate()


def run_library_maintenance(db: LibraryDB, *, settings_cls=None) -> None:
    from tidal_dl.gui.services.db import run_library_maintenance as maintain

    maintain(db, settings_cls=settings_cls)


def configured_music_roots(settings_cls=None) -> list[Path]:
    from tidal_dl.gui.services.db import configured_music_roots as roots

    return roots(settings_cls)


def _record_completion(db: LibraryDB, key: str) -> None:
    """Persist a completion timestamp for diagnostics."""
    try:
        with db.write_transaction():
            db.set_meta(key, str(time.time()))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record %s: %s", key, exc)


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


def _flush_scan_records(db: LibraryDB, records: list[dict]) -> None:
    """Write a short batch so FS work never sits in a writer txn."""
    flush_record_batch(db, records)
    records.clear()


_METADATA_READ_WORKERS = 8


def _read_file_metadata(
    file_path: Path,
    scan_dirs: list[Path],
    allowed_dirs: list[str],
    *,
    require_file: bool = False,
) -> tuple[dict | None, bool, dict, tuple[str, str] | None]:
    """Read tags, art presence, and file identity for one path (thread-safe)."""
    try:
        if require_file and not file_path.is_file():
            return None, False, {}, ("skip", "NotFound")
        meta = _read_metadata(file_path, scan_dirs)
        art_available = _meta_art(meta, file_path)
        identity_fields = _file_identity_fields(file_path, allowed_dirs=allowed_dirs)
        return meta, art_available, identity_fields, None
    except OSError as exc:
        return None, False, {}, ("io", type(exc).__name__)
    except (OverflowError, ValueError) as exc:
        return None, False, {}, ("skip", type(exc).__name__)


def _configured_music_paths() -> list[Path]:
    """Configured music roots even when the share is currently offline."""
    settings = Settings()
    dirs: list[Path] = []
    raw_paths = [settings.data.download_base_path]
    if settings.data.scan_paths:
        raw_paths.extend(settings.data.scan_paths.split(","))
    for raw in raw_paths:
        value = str(raw or "").strip()
        if not value:
            continue
        expanded = Path(value).expanduser()
        if expanded not in dirs:
            dirs.append(expanded)
    return dirs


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
        logger.warning("Skipping file: %s", type(exc).__name__)
        return {}


def _backfill_file_identity(
    db: LibraryDB,
    disk_paths: set[str] | None,
    scan_dirs: list[Path],
    on_disk_by_key: dict[str, str] | None = None,
) -> int:
    """Stat live rows written before file identity existed."""
    paths = db.paths_missing_file_size()
    db.commit()
    allowed = [str(directory) for directory in scan_dirs]
    listing = on_disk_by_key or {}
    updates: list[tuple] = []
    for path in paths:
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
            logger.warning("Skipping file: %s", type(exc).__name__)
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


def _index_reconciled_file(
    db: LibraryDB,
    file_path: Path,
    identity,
    meta: dict | None,
) -> None:
    if meta is None:
        db.record(
            str(file_path),
            status="unreadable",
            codec="unknown",
            metadata_complete=True,
            art_available=_has_local_art(file_path),
            file_size=identity.size,
            file_mtime=identity.mtime,
            file_inode=sqlite_int64(identity.inode),
            file_device=sqlite_int64(identity.device),
        )
        return
    db.record(
        str(file_path),
        status="tagged" if meta.get("isrc") else "needs_isrc",
        isrc=meta.get("isrc") or None,
        artist=meta.get("artist") or identity.artist,
        title=meta.get("name") or meta.get("title") or identity.title,
        album=meta.get("album") or identity.album,
        album_artist=meta.get("album_artist"),
        release_date=meta.get("release_date"),
        track_number=meta.get("track_number"),
        track_total=meta.get("track_total"),
        disc_number=meta.get("disc_number"),
        disc_total=meta.get("disc_total"),
        musicbrainz_release_id=meta.get("musicbrainz_release_id"),
        musicbrainz_release_group_id=meta.get("musicbrainz_release_group_id"),
        provider_namespace=meta.get("provider_namespace"),
        provider_album_id=meta.get("provider_album_id"),
        barcode=meta.get("barcode"),
        duration=meta.get("duration") if meta.get("duration") is not None else identity.duration,
        genre=meta.get("genre"),
        quality=meta.get("quality"),
        fmt=meta.get("format") or meta.get("fmt"),
        codec=meta.get("codec") or identity.codec or "unknown",
        metadata_complete=True,
        metadata_source=meta.get("metadata_source"),
        audio_digest=meta.get("audio_digest"),
        audio_digest_kind=meta.get("audio_digest_kind"),
        art_available=_meta_art(meta, file_path),
        file_size=identity.size,
        file_mtime=identity.mtime,
        file_inode=sqlite_int64(identity.inode),
        file_device=sqlite_int64(identity.device),
    )


def _path_reconciler(db: LibraryDB, scan_dirs: list[Path]):
    from tidal_dl.helper.library_reconcile import PathReconciler

    def read_metadata_for(file_path: Path) -> dict | None:
        return _read_metadata(file_path, scan_dirs)

    def index_file(file_path: Path, identity, meta: dict | None) -> None:
        _index_reconciled_file(db, file_path, identity, meta)

    return PathReconciler(
        db,
        scan_dirs,
        read_metadata=read_metadata_for,
        index_file=index_file,
    )


def _dir_signatures_unchanged(db: LibraryDB, scan_dirs: list[Path]) -> bool:
    """True when every walked directory matches its stored signature."""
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
    """Heal moved/missing paths. Distinct from metadata repair."""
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
    """Identity-migrate rows before the scan indexes new paths or prunes old ones."""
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
            vanished.append(_row_identity(row))

    listing = on_disk_by_key or {}
    appeared = []
    appeared_by_path: dict[str, FileIdentity] = {}
    for path in appeared_paths:
        file_path = Path(listing.get(path, path))
        try:
            st = file_path.stat()
        except OSError:
            continue
        # Transient metadata I/O must not drop the appeared path: inode/size
        # identity is enough to migrate play counts and favorites onto the
        # new path. Tag fields stay empty until a later successful read.
        meta = None
        try:
            meta = _read_metadata(file_path, scan_dirs)
        except OSError:
            meta = None
        except (OverflowError, ValueError) as exc:
            logger.warning("Skipping file: %s", type(exc).__name__)
            continue
        try:
            identity = identity_from_stat(file_path, st, meta)
        except (OverflowError, ValueError) as exc:
            logger.warning("Skipping file: %s", type(exc).__name__)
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
    remember_playback_migrations(kept)
    return {canonical_library_path(old) for old, _new in kept}


def _unreadable_roots(scan_dirs: list[Path], unreadable: Iterable[str]) -> list[Path]:
    """Configured roots that exist but could not be listed."""
    bad = {canon_path(path) for path in unreadable}
    return [root for root in scan_dirs if canon_path(root) in bad]


def _under_any_dir(path: str, directories: set[str]) -> bool:
    """True when *path* is one of *directories* or a file inside one."""
    from tidal_dl.helper.library_reconcile import _is_under

    if not path or not directories:
        return False
    return _is_under(path, directories)


def _scan_root_unlistable(root: Path) -> bool:
    """True when a configured directory cannot be listed."""
    actual = os.path.normpath(os.fspath(root))
    try:
        os.stat(actual)
        with os.scandir(actual):
            return False
    except OSError:
        return True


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
        identities[actual] = _file_identity_fields(Path(actual), allowed_dirs=allowed)
    if needs:
        db.align_stored_paths(on_disk_by_key, identities, canonical_library_path)


def _identityless_keys(db: LibraryDB) -> set[str]:
    """Rows stored before the identity columns existed."""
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
    """Rescan: re-read only files whose stored identity no longer matches disk."""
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
            changed.add(key)
            continue
        size, mtime = row.get("file_size"), row.get("file_mtime")
        if size is None or mtime is None:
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
    """Rewrite stored path prefixes when a volume remounts under a different name."""
    stored_paths = db.sample_paths(10)
    if not stored_paths:
        return

    for scan_dir in scan_dirs:
        current_prefix = str(scan_dir)
        if any(_stored_under_prefix(p, current_prefix) for p in stored_paths):
            continue
        scan_parent = str(Path(current_prefix).parent)
        scan_leaf = Path(current_prefix).name
        old_prefix = None
        for sp in stored_paths:
            # os.sep so remount detection also works on Windows paths.
            parent_sep = scan_parent + os.sep
            if not sp.startswith(parent_sep):
                continue
            remainder = sp[len(parent_sep):]
            stored_leaf = remainder.split(os.sep)[0]
            if stored_leaf != scan_leaf:
                old_prefix = scan_parent + os.sep + stored_leaf
                break
        if not old_prefix:
            continue
        count = db.count_paths_under_prefix(old_prefix)
        if count == 0:
            continue
        new_prefix = current_prefix
        logger.info("Volume remount detected: rewriting %d paths", count)
        db.rewrite_volume_prefix(old_prefix, new_prefix)
        logger.info("Volume prefix migration complete — %d paths updated", count)


_nas_heartbeat_last: dict[str, bool] = {}


def nas_heartbeat_once() -> dict[str, bool]:
    """Touch each music root so SMB sessions stay active; heal when one returns."""
    statuses: dict[str, bool] = {}
    reconnected = False
    for root in _configured_music_paths():
        key = str(root)
        try:
            online = music_root_online(root, library_db)
        except Exception:  # noqa: BLE001
            online = False
        previous = _nas_heartbeat_last.get(key)
        if previous is False and online:
            reconnected = True
        _nas_heartbeat_last[key] = online
        statuses[key] = online
    if reconnected:
        try:
            default_index.request_heal(force=True)
        except Exception:  # noqa: BLE001, S110
            pass
    return statuses


def _nas_heartbeat_config() -> tuple[bool, int]:
    try:
        data = Settings().data
        enabled = bool(getattr(data, "nas_heartbeat_enabled", True))
        interval = clamp_nas_heartbeat_interval(
            getattr(data, "nas_heartbeat_interval_sec", NAS_HEARTBEAT_DEFAULT_SEC)
        )
    except Exception:  # noqa: BLE001
        enabled, interval = True, NAS_HEARTBEAT_DEFAULT_SEC
    return enabled, interval


def run_nas_heartbeat(stop_event: threading.Event) -> None:
    """Background thread: keep NAS mounts warm and heal after reconnect."""
    while not stop_event.is_set():
        enabled, interval = _nas_heartbeat_config()
        statuses: dict[str, bool] = {}
        failed = False
        if enabled:
            try:
                statuses = nas_heartbeat_once()
            except Exception:  # noqa: BLE001, S110
                failed = True
        if not enabled:
            delay = 30.0
        elif failed or (statuses and not all(statuses.values())):
            delay = float(min(interval, NAS_HEARTBEAT_MIN_SEC))
        else:
            delay = float(interval)
        if stop_event.wait(delay):
            return


class LibraryIndex:
    """One exclusive scan/heal lifecycle with progress and busy state."""

    def __init__(self) -> None:
        self._scan_lock = threading.Lock()
        self._scan_running = False
        self._scan_progress = _new_scan_progress()
        self._reconcile_running = False
        self._reconcile_last_at = 0.0
        self._reconcile_progress = _new_reconcile_progress()

    def _update_scan_progress(self, **overrides) -> None:
        with self._scan_lock:
            self._scan_progress = {**self._scan_progress, **overrides}

    def _update_reconcile_progress(self, **overrides) -> None:
        with self._scan_lock:
            self._reconcile_progress = {**self._reconcile_progress, **overrides}

    def _complete_scan_progress(self, **overrides) -> None:
        with self._scan_lock:
            self._scan_running = False
            self._scan_progress = {**self._scan_progress, **overrides}

    def _complete_reconcile_progress(self, *, last_at: bool = False, **overrides) -> None:
        with self._scan_lock:
            self._reconcile_running = False
            self._reconcile_progress = {**self._reconcile_progress, **overrides}
            if last_at:
                self._reconcile_last_at = time.time()

    def scan_status(self) -> dict:
        with self._scan_lock:
            return {"scanning": self._scan_running, **self._scan_progress}

    def reconcile_status(self) -> dict:
        with self._scan_lock:
            return {"reconciling": self._reconcile_running, **self._reconcile_progress}

    def writer_busy(self) -> bool:
        with self._scan_lock:
            return self._scan_running or self._reconcile_running

    def request_scan(self, *, rescan: bool = False, force: bool = False) -> dict:
        with self._scan_lock:
            if self._scan_running or self._reconcile_running:
                return {"status": "already_running", **self._scan_progress}
            self._scan_running = True
            self._scan_progress = _new_scan_progress(phase="preparing")

        thread = threading.Thread(
            target=self._background_scan, args=(rescan, force), daemon=True
        )
        thread.start()
        return {"status": "started"}

    def request_heal(self, *, force: bool = False) -> dict:
        """Debounced incremental path heal. Never runs two jobs concurrently."""
        now = time.time()
        with self._scan_lock:
            if self._scan_running or self._reconcile_running:
                return {"status": "already_running", **self._reconcile_progress}
            if not force and self._reconcile_last_at and (now - self._reconcile_last_at) < RECONCILE_MIN_INTERVAL_SEC:
                return {"status": "debounced", **self._reconcile_progress}
            self._reconcile_running = True
            self._reconcile_progress = _new_reconcile_progress(phase="preparing")

        thread = threading.Thread(target=self._background_path_reconcile, daemon=True)
        thread.start()
        return {"status": "started"}

    def run_scan_blocking(self, *, rescan: bool = False, force: bool = False) -> None:
        """Synchronous scan hook for tests and callers that own the thread."""
        with self._scan_lock:
            if self._scan_running or self._reconcile_running:
                return
            self._scan_running = True
            self._scan_progress = _new_scan_progress(phase="preparing")
        self._background_scan(rescan, force)

    def run_heal_blocking(self, *, force: bool = False) -> None:
        """Synchronous heal hook for tests and callers that own the thread."""
        with self._scan_lock:
            if self._scan_running or self._reconcile_running:
                return
            if not force and self._reconcile_last_at and (time.time() - self._reconcile_last_at) < RECONCILE_MIN_INTERVAL_SEC:
                return
            self._reconcile_running = True
            self._reconcile_progress = _new_reconcile_progress(phase="preparing")
        self._background_path_reconcile()

    def _finish_album_scan(self, db: LibraryDB) -> None:
        """Release scan resources, then score and enrich off the scan thread."""
        invalidate_library_db()
        release_enrichment.schedule_album_enrichment()

    def _reconcile_library_rows(
        self, db: LibraryDB, *, scan_dirs: list[Path], on_progress=None
    ) -> int:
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
        if not eligible:
            return 0
        report = on_progress or self._update_scan_progress
        report(phase="repairing", scanned=0, total=total, done=False)
        allowed_dirs = [str(directory) for directory in scan_dirs]
        workers = min(_METADATA_READ_WORKERS, len(eligible))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for offset in range(0, total, 100):
                chunk = eligible[offset:offset + 100]
                results = list(pool.map(
                    lambda row: _read_file_metadata(
                        Path(row["path"]), scan_dirs, allowed_dirs, require_file=True
                    ),
                    chunk,
                ))
                for row, (meta, art_available, identity_fields, err) in zip(chunk, results):
                    if err or (meta is None and not identity_fields):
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
                            "metadata_source": meta.get("metadata_source"),
                            "audio_digest": meta.get("audio_digest"),
                            "audio_digest_kind": meta.get("audio_digest_kind"),
                            "art_available": art_available,
                            **identity_fields,
                        })
                    else:
                        pending.append({
                            "path": row["path"],
                            "status": "unreadable",
                            "codec": "unknown",
                            "metadata_complete": True,
                            **identity_fields,
                        })
                    repaired += 1
                    report(phase="repairing", scanned=repaired, total=total, done=False)
                    if len(pending) >= 50:
                        _flush_scan_records(db, pending)
        _flush_scan_records(db, pending)
        return repaired

    def _background_path_reconcile(self) -> None:
        db = None
        clear_cover_cache()
        self._update_reconcile_progress(phase="walking")
        try:
            scan_dirs = _scan_directories()
            if any(_scan_root_unlistable(root) for root in scan_dirs):
                logger.warning("Library folder is not readable — skipping reconcile to preserve cache")
                self._complete_reconcile_progress(
                    phase="error",
                    done=True,
                    error=_UNREADABLE_ROOT_ERROR,
                    last_at=True,
                )
                return
            db = library_db()
            if scan_dirs:
                _migrate_volume_prefixes(db, scan_dirs)
            result = _run_path_reconcile(
                db, scan_dirs, on_progress=self._update_reconcile_progress
            )
            unreadable_roots = _unreadable_roots(scan_dirs, result.skipped_dirs)
            repaired = 0
            if not unreadable_roots:
                repaired = self._reconcile_library_rows(
                    db,
                    scan_dirs=scan_dirs,
                    on_progress=lambda **kw: self._update_reconcile_progress(
                        phase=kw.get("phase", "repairing"),
                        scanned=kw.get("scanned", 0),
                        total=kw.get("total", 0),
                    ),
                )
            if not result.unchanged:
                dropped = drop_skipped_scan_paths(db)
                if dropped:
                    logger.info("Dropped %d rows under skipped directories", dropped)
            if unreadable_roots:
                logger.warning("Library folder is not readable — skipping reconcile to preserve cache")
            if not unreadable_roots:
                _record_completion(db, "last_reconcile_at")
            remember_playback_migrations(result.migrations)
            if not result.unchanged or repaired:
                self._finish_album_scan(db)
                db = None
            else:
                invalidate_library_db()
                db = None
            self._complete_reconcile_progress(
                phase="error" if unreadable_roots else "done",
                done=True,
                migrated=len(result.migrations),
                indexed=len(result.indexed),
                missing=len(result.marked_missing),
                directory_moves=len(result.directory_moves),
                error=_UNREADABLE_ROOT_ERROR if unreadable_roots else None,
                last_at=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Path reconcile failed: %s", exc)
            self._complete_reconcile_progress(phase="error", done=True, error=str(exc))
        finally:
            if db is not None:
                db.release_transaction()
            with self._scan_lock:
                self._reconcile_running = False

    def _background_scan(self, rescan: bool, force: bool = False) -> None:
        """Walk all configured dirs, read tags for unknown files, prune deleted ones."""
        clear_cover_cache()
        full_walk = rescan or force
        db = None
        self._update_scan_progress(**_new_scan_progress(phase="preparing"))
        try:
            scan_dirs = _scan_directories()
            _backup_library_db(Path(path_config_base()) / "library.db")
            db = library_db()

            if scan_dirs:
                _migrate_volume_prefixes(db, scan_dirs)

            db.collapse_unicode_path_twins()
            db.commit()

            dropped_unrooted = drop_stale_library_rows(db, configured_music_roots(Settings))
            if dropped_unrooted:
                logger.info("Dropped %d rows outside music roots", dropped_unrooted)

            if not scan_dirs:
                logger.warning("No scan directories reachable — skipping scan to preserve cache")
                self._complete_scan_progress(phase="done", scanned=0, total=0, done=True, error=None)
                return

            if any(music_root_offline(root, db) for root in scan_dirs):
                logger.warning("Library folder is offline — skipping scan to preserve cache")
                # Must COMPLETE (not just update) progress: without resetting
                # _scan_running, one offline scan blocks every future scan
                # until process restart.
                self._complete_scan_progress(
                    phase="error", scanned=0, total=0, done=True, error=_UNREADABLE_ROOT_ERROR
                )
                return

            prior_known = {canonical_library_path(path) for path in db.known_paths()}
            known = set() if force else set(prior_known)
            legacy_keys = _identityless_keys(db) if rescan and not force else set()
            db.commit()

            if not full_walk and _dir_signatures_unchanged(db, scan_dirs):
                logger.info("Directory signatures unchanged — skipping walk")
                db.stamp_complete_identity_rows()
                backfilled = _backfill_file_identity(db, None, scan_dirs)
                if backfilled:
                    logger.info("Backfilled file identity for %d rows", backfilled)
                repaired = self._reconcile_library_rows(db, scan_dirs=scan_dirs)
                if repaired:
                    logger.info("Repaired metadata for %d cached rows", repaired)
                dropped = drop_skipped_scan_paths(db)
                if dropped:
                    logger.info("Dropped %d rows under skipped directories", dropped)
                _record_completion(db, "last_scan_at")
                self._finish_album_scan(db)
                db = None
                self._complete_scan_progress(phase="done", scanned=0, total=0, done=True, error=None)
                return

            self._update_scan_progress(phase="discovering", scanned=0, total=0, done=False, error=None)
            on_disk_by_key: dict[str, str] = {}
            walk_errors: set[str] = set()
            discovery_failures: set[str] = set()

            def _on_walk_error(exc: OSError) -> None:
                if exc.filename:
                    walk_errors.add(canonical_library_path(os.path.normpath(str(exc.filename))))

            for scan_dir in scan_dirs:
                for walk_root, dirs, files in os.walk(scan_dir, onerror=_on_walk_error):
                    dirs[:] = [name for name in dirs if not is_skipped_scan_dir(name)]
                    for fname in files:
                        f = Path(walk_root) / fname
                        try:
                            if path_has_skipped_scan_dir(f):
                                continue
                            if f.is_symlink():
                                continue
                            if f.suffix.lower() not in _AUDIO_EXTENSIONS:
                                continue
                            listed = str(f)
                            key = canonical_library_path(listed)
                            on_disk_by_key[key] = prefer_listed_spelling(on_disk_by_key.get(key), listed)
                        except (OSError, OverflowError, ValueError) as exc:
                            logger.warning("Skipping file: %s", type(exc).__name__)
                            discovery_failures.add(
                                canonical_library_path(os.path.normpath(str(f)))
                            )
                            continue
                        self._update_scan_progress(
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
                logger.warning(
                    "%d library folder(s) not readable — skipping scan to preserve cache",
                    len(unreadable_roots),
                )
                self._complete_scan_progress(phase="error", done=True, error=_UNREADABLE_ROOT_ERROR)
                return

            _align_scan_spellings(db, on_disk_by_key, scan_dirs)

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
            io_error_dirs: set[str] = set()
            self._update_scan_progress(
                phase="indexing",
                scanned=0,
                total=len(new_paths),
                done=False,
            )
            allowed = [str(directory) for directory in scan_dirs]
            path_list = list(new_paths)
            if path_list:
                workers = min(_METADATA_READ_WORKERS, len(path_list))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for offset in range(0, len(path_list), 100):
                        batch = path_list[offset:offset + 100]
                        listed_batch = [on_disk_by_key.get(path_str, path_str) for path_str in batch]
                        results = list(pool.map(
                            lambda listed: _read_file_metadata(Path(listed), scan_dirs, allowed),
                            listed_batch,
                        ))
                        for listed, (meta, art_available, identity_fields, err) in zip(listed_batch, results):
                            if err:
                                kind, error_name = err
                                if kind == "io":
                                    io_error_dirs.add(canon_path(str(Path(listed).parent)))
                                logger.warning("Skipping file: %s", error_name)
                                continue
                            if meta:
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
                                    "metadata_source": meta.get("metadata_source"),
                                    "audio_digest": meta.get("audio_digest"),
                                    "audio_digest_kind": meta.get("audio_digest_kind"),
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
                            self._update_scan_progress(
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
                    logger.info("Backfilled file identity for %d rows", backfilled)

            if not force:
                repaired = self._reconcile_library_rows(db, scan_dirs=scan_dirs)
                if repaired:
                    logger.info("Repaired metadata for %d cached rows", repaired)

            self._update_scan_progress(phase="sweeping", scanned=0, total=0, done=False)
            dropped = drop_skipped_scan_paths(db)
            if dropped:
                logger.info("Dropped %d rows under skipped directories", dropped)
            prune_base = prior_known if full_walk else known
            stale = prune_base - disk_paths
            skipped_stale = {path for path in stale if path_has_skipped_scan_dir(path)}
            unreadable_stale = {path for path in stale if _under_any_dir(path, protected)}
            prune = stale - skipped_stale - unreadable_stale - migrated_old
            if should_skip_mass_missing(len(prune_base), len(prune)):
                logger.warning(
                    "Skipping prune: %d/%d paths would be removed — possible volume remount",
                    len(prune),
                    len(prune_base),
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

            self._update_scan_progress(phase="finalizing", scanned=0, total=0, done=False)

            try:
                rec = _path_reconciler(db, scan_dirs)
                current, unreadable = rec.walk_dirs()
                with db.write_transaction():
                    db.replace_dir_signatures(
                        {
                            path: info.signature
                            for path, info in current.items()
                            if path not in io_error_dirs
                        },
                        checked_at=int(time.time()),
                        keep_dirs=unreadable | io_error_dirs,
                    )
            except OSError:
                pass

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
                                genre = normalize_genre(str(raw[0]))
                            elif raw:
                                genre = normalize_genre(str(raw))
                            else:
                                genre = None
                            if genre:
                                genre_updates.append((genre, path_str))
                    except Exception:  # noqa: BLE001, S110
                        pass
                if genre_updates:
                    with db.write_transaction():
                        db.set_genre_batch(genre_updates)

            _record_completion(db, "last_scan_at")
            run_library_maintenance(db, settings_cls=Settings)
            self._finish_album_scan(db)
            db = None
            self._complete_scan_progress(
                phase="done",
                done=True,
                scanned=indexed,
                total=len(new_paths),
                error=None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Scan failed: %s", exc)
            self._complete_scan_progress(phase="error", done=True, error=str(exc))
        finally:
            if db is not None:
                db.release_transaction()
            with self._scan_lock:
                self._scan_running = False


default_index = LibraryIndex()
