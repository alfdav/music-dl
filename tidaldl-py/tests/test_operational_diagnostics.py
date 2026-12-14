"""Operational diagnostics: health evidence, lock counters and scan success.

Every test uses real temporary resources (SQLite files, threads, directories).
None patches internals; the stall logic is a pure function tested with supplied
evidence, and the composition tests read real databases.
"""

import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from tidal_dl.gui.services.job_models import JobStatus
from tidal_dl.helper.library_db import LibraryDB


@pytest.fixture(autouse=True)
def _clean_lock_stats():
    """Lock counters are process-global; keep every test order-independent."""
    from tidal_dl.helper.library_db import core

    core.reset_lock_stats_for_tests()
    yield
    core.reset_lock_stats_for_tests()


def _jobs(**overrides):
    status = {
        "expected": 3,
        "live": 3,
        "in_flight": 0,
        "paused": False,
        "cancel_all": False,
        "last_claim_at": None,
        "last_completion_at": None,
        "seconds_since_progress": 5.0,
    }
    status.update(overrides)
    jobs = SimpleNamespace(worker_status=lambda: dict(status))
    return jobs


def _request(jobs, db_path=None):
    if db_path is not None:
        jobs._db_path = db_path
    state = SimpleNamespace(download_jobs=jobs, source_restored=False)
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _diagnostics(jobs, db_path=None):
    from tidal_dl.gui.api.server_control import _safe_diagnostics

    return _safe_diagnostics(_request(jobs, db_path))


def _signals(*, workers=None, queue=None, locks=None, now=None):
    from tidal_dl.gui.api.server_control import _stall_signals

    workers = _jobs().worker_status() if workers is None else workers
    queue = {
        "queued": 0,
        "active": 0,
        "oldest_queued_age_s": None,
    } if queue is None else queue
    locks = {} if locks is None else locks
    return _stall_signals(
        workers=workers,
        queue=queue,
        locks=locks,
        now=time.time() if now is None else now,
    )


def _seed_job(db, *, status, created_at, started_at=None, finished_at=None):
    assert db._conn is not None
    db._conn.execute(
        """INSERT INTO download_jobs
               (kind, status, track_id, name, created_at, started_at, finished_at)
           VALUES ('download', ?, 1, 'Track', ?, ?, ?)""",
        (status, created_at, started_at, finished_at),
    )
    db.commit()


def _library(path):
    db = LibraryDB(path)
    db.open()
    return db


def _seed_terminal_jobs(db, count: int, *, now: float) -> None:
    assert db._conn is not None
    db._conn.executemany(
        """INSERT INTO download_jobs
               (kind, status, track_id, name, created_at, started_at, finished_at)
           VALUES ('download', ?, 1, 'Track', ?, ?, ?)""",
        [
            ("done", now - 86400 * 2 - index, now - 86400 * 2 - index, now - 86400 * 2 - index)
            for index in range(count)
        ],
    )
    db.commit()


# --- pure stall-signal logic -------------------------------------------------


def test_idle_evidence_has_no_signals():
    assert _signals() == []


def test_pause_and_cancel_suppress_the_stall_signal():
    backlog = {"queued": 5, "active": 0, "oldest_queued_age_s": 900.0}

    paused = _signals(workers=_jobs(paused=True).worker_status(), queue=backlog)
    assert paused == ["paused"]

    cancelling = _signals(workers=_jobs(cancel_all=True).worker_status(), queue=backlog)
    assert cancelling == ["cancelling"]

    stalled = _signals(
        workers=_jobs(seconds_since_progress=900.0).worker_status(), queue=backlog,
    )
    assert stalled == ["queue_not_advancing"]


def test_dead_worker_pool_is_signalled():
    assert "workers_dead" in _signals(workers=_jobs(expected=3, live=2).worker_status())
    assert "workers_dead" in _signals(workers=_jobs(expected=3, live=0).worker_status())


def test_stall_signal_requires_every_condition():
    now = time.time()
    backlog = {"queued": 1, "active": 0, "oldest_queued_age_s": 600.0}
    assert "queue_not_advancing" in _signals(
        workers=_jobs(seconds_since_progress=600.0).worker_status(), queue=backlog, now=now,
    )

    quiet = _jobs(seconds_since_progress=10.0).worker_status()
    assert "queue_not_advancing" not in _signals(workers=quiet, queue=backlog, now=now)

    in_flight = _jobs(in_flight=1, seconds_since_progress=600.0).worker_status()
    assert "queue_not_advancing" not in _signals(workers=in_flight, queue=backlog, now=now)

    busy_active = dict(backlog, active=1)
    assert "queue_not_advancing" not in _signals(
        workers=_jobs(seconds_since_progress=600.0).worker_status(),
        queue=busy_active,
        now=now,
    )

    dead = _jobs(live=0, expected=3, seconds_since_progress=600.0).worker_status()
    assert "queue_not_advancing" not in _signals(workers=dead, queue=backlog, now=now)

    no_backlog = {"queued": 0, "active": 0, "oldest_queued_age_s": None}
    assert "queue_not_advancing" not in _signals(
        workers=_jobs(seconds_since_progress=600.0).worker_status(),
        queue=no_backlog,
        now=now,
    )


