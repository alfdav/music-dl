"""A hung music folder cannot freeze the app or other requests."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tidal_dl.helper.library_db import LibraryDB

_BUDGET_SEC = 4.0


def _seed(db_path: Path, path: Path) -> None:
    db = LibraryDB(db_path)
    db.open()
    db.record(
        str(path),
        status="tagged",
        artist="Harbor Lane",
        title="Dawn",
        album="Signal Garden",
        duration=1,
        codec="pcm",
        metadata_complete=True,
    )
    db.commit()
    db.close()


def _make_client(tmp_path: Path, monkeypatch, roots: list[Path]) -> tuple[TestClient, dict]:
    import tidal_dl.gui.api.playback as playback_api
    from tidal_dl.gui import create_app
    from tidal_dl.gui.api import library as library_api
    from tidal_dl.gui.services import db as shared_db
    from tidal_dl.helper import library_index

    class FakeSettings:
        data = SimpleNamespace(
            download_base_path=str(roots[0]),
            scan_paths=",".join(str(root) for root in roots[1:]),
        )

    monkeypatch.setattr(library_api, "Settings", FakeSettings)
    monkeypatch.setattr(library_index, "Settings", FakeSettings)
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(shared_db, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(playback_api, "get_download_paths", lambda: [str(root) for root in roots])
    shared_db.invalidate_library_db()
    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    return TestClient(app), {"host": "localhost:8765"}


def _hang_share(monkeypatch, hung_root: Path) -> tuple[threading.Event, threading.Event]:
    """Make filesystem calls under *hung_root* block until release is set."""
    release = threading.Event()
    entered = threading.Event()
    prefix = str(hung_root)
    real_is_dir = Path.is_dir
    real_resolve = Path.resolve
    real_scandir = os.scandir

    def _is_hung(path) -> bool:
        return str(path).startswith(prefix)

    def _block():
        entered.set()
        release.wait(10)
        raise OSError("share hung")

    def hanging_is_dir(self):
        if _is_hung(self):
            _block()
        return real_is_dir(self)

    def hanging_resolve(self, *args, **kwargs):
        if _is_hung(self):
            _block()
        return real_resolve(self, *args, **kwargs)

    def hanging_scandir(path="."):
        if _is_hung(path):
            _block()
        return real_scandir(path)

    monkeypatch.setattr(Path, "is_dir", hanging_is_dir)
    monkeypatch.setattr(Path, "resolve", hanging_resolve)
    monkeypatch.setattr(os, "scandir", hanging_scandir)
    return release, entered


def _share_root(tmp_path: Path) -> Path:
    root = tmp_path / "Share"
    root.mkdir()
    # A dummy entry makes the folder read online when it is not hung.
    (root / "keep.txt").write_text("present")
    return root


def test_hung_share_cover_flood_keeps_health_answering(tmp_path, monkeypatch):
    root = _share_root(tmp_path)
    track = root / "Harbor Lane" / "Signal Garden" / "01 Dawn.wav"
    _seed(tmp_path / "library.db", track)
    client, headers = _make_client(tmp_path, monkeypatch, [root])
    release, entered = _hang_share(monkeypatch, root)
    try:
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=45) as pool:
            covers = [
                pool.submit(
                    client.get,
                    "/api/library/art",
                    params={"path": str(track)},
                    headers=headers,
                )
                for _ in range(45)
            ]
            assert entered.wait(1.0), "probe never reached the hung file call"
            health_started = time.monotonic()
            health = client.get("/api/server/health", headers=headers)
            health_elapsed = time.monotonic() - health_started
            responses = [future.result(timeout=15) for future in covers]
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert health.status_code == 200, health.text
    assert health_elapsed < 1.0, f"health blocked for {health_elapsed:.3f}s"
    assert all(response.status_code == 200 for response in responses)
    assert all(response.headers["content-type"] == "image/png" for response in responses)
    assert elapsed >= 1.5, f"hang path was not exercised ({elapsed:.3f}s)"
    assert elapsed < _BUDGET_SEC + 3.0, f"cover flood took {elapsed:.3f}s"


def test_storage_endpoint_reports_hung_folder_offline(tmp_path, monkeypatch):
    root = _share_root(tmp_path)
    client, headers = _make_client(tmp_path, monkeypatch, [root])
    release, entered = _hang_share(monkeypatch, root)
    try:
        started = time.monotonic()
        response = client.get("/api/library/storage", headers=headers)
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert entered.is_set(), "probe never reached the hung file call"
    assert response.status_code == 200, response.text
    assert response.json() == {"folders": [{"path": str(root), "online": False}]}
    assert 1.5 <= elapsed < _BUDGET_SEC, f"storage check took {elapsed:.3f}s"


def test_playback_and_waveform_answer_storage_offline_when_share_hangs(tmp_path, monkeypatch):
    root = _share_root(tmp_path)
    track = root / "Harbor Lane" / "Signal Garden" / "01 Dawn.wav"
    _seed(tmp_path / "library.db", track)
    client, headers = _make_client(tmp_path, monkeypatch, [root])
    release, entered = _hang_share(monkeypatch, root)
    try:
        started = time.monotonic()
        response = client.get("/api/playback/local", params={"path": str(track)}, headers=headers)
        elapsed = time.monotonic() - started
        assert entered.is_set(), "probe never reached the hung file call"
        assert response.status_code == 503, response.text
        assert response.json() == {"reason": "storage_offline"}
        assert 1.5 <= elapsed < _BUDGET_SEC, f"playback blocked for {elapsed:.3f}s"

        started = time.monotonic()
        response = client.get("/api/playback/waveform", params={"path": str(track)}, headers=headers)
        elapsed = time.monotonic() - started
        assert response.status_code == 503, response.text
        assert response.json() == {"reason": "storage_offline"}
        assert elapsed < _BUDGET_SEC, f"waveform blocked for {elapsed:.3f}s"
    finally:
        release.set()


def test_storage_io_caps_hung_work_instead_of_queueing_it():
    from tidal_dl.helper import library_scanner as scanner

    release = threading.Event()
    calls: list[int] = []

    def hung_work():
        calls.append(1)
        release.wait(10)

    async def flood():
        return await asyncio.gather(
            *(scanner.run_storage_io(hung_work) for _ in range(10)),
            return_exceptions=True,
        )

    try:
        results = asyncio.run(flood())
    finally:
        release.set()

    assert all(isinstance(result, scanner.StorageTimeoutError) for result in results)
    assert len(calls) == scanner._STORAGE_IO_WORKERS


def test_row_probe_fails_fast_when_workers_hang():
    from tidal_dl.helper import library_scanner as scanner

    release = threading.Event()
    workers = scanner._STORAGE_ROW_PROBE_WORKERS

    def hung(_item):
        release.wait(5)
        return True

    try:
        started = time.monotonic()
        results = scanner.parallel_storage_probe(
            hung, list(range(workers * 2)), timeout=0.2
        )
        elapsed = time.monotonic() - started
    finally:
        release.set()

    assert results == [None] * (workers * 2)
    assert elapsed < 2.0


def test_hung_folder_probe_is_not_restarted_while_in_flight(monkeypatch, tmp_path):
    from tidal_dl.helper import library_scanner as scanner

    release = threading.Event()
    calls: list[str] = []

    def hung_probe(root, db=None):
        calls.append(str(root))
        release.wait(5)
        return True

    monkeypatch.setattr(scanner, "music_root_offline", hung_probe)
    root_path = tmp_path / "hung-share-probe-fixture"
    root_path.mkdir()
    root = str(root_path)
    key = scanner._music_root_key(root)
    try:
        assert scanner.music_root_online(root) is False
        scanner._storage_online.pop(key, None)
        assert scanner.music_root_online(root) is False
    finally:
        release.set()

    assert len(calls) == 1
