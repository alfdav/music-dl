"""Server lifecycle API — health check and restart (browser mode)."""

import logging
import sys
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

router = APIRouter(prefix="/server", tags=["server"])
logger = logging.getLogger("music-dl.server")


_DB_PROBE_BUSY_MS = 100
_CONTENTION_WINDOW_SEC = 300.0
_QUEUE_STALL_SEC = 120.0
_FAILURE_WINDOW_SEC = 24 * 60 * 60


def _read_only_conn(db_path: Path):
    """Open the library read-only with a short wait budget.

    ``mode=ro`` refuses to create or migrate, so a health request can never
    become the reason a database is initialized.
    """
    import sqlite3

    # as_uri() percent-encodes the path, so '?', '#', '%' or spaces in a
    # filesystem path cannot corrupt the read-only URI.
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={_DB_PROBE_BUSY_MS}")
    return conn


def _log_probe_failure(section: str) -> None:
    logger.warning("Health probe could not read %s", section)


def _close_quietly(conn) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001, S110
        pass


def _meta_timestamp(conn, key: str) -> float | None:
    try:
        row = conn.execute(
            "SELECT value FROM library_meta WHERE key = ?", (key,)
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if not row or row[0] in (None, ""):
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def _worker_section(jobs) -> dict | None:
    status = getattr(jobs, "worker_status", None)
    if jobs is None or status is None:
        return None
    try:
        return status()
    except Exception:  # noqa: BLE001
        return None


def _scan_sections() -> tuple[dict | None, dict | None]:
    try:
        from tidal_dl.gui.api import library as library_api

        with library_api._scan_lock:
            running = library_api._scan_running
            progress = dict(library_api._scan_progress)
            reconciling = library_api._reconcile_running
            reconcile_progress = dict(library_api._reconcile_progress)
    except Exception:  # noqa: BLE001
        return None, None
    scan = {
        "running": bool(running),
        "phase": progress.get("phase"),
        "scanned": int(progress.get("scanned") or 0),
        "total": int(progress.get("total") or 0),
        "error": bool(progress.get("error")),
        "last_success_at": None,
    }
    reconcile = {
        "running": bool(reconciling),
        "phase": reconcile_progress.get("phase"),
        "error": bool(reconcile_progress.get("error")),
        "last_success_at": None,
    }
    return scan, reconcile


def _age(now: float, timestamp: float | None) -> float | None:
    if timestamp is None:
        return None
    return max(0.0, now - float(timestamp))


def _stall_signals(
    *,
    workers: dict | None,
    queue: dict | None,
    locks: dict,
    now: float,
) -> list[str]:
    """Enumerate stall evidence; an empty list means no evidence, not health."""
    signals: list[str] = []
    if workers and workers.get("paused"):
        signals.append("paused")
    if workers and workers.get("cancel_all"):
        signals.append("cancelling")
    if workers and int(workers.get("live") or 0) < int(workers.get("expected") or 0):
        signals.append("workers_dead")
    last_exhausted = float(locks.get("last_exhausted_at") or 0.0)
    if float(locks.get("waiting") or 0.0) > 0 or (
        last_exhausted and now - last_exhausted <= _CONTENTION_WINDOW_SEC
    ):
        signals.append("db_contention")
    if workers and queue:
        oldest_queued = queue.get("oldest_queued_age_s")
        if (
            int(queue.get("queued") or 0) > 0
            and int(workers.get("in_flight") or 0) == 0
            and int(queue.get("active") or 0) == 0
            and not workers.get("paused")
            and not workers.get("cancel_all")
            and int(workers.get("live") or 0) > 0
            and oldest_queued is not None
            and oldest_queued > _QUEUE_STALL_SEC
            and float(workers.get("seconds_since_progress") or 0.0) > _QUEUE_STALL_SEC
        ):
            signals.append("queue_not_advancing")
    return signals


def _safe_diagnostics(request: Request) -> dict:
    from tidal_dl.helper.library_db.core import read_lock_stats
    from tidal_dl.helper.library_db.downloads import read_download_queue_diagnostics
    from tidal_dl.helper.path import path_config_base

    now = time.time()
    library_db_path = Path(path_config_base()) / "library.db"
    db_exists = library_db_path.is_file()
    jobs = getattr(request.app.state, "download_jobs", None)
    workers = _worker_section(jobs)
    scan, reconcile = _scan_sections()

    # The worker may keep its queue in a database other than the library one.
    job_db_path = Path(getattr(jobs, "_db_path", library_db_path))

    queue = None
    if job_db_path.is_file():
        conn = None
        try:
            conn = _read_only_conn(job_db_path)
        except Exception:  # noqa: BLE001
            conn = None
        if conn is not None:
            try:
                queue = read_download_queue_diagnostics(
                    conn, failed_since=now - _FAILURE_WINDOW_SEC
                )
            except Exception:  # noqa: BLE001
                queue = None
                _log_probe_failure("queue evidence")
            finally:
                _close_quietly(conn)

    if db_exists and (scan is not None or reconcile is not None):
        conn = None
        try:
            conn = _read_only_conn(library_db_path)
        except Exception:  # noqa: BLE001
            conn = None
        if conn is not None:
            try:
                if scan is not None:
                    scan["last_success_at"] = _meta_timestamp(conn, "last_scan_at")
                if reconcile is not None:
                    reconcile["last_success_at"] = _meta_timestamp(conn, "last_reconcile_at")
            except Exception:  # noqa: BLE001
                _log_probe_failure("scan timestamps")
            finally:
                _close_quietly(conn)
    if queue is not None:
        queue = {
            "queued": queue["queued"],
            "running": queue["running"],
            "indexing": queue["indexing"],
            "retrying": queue["retrying"],
            "paused": queue["paused_jobs"],
            "active": queue["running"] + queue["indexing"] + queue["retrying"] + queue["paused_jobs"],
            "oldest_queued_age_s": _age(now, queue["oldest_queued_at"]),
            "oldest_active_age_s": _age(now, queue["oldest_active_at"]),
            "failed_last_24h": queue["failed_last_24h"],
            "unavailable_last_24h": queue["unavailable_last_24h"],
            "interrupted_last_24h": queue["interrupted_last_24h"],
            "last_failure_at": queue["last_failure_at"],
        }

    raw_locks = read_lock_stats()
    locks = {
        "waiting": max(0, round(raw_locks["waiting"])),
        "retries": round(raw_locks["retries"]),
        "exhausted": round(raw_locks["exhausted"]),
        "last_wait_ms": round(raw_locks["last_wait_ms"], 1),
        "wait_ms_total": round(raw_locks["wait_ms_total"], 1),
        "last_exhausted_at": raw_locks["last_exhausted_at"] or None,
        "writer_lock_blocks": round(raw_locks["writer_lock_blocks"]),
        "writer_lock_wait_ms_total": round(raw_locks["writer_lock_wait_ms_total"], 1),
    }

    scan_status = None
    try:
        from tidal_dl.gui.api.upgrade import _scan_lock, _scan_state

        with _scan_lock:
            scan_status = _scan_state.get("status")
    except Exception:  # noqa: BLE001
        scan_status = None

    return {
        "db_exists": db_exists,
        "source_restored": bool(getattr(request.app.state, "source_restored", False)),
        "active_downloads": int(workers["in_flight"]) if workers else None,
        "upgrade_scan_status": scan_status,
        "workers": workers,
        "queue": queue,
        "scan": scan,
        "reconcile": reconcile,
        "locks": locks,
        "signals": _stall_signals(workers=workers, queue=queue, locks=locks, now=now),
    }


@router.get("/health")
async def health(request: Request):
    """Structured readiness probe for daemon clients."""
    meta = request.app.state.daemon_meta
    diagnostics = await run_in_threadpool(_safe_diagnostics, request)
    return {
        "app": meta.app,
        "version": meta.version,
        "status": meta.status,
        "pid": meta.pid,
        "host": meta.host,
        "port": meta.port,
        "base_url": meta.base_url,
        "health_url": meta.health_url,
        "mode": meta.mode,
        "started_at": meta.started_at,
        "diagnostics": diagnostics,
    }


@router.post("/restart")
async def restart():
    """Trigger a graceful server restart.

    Only works in browser mode (``music-dl gui``).  In sidecar / Tauri mode
    the desktop shell manages the process lifecycle, so this returns 400.
    """
    if getattr(sys, "frozen", False):
        raise HTTPException(
            status_code=400,
            detail="Restart is managed by the desktop app",
        )

    # Import lazily so the module-level reference is resolved at call time
    import tidal_dl.gui.server as srv

    srv.request_restart()

    # BackgroundTask runs *after* the response is fully sent to the client,
    # avoiding the race where call_later fires before the HTTP body is flushed.
    return JSONResponse(
        {"status": "restarting"},
        background=BackgroundTask(_trigger_shutdown),
    )


def _trigger_shutdown() -> None:
    """Set the uvicorn exit flag so ``serve()`` returns cleanly."""
    # Small grace period for the response to be fully flushed by the OS
    time.sleep(0.2)

    import tidal_dl.gui.server as srv

    if srv._server_instance is not None:
        srv._server_instance.should_exit = True
