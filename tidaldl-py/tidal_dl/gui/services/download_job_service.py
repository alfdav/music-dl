from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from enum import StrEnum
from pathlib import Path
from typing import Any

import requests

from tidal_dl.constants import COVER_NAME, EXTENSION_LYRICS, QUALITY_STRING_TO_ENUM
from tidal_dl.download.api_pacing import retry_after_seconds, shared_pacer
from tidal_dl.download.items import UNAVAILABLE_ON_TIDAL_REASON
from tidal_dl.download.streams import (
    _EXPECTED_CODECS,
    _HIRES_TIERS,
    _LOSSLESS_TIERS,
    QualityMismatchError,
)
from tidal_dl.gui.services.job_events import JobEventHub
from tidal_dl.gui.services.job_models import (
    ACTIVE_JOB_STATUSES,
    DownloadJob,
    JobKind,
    JobStatus,
    UpgradeJobInput,
    is_irrevocable_upgrade_indexing,
)
from tidal_dl.gui.services.upgrade_jobs import (
    cleanup_replaced_track_files,
    norm,
    resolve_tidal_album,
)
from tidal_dl.helper.library_db import LibraryDB, is_sqlite_lock_error
from tidal_dl.helper.path import format_path_media, path_config_base
from tidal_dl.model.downloader import DownloadOutcome

logger = logging.getLogger("music-dl.gui")


class CancelTargetBusyError(RuntimeError):
    """Raised when SQLite is too busy to identify targeted cancellation jobs."""
_REAL_TIME_SLEEP = time.sleep
_LOSSLESS_CODECS = frozenset({"flac", "alac", "pcm"})
_LOSSY_TIERS = frozenset({"LOW", "HIGH"})
_LOSSY_CODECS = frozenset({"aac", "mp3", "ogg"})
Settings: Any = None
Tidal: Any = None
Download: Any = None
register_downloaded_track: Any = None


class CancelAllState(StrEnum):
    """Lifecycle of a queue-wide cancel request (all fields guarded by ``_cancel_lock``).

    * ``IDLE``       -- no cancel-all intent.
    * ``CANCELLING`` -- cancel-all active (``_cancel_all``) or its cutoff still
                        recorded; the DB cancel is in progress or workers are
                        acknowledging it.
    * ``DEFERRED``   -- the DB cancel was deferred; a retry thread owns the
                        generation (``_cancel_all_pending_generation``), so the
                        invariant "queued rows cancelled or cancel retried"
                        holds until the retry succeeds or terminates.

    ``_cancel_all`` is released only through
    ``_release_cancel_all_if_quiesced_locked`` (workers quiesced) or when a
    generation terminates (success, supersede, non-lock error, or exhaustion).
    """

    IDLE = "idle"
    CANCELLING = "cancelling"
    DEFERRED = "deferred"


def _download_dependencies() -> tuple[Any, Any, Any]:
    global Settings, Tidal, Download
    if Settings is None or Tidal is None:
        from tidal_dl.config import Settings as _Settings
        from tidal_dl.config import Tidal as _Tidal

        Settings = Settings or _Settings
        Tidal = Tidal or _Tidal
    if Download is None:
        from tidal_dl.download import Download as _Download

        Download = _Download
    return Settings, Tidal, Download


def _upgrade_dependencies() -> tuple[Any, Any, Any, Any, Any]:
    global register_downloaded_track
    settings_cls, tidal_cls, download_cls = _download_dependencies()
    if register_downloaded_track is None:
        from tidal_dl.download import register_downloaded_track as _register_downloaded_track

        register_downloaded_track = _register_downloaded_track
    return settings_cls, tidal_cls, download_cls, DownloadOutcome, register_downloaded_track


def _iter_download_files(root: Path, extensions: set[str]) -> Iterable[Path]:
    from tidal_dl.helper.library_scanner import is_skipped_scan_dir, path_has_skipped_scan_dir

    if not root.is_dir():
        return
    for walk_root, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if not is_skipped_scan_dir(name)]
        for fname in files:
            file_path = Path(walk_root) / fname
            if path_has_skipped_scan_dir(file_path):
                continue
            if file_path.suffix.lower() not in extensions:
                continue
            yield file_path


def _prepare_downloaded_file(
    file_path: Path,
    roots: list[Path],
    known: set[str],
    *,
    metadata_reader: Callable[[Path, list[Path] | None], dict | None] | None = None,
) -> dict | None:
    from tidal_dl.helper.library_scanner import (
        LIBRARY_AUDIO_EXTENSIONS,
        path_has_skipped_scan_dir,
        read_metadata,
    )

    if path_has_skipped_scan_dir(file_path):
        return None
    if file_path.suffix.lower() not in LIBRARY_AUDIO_EXTENSIONS:
        return None
    from tidal_dl.helper.library_db.utils import canonical_library_path

    listed = str(file_path)
    path_key = canonical_library_path(listed)
    if path_key in known:
        return None
    reader = metadata_reader or read_metadata
    try:
        meta = reader(file_path, roots)
    except OSError:
        return None
    from tidal_dl.helper.library_db.utils import sqlite_int64

    try:
        st = file_path.stat()
        identity = {
            "file_size": st.st_size,
            "file_mtime": int(st.st_mtime),
            "file_inode": sqlite_int64(st.st_ino),
            "file_device": sqlite_int64(st.st_dev),
        }
    except (OSError, OverflowError, ValueError):
        identity = {}
    if meta:
        record = {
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
            "audio_digest": meta.get("audio_digest"),
            "audio_digest_kind": meta.get("audio_digest_kind"),
            **identity,
        }
    else:
        record = {
            "path": listed,
            "status": "unreadable",
            "codec": "unknown",
            "metadata_complete": True,
            **identity,
        }
    known.add(path_key)
    return record


def scan_new_downloads(
    db,
    settings,
    paths: Iterable[Path] | None = None,
    *,
    metadata_reader: Callable[[Path, list[Path] | None], dict | None] | None = None,
) -> None:
    from tidal_dl.helper.library_scanner import LIBRARY_AUDIO_EXTENSIONS, flush_record_batch

    dl_path = Path(settings.data.download_base_path).expanduser()
    roots = [dl_path]
    from tidal_dl.helper.library_db.utils import canonical_library_path

    pending: list[dict] = []

    if paths is not None:
        candidate_paths = [Path(path) for path in paths]
        # Targeted scans must refresh explicit outputs (e.g. previously missing,
        # unreadable, or overwritten files) rather than skipping known paths.
        # Do not clear missing_since before Mutagen I/O (an uncommitted UPDATE
        # holds SQLite's writer lock); flush_record_batch -> db.record() clears
        # missing_since = NULL atomically inside write_transaction().
        known: set[str] = set()
        candidates = candidate_paths
    else:
        known = {canonical_library_path(path) for path in db.known_paths()}
        candidates = _iter_download_files(dl_path, LIBRARY_AUDIO_EXTENSIONS)

    for file_path in candidates:
        if not file_path.is_file():
            continue
        record = _prepare_downloaded_file(
            file_path,
            roots,
            known,
            metadata_reader=metadata_reader,
        )
        if record is None:
            continue
        pending.append(record)
        if len(pending) >= 50:
            flush_record_batch(db, pending)
            pending.clear()

    flush_record_batch(db, pending)

    from tidal_dl.gui.services.db import invalidate_library_db

    invalidate_library_db()