def test_contention_signal_prefers_current_evidence_and_expires():
    now = time.time()
    assert "db_contention" in _signals(locks={"waiting": 1})

    assert "db_contention" in _signals(
        locks={"last_exhausted_at": now - 10}, now=now,
    )
    assert "db_contention" not in _signals(
        locks={"last_exhausted_at": now - 3600}, now=now,
    )


# --- composed diagnostics over real databases --------------------------------


def test_missing_database_reports_null_sections_without_creating_it(tmp_path):
    db_path = tmp_path / "library.db"
    assert not db_path.exists()

    diagnostics = _diagnostics(_jobs())

    assert diagnostics["db_exists"] is False
    assert diagnostics["queue"] is None
    assert diagnostics["scan"]["last_success_at"] is None
    assert diagnostics["reconcile"]["last_success_at"] is None
    assert isinstance(diagnostics["locks"]["exhausted"], (int, float))
    assert not db_path.exists()


def test_unreadable_database_degrades_to_null_sections(tmp_path):
    db_path = tmp_path / "library.db"
    db_path.write_bytes(b"this is not a sqlite database")

    diagnostics = _diagnostics(_jobs())

    assert diagnostics["db_exists"] is True
    assert diagnostics["queue"] is None
    assert diagnostics["scan"]["last_success_at"] is None


def test_queue_evidence_follows_the_worker_database(tmp_path):
    jobs_db = tmp_path / "jobs.db"
    library_db = tmp_path / "library.db"
    db = _library(jobs_db)
    _seed_job(db, status="queued", created_at=time.time() - 300)
    db.close()
    meta = _library(library_db)
    meta.set_meta("last_scan_at", str(time.time() - 60))
    meta.commit()
    meta.close()

    diagnostics = _diagnostics(_jobs(), db_path=jobs_db)

    assert diagnostics["queue"]["queued"] == 1
    assert 290 <= diagnostics["queue"]["oldest_queued_age_s"] <= 320
    assert diagnostics["scan"]["last_success_at"] is not None


def test_queue_probe_handles_paths_with_uri_metacharacters(tmp_path):
    jobs_dir = tmp_path / "lib ?# dir"
    jobs_dir.mkdir()
    jobs_db = jobs_dir / "library.db"
    db = _library(jobs_db)
    _seed_job(db, status="queued", created_at=time.time() - 90)
    db.close()

    diagnostics = _diagnostics(_jobs(), db_path=jobs_db)

    assert diagnostics["queue"] is not None
    assert diagnostics["queue"]["queued"] == 1
    assert 85 <= diagnostics["queue"]["oldest_queued_age_s"] <= 120


def test_failure_recency_separates_terminal_failure_statuses(tmp_path):
    db = _library(tmp_path / "library.db")
    now = time.time()
    for status in (
        JobStatus.ERROR.value,
        JobStatus.UNAVAILABLE.value,
        JobStatus.INTERRUPTED.value,
    ):
        _seed_job(
            db, status=status, created_at=now - 4000, started_at=now - 4000,
            finished_at=now - 3600,
        )
    _seed_job(
        db, status=JobStatus.ERROR.value, created_at=now - 200000,
        started_at=now - 200000, finished_at=now - 172800,
    )
    _seed_job(
        db, status=JobStatus.DONE.value, created_at=now - 4000,
        started_at=now - 4000, finished_at=now - 3500,
    )
    _seed_job(db, status=JobStatus.CANCELLED.value, created_at=now - 4000, finished_at=now - 3500)
    db.close()

    queue = _diagnostics(_jobs())["queue"]

    assert queue["failed_last_24h"] == 1
    assert queue["unavailable_last_24h"] == 1
    assert queue["interrupted_last_24h"] == 1
    assert queue["last_failure_at"] is not None


