"""Regression tests for Backend Quality-of-Life improvements."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tidal_dl.gui import create_app
from tidal_dl.gui.services.download_job_service import DownloadJobService, scan_new_downloads
from tidal_dl.helper.library_db import LibraryDB, reset_collapsed_db_cache
from tidal_dl.helper.library_scanner import (
    purge_skipped_library_rows,
    reset_purged_skipped_cache,
)


def test_collapse_unicode_twins_runs_once_per_db_file(tmp_path):
    reset_collapsed_db_cache()
    db_path = tmp_path / "library.db"
    calls = 0

    class SpyDB(LibraryDB):
        # Count only this test's own opens; lingering background scan/worker
        # threads from earlier tests in the same xdist worker must not count.
        def collapse_unicode_path_twins(self):
            nonlocal calls
            calls += 1
            return super().collapse_unicode_path_twins()

    first = SpyDB(db_path)
    first.open()
    first.close()

    second = SpyDB(db_path)
    second.open()
    second.close()

    assert calls == 1

    # Different DB file in the same process still runs once.
    other = SpyDB(tmp_path / "library_other.db")
    other.open()
    other.close()
    assert calls == 2


def test_purge_skipped_library_rows_runs_once_per_db_file(tmp_path, monkeypatch):
    reset_purged_skipped_cache()
    db_path = tmp_path / "library.db"
    setup_db = LibraryDB(db_path)
    setup_db.open()
    setup_db.close()

    seen = 0

    def spy_drop(_db):
        nonlocal seen
        seen += 1
        return 0

    monkeypatch.setattr("tidal_dl.helper.library_scanner.drop_skipped_scan_paths", spy_drop)

    a = LibraryDB(db_path)
    a.open()
    b = LibraryDB(db_path)
    b.open()
    try:
        assert purge_skipped_library_rows(a) == 0
        assert purge_skipped_library_rows(b) == 0
        assert seen == 1
    finally:
        a.close()
        b.close()


def test_download_worker_sleeps_without_polling_when_idle_and_wakes_on_enqueue(tmp_path, monkeypatch):
    db_path = tmp_path / "jobs.db"
    claims = 0
    orig_claim = LibraryDB.claim_next_download_job

    def spy_claim(self):
        nonlocal claims
        claims += 1
        return orig_claim(self)

    monkeypatch.setattr(LibraryDB, "claim_next_download_job", spy_claim)
    monkeypatch.setattr(DownloadJobService, "_worker_count", lambda self: 1)

    service = DownloadJobService(db_path=db_path, autostart=True)
    try:
        time.sleep(0.55)
        idle_claims = claims
        assert idle_claims <= 2, f"Expected event-driven sleep instead of busy polling, got {idle_claims} claims"

        woke = threading.Event()

        def spy_exec(job):
            woke.set()
            raise RuntimeError("stop test job cleanly")

        monkeypatch.setattr(service, "_execute_job", spy_exec)
        service.enqueue_download([999123])
        assert woke.wait(timeout=0.5), "Worker did not wake promptly after enqueue_download"
    finally:
        service.stop_worker()


def test_scan_new_downloads_skips_full_known_paths_when_paths_given(tmp_path):
    target = tmp_path / "Track.flac"
    target.write_bytes(b"fLaC")

    class _NoFullScanDB(LibraryDB):
        def known_paths(self):
            raise AssertionError("known_paths() full scan should not run when specific paths are given")

    db = _NoFullScanDB(tmp_path / "library.db")
    db.open()
    try:
        settings = SimpleNamespace(data=SimpleNamespace(download_base_path=str(tmp_path)))
        scan_new_downloads(db, settings, paths=[target])
        assert db.get(str(target)) is not None
    finally:
        db.close()


def test_token_refresh_middleware_skips_local_routes(monkeypatch, tmp_path):
    called = 0

    def spy_refresh():
        nonlocal called
        called += 1

    monkeypatch.setattr("tidal_dl.gui._refresh_tidal_token_if_needed", spy_refresh)
    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    with TestClient(app) as client:
        headers = {"Host": "localhost:8765"}
        client.get("/api/home", headers=headers)
        client.get("/api/downloads/history", headers=headers)
        client.get("/api/server/health", headers=headers)

    assert called == 0


def test_retry_after_seconds_parses_numeric_http_date_and_invalid():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    from tidal_dl.download.api_pacing import retry_after_seconds

    assert retry_after_seconds(SimpleNamespace(headers={"Retry-After": "12"}), 5.0) == 12.0
    future = datetime.now(UTC) + timedelta(seconds=20)
    parsed = retry_after_seconds(
        SimpleNamespace(headers={"Retry-After": format_datetime(future, usegmt=True)}),
        fallback=3.0,
    )
    assert 15.0 <= parsed <= 21.0
    assert retry_after_seconds(SimpleNamespace(headers={"Retry-After": "not-a-date"}), 4.5) == 4.5


def test_ledger_configures_busy_timeout(tmp_path):
    from tidal_dl.playlist_sync.ledger import Ledger

    ledger = Ledger(tmp_path / "sync.db")
    try:
        timeout = ledger._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert timeout >= 5000
    finally:
        ledger.close()


def test_interruptible_wait_aborts_immediately_on_stop(tmp_path):
    service = DownloadJobService(db_path=tmp_path / "jobs.db", autostart=False)
    job = SimpleNamespace(id=1, track_id=101, status=SimpleNamespace(value="running"))
    timer = threading.Timer(0.05, service._stop.set)
    timer.start()
    started = time.monotonic()
    ok = service._interruptible_wait(10.0, job)
    elapsed = time.monotonic() - started
    timer.join()
    assert ok is False
    assert elapsed < 0.8


def test_stream_tidal_track_range_close_and_redirect_validation(monkeypatch, tmp_path):
    import requests as http_requests

    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    closed = False

    class _FakeResp:
        def __init__(self, *, url: str, status_code: int = 206):
            self.url = url
            self.status_code = status_code
            self.headers = {
                "Content-Type": "audio/flac",
                "Content-Range": "bytes 0-3/10",
                "Accept-Ranges": "bytes",
                "Content-Length": "4",
            }

        def iter_content(self, chunk_size: int = 65536):
            assert chunk_size == 65536
            yield b"fLaC"

        def close(self):
            nonlocal closed
            closed = True

    seen_headers: list[dict | None] = []

    def fake_get(url, **kwargs):
        if url.startswith("https://sp-pr-cf.audio.tidal.com/"):
            seen_headers.append(kwargs.get("headers"))
        return _FakeResp(url=url)

    monkeypatch.setattr(http_requests, "get", fake_get)
    monkeypatch.setattr(
        "tidal_dl.gui.api.settings.call_tidal",
        lambda _tidal, _fn: ["https://sp-pr-cf.audio.tidal.com/track.flac"],
    )

    with TestClient(app) as client:
        resp = client.get(
            "/api/playback/stream/42",
            headers={"Host": "localhost:8765", "Range": "bytes=0-3"},
        )
        assert resp.status_code == 206
        assert resp.headers.get("content-range") == "bytes 0-3/10"
        assert resp.headers.get("accept-ranges") == "bytes"
        assert resp.content == b"fLaC"
        assert seen_headers == [{"Range": "bytes=0-3"}]
        assert closed is True

        # Reject redirect onto untrusted host even if initial URL was trusted
        closed = False
        monkeypatch.setattr(
            http_requests,
            "get",
            lambda _url, **_kw: _FakeResp(url="https://evil.example.com/payload.flac", status_code=200),
        )
        bad = client.get("/api/playback/stream/42", headers={"Host": "localhost:8765"})
        assert bad.status_code == 502
        assert closed is True


def test_middleware_order_rejects_bad_host_before_token_refresh_and_asgi_guards(monkeypatch, tmp_path):
    from fastapi import FastAPI

    from tidal_dl.gui.security import (
        CSRFMiddleware,
        HostValidationMiddleware,
        UISecretMiddleware,
    )

    refresh_calls = 0

    def spy_refresh():
        nonlocal refresh_calls
        refresh_calls += 1

    monkeypatch.setattr("tidal_dl.gui._refresh_tidal_token_if_needed", spy_refresh)
    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    with TestClient(app) as client:
        resp = client.get("/api/search?q=test", headers={"Host": "evil.example"})
        assert resp.status_code == 403
        assert refresh_calls == 0

    mini = FastAPI()

    @mini.get("/api/ping")
    @mini.post("/api/ping")
    def ping():
        return {"ok": True}

    asgi_csrf = CSRFMiddleware(mini, csrf_token="secret-csrf")
    with TestClient(asgi_csrf) as c:
        assert c.get("/api/ping").status_code == 200
        assert c.post("/api/ping").status_code == 403
        assert c.post("/api/ping", headers={"X-CSRF-Token": "secret-csrf"}).status_code == 200

    asgi_ui = UISecretMiddleware(mini, ui_secret="secret-ui")
    with TestClient(asgi_ui) as c:
        assert c.post("/api/ping").status_code == 403
        assert c.post("/api/ping", headers={"X-Music-DL-UI": "secret-ui"}).status_code == 200

    asgi_host = HostValidationMiddleware(mini, allowed_hosts=["localhost:8765"])
    with TestClient(asgi_host) as c:
        assert c.get("/api/ping", headers={"Host": "evil.example"}).status_code == 403
        assert c.get("/api/ping", headers={"Host": "localhost:8765"}).status_code == 200


def test_health_includes_non_blocking_diagnostics(tmp_path):
    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    with TestClient(app) as client:
        resp = client.get("/api/server/health", headers={"Host": "localhost:8765"})
    assert resp.status_code == 200
    data = resp.json()
    for key in (
        "app",
        "version",
        "status",
        "pid",
        "host",
        "port",
        "base_url",
        "health_url",
        "mode",
        "started_at",
    ):
        assert key in data
    diag = data["diagnostics"]
    assert isinstance(diag["db_exists"], bool)
    assert isinstance(diag["source_restored"], bool)
    assert diag["active_downloads"] == 0
    assert "upgrade_scan_status" in diag


def test_graceful_shutdown_helpers_cancel_scan_and_close_db_cache(tmp_path, monkeypatch):
    from tidal_dl.gui.api import upgrade
    from tidal_dl.gui.services import db as shared_db

    # No-op when idle
    upgrade.cancel_active_scan()

    cancel_ev = threading.Event()
    with upgrade._scan_lock:
        prev_cancel = upgrade._scan_state.get("cancel")
        upgrade._scan_state["cancel"] = cancel_ev
    try:
        upgrade.cancel_active_scan()
        assert cancel_ev.is_set()
    finally:
        with upgrade._scan_lock:
            upgrade._scan_state["cancel"] = prev_cancel

    monkeypatch.setattr(shared_db, "path_config_base", lambda: str(tmp_path))
    shared_db.invalidate_library_db()
    db = shared_db.get_library_db()
    assert db._conn is not None
    shared_db.shutdown_library_db()
    assert db._conn is None


def test_library_and_home_share_thread_local_db_instance(tmp_path, monkeypatch):
    import tidal_dl.gui.api.home as home_api
    import tidal_dl.gui.api.library as library_api
    from tidal_dl.gui.services import db as shared_db

    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(shared_db, "path_config_base", lambda: str(tmp_path))
    shared_db.invalidate_library_db()
    try:
        lib_db = library_api.library_db()
        home_db = home_api.library_db()
        assert lib_db is home_db
    finally:
        shared_db.invalidate_library_db()