class DownloadJobService:
    _cancel_retry_base_delay: float = 0.1
    _cancel_retry_max_delay: float = 1.0
    _cancel_retry_max_attempts: int = 6

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        autostart: bool = True,
        dependency_provider: Callable[[], tuple[Any, Any, Any]] | None = None,
        upgrade_dependency_provider: Callable[[], tuple[Any, Any, Any, Any, Any]] | None = None,
    ) -> None:
        self._db_path = db_path or Path(path_config_base()) / "library.db"
        self._download_dependency_provider = dependency_provider or _download_dependencies
        self._upgrade_dependency_provider = upgrade_dependency_provider or _upgrade_dependencies
        self.events = JobEventHub()
        self._running = threading.Event()
        self._running.set()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._wait_wakeup = threading.Event()
        self._cancel_lock = threading.Lock()
        self._cancel_all = False
        self._cancel_all_pending_generation: int | None = None
        self._cancel_generation = 0
        self._cancel_ticket_seq = 0
        self._pause_generation = 0
        self._cancel_all_cutoff: int | None = None
        self._cancel_all_cutoffs: dict[int, int] = {}
        self._cancel_all_pause_gens: dict[int, int] = {}
        self._cancel_acks: set[int] = set()
        self._exiting_worker_tids: set[int] = set()
        self._in_flight = 0
        self._in_flight_cancelled_job_ids: set[int] = set()
        self._pending_cancel_requests: dict[int, set[int]] = {}
        self._cancel_request_seq = 0
        self._cancelled_job_tracks: dict[int, int] = {}
        self._retired_job_ids: set[int] = set()
        self._retired_job_order: deque[int] = deque()
        self._retry_threads: list[threading.Thread] = []
        self._worker_started = False
        self._worker_thread: threading.Thread | None = None
        self._worker_threads: list[threading.Thread] = []
        self._expected_workers = 0
        self._last_claim_at: float | None = None
        self._last_completion_at: float | None = None
        self._progress_monotonic = time.monotonic()
        if autostart:
            self.recover_on_startup()
            self._wake.set()
            self.start_worker()

    def _notify_workers(self) -> None:
        self._wake.set()

    def _open_db(self) -> LibraryDB:
        db = LibraryDB(self._db_path)
        db.open()
        return db

    def _run_db_op(
        self,
        op_name: str,
        fn: Callable[[LibraryDB], Any],
        *,
        max_attempts: int = 8,
        base_delay: float = 0.05,
        max_delay: float = 0.5,
    ) -> Any:
        """Execute a short DB operation with bounded retries on SQLite lock errors."""
        delay = base_delay
        for attempt in range(max_attempts):
            db: LibraryDB | None = None
            try:
                db = self._open_db()
                return fn(db)
            except sqlite3.OperationalError as exc:
                if not is_sqlite_lock_error(exc) or attempt == max_attempts - 1 or self._stop.is_set():
                    raise
                logger.warning(
                    "download worker deferred %s due to SQLite lock (attempt %d/%d)",
                    op_name,
                    attempt + 1,
                    max_attempts,
                )
            finally:
                if db is not None:
                    db.close()
            self._stop.wait(timeout=delay)
            delay = min(delay * 2, max_delay)
        raise sqlite3.OperationalError(f"SQLite locked during {op_name}")

    def _safe_get_job(self, job_id: int) -> DownloadJob | None:
        """Fetch a job snapshot with bounded lock retries, returning None on DB error."""
        try:
            row = self._run_db_op(
                "get_download_job",
                lambda db: db.get_download_job(job_id),
                max_attempts=4,
            )
            return DownloadJob.from_row(row) if row else None
        except sqlite3.Error as exc:
            logger.warning("Could not refresh job %s state from SQLite: %s", job_id, exc)
            return None

    def recover_on_startup(self) -> int:
        db = self._open_db()
        try:
            return db.recover_download_jobs()
        finally:
            db.close()

    def _worker_count(self) -> int:
        """Media jobs may run concurrently; Tidal API pressure is paced separately."""
        settings_cls, _, _ = self._download_dependency_provider()
        try:
            data = settings_cls().data
            n = int(getattr(data, "downloads_concurrent_max", 3) or 3)
        except (TypeError, ValueError, AttributeError, OSError):
            n = 3
        return max(1, min(n, 10))

    def start_worker(self) -> None:
        if self._worker_started:
            return
        self._worker_started = True
        with self._cancel_lock:
            self._exiting_worker_tids.clear()
        self._worker_threads = []
        self._expected_workers = self._worker_count()
        self._progress_monotonic = time.monotonic()
        for index in range(self._expected_workers):
            thread = threading.Thread(
                target=self._worker_loop,
                name=f"download-worker-{index}",
                daemon=True,
            )
            thread.start()
            self._worker_threads.append(thread)
        self._worker_thread = self._worker_threads[0]
        self._notify_workers()

    def _live_worker_threads(self) -> list:
        threads = list(self._worker_threads)
        if not threads and self._worker_thread is not None:
            threads = [self._worker_thread]
        return threads

    def worker_status(self) -> dict:
        """Process-state evidence for diagnostics; never opens the database."""
        threads = self._live_worker_threads()
        live = sum(1 for thread in threads if thread.is_alive())
        return {
            "expected": self._expected_workers,
            "live": live,
            "in_flight": int(self._in_flight),
            "paused": not self._running.is_set(),
            "cancel_all": bool(self._cancel_all),
            "last_claim_at": self._last_claim_at,
            "last_completion_at": self._last_completion_at,
            "seconds_since_progress": max(0.0, time.monotonic() - self._progress_monotonic),
        }

    def has_live_workers(self) -> bool:
        """Return True when any spawned download worker thread is still running."""
        return any(thread.is_alive() for thread in self._live_worker_threads())

    def stop_worker(self, join_timeout: float = 2.0) -> bool:
        """Stop workers and return True iff all worker threads exited within *join_timeout*."""
        self._stop.set()
        self._running.set()
        self._wait_wakeup.set()
        self._notify_workers()
        threads = self._live_worker_threads()
        with self._cancel_lock:
            retry_threads = [t for t in self._retry_threads if t.is_alive()]
        for thread in threads:
            thread.join(timeout=join_timeout)
        for thread in retry_threads:
            thread.join(timeout=join_timeout)
        survivors = [thread.name for thread in (*threads, *retry_threads) if thread.is_alive()]
        if survivors:
            logger.warning(
                "download workers still running after %.2fs shutdown timeout: %s",
                join_timeout,
                ", ".join(survivors),
            )
            return False
        return True

    def enqueue_download(self, track_ids: list[int], *, quality: str | None = None) -> dict:
        if quality is not None:
            captured_quality = self._validate_requested_quality(quality)
        else:
            try:
                settings_cls, _, _ = self._download_dependency_provider()
                raw_quality = getattr(settings_cls().data, "quality_audio", None)
            except (AttributeError, OSError, TypeError, ValueError) as exc:
                raise QualityMismatchError(
                    f"Unable to capture valid audio quality setting at enqueue time: {exc}"
                ) from exc
            if raw_quality is None or not str(raw_quality).strip():
                raise QualityMismatchError(
                    "Unable to capture valid audio quality setting at enqueue time: empty setting"
                )
            captured_quality = self._validate_requested_quality(raw_quality)

        queued = 0
        for track_id in dict.fromkeys(track_ids):
            db = self._open_db()
            try:
                job_id = db.create_download_job_if_not_active(
                    kind=JobKind.DOWNLOAD.value,
                    track_id=track_id,
                    name=f"Track {track_id}",
                    quality=captured_quality,
                )
                if job_id is not None:
                    queued += 1
            finally:
                db.close()

        if queued == 0:
            return {"status": "already_queued", "count": 0}

        self._notify_workers()
        self.events.broadcast(self._queue_event("batch_queued"))
        return {"status": "queued", "count": queued}

    def enqueue_upgrade(self, items: list[UpgradeJobInput]) -> dict:
        queued = 0
        skipped = 0
        for item in items:
            db = self._open_db()
            try:
                job_id = db.create_download_job_if_not_active(
                    kind=JobKind.UPGRADE.value,
                    track_id=item.track_id,
                    name=f"Track {item.track_id}",
                    quality=item.quality,
                    old_path=item.old_path,
                    metadata_json=json.dumps(item.metadata or {}),
                )
            finally:
                db.close()
            if job_id is None:
                skipped += 1
            else:
                queued += 1

        if queued > 0:
            self._notify_workers()
            self.events.broadcast(self._queue_event("batch_queued"))
        return {"status": "queued", "count": queued, "skipped": skipped}

    def pause(self) -> dict:
        with self._cancel_lock:
            self._pause_generation += 1
            self._running.clear()
            self._release_cancel_all_if_quiesced_locked()
        self.events.broadcast(self._queue_event("queue_paused"))
        return {"status": "paused"}

    def resume(self) -> dict:
        with self._cancel_lock:
            self._pause_generation += 1
            self._running.set()
        self._wait_wakeup.set()
        self._progress_monotonic = time.monotonic()
        self._notify_workers()
        self.events.broadcast(self._queue_event("queue_resumed"))
        return {"status": "running"}

    @property
    def _cancel_all_pending(self) -> bool:
        return self._cancel_all_pending_generation is not None

    @_cancel_all_pending.setter
    def _cancel_all_pending(self, value: bool) -> None:
        if value:
            self._cancel_all_pending_generation = self._cancel_generation
        else:
            self._cancel_all_pending_generation = None

    def _cancel_all_state_locked(self) -> CancelAllState:
        """Return the cancel-all lifecycle state; caller must hold ``_cancel_lock``."""
        if self._cancel_all_pending_generation is not None:
            return CancelAllState.DEFERRED
        if self._cancel_all or self._cancel_generation in self._cancel_all_cutoffs:
            return CancelAllState.CANCELLING
        return CancelAllState.IDLE

    def _has_cancel_all_intent_locked(self) -> bool:
        return self._cancel_all_state_locked() is not CancelAllState.IDLE

    @property
    def _cancelled_job_ids(self) -> set[int]:
        """Current targeted job IDs marked cancelled in memory."""
        with self._cancel_lock:
            ids = set(self._in_flight_cancelled_job_ids)
            for targets in self._pending_cancel_requests.values():
                ids.update(targets)
            return ids

    @staticmethod
    def _is_irrevocable_upgrade_indexing(job: DownloadJob) -> bool:
        return is_irrevocable_upgrade_indexing(
            getattr(job, "kind", None), getattr(job, "status", None)
        )

    def _prune_job_track_locked(self, job_id: int) -> None:
        if job_id in self._in_flight_cancelled_job_ids:
            return
        if any(job_id in targets for targets in self._pending_cancel_requests.values()):
            return
        self._cancelled_job_tracks.pop(job_id, None)

    def _retire_job_id_locked(self, job_id: int) -> None:
        self._in_flight_cancelled_job_ids.discard(job_id)
        for targets in self._pending_cancel_requests.values():
            targets.discard(job_id)
        self._cancelled_job_tracks.pop(job_id, None)
        if job_id not in self._retired_job_ids:
            self._retired_job_ids.add(job_id)
            self._retired_job_order.append(job_id)
            while len(self._retired_job_order) > 4096:
                oldest = self._retired_job_order.popleft()
                self._retired_job_ids.discard(oldest)

    def _record_pending_request_locked(self, targets: list[tuple[int, int]]) -> int:
        self._cancel_request_seq += 1
        req_id = self._cancel_request_seq
        target_ids: set[int] = set()
        for job_id, track_id in targets:
            if job_id not in self._retired_job_ids:
                target_ids.add(job_id)
                self._cancelled_job_tracks[job_id] = track_id
        self._pending_cancel_requests[req_id] = target_ids
        return req_id

    def _resolve_pending_request_locked(
        self,
        req_id: int,
        *,
        in_flight_targets: list[tuple[int, int]],
        done_job_ids: Iterable[int],
    ) -> None:
        req_targets = self._pending_cancel_requests.pop(req_id, set())
        for job_id, track_id in in_flight_targets:
            if job_id not in self._retired_job_ids:
                self._in_flight_cancelled_job_ids.add(job_id)
                self._cancelled_job_tracks[job_id] = track_id
        for job_id in done_job_ids:
            self._retire_job_id_locked(job_id)
        for job_id in req_targets:
            self._prune_job_track_locked(job_id)

    def _expire_pending_request_locked(self, req_id: int) -> None:
        req_targets = self._pending_cancel_requests.pop(req_id, set())
        for job_id in req_targets:
            self._prune_job_track_locked(job_id)

    def _spawn_retry_thread(
        self,
        *,
        target: Callable[..., None],
        args: tuple[Any, ...],
        name: str,
    ) -> None:
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        with self._cancel_lock:
            self._retry_threads = [t for t in self._retry_threads if t.is_alive()]
            self._retry_threads.append(thread)
        thread.start()

    def cancel(self, track_ids: list[int] | None = None) -> dict:
        """Cancel queued work, or defer the request when the queue cannot be written.

        A foreign or in-process writer can hold the database past the bounded
        retry budget. Targeted cancels first resolve eligible job IDs via a
        short WAL read so deferred retries never leak into future attempts.
        """
        if track_ids is not None:
            return self._cancel_targeted(track_ids)
        return self._cancel_all_flow()

    def _cancel_targeted(self, track_ids: list[int]) -> dict:
        if len(track_ids) == 0:
            try:
                db = self._open_db()
                try:
                    active_count = db.active_download_job_count()
                finally:
                    db.close()
            except sqlite3.OperationalError as exc:
                if is_sqlite_lock_error(exc):
                    raise CancelTargetBusyError(
                        "Library database is busy; retry cancellation"
                    ) from exc
                raise
            return {"status": "cancelled", "count": 0, "active_count": active_count}

        try:
            db = self._open_db()
            try:
                targets = db.find_cancellable_job_targets(track_ids)
                if not targets:
                    active_count = db.active_download_job_count()
                    return {"status": "cancelled", "count": 0, "active_count": active_count}
            finally:
                db.close()
        except sqlite3.OperationalError as exc:
            if is_sqlite_lock_error(exc):
                raise CancelTargetBusyError(
                    "Library database is busy; cannot identify cancellation targets"
                ) from exc
            raise

        target_job_ids = [job_id for job_id, _track_id in targets]
        try:
            return self._cancel_job_ids_in_database(target_job_ids)
        except sqlite3.OperationalError as exc:
            if not is_sqlite_lock_error(exc):
                raise
            logger.warning("Download cancellation deferred; library db is locked")
            with self._cancel_lock:
                req_id = self._record_pending_request_locked(targets)
            self._wait_wakeup.set()
            self._notify_workers()
            self._spawn_retry_thread(
                target=self._retry_deferred_cancel_targets,
                args=(req_id, target_job_ids),
                name="download-cancel-retry",
            )
            return {
                "status": "deferred",
                "count": 0,
                "active_count": self._in_flight,
                "deferred": True,
            }

    def _maybe_clear_cancel_all_cutoff_locked(self) -> None:
        """Drop the shared cutoff once no cancel-all intent remains."""
        if (
            not self._cancel_all
            and self._cancel_all_pending_generation is None
            and self._cancel_generation not in self._cancel_all_cutoffs
        ):
            self._cancel_all_cutoff = None

    def _clear_cancel_all_generation_locked(
        self,
        generation: int,
        *,
        release_active: bool = False,
    ) -> None:
        self._cancel_all_cutoffs.pop(generation, None)
        self._cancel_all_pause_gens.pop(generation, None)
        if self._cancel_all_pending_generation == generation:
            self._cancel_all_pending_generation = None
        if release_active and self._cancel_generation == generation:
            self._cancel_all = False
            self._cancel_acks.clear()
        self._maybe_clear_cancel_all_cutoff_locked()

    def _cancel_all_flow(self) -> dict:
        with self._cancel_lock:
            self._cancel_ticket_seq = max(self._cancel_ticket_seq, self._cancel_generation) + 1
            ticket = self._cancel_ticket_seq
            pause_gen = self._pause_generation

        try:
            db = self._open_db()
            try:
                cutoff_id = db.max_download_job_id()
            finally:
                db.close()
        except sqlite3.OperationalError as exc:
            if is_sqlite_lock_error(exc):
                raise CancelTargetBusyError(
                    "Library database is busy; cannot determine cancellation cutoff"
                ) from exc
            raise

        with self._cancel_lock:
            if ticket <= self._cancel_generation:
                return {
                    "status": "cancelled",
                    "count": 0,
                    "active_count": self._in_flight,
                    "superseded": True,
                }
            self._cancel_generation = ticket
            generation = ticket
            self._cancel_all = True
            self._cancel_all_pending_generation = None
            self._cancel_all_cutoff = cutoff_id
            self._cancel_all_cutoffs[generation] = cutoff_id
            self._cancel_all_pause_gens[generation] = pause_gen
            self._cancel_acks.clear()
        self._wait_wakeup.set()
        self._notify_workers()
        try:
            return self._cancel_all_in_database(expected_generation=generation, is_retry=False)
        except sqlite3.OperationalError as exc:
            if not is_sqlite_lock_error(exc):
                with self._cancel_lock:
                    self._clear_cancel_all_generation_locked(generation, release_active=True)
                raise
            logger.warning("Download cancellation deferred; library db is locked")
            with self._cancel_lock:
                if self._cancel_generation != generation:
                    self._clear_cancel_all_generation_locked(generation)
                    return {
                        "status": "cancelled",
                        "count": 0,
                        "active_count": self._in_flight,
                        "superseded": True,
                    }
                self._cancel_all_pending_generation = generation
            self._wait_wakeup.set()
            self._notify_workers()
            self._spawn_retry_thread(
                target=self._retry_deferred_cancel_all,
                args=(generation,),
                name="download-cancel-all-retry",
            )
            return {
                "status": "deferred",
                "count": 0,
                "active_count": self._in_flight,
                "deferred": True,
            }
        except Exception:
            with self._cancel_lock:
                self._clear_cancel_all_generation_locked(generation, release_active=True)
            raise

    def _retry_deferred_cancel_targets(self, req_id: int, target_job_ids: list[int]) -> None:
        """Bounded background retry for attempt-scoped targeted cancellation."""
        delay = self._cancel_retry_base_delay
        for _ in range(self._cancel_retry_max_attempts):
            if self._stop.wait(timeout=delay):
                with self._cancel_lock:
                    self._expire_pending_request_locked(req_id)
                return
            delay = min(delay * 2, self._cancel_retry_max_delay)
            try:
                self._cancel_job_ids_in_database(target_job_ids, req_id=req_id)
                return
            except sqlite3.OperationalError as exc:
                if not is_sqlite_lock_error(exc):
                    logger.error("Deferred cancellation failed: %s", exc)
                    with self._cancel_lock:
                        self._expire_pending_request_locked(req_id)
                    return
            except Exception as exc:  # noqa: BLE001
                logger.error("Deferred cancellation failed: %s", exc)
                with self._cancel_lock:
                    self._expire_pending_request_locked(req_id)
                return
        with self._cancel_lock:
            self._expire_pending_request_locked(req_id)
        logger.warning("Could not cancel queued jobs; retry the cancel request")

    def _cancel_all_rows_remain(self, generation: int) -> bool:
        """True when jobs within *generation*'s cutoff are still cancellable.

        A read failure cannot prove the queue is clear, so it keeps the retry
        alive rather than abandoning cancel-all with rows left queued.
        """
        with self._cancel_lock:
            cutoff = self._cancel_all_cutoffs.get(generation)
        if cutoff is None:
            return False
        try:
            db = self._open_db()
            try:
                return db.has_cancellable_download_jobs(max_job_id=cutoff)
            finally:
                db.close()
        except sqlite3.Error:
            return True

    def _retry_deferred_cancel_all(self, generation: int) -> None:
        """Background retry so a deferred cancel-all still clears the queue.

        Lock errors are retried with capped backoff. After
        ``_cancel_retry_max_attempts`` attempts the retry stops only when no
        cancellable rows remain; otherwise it keeps retrying until success, a
        terminal error, supersession, or shutdown. This guarantees the system
        never rests in (_cancel_all True + queued rows remain + no retry).
        """
        delay = self._cancel_retry_base_delay
        attempts = 0
        while True:
            with self._cancel_lock:
                if self._cancel_generation != generation:
                    self._clear_cancel_all_generation_locked(generation)
                    return
            if self._stop.wait(timeout=delay):
                with self._cancel_lock:
                    self._clear_cancel_all_generation_locked(generation)
                return
            with self._cancel_lock:
                if self._cancel_generation != generation:
                    self._clear_cancel_all_generation_locked(generation)
                    return
            delay = min(delay * 2, self._cancel_retry_max_delay)
            attempts += 1
            try:
                self._cancel_all_in_database(expected_generation=generation, is_retry=True)
                return
            except sqlite3.OperationalError as exc:
                if not is_sqlite_lock_error(exc):
                    logger.error("Deferred cancellation failed: %s", exc)
                    with self._cancel_lock:
                        self._clear_cancel_all_generation_locked(
                            generation, release_active=True
                        )
                    return
                if attempts >= self._cancel_retry_max_attempts and not self._cancel_all_rows_remain(
                    generation
                ):
                    with self._cancel_lock:
                        self._clear_cancel_all_generation_locked(generation)
                        if self._cancel_generation == generation:
                            self._release_cancel_all_if_quiesced_locked()
                    logger.warning("Could not cancel queued jobs; retry the cancel request")
                    return
            except Exception as exc:  # noqa: BLE001
                logger.error("Deferred cancellation failed: %s", exc)
                with self._cancel_lock:
                    self._clear_cancel_all_generation_locked(generation, release_active=True)
                return

    def _cancel_job_ids_in_database(
        self,
        target_job_ids: list[int],
        *,
        req_id: int | None = None,
    ) -> dict:
        db = self._open_db()
        try:
            cancelled_queued, in_flight_active = db.cancel_job_ids_returning_targets(
                target_job_ids
            )
            active_count = db.active_download_job_count()
        finally:
            db.close()

        cancelled_ids = {job_id for job_id, _track_id, _kind, _name in cancelled_queued}
        in_flight_ids = {job_id for job_id, _track_id in in_flight_active}
        done_or_irrevocable_ids = [
            job_id
            for job_id in target_job_ids
            if job_id not in cancelled_ids and job_id not in in_flight_ids
        ]
        retired_ids = [*cancelled_ids, *done_or_irrevocable_ids]

        with self._cancel_lock:
            if req_id is not None:
                self._resolve_pending_request_locked(
                    req_id,
                    in_flight_targets=in_flight_active,
                    done_job_ids=retired_ids,
                )
            else:
                for job_id, track_id in in_flight_active:
                    if job_id not in self._retired_job_ids:
                        self._in_flight_cancelled_job_ids.add(job_id)
                        self._cancelled_job_tracks[job_id] = track_id
                for job_id in retired_ids:
                    self._retire_job_id_locked(job_id)

        if in_flight_active:
            self._wait_wakeup.set()
        for job_id, track_id, kind, name in cancelled_queued:
            self.events.broadcast(
                {
                    "type": "cancelled",
                    "job_id": job_id,
                    "kind": kind,
                    "track_id": track_id,
                    "name": name,
                }
            )
        return {
            "status": "cancelled",
            "count": len(cancelled_queued),
            "active_count": active_count,
        }

    def _cancel_all_in_database(self, *, expected_generation: int, is_retry: bool = False) -> dict:
        with self._cancel_lock:
            cutoff_id = self._cancel_all_cutoffs.get(expected_generation)
            cancel_pause_gen = self._cancel_all_pause_gens.get(expected_generation)
            if self._cancel_generation != expected_generation or cutoff_id is None:
                self._clear_cancel_all_generation_locked(expected_generation)
                return {
                    "status": "cancelled",
                    "count": 0,
                    "active_count": self._in_flight,
                    "superseded": True,
                }

        db = self._open_db()
        try:
            count = db.cancel_all_queued_download_jobs(max_job_id=cutoff_id)
            active_count = db.active_download_job_count()
        finally:
            db.close()

        with self._cancel_lock:
            is_current = self._cancel_generation == expected_generation
            self._clear_cancel_all_generation_locked(expected_generation)
            should_resume = (
                is_current
                and cancel_pause_gen is not None
                and self._pause_generation == cancel_pause_gen
            )
            if should_resume:
                self._running.set()
            self._release_cancel_all_if_quiesced_locked()
        if is_current:
            self._wait_wakeup.set()
            self._notify_workers()
            self.events.broadcast(self._queue_event("queue_cancelled", cancelled_count=count))
        return {"status": "cancelled", "count": count, "active_count": active_count}

    def queue_state(self) -> dict:
        db = self._open_db()
        try:
            active_count = db.active_download_job_count()
        finally:
            db.close()
        with self._cancel_lock:
            cancelled = self._has_cancel_all_intent_locked()
        return {
            "paused": not self._running.is_set(),
            "cancelled": cancelled,
            "active_count": active_count,
        }

    def snapshot(self) -> dict:
        db = self._open_db()
        try:
            data = db.download_jobs_snapshot()
        finally:
            db.close()
        data["paused"] = not self._running.is_set()
        data["active_count"] = data["queued_count"] + len(data["active"])
        return data

    def _queue_event(self, event_type: str, **extra) -> dict:
        snapshot = self.snapshot()
        event = {
            "type": event_type,
            "count": snapshot["queued_count"],
            "queued_count": snapshot["queued_count"],
            "active_count": snapshot["active_count"],
            "paused": snapshot["paused"],
        }
        event.update(extra)
        return event

    def initial_events(self) -> list[dict]:
        snapshot = self.snapshot()
        events = []
        for row in snapshot["active"]:
            job = DownloadJob.from_row(row)
            events.append(
                {
                    "type": "progress",
                    "track_id": job.track_id,
                    "name": job.name,
                    "artist": job.artist,
                    "album": job.album,
                    "cover_url": job.cover_url,
                    "quality": job.quality,
                    "status": job.status.value,
                    "progress": job.progress,
                    "job_id": job.id,
                    "kind": job.kind.value,
                }
            )
        queued_count = snapshot["queued_count"]
        if queued_count > 0:
            events.append(self._queue_event("batch_queued"))
        return events

    def _note_claim(self) -> None:
        """Record a claimed row; claim evidence never implies completion."""
        self._last_claim_at = time.time()
        self._progress_monotonic = time.monotonic()

    def claim_next_for_test(self) -> DownloadJob | None:
        db = self._open_db()
        try:
            row = db.claim_next_download_job()
            if row is None:
                return None
            self._note_claim()
            return DownloadJob.from_row(row)
        finally:
            db.close()

    def execute_job_for_test(self, job: DownloadJob | None) -> None:
        if job is None:
            return
        self._execute_job(job)

    def get_job(self, job_id: int) -> DownloadJob | None:
        db = self._open_db()
        try:
            row = db.get_download_job(job_id)
            return DownloadJob.from_row(row) if row else None
        finally:
            db.close()

    def history(self, limit: int = 50) -> dict:
        db = self._open_db()
        try:
            return {"downloads": db.download_history(limit)}
        finally:
            db.close()

    def job_status_for_track(self, track_id: int) -> dict | None:
        db = self._open_db()
        try:
            job_row = db.latest_job_row(track_id)
            if job_row is not None:
                job = DownloadJob.from_row(job_row)
                payload = {
                    "job_id": str(track_id),
                    "status": job.status.value,
                    "progress": job.progress,
                    "title": job.name,
                    "artist": job.artist,
                    "started_at": job.started_at,
                    "finished_at": job.finished_at,
                }
                if job.status not in ACTIVE_JOB_STATUSES:
                    payload["error"] = job.error
                return payload

            hist_row = db.latest_history_row(track_id)
            if hist_row is None:
                return None
            return {
                "job_id": str(track_id),
                "status": hist_row["status"],
                "progress": 100.0 if hist_row["status"] == "done" else 0.0,
                "title": hist_row["name"],
                "artist": hist_row["artist"],
                "started_at": hist_row["started_at"],
                "finished_at": hist_row["finished_at"],
                "error": hist_row["error"],
            }
        finally:
            db.close()

    def is_cancelled_for_test(self, track_id: int) -> bool:
        with self._cancel_lock:
            if self._cancel_all or self._cancel_all_pending:
                return True
            return any(
                tid == track_id
                for jid, tid in self._cancelled_job_tracks.items()
                if jid in self._in_flight_cancelled_job_ids
                or any(jid in targets for targets in self._pending_cancel_requests.values())
            )

    def _is_cancel_requested(self, job: DownloadJob) -> bool:
        # ``_cancel_all_pending_generation`` keeps a deferred cancel-all honest after
        # workers acknowledge it, bounded by the generation's job-ID cutoff.
        if self._is_irrevocable_upgrade_indexing(job):
            return False
        with self._cancel_lock:
            has_cancel_all_intent = self._has_cancel_all_intent_locked()
            if has_cancel_all_intent:
                cutoff = self._cancel_all_cutoff
                if cutoff is None:
                    cutoff = self._cancel_all_cutoffs.get(self._cancel_generation)
                if cutoff is None or job.id <= cutoff:
                    return True
            if job.id in self._in_flight_cancelled_job_ids:
                return True
            return any(job.id in targets for targets in self._pending_cancel_requests.values())

    def _acknowledge_cancel_all(self) -> None:
        with self._cancel_lock:
            if not self._cancel_all:
                return
            self._cancel_acks.add(threading.get_ident())
            self._release_cancel_all_if_quiesced_locked()

    def _begin_in_flight(self) -> None:
        with self._cancel_lock:
            self._in_flight += 1

    def _end_in_flight(self) -> None:
        with self._cancel_lock:
            self._in_flight = max(0, self._in_flight - 1)
            if self._cancel_all:
                self._cancel_acks.add(threading.get_ident())
                self._release_cancel_all_if_quiesced_locked()

    def _release_cancel_all_if_quiesced_locked(self) -> None:
        alive_all = {
            thread.ident
            for thread in self._worker_threads
            if thread.is_alive() and thread.ident is not None
        }
        self._exiting_worker_tids.intersection_update(alive_all)
        if not self._cancel_all or self._in_flight > 0:
            return
        if not self._running.is_set():
            # Paused workers sit in the pause wait and never acknowledge; with no
            # in-flight job the queue is quiesced.
            self._cancel_all = False
            self._cancel_acks.clear()
            self._maybe_clear_cancel_all_cutoff_locked()
            return
        live_tids = alive_all - self._exiting_worker_tids
        self._cancel_acks.intersection_update(live_tids)
        if not live_tids or live_tids.issubset(self._cancel_acks):
            self._cancel_all = False
            self._cancel_acks.clear()
            self._maybe_clear_cancel_all_cutoff_locked()

    def _on_worker_exit(self) -> None:
        tid = threading.get_ident()
        with self._cancel_lock:
            self._exiting_worker_tids.add(tid)
            self._release_cancel_all_if_quiesced_locked()

    def _worker_loop(self) -> None:
        consecutive_claim_locks = 0
        try:
            while not self._stop.is_set():
                if not self._running.is_set():
                    self._running.wait(timeout=1.0)
                    continue
                if self._cancel_all:
                    self._acknowledge_cancel_all()
                    self._stop.wait(timeout=0.25)
                    continue

                self._wake.clear()
                db = None
                try:
                    db = self._open_db()
                    row = db.claim_next_download_job()
                    consecutive_claim_locks = 0
                except sqlite3.OperationalError as exc:
                    if is_sqlite_lock_error(exc):
                        consecutive_claim_locks += 1
                        delay = min(0.1 * (2 ** min(consecutive_claim_locks - 1, 4)), 1.0)
                        if consecutive_claim_locks == 1:
                            logger.warning("download worker deferred claim; library db locked")
                        elif consecutive_claim_locks % 5 == 0:
                            logger.error(
                                "download worker persistent SQLite lock during claim (%d attempts): %s",
                                consecutive_claim_locks,
                                exc,
                            )
                        self._stop.wait(timeout=delay)
                        continue
                    logger.error("download worker SQLite operational error during claim: %s", exc)
                    self._stop.wait(timeout=1.0)
                    continue
                except sqlite3.Error as exc:
                    logger.error("download worker SQLite error during claim: %s", exc)
                    self._stop.wait(timeout=1.0)
                    continue
                finally:
                    if db is not None:
                        db.close()
                if row is None:
                    self._wake.wait(timeout=5.0)
                    continue

                self._note_claim()
                job = DownloadJob.from_row(row)
                # A pause() can land between the top-of-loop check and the claim; do not
                # start a job that was claimed after the queue was paused.
                while not self._running.is_set() and not self._stop.is_set():
                    self._running.wait(timeout=1.0)
                if self._stop.is_set():
                    break
                try:
                    self._execute_job(job)
                except Exception as exc:  # noqa: BLE001
                    current = self._safe_get_job(job.id)
                    marked_cancelled = False
                    if current is not None and (
                        (current.status is JobStatus.CANCELLED or self._is_cancel_requested(current))
                        and not self._is_irrevocable_upgrade_indexing(current)
                    ):
                        try:
                            marked_cancelled = self._mark_cancelled(current)
                        except Exception:
                            logger.exception(
                                "Failed to mark cancelled job %s after error", current.id
                            )
                    error_job = current or job
                    if not marked_cancelled:
                        # Broadcast even when the DB persist fails — the UI
                        # must hear about the error either way.
                        self._mark_job_error(error_job, exc)
                        self._broadcast_error(error_job, exc)
        finally:
            self._on_worker_exit()

    def _execute_job(self, job: DownloadJob) -> None:
        self._begin_in_flight()
        try:
            if self._is_cancel_requested(job):
                self._mark_cancelled(job)
                return
            if job.kind is JobKind.DOWNLOAD:
                self._execute_download_job(job)
                return
            if job.kind is JobKind.UPGRADE:
                self._execute_upgrade_job(job)
                return
            raise ValueError(f"Unsupported job kind: {job.kind.value}")
        finally:
            self._end_in_flight()

    def _interruptible_wait(self, seconds: float, job: DownloadJob) -> bool:
        """Sleep up to *seconds*, honouring pause, and returning False early on stop or cancel."""
        delay = max(0.0, float(seconds))
        if time.sleep is not _REAL_TIME_SLEEP:
            time.sleep(delay)
            return not (self._stop.is_set() or self._is_cancel_requested(job))
        deadline = time.monotonic() + delay
        while not self._stop.is_set():
            if self._is_cancel_requested(job):
                return False
            if not self._running.is_set():
                self._wait_wakeup.clear()
                if not self._running.is_set() and not self._stop.is_set() and not self._is_cancel_requested(job):
                    self._wait_wakeup.wait(timeout=0.05)
                deadline = max(deadline, time.monotonic())
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            self._wait_wakeup.clear()
            if self._stop.is_set() or self._is_cancel_requested(job):
                return False
            if not self._running.is_set():
                continue
            self._wait_wakeup.wait(timeout=min(0.05, remaining))
        return False

    def _execute_download_job(self, job: DownloadJob) -> None:
        settings_cls, tidal_cls, download_cls = self._download_dependency_provider()
        settings = settings_cls()
        started_at = job.started_at or time.time()

        if self._is_cancel_requested(job):
            self._mark_cancelled(job)
            return

        tidal = tidal_cls()
        track = tidal.session.track(job.track_id)
        name = track.full_name or track.name or job.name
        artist = ", ".join(a.name for a in track.artists if a.name) if track.artists else ""
        album = (track.album.name or "") if track.album else ""
        cover_url = self._cover_url(track)
        # Legacy rows already in SQLite without captured quality fall back to current Settings.
        try:
            quality = self._validate_requested_quality(job.quality or settings.data.quality_audio)
        except QualityMismatchError as exc:
            if self._is_cancel_requested(job):
                self._mark_cancelled(job)
                return
            self._mark_job_error(job, exc)
            self._broadcast_error(job, exc)
            return
        requested_enum = QUALITY_STRING_TO_ENUM[quality]

        if self._is_cancel_requested(job):
            self._mark_cancelled(job)
            return
        if not self._update_job(
            job,
            name=name,
            artist=artist,
            album=album,
            cover_url=cover_url,
            quality=quality,
            status=JobStatus.RUNNING.value,
            progress=0,
        ):
            self._mark_cancelled(job)
            return
        current = self.get_job(job.id) or job
        self.events.broadcast(
            self._queue_event(
                "progress",
                job_id=job.id,
                kind=job.kind.value,
                track_id=job.track_id,
                name=name,
                artist=artist,
                album=album,
                cover_url=cover_url,
                quality=quality,
                status="downloading",
                progress=0,
            )
        )

        if self._is_cancel_requested(current):
            self._mark_cancelled(current)
            return

        dl = download_cls(
            tidal_obj=tidal,
            path_base=settings.data.download_base_path,
            fn_logger=logger,
            skip_existing=settings.data.skip_existing,
        )

        retryable = (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
            ConnectionError,
            OSError,
        )
        max_retries = 3
        for attempt in range(max_retries + 1):
            if self._is_cancel_requested(current):
                self._mark_cancelled(current)
                return
            try:
                download_outcome, output_path = dl.item(
                    file_template=settings.data.format_track,
                    media=track,
                    quality_audio=requested_enum,
                    download_delay=bool(getattr(settings.data, "download_delay", False)),
                )
                break
            except requests.exceptions.HTTPError as http_exc:
                if (
                    getattr(http_exc, "response", None) is not None
                    and http_exc.response.status_code == 429
                    and attempt < max_retries
                ):
                    if self._is_cancel_requested(current):
                        self._mark_cancelled(current)
                        return
                    if not self._mark_retrying(current, attempt + 1, max_retries):
                        return
                    delay = retry_after_seconds(http_exc.response, 2 ** (attempt + 1))
                    shared_pacer().note_429(delay)
                    if not self._interruptible_wait(delay, current):
                        if self._is_cancel_requested(current):
                            self._mark_cancelled(current)
                        return
                    continue
                raise
            except retryable:
                if attempt >= max_retries:
                    raise
                if self._is_cancel_requested(current):
                    self._mark_cancelled(current)
                    return
                if not self._mark_retrying(current, attempt + 1, max_retries):
                    return
                if not self._interruptible_wait(2 ** (attempt + 1), current):
                    if self._is_cancel_requested(current):
                        self._mark_cancelled(current)
                    return

        if self._is_cancel_requested(current):
            self._mark_cancelled(current)
            return
        if download_outcome == DownloadOutcome.FAILED:
            error = RuntimeError(f"Download failed for track {job.track_id}")
            self._mark_job_error(current, error)
            self._broadcast_error(current, error)
            return
        if download_outcome == DownloadOutcome.UNAVAILABLE:
            committed = self._finalize_terminal_job(
                current,
                job_status=JobStatus.UNAVAILABLE.value,
                history_status=JobStatus.UNAVAILABLE.value,
                progress=0.0,
                error=UNAVAILABLE_ON_TIDAL_REASON,
                started_at=started_at,
                quality=quality,
            )
            if committed:
                self.events.broadcast(
                    {
                        "type": "error",
                        "job_id": job.id,
                        "kind": job.kind.value,
                        "track_id": job.track_id,
                        "name": name,
                        "artist": artist,
                        "album": album,
                        "cover_url": cover_url,
                        "quality": quality,
                        "status": JobStatus.UNAVAILABLE.value,
                        "error": UNAVAILABLE_ON_TIDAL_REASON,
                    }
                )
            return

        if download_outcome == DownloadOutcome.SKIPPED:
            if not output_path:
                if self._is_cancel_requested(current):
                    self._mark_cancelled(current)
                    return
                error = ValueError("Skipped track missing output path verification target")
                self._mark_job_error(current, error)
                self._broadcast_error(current, error)
                return
            verified_path = Path(str(output_path))
            verified_quality = self._verify_audio_output(
                verified_path,
                requested_quality=quality,
                delivered_quality=getattr(dl, "last_delivered_quality", None),
            )
            self._index_and_verify_library_record(settings, verified_path)
            if self._is_cancel_requested(current):
                self._mark_cancelled(current)
                return
            committed = self._finalize_terminal_job(
                current,
                job_status=JobStatus.SKIPPED.value,
                history_status=JobStatus.SKIPPED.value,
                progress=100.0,
                error="Already in library",
                started_at=started_at,
                quality=verified_quality,
                new_path=str(verified_path),
            )
            if committed:
                self.events.broadcast(
                    {
                        "type": "skipped",
                        "job_id": job.id,
                        "kind": job.kind.value,
                        "track_id": job.track_id,
                        "name": name,
                        "artist": artist,
                        "album": album,
                        "cover_url": cover_url,
                        "quality": verified_quality,
                        "status": JobStatus.SKIPPED.value,
                    }
                )
            elif self._is_cancel_requested(current):
                self._mark_cancelled(current)
            else:
                stored = self.get_job(job.id)
                if stored is not None and stored.status is JobStatus.CANCELLED:
                    self.events.broadcast(
                        {
                            "type": "cancelled",
                            "job_id": job.id,
                            "kind": job.kind.value,
                            "track_id": job.track_id,
                            "name": current.name,
                        }
                    )
            return

        if not self._update_job(job, status=JobStatus.INDEXING.value, progress=100):
            self._mark_cancelled(job)
            return
        self.events.broadcast(
            self._queue_event(
                "progress",
                job_id=job.id,
                kind=job.kind.value,
                track_id=job.track_id,
                name=name,
                artist=artist,
                album=album,
                cover_url=cover_url,
                quality=quality,
                status="indexing",
                progress=100,
            )
        )

        if not output_path:
            if self._is_cancel_requested(current):
                self._mark_cancelled(current)
                return
            error = ValueError(f"Download reported {download_outcome} without an output path")
            self._mark_job_error(current, error)
            self._broadcast_error(current, error)
            return
        verified_path = Path(str(output_path))
        try:
            verified_quality = self._verify_audio_output(
                verified_path,
                requested_quality=quality,
                delivered_quality=getattr(dl, "last_delivered_quality", None),
            )
            self._index_and_verify_library_record(settings, verified_path)
        except Exception as exc:  # noqa: BLE001
            if self._is_cancel_requested(current):
                self._mark_cancelled(current)
                return
            self._mark_job_error(current, exc)
            self._broadcast_error(current, exc)
            return

        if self._is_cancel_requested(current):
            self._mark_cancelled(current)
            return

        committed = self._finalize_terminal_job(
            current,
            job_status=JobStatus.DONE.value,
            history_status=JobStatus.DONE.value,
            progress=100.0,
            error=None,
            started_at=started_at,
            quality=verified_quality,
            new_path=str(verified_path),
        )
        if not committed:
            stored = self.get_job(job.id)
            if stored is not None and stored.status is JobStatus.CANCELLED:
                self.events.broadcast(
                    {
                        "type": "cancelled",
                        "job_id": job.id,
                        "kind": job.kind.value,
                        "track_id": job.track_id,
                        "name": current.name,
                    }
                )
            return

        self.events.broadcast(
            {
                "type": "complete",
                "job_id": job.id,
                "kind": job.kind.value,
                "track_id": job.track_id,
                "name": name,
                "artist": artist,
                "album": album,
                "cover_url": cover_url,
                "quality": verified_quality,
                "status": "done",
            }
        )

    def _cleanup_failed_upgrade_replacement(
        self,
        db: LibraryDB,
        replacement: Path,
        old_path: str,
        *,
        old_existed: bool,
        lyrics_existed_before: bool,
        cover_existed_before: bool,
        destination_cover_existed: bool | None,
        destination_lyrics_existed: bool | None,
    ) -> None:
        old = Path(old_path)
        try:
            same_path = replacement.resolve() == old.resolve()
        except OSError:
            same_path = str(replacement) == old_path
        if same_path and old_existed:
            return
        try:
            replacement.unlink(missing_ok=True)
        except OSError:
            pass
        replacement_lyrics = replacement.with_suffix(EXTENSION_LYRICS)
        old_lyrics = old.with_suffix(EXTENSION_LYRICS)
        try:
            same_lyrics = replacement_lyrics.resolve() == old_lyrics.resolve()
        except OSError:
            same_lyrics = replacement_lyrics == old_lyrics
        if same_lyrics:
            if not lyrics_existed_before:
                try:
                    replacement_lyrics.unlink(missing_ok=True)
                except OSError:
                    pass
        elif destination_lyrics_existed is False:
            try:
                replacement_lyrics.unlink(missing_ok=True)
            except OSError:
                pass
        if not same_path:
            try:
                db.release_transaction()
                with db.write_transaction():
                    db.remove(str(replacement))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Could not remove failed replacement row for %s: %s",
                    replacement,
                    exc,
                )
        try:
            cover = replacement.parent / COVER_NAME
            try:
                same_parent = replacement.parent.resolve() == old.parent.resolve()
            except OSError:
                same_parent = replacement.parent == old.parent
            if cover.is_file():
                if same_parent:
                    if not cover_existed_before:
                        cover.unlink(missing_ok=True)
                else:
                    other_entries = [
                        entry
                        for entry in replacement.parent.iterdir()
                        if entry.name not in (COVER_NAME, replacement.name)
                    ]
                    if destination_cover_existed is False and not other_entries:
                        cover.unlink(missing_ok=True)
        except OSError:
            pass

    def _execute_upgrade_job(self, job: DownloadJob) -> None:
        settings_cls, tidal_cls, download_cls, outcome_cls, register_func = (
            self._upgrade_dependency_provider()
        )
        settings = settings_cls()
        started_at = job.started_at or time.time()
        old_path = job.old_path or ""
        if not old_path:
            raise ValueError("Upgrade job missing old_path")

        db = self._open_db()
        try:
            row = db.get(old_path)
            if row is None:
                raise ValueError(f"Not in library: {old_path}")
            db.release_transaction()

            tidal = tidal_cls()
            track = tidal.session.track(job.track_id)
            name = track.full_name or track.name or job.name
            artist = ", ".join(a.name for a in track.artists if a.name) if track.artists else ""
            album = (track.album.name or "") if track.album else ""
            cover_url = self._cover_url(track)
            quality = job.quality or getattr(
                settings.data, "upgrade_target_quality", "HI_RES_LOSSLESS"
            )
            file_template = settings.data.format_track

            local_album = row.get("album") or ""
            isrc = row.get("isrc") or ""
            if local_album and isrc and hasattr(settings.data, "format_album"):
                tidal_album, album_tracks = resolve_tidal_album(
                    tidal.session,
                    local_album,
                    row.get("artist") or "",
                    [isrc],
                )
                album_track = self._track_by_isrc(album_tracks, isrc)
                if tidal_album and album_track:
                    track = album_track
                    name = track.full_name or track.name or name
                    artist = ", ".join(a.name for a in track.artists if a.name) if track.artists else artist
                    album = (track.album.name or "") if track.album else album
                    cover_url = self._cover_url(track)
                    file_template = format_path_media(
                        settings.data.format_album,
                        tidal_album,
                        delimiter_artist=settings.data.filename_delimiter_artist,
                        delimiter_album_artist=settings.data.filename_delimiter_album_artist,
                        use_primary_album_artist=settings.data.use_primary_album_artist,
                    )

            if self._is_cancel_requested(job):
                self._mark_cancelled(job)
                return
            if not self._update_job(
                job,
                name=name,
                artist=artist,
                album=album,
                cover_url=cover_url,
                quality=quality,
                status=JobStatus.RUNNING.value,
                progress=0,
            ):
                self._mark_cancelled(job)
                return
            self.events.broadcast(
                self._queue_event(
                    "progress",
                    job_id=job.id,
                    kind=job.kind.value,
                    track_id=job.track_id,
                    name=name,
                    artist=artist,
                    album=album,
                    cover_url=cover_url,
                    quality=quality,
                    status="downloading",
                    progress=0,
                )
            )
            self.events.broadcast(
                {
                    "type": "upgrade_progress",
                    "job_id": job.id,
                    "track_id": job.track_id,
                    "name": name,
                    "artist": artist,
                    "status": "upgrading",
                    "old_path": old_path,
                }
            )

            local_artist = norm(row.get("artist", ""))
            tidal_artist = norm(artist)
            if local_artist and tidal_artist and local_artist != tidal_artist:
                raise ValueError(f"Artist mismatch: expected {row.get('artist') or ''}, got {artist}")

            quality = self._validate_requested_quality(
                job.quality or getattr(settings.data, "upgrade_target_quality", "")
            )
            quality_enum = QUALITY_STRING_TO_ENUM.get(quality)
            if quality_enum is None:
                raise QualityMismatchError(f"Unsupported upgrade quality tier: {quality!r}")

            if self._is_cancel_requested(job):
                self._mark_cancelled(job)
                return

            dl = download_cls(
                tidal_obj=tidal,
                path_base=settings.data.download_base_path,
                fn_logger=logger,
                skip_existing=False,
            )
            # An upgrade must deliver the requested tier; never accept the
            # session-capped CD fallback a normal download allows.
            dl.allow_cd_fallback = False
            try:
                old_file = Path(old_path)
                old_existed = old_file.is_file()
                lyrics_existed_before = old_file.with_suffix(EXTENSION_LYRICS).is_file()
                cover_existed_before = (old_file.parent / COVER_NAME).is_file()
            except OSError:
                old_existed = True
                lyrics_existed_before = True
                cover_existed_before = True
            result = dl.item(
                file_template=file_template,
                media=track,
                quality_audio=quality_enum,
                duplicate_action_override="redownload",
                download_delay=bool(getattr(settings.data, "download_delay", False)),
                defer_identity_collapse=True,
            )
            destination_cover_existed = getattr(dl, "_cover_existed_before_move", None)
            destination_lyrics_existed = getattr(dl, "_lyrics_existed_before_move", None)
            outcome, new_path = result if isinstance(result, tuple) else (None, result)
            successful = {outcome_cls.DOWNLOADED, outcome_cls.COPIED}
            if outcome not in successful or not new_path:
                raise ValueError(f"Download outcome: {outcome}")

            if self._is_cancel_requested(job):
                self._mark_cancelled(job)
                return
            current_row = db.get_download_job(job.id)
            if current_row is not None and current_row.get("status") == JobStatus.CANCELLED.value:
                return

            verified_new = Path(str(new_path))
            try:
                verified_quality = self._verify_audio_output(
                    verified_new,
                    requested_quality=quality,
                    delivered_quality=getattr(dl, "last_delivered_quality", None),
                    allow_cd_fallback=False,
                )
            except Exception:
                # The replacement failed verification before any library file
                # was touched; remove the freshly downloaded copy, its sidecars,
                # and its replacement row.
                self._cleanup_failed_upgrade_replacement(
                    db,
                    verified_new,
                    old_path,
                    old_existed=old_existed,
                    lyrics_existed_before=lyrics_existed_before,
                    cover_existed_before=cover_existed_before,
                    destination_cover_existed=destination_cover_existed,
                    destination_lyrics_existed=destination_lyrics_existed,
                )
                raise

            # Final cancellation check + atomic conditional transition immediately
            # before destructive filesystem cleanup; once cleanup_replaced_track_files
            # starts removing old files, replacement is irrevocable.
            if self._is_cancel_requested(job):
                self._mark_cancelled(job)
                return
            if not db.update_download_job_if_active(
                job.id,
                status=JobStatus.INDEXING.value,
                progress=100,
            ):
                self._mark_cancelled(job)
                return

            removed_paths = cleanup_replaced_track_files(
                db,
                old_path=old_path,
                new_path=str(verified_new),
                isrc=row.get("isrc"),
            )
            db.commit()
            from tidal_dl.helper.recording_identity import adopt_original_name

            new_path = adopt_original_name(
                verified_new,
                removed_paths,
                db,
                preferred=old_path or None,
                isrc=row.get("isrc"),
            )
            # Registration opens its own connection; holding our write
            # transaction here deadlocks it, so commit the path move first.
            db.commit()
            registered = register_func(new_path)
            db.commit()

            indexed_row = db.get(str(new_path))
            if registered is False or (
                indexed_row is None
                or indexed_row.get("status") == "unreadable"
                or indexed_row.get("missing_since") is not None
            ):
                raise RuntimeError(
                    f"Upgraded audio verified and preserved on disk, but library registration failed "
                    f"for {Path(new_path).name} — retry to index"
                )

            isrc = row.get("isrc")
            if isrc:
                with db.write_transaction(immediate=True):
                    db.delete_probe(isrc)

            finished_at = time.time()
            committed = self._finalize_terminal_job(
                job,
                job_status=JobStatus.DONE.value,
                history_status="done",
                progress=100.0,
                error=None,
                started_at=started_at,
                finished_at=finished_at,
                quality=verified_quality,
                new_path=str(new_path),
                name=name,
                artist=artist,
                album=album,
                cover_url=cover_url,
            )
            if committed:
                self.events.broadcast(
                    {
                        "type": "complete",
                        "job_id": job.id,
                        "kind": job.kind.value,
                        "track_id": job.track_id,
                        "name": name,
                        "artist": artist,
                        "album": album,
                        "cover_url": cover_url,
                        "quality": verified_quality,
                        "status": "done",
                    }
                )
                self.events.broadcast(
                    {
                        "type": "upgrade_complete",
                        "job_id": job.id,
                        "track_id": job.track_id,
                        "name": name,
                        "artist": artist,
                        "status": "done",
                        "old_path": old_path,
                        "new_path": str(new_path),
                        "removed_paths": removed_paths,
                    }
                )
        finally:
            db.close()

    def _track_by_isrc(self, tracks: list, isrc: str):
        target = isrc.upper()
        for track in tracks:
            track_isrc = getattr(track, "isrc", None)
            if track_isrc and track_isrc.upper() == target:
                return track
        return None

    def _cover_url(self, track) -> str:
        if not track.album:
            return ""
        for size in (320, 160):
            try:
                url = track.album.image(size)
            except Exception:  # noqa: BLE001, S112
                continue
            if url:
                return url
        return ""

    def _quality_value(self, quality) -> str:
        # No silent default: an empty quality must fail validation loudly
        # instead of pretending the user asked for LOSSLESS.
        return quality.value if hasattr(quality, "value") else str(quality or "")

    def _validate_requested_quality(self, quality: Any) -> str:
        """Ensure requested audio quality is a known contract tier."""
        name = self._quality_value(quality).strip().upper()
        if name not in _EXPECTED_CODECS:
            raise QualityMismatchError(f"Unknown or unsupported quality tier: {name!r}")
        return name

    def _detect_actual_codec(self, file_path: Path, audio: Any) -> str:
        """Extract normalized audio codec family from a Mutagen file handle."""
        cls_name = type(audio).__name__.upper()
        if "FLAC" in cls_name:
            return "flac"
        if "WAVE" in cls_name:
            return "pcm"
        if "MP3" in cls_name:
            return "mp3"
        if "OGG" in cls_name or "OPUS" in cls_name:
            return "ogg"
        if "MP4" in cls_name:
            info_codec = str(getattr(getattr(audio, "info", None), "codec", "") or "").lower()
            if "alac" in info_codec:
                return "alac"
            if "flac" in info_codec:
                return "flac"
            return "aac"
        ext = file_path.suffix.lower()
        return {
            ".flac": "flac",
            ".wav": "pcm",
            ".mp3": "mp3",
            ".ogg": "ogg",
            ".m4a": "aac",
            ".aac": "aac",
        }.get(ext, "unknown")

    def _verify_audio_output(
        self,
        output_path: Path,
        *,
        requested_quality: str,
        delivered_quality: Any = None,
        allow_cd_fallback: bool = True,
    ) -> str:
        """Verify downloaded audio file existence, stream properties, and quality tier."""
        if not output_path.is_file() or output_path.stat().st_size <= 0:
            raise ValueError(f"Missing or empty downloaded audio file: {output_path.name}")

        from mutagen import File as MutagenFile

        audio = MutagenFile(str(output_path))
        info = getattr(audio, "info", None) if audio is not None else None
        length = getattr(info, "length", None)
        if audio is None or info is None or length is None or length <= 0:
            raise ValueError(f"Invalid or unreadable audio file: {output_path.name}")

        actual_codec = self._detect_actual_codec(output_path, audio)
        if actual_codec == "unknown":
            raise ValueError(f"Unsupported or unknown audio stream codec in {output_path.name}")

        req_name = self._validate_requested_quality(requested_quality)
        sample_rate = int(getattr(info, "sample_rate", 0) or 0)
        bits_per_sample = int(getattr(info, "bits_per_sample", 0) or 0)
        is_hires_audio = bits_per_sample >= 24 or sample_rate > 48000

        if req_name in _LOSSLESS_TIERS and actual_codec not in _LOSSLESS_CODECS:
            raise QualityMismatchError(
                f"Quality mismatch: requested {req_name} but verified {actual_codec} in {output_path.name}."
            )
        if req_name in _LOSSY_TIERS and actual_codec not in _LOSSY_CODECS:
            raise QualityMismatchError(
                f"Quality mismatch: requested {req_name} but verified {actual_codec} in {output_path.name}."
            )

        if delivered_quality is not None and str(delivered_quality).strip():
            delivered_name = self._quality_value(delivered_quality).strip().upper()
            if delivered_name not in _EXPECTED_CODECS:
                raise QualityMismatchError(f"Unknown delivered quality tier: {delivered_name!r}")
            if req_name in _HIRES_TIERS:
                if delivered_name in _HIRES_TIERS:
                    if not is_hires_audio:
                        raise QualityMismatchError(
                            f"Quality mismatch: requested {req_name} ({delivered_name}) "
                            f"but verified {sample_rate}Hz/{bits_per_sample}bit in {output_path.name}."
                        )
                    return delivered_name
                if delivered_name == "LOSSLESS":
                    if not allow_cd_fallback:
                        raise QualityMismatchError(
                            f"Quality mismatch: requested {req_name} but received CD fallback {delivered_name}."
                        )
                    return "LOSSLESS"
                raise QualityMismatchError(
                    f"Quality mismatch: requested {req_name} but received {delivered_name}."
                )
            if req_name == "LOSSLESS":
                if delivered_name not in _LOSSLESS_TIERS:
                    raise QualityMismatchError(
                        f"Quality mismatch: requested LOSSLESS but received {delivered_name}."
                    )
                if not allow_cd_fallback and delivered_name != "LOSSLESS":
                    raise QualityMismatchError(
                        f"Quality mismatch: requested LOSSLESS but received {delivered_name}."
                    )
                if delivered_name in _HIRES_TIERS and not is_hires_audio:
                    raise QualityMismatchError(
                        f"Quality mismatch: reported {delivered_name} "
                        f"but verified {sample_rate}Hz/{bits_per_sample}bit in {output_path.name}."
                    )
                return delivered_name
            if delivered_name != req_name:
                raise QualityMismatchError(
                    f"Quality mismatch: requested {req_name} but received {delivered_name}."
                )
            return delivered_name

        # No explicit delivered quality reported: infer strictly from verified file properties.
        if req_name in _HIRES_TIERS:
            if not is_hires_audio:
                raise QualityMismatchError(
                    f"Quality mismatch: requested {req_name} with unknown delivery, "
                    f"and {output_path.name} is {sample_rate}Hz/{bits_per_sample}bit."
                )
            return "HI_RES_LOSSLESS"
        if req_name == "LOSSLESS":
            if not allow_cd_fallback and is_hires_audio:
                raise QualityMismatchError(
                    f"Quality mismatch: requested LOSSLESS with unknown delivery, "
                    f"and {output_path.name} is {sample_rate}Hz/{bits_per_sample}bit."
                )
            return "HI_RES_LOSSLESS" if is_hires_audio else "LOSSLESS"

        bitrate = int(getattr(info, "bitrate", 0) or 0)
        if bitrate <= 0:
            raise QualityMismatchError(
                f"Quality mismatch: requested {req_name} with unknown delivery and unverifiable bitrate in {output_path.name}."
            )
        if req_name == "HIGH" and bitrate < 192_000:
            raise QualityMismatchError(
                f"Quality mismatch: requested HIGH with unknown delivery, "
                f"and {output_path.name} bitrate is {bitrate}bps."
            )
        if req_name == "LOW" and bitrate > 192_000:
            raise QualityMismatchError(
                f"Quality mismatch: requested LOW with unknown delivery, "
                f"and {output_path.name} bitrate is {bitrate}bps."
            )
        return req_name

    def _index_and_verify_library_record(self, settings: Any, output_path: Path) -> None:
        """Index the verified output file and confirm its library row is readable."""
        db = self._open_db()
        try:
            try:
                scan_new_downloads(db, settings, [output_path])
            except Exception as exc:
                raise RuntimeError(
                    f"Audio verified and preserved on disk, but library indexing failed — retry to index ({exc})"
                ) from exc
            row = db.get(str(output_path))
            if row is None or row.get("status") == "unreadable" or row.get("missing_since") is not None:
                raise RuntimeError(
                    f"Audio verified and preserved on disk, but library record missing for {output_path.name} — retry to index"
                )
        finally:
            db.close()

    def _finalize_terminal_job(
        self,
        job: DownloadJob,
        *,
        job_status: str,
        history_status: str,
        progress: float,
        error: str | None = None,
        started_at: float | None = None,
        finished_at: float | None = None,
        quality: str | None = None,
        new_path: str | None = None,
        name: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        cover_url: str | None = None,
    ) -> bool:
        """Atomically commit terminal job state and history on one SQLite transaction.

        Completion evidence (``last_completion_at`` and the progress clock) moves
        only after the transition committed, so a failed write cannot look like a
        finished job.
        """
        committed = self._run_db_op(
            "complete_download_job",
            lambda db: db.complete_download_job(
                job_id=job.id,
                job_status=job_status,
                history_status=history_status,
                track_id=job.track_id,
                name=name or job.name,
                artist=artist if artist is not None else job.artist,
                album=album if album is not None else job.album,
                error=error,
                started_at=job.started_at if started_at is None else started_at,
                finished_at=finished_at,
                cover_url=cover_url if cover_url is not None else job.cover_url,
                quality=quality if quality is not None else job.quality,
                new_path=new_path,
                progress=progress,
            ),
        )
        with self._cancel_lock:
            self._retire_job_id_locked(job.id)
        if committed:
            self._last_completion_at = time.time()
            self._progress_monotonic = time.monotonic()
        return committed

    def _update_job(self, job: DownloadJob, **fields) -> bool:
        new_status = fields.get("status")
        if new_status is not None:
            new_status = JobStatus(new_status)
        if new_status in ACTIVE_JOB_STATUSES and self._is_cancel_requested(job):
            return False
        return self._run_db_op(
            "update_download_job_if_active",
            lambda db: db.update_download_job_if_active(job.id, **fields),
        )

    def _record_history(self, **fields) -> None:
        db = self._open_db()
        try:
            with db.write_transaction():
                db.record_download(**fields)
        finally:
            db.close()

    def _record_error_history(self, job: DownloadJob, exc: Exception) -> None:
        try:
            self._record_history(
                track_id=job.track_id,
                name=job.name,
                artist=job.artist,
                album=job.album,
                status="error",
                error=str(exc),
                started_at=job.started_at,
                finished_at=time.time(),
                cover_url=job.cover_url,
                quality=job.quality,
            )
        except Exception:
            logger.exception("Failed to persist download error for track %s", job.track_id)

    def _mark_retrying(self, job: DownloadJob, attempt: int, max_retries: int) -> bool:
        if self._is_cancel_requested(job):
            self._mark_cancelled(job)
            return False
        if not self._update_job(job, status=JobStatus.RETRYING.value):
            self._mark_cancelled(job)
            return False
        self.events.broadcast(
            self._queue_event(
                "progress",
                job_id=job.id,
                kind=job.kind.value,
                track_id=job.track_id,
                name=job.name,
                artist=job.artist,
                album=job.album,
                cover_url=job.cover_url,
                quality=job.quality,
                status="retrying",
                progress=job.progress,
                retry=attempt,
                max_retries=max_retries,
            )
        )
        return True

    def _mark_cancelled(self, job: DownloadJob) -> bool:
        def _commit_cancel(db: LibraryDB) -> tuple[bool, dict | None]:
            committed_row = db.update_download_job_if_active(
                job.id,
                status=JobStatus.CANCELLED.value,
                finished_at=time.time(),
            )
            current_row = None if committed_row else db.get_download_job(job.id)
            return committed_row, current_row

        committed, current = self._run_db_op("mark_cancelled", _commit_cancel)
        already_cancelled = current is not None and current.get("status") == JobStatus.CANCELLED.value
        is_terminal = current is not None and current.get("status") not in {
            s.value for s in ACTIVE_JOB_STATUSES
        }
        if committed or already_cancelled or is_terminal:
            with self._cancel_lock:
                self._retire_job_id_locked(job.id)
        if not committed:
            return already_cancelled
        self.events.broadcast(
            {
                "type": "cancelled",
                "job_id": job.id,
                "kind": job.kind.value,
                "track_id": job.track_id,
                "name": job.name,
            }
        )
        return True

    def _mark_job_error(self, job: DownloadJob, exc: Exception) -> bool:
        logger.error("%s", str(exc))
        try:
            return self._finalize_terminal_job(
                job,
                job_status=JobStatus.ERROR.value,
                history_status="error",
                progress=0.0,
                error=str(exc),
                finished_at=time.time(),
            )
        except Exception:
            logger.exception("Failed to persist download error for track %s", job.track_id)
            return False

    def _broadcast_error(self, job: DownloadJob, exc: Exception) -> None:
        self.events.broadcast(
            {
                "type": "error",
                "job_id": job.id,
                "kind": job.kind.value,
                "track_id": job.track_id,
                "name": job.name,
                "artist": job.artist,
                "album": job.album,
                "cover_url": job.cover_url,
                "error": str(exc),
            }
        )
        if job.kind is JobKind.UPGRADE:
            self.events.broadcast(
                {
                    "type": "upgrade_error",
                    "job_id": job.id,
                    "track_id": job.track_id,
                    "name": job.name,
                    "artist": job.artist,
                    "error": str(exc),
                    "old_path": job.old_path,
                }
            )
