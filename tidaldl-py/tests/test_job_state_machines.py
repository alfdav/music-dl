"""Regression tests for the explicit job-status and cancel-all state machines."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from tidal_dl.gui.services.download_job_service import CancelAllState, DownloadJobService
from tidal_dl.gui.services.job_models import (
    ACTIVE_JOB_STATUSES,
    JOB_STATUS_TRANSITIONS,
    JobStatus,
    can_transition,
)
from tidal_dl.helper import job_status
from tidal_dl.helper.library_db import LibraryDB


# ---------------------------------------------------------------------------
# Machine 1: DownloadJob lifecycle (JobStatus transition table)
# ---------------------------------------------------------------------------


def test_can_transition_accepts_legal_lifecycle_paths():
    legal = [
        (JobStatus.QUEUED, JobStatus.RUNNING),
        (JobStatus.QUEUED, JobStatus.CANCELLED),
        (JobStatus.QUEUED, JobStatus.DONE),
        (JobStatus.RUNNING, JobStatus.RUNNING),
        (JobStatus.RUNNING, JobStatus.RETRYING),
        (JobStatus.RUNNING, JobStatus.INDEXING),
        (JobStatus.RETRYING, JobStatus.RETRYING),
        (JobStatus.RETRYING, JobStatus.INDEXING),
        (JobStatus.RUNNING, JobStatus.DONE),
        (JobStatus.RUNNING, JobStatus.SKIPPED),
        (JobStatus.RUNNING, JobStatus.UNAVAILABLE),
        (JobStatus.RUNNING, JobStatus.ERROR),
        (JobStatus.RUNNING, JobStatus.CANCELLED),
        (JobStatus.RUNNING, JobStatus.INTERRUPTED),
        (JobStatus.INDEXING, JobStatus.DONE),
        (JobStatus.INDEXING, JobStatus.ERROR),
        (JobStatus.INDEXING, JobStatus.CANCELLED),
        (JobStatus.INDEXING, JobStatus.INTERRUPTED),
        (JobStatus.RETRYING, JobStatus.ERROR),
        (JobStatus.RETRYING, JobStatus.INTERRUPTED),
    ]
    for src, dst in legal:
        assert can_transition(src, dst), f"expected legal: {src} -> {dst}"
        assert can_transition(src.value, dst.value)


def test_can_transition_rejects_illegal_transitions():
    illegal = [
        (JobStatus.QUEUED, JobStatus.INDEXING),
        (JobStatus.QUEUED, JobStatus.INTERRUPTED),
        (JobStatus.INDEXING, JobStatus.RUNNING),
        (JobStatus.DONE, JobStatus.RUNNING),
        (JobStatus.CANCELLED, JobStatus.RUNNING),
        (JobStatus.ERROR, JobStatus.DONE),
        (JobStatus.INTERRUPTED, JobStatus.QUEUED),
    ]
    for src, dst in illegal:
        assert not can_transition(src, dst), f"expected illegal: {src} -> {dst}"
    # Unknown statuses never transition.
    assert not can_transition("paused", "running")
    assert not can_transition("queued", "paused")
    assert not can_transition("bogus", "running")


def test_active_set_is_derived_from_the_transition_table():
    expected_active = frozenset(
        status for status, targets in JOB_STATUS_TRANSITIONS.items() if targets
    )
    assert job_status.ACTIVE_JOB_STATUSES == expected_active
    assert ACTIVE_JOB_STATUSES == expected_active
    assert ACTIVE_JOB_STATUSES is job_status.ACTIVE_JOB_STATUSES
    assert expected_active == frozenset(
        {
            JobStatus.QUEUED,
            JobStatus.RUNNING,
            JobStatus.INDEXING,
            JobStatus.RETRYING,
        }
    )
    assert job_status.ACTIVE_JOB_STATUS_SQL == "('queued', 'running', 'indexing', 'retrying')"
    assert job_status.IN_PROGRESS_JOB_STATUS_SQL == "('running', 'indexing', 'retrying')"


def test_downloads_mixin_uses_the_shared_active_set_not_a_local_copy():
    from tidal_dl.helper.library_db import downloads

    assert not hasattr(downloads, "_ACTIVE_JOB_STATUSES")
    assert not hasattr(downloads, "_TRACKED_JOB_STATUSES")
    assert downloads.ACTIVE_JOB_STATUS_SQL is job_status.ACTIVE_JOB_STATUS_SQL


def test_paused_is_not_a_job_status():
    with pytest.raises(ValueError):
        JobStatus("paused")
    assert "paused" not in job_status.ACTIVE_JOB_STATUS_SQL
    assert "paused" not in {status.value for status in JobStatus}


def test_db_guard_enforces_legal_transitions(tmp_path):
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    try:
        job_id = db.create_download_job_if_not_active(kind="download", track_id=1)
        assert job_id is not None

        # Illegal: queued cannot jump straight to indexing without being claimed.
        assert db.update_download_job_if_active(job_id, status="indexing") is False
        assert db.get_download_job(job_id)["status"] == "queued"

        # Legal: queued -> running via claim.
        claimed = db.claim_next_download_job()
        assert claimed is not None and claimed["id"] == job_id
        assert claimed["status"] == "running"

        # Legal: running -> indexing -> cancelled.
        assert db.update_download_job_if_active(job_id, status="indexing") is True
        assert db.update_download_job_if_active(job_id, status="cancelled") is True

        # Terminal: cancelled cannot transition further.
        assert db.update_download_job_if_active(job_id, status="done") is False
        assert db.get_download_job(job_id)["status"] == "cancelled"
    finally:
        db.close()


def test_irrevocable_upgrade_indexing_is_never_cancelled(tmp_path):
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    try:
        job_id = db.create_download_job_if_not_active(
            kind="upgrade", track_id=7, old_path="/tmp/old.flac"
        )
        assert job_id is not None
        assert db.claim_next_download_job()["status"] == "running"
        assert db.update_download_job_if_active(job_id, status="indexing") is True

        # Cancel-all and targeted cancel predicates must skip the indexing upgrade.
        assert db.cancel_all_queued_download_jobs() == 0
        assert db.find_cancellable_job_targets([7]) == []
        assert db.cancel_job_ids_returning_targets([job_id]) == ([], [])

        # The state model refuses to cancel it directly as well.
        assert db.update_download_job_if_active(job_id, status="cancelled") is False
        assert db.get_download_job(job_id)["status"] == "indexing"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Machine 2: cancel-all / deferred-cancel protocol
# ---------------------------------------------------------------------------


class _IdleSettings:
    data = type(
        "Data",
        (),
        {
            "download_base_path": "/tmp",
            "skip_existing": False,
            "format_track": "{track_title}",
            "quality_audio": "LOSSLESS",
            "download_delay": False,
            "downloads_concurrent_max": 1,
        },
    )()


def test_cancel_all_state_derivation(tmp_path):
    svc = DownloadJobService(db_path=tmp_path / "state.db", autostart=False)
    with svc._cancel_lock:
        assert svc._cancel_all_state_locked() is CancelAllState.IDLE
        assert svc._has_cancel_all_intent_locked() is False

        svc._cancel_all = True
        assert svc._cancel_all_state_locked() is CancelAllState.CANCELLING
        assert svc._has_cancel_all_intent_locked() is True

        svc._cancel_all_pending = True
        assert svc._cancel_all_state_locked() is CancelAllState.DEFERRED

        svc._cancel_all = False
        svc._cancel_all_pending = False
        assert svc._cancel_all_state_locked() is CancelAllState.IDLE


def test_cancel_all_exhaustion_keeps_retrying_while_rows_remain(tmp_path):
    """Beyond the attempt cap, queued rows keep the retry alive until cancelled."""
    db_path = tmp_path / "exhaust_rows.db"
    retry_done = threading.Event()
    allow_success = threading.Event()
    calls = {"retry": 0}

    class FlakyRetryService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01
        _cancel_retry_max_attempts = 3

        def _cancel_all_in_database(self, *, expected_generation, is_retry):
            if is_retry and not allow_success.is_set():
                calls["retry"] += 1
                raise sqlite3.OperationalError("database is locked")
            return super()._cancel_all_in_database(
                expected_generation=expected_generation, is_retry=is_retry
            )

        def _retry_deferred_cancel_all(self, generation):
            try:
                return super()._retry_deferred_cancel_all(generation)
            finally:
                retry_done.set()

    svc = FlakyRetryService(
        db_path=db_path,
        autostart=False,
        dependency_provider=lambda: (_IdleSettings, object, object),
    )
    try:
        svc.enqueue_download([42], quality="LOSSLESS")
        writer = LibraryDB(db_path)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc.cancel()
        finally:
            writer._conn.rollback()
            writer.close()
        assert resp["status"] == "deferred"

        # Wait past the attempt cap: the retry must still be alive because a row remains.
        deadline = time.monotonic() + 5.0
        while calls["retry"] < 3 + 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert calls["retry"] >= 3 + 2, "retry stopped while a queued row remained"
        assert not retry_done.is_set()

        allow_success.set()
        assert retry_done.wait(timeout=5.0)
        assert svc.get_job(1).status is JobStatus.CANCELLED
        assert svc._cancel_all_pending is False
    finally:
        allow_success.set()
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)


def test_cancel_all_exhaustion_settles_when_no_rows_remain(tmp_path):
    """With no cancellable rows left, exhaustion releases intent and stops retrying."""
    db_path = tmp_path / "exhaust_empty.db"
    retry_done = threading.Event()

    class AlwaysLockedService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01
        _cancel_retry_max_attempts = 2

        def _cancel_all_in_database(self, *, expected_generation, is_retry):
            if is_retry:
                raise sqlite3.OperationalError("database is locked")
            return super()._cancel_all_in_database(
                expected_generation=expected_generation, is_retry=is_retry
            )

        def _retry_deferred_cancel_all(self, generation):
            try:
                return super()._retry_deferred_cancel_all(generation)
            finally:
                retry_done.set()

    svc = AlwaysLockedService(
        db_path=db_path,
        autostart=False,
        dependency_provider=lambda: (_IdleSettings, object, object),
    )
    try:
        writer = LibraryDB(db_path)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc.cancel()
        finally:
            writer._conn.rollback()
            writer.close()
        assert resp["status"] == "deferred"

        assert retry_done.wait(timeout=5.0)
        assert svc._cancel_all_pending is False
        assert svc._cancel_all is False
        assert svc.queue_state()["cancelled"] is False
    finally:
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)