def test_real_terminal_transition_feeds_queue_and_completion_evidence(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    db_path = tmp_path / "library.db"
    service = DownloadJobService(db_path=db_path, autostart=False)
    db = _library(db_path)
    _seed_job(db, status="queued", created_at=time.time() - 30)
    db.close()

    job = service.claim_next_for_test()
    assert job is not None
    assert service.worker_status()["last_claim_at"] is not None
    assert service.worker_status()["last_completion_at"] is None

    writer = _library(db_path)
    assert writer._conn is not None
    writer._conn.execute("BEGIN IMMEDIATE")
    writer._conn.execute(
        "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    try:
        assert service._mark_job_error(job, RuntimeError("boom")) is False
    finally:
        writer._conn.rollback()
        writer.close()
    assert service.worker_status()["last_completion_at"] is None

    assert service._mark_job_error(job, RuntimeError("boom")) is True
    status = service.worker_status()
    assert status["last_completion_at"] is not None
    assert status["seconds_since_progress"] < 5

    queue = _diagnostics(_jobs(), db_path=db_path)["queue"]
    assert queue["failed_last_24h"] == 1
    assert queue["active"] == 0


def test_large_history_with_few_active_jobs_stays_cheap(tmp_path):
    db = _library(tmp_path / "library.db")
    now = time.time()
    _seed_terminal_jobs(db, 5000, now=now)
    _seed_job(db, status="queued", created_at=now - 400)
    _seed_job(db, status="running", created_at=now - 500, started_at=now - 40)
    _seed_job(db, status="indexing", created_at=now - 500, started_at=now - 30)
    db.close()

    first = time.perf_counter()
    diagnostics = _diagnostics(_jobs(in_flight=2))
    elapsed_ms = (time.perf_counter() - first) * 1000

    queue = diagnostics["queue"]
    assert queue["queued"] == 1
    assert queue["active"] == 2
    assert queue["running"] == 1 and queue["indexing"] == 1
    assert queue["failed_last_24h"] == 0
    assert elapsed_ms < 100, elapsed_ms


def test_real_contention_produces_counters_and_a_recent_signal(tmp_path):
    from tidal_dl.helper.library_db import core

    core.reset_lock_stats_for_tests()
    db_path = tmp_path / "library.db"
    db = _library(db_path)
    writer = _library(db_path)
    assert writer._conn is not None
    writer._conn.execute("BEGIN IMMEDIATE")
    writer._conn.execute(
        "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    try:
        try:
            with db.write_transaction(immediate=True):
                pass
        except sqlite3.OperationalError:
            pass
    finally:
        writer._conn.rollback()
        writer.close()

    stats = core.read_lock_stats()
    assert stats["retries"] >= 1
    assert stats["exhausted"] >= 1
    assert stats["last_wait_ms"] >= 1
    assert stats["wait_ms_total"] >= stats["last_wait_ms"]
    assert stats["waiting"] == 0

    diagnostics = _diagnostics(_jobs())
    assert "db_contention" in diagnostics["signals"]
    assert diagnostics["locks"]["exhausted"] == stats["exhausted"]

    core.reset_lock_stats_for_tests()
    assert core.read_lock_stats()["retries"] == 0
    assert "db_contention" not in _diagnostics(_jobs())["signals"]
    db.close()


def test_writer_lock_wait_is_counted(tmp_path):
    from tidal_dl.helper.library_db import core

    core.reset_lock_stats_for_tests()
    db_path = tmp_path / "library.db"
    db = _library(db_path)
    lock = core.write_lock_for(db_path)
    lock.acquire()
    finished = threading.Event()

    def writer():
        try:
            with db.write_transaction():
                pass
        finally:
            finished.set()

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    time.sleep(0.05)
    lock.release()
    assert finished.wait(timeout=5)
    thread.join(timeout=5)

    stats = core.read_lock_stats()
    assert stats["writer_lock_blocks"] >= 1
    assert stats["writer_lock_wait_ms_total"] >= 1
    db.close()


def test_health_body_never_exposes_library_content(tmp_path):
    db = _library(tmp_path / "library.db")
    db.record(
        "/Users/private/Music/Secret Artist/Secret Album/01 Secret Song.flac",
        status="tagged",
        artist="Secret Artist",
        album="Secret Album",
        title="Secret Song",
        isrc="USSECRET00001",
    )
    db.commit()
    db.close()

    body = json.dumps(_diagnostics(_jobs()), default=str)

    for secret in (
        "Secret Artist",
        "Secret Album",
        "Secret Song",
        "/Users/private",
        "USSECRET00001",
        str(tmp_path),
        "flac",
    ):
        assert secret not in body, secret


# --- scan and reconcile success semantics ------------------------------------


def test_scan_records_success_only_when_roots_are_reachable(library_scan_env):
    from tests.library_scan_support import write_wav

    lib, root, tmp_path = library_scan_env
    db = _library(tmp_path / "library.db")
    db.set_meta("last_scan_at", "1000.0")
    db.commit()
    db.close()

    moved = root.with_name("moved")
    root.rename(moved)
    lib._scan_running = True
    lib._background_scan(False)
    moved.rename(root)

    db = _library(tmp_path / "library.db")
    assert db.get_meta("last_scan_at") == "1000.0"
    db.close()

    write_wav(root / "Artist" / "Album" / "01 Song.wav", 8)
    lib._scan_running = True
    lib._background_scan(False)

    db = _library(tmp_path / "library.db")
    recorded_text = db.get_meta("last_scan_at")
    db.close()
    assert recorded_text is not None
    assert float(recorded_text) > 1000.0


def test_scan_success_survives_reopen(library_scan_env):
    from tests.library_scan_support import write_wav

    lib, root, tmp_path = library_scan_env
    write_wav(root / "Artist" / "Album" / "01 Song.wav", 8)
    lib._scan_running = True
    lib._background_scan(False)

    db = _library(tmp_path / "library.db")
    first = db.get_meta("last_scan_at")
    db.close()
    assert first is not None

    reopened = _library(tmp_path / "library.db")
    assert reopened.get_meta("last_scan_at") == first
    reopened.close()


def test_reconcile_records_last_success(library_scan_env):
    lib, _root, tmp_path = library_scan_env
    lib._reconcile_running = True
    lib._background_path_reconcile()

    db = _library(tmp_path / "library.db")
    recorded = db.get_meta("last_reconcile_at")
    db.close()
    assert recorded is not None
    assert float(recorded) > 0


def test_cancel_endpoint_reports_deferred_instead_of_500(tmp_path):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    job_db = tmp_path / "jobs.db"
    app = create_app(port=8765, job_db_path=job_db)
    with TestClient(app) as client:
        headers = {"host": "localhost:8765"}
        secret = getattr(app.state, "ui_secret", "") or getattr(app.state, "csrf_token", "")
        headers["X-Music-DL-UI"] = secret
        headers["X-CSRF-Token"] = secret
        assert app.state.download_jobs.stop_worker(join_timeout=2.0) is True
        app.state.download_jobs = DownloadJobService(db_path=job_db, autostart=False)

        seed = _library(job_db)
        _seed_job(seed, status="queued", created_at=time.time() - 10)
        seed.close()

        writer = _library(job_db)
        assert writer._conn is not None
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            response = client.post("/api/downloads/cancel", headers=headers, json={})
        finally:
            writer._conn.rollback()
            writer.close()

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] in {"deferred", "cancelled"}
        assert body.get("deferred") is True or body["status"] == "cancelled"

        status = None
        deadline = time.time() + 6
        while time.time() < deadline:
            check = _library(job_db)
            try:
                status = check._conn.execute(
                    "SELECT status FROM download_jobs"
                ).fetchone()[0]
            finally:
                check.close()
            if status == "cancelled":
                break
            time.sleep(0.1)
        assert status == "cancelled"


def _auth_headers(app) -> dict[str, str]:
    secret = getattr(app.state, "ui_secret", "") or getattr(app.state, "csrf_token", "")
    return {
        "host": "localhost:8765",
        "X-Music-DL-UI": secret,
        "X-CSRF-Token": secret,
    }


def _seed_track_job(db, *, track_id: int, status: str, created_at: float) -> int:
    assert db._conn is not None
    cur = db._conn.execute(
        """INSERT INTO download_jobs
               (kind, status, track_id, name, created_at)
           VALUES ('download', ?, ?, ?, ?)""",
        (status, track_id, f"Track {track_id}", created_at),
    )
    db.commit()
    return int(cur.lastrowid)


def test_cancel_endpoint_targeted_immediate_empty_and_zero_target(tmp_path):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    job_db = tmp_path / "jobs.db"
    app = create_app(port=8765, job_db_path=job_db)
    with TestClient(app) as client:
        headers = _auth_headers(app)
        assert app.state.download_jobs.stop_worker(join_timeout=2.0) is True
        svc = DownloadJobService(db_path=job_db, autostart=False)
        app.state.download_jobs = svc

        seed = _library(job_db)
        _seed_track_job(seed, track_id=101, status="queued", created_at=time.time() - 10)
        _seed_track_job(seed, track_id=102, status="queued", created_at=time.time() - 5)
        seed.close()

        empty_resp = client.post(
            "/api/downloads/cancel", headers=headers, json={"track_ids": []}
        )
        assert empty_resp.status_code == 200, empty_resp.text
        assert empty_resp.json() == {"status": "cancelled", "count": 0, "active_count": 2}

        zero_resp = client.post(
            "/api/downloads/cancel", headers=headers, json={"track_ids": [9999]}
        )
        assert zero_resp.status_code == 200, zero_resp.text
        assert zero_resp.json() == {"status": "cancelled", "count": 0, "active_count": 2}

        one_resp = client.post(
            "/api/downloads/cancel", headers=headers, json={"track_ids": [101]}
        )
        assert one_resp.status_code == 200, one_resp.text
        assert one_resp.json() == {"status": "cancelled", "count": 1, "active_count": 1}

        check = _library(job_db)
        try:
            statuses = dict(
                check._conn.execute("SELECT track_id, status FROM download_jobs").fetchall()
            )
        finally:
            check.close()
        assert statuses == {101: "cancelled", 102: "queued"}

        all_resp = client.post("/api/downloads/cancel", headers=headers, json={})
        assert all_resp.status_code == 200, all_resp.text
        assert all_resp.json() == {"status": "cancelled", "count": 1, "active_count": 0}


def test_cancel_endpoint_targeted_deferred_and_diagnostics_during_hold(tmp_path):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    job_db = tmp_path / "jobs.db"
    app = create_app(port=8765, job_db_path=job_db)
    with TestClient(app) as client:
        headers = _auth_headers(app)
        assert app.state.download_jobs.stop_worker(join_timeout=2.0) is True
        svc = DownloadJobService(db_path=job_db, autostart=False)
        app.state.download_jobs = svc

        seed = _library(job_db)
        _seed_track_job(seed, track_id=42, status="queued", created_at=time.time() - 10)
        seed.close()

        writer = _library(job_db)
        assert writer._conn is not None
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            pre_health = client.get("/api/server/health", headers=headers)
            assert pre_health.status_code == 200
            pre_diag = pre_health.json()["diagnostics"]
            assert "db_contention" not in pre_diag["signals"]

            response = client.post(
                "/api/downloads/cancel", headers=headers, json={"track_ids": [42]}
            )
            assert response.status_code == 200, response.text
            assert response.json() == {
                "status": "deferred",
                "count": 0,
                "active_count": 0,
                "deferred": True,
            }

            during_health = client.get("/api/server/health", headers=headers)
            assert during_health.status_code == 200
            during_diag = during_health.json()["diagnostics"]
            assert "db_contention" in during_diag["signals"]
            assert during_diag["locks"]["exhausted"] >= 1
        finally:
            writer._conn.rollback()
            writer.close()

        for thread in list(svc._retry_threads):
            thread.join(timeout=5.0)
        assert all(not thread.is_alive() for thread in svc._retry_threads)

        check = _library(job_db)
        try:
            job_status = check._conn.execute(
                "SELECT status FROM download_jobs WHERE track_id = 42"
            ).fetchone()[0]
            hist_count = check._conn.execute(
                "SELECT COUNT(*) FROM download_history WHERE track_id = 42"
            ).fetchone()[0]
        finally:
            check.close()
        assert job_status == "cancelled"
        assert hist_count == 0
        assert svc.is_cancelled_for_test(42) is False
        assert svc.stop_worker(join_timeout=2.0) is True


def test_cancel_endpoint_returns_503_with_retry_after_when_target_read_is_busy(tmp_path):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    class BusyTargetReadDB(LibraryDB):
        def find_cancellable_job_targets(self, track_ids, *, busy_timeout_ms=100):
            raise sqlite3.OperationalError("database is locked")

    class BusyReadService(DownloadJobService):
        def _open_db(self):
            db = BusyTargetReadDB(self._db_path)
            db.open()
            return db

    job_db = tmp_path / "jobs.db"
    app = create_app(port=8765, job_db_path=job_db)
    with TestClient(app) as client:
        headers = _auth_headers(app)
        app.state.download_jobs.stop_worker(join_timeout=2.0)
        busy_svc = BusyReadService(db_path=job_db, autostart=False)
        app.state.download_jobs = busy_svc

        seed = _library(job_db)
        _seed_track_job(seed, track_id=55, status="queued", created_at=time.time() - 10)
        seed.close()

        response = client.post(
            "/api/downloads/cancel", headers=headers, json={"track_ids": [55]}
        )
        assert response.status_code == 503, response.text
        assert response.headers.get("retry-after") == "1"
        assert busy_svc.is_cancelled_for_test(55) is False
        assert busy_svc._cancelled_job_ids == set()
