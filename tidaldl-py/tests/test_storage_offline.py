"""Offline music folders report storage_offline instead of Access denied."""

from __future__ import annotations

import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tidal_dl.helper.library_db import LibraryDB


def _write_wav(path: Path, *, frames: int = 2000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x00\x00" * frames)
    return path


def _seed(db_path: Path, path: Path, **extra) -> None:
    db = LibraryDB(db_path)
    db.open()
    identity = {}
    if path.is_file():
        st = path.stat()
        identity = {
            "file_size": st.st_size,
            "file_mtime": int(st.st_mtime),
            "file_inode": st.st_ino,
            "file_device": st.st_dev,
        }
    db.record(
        str(path),
        status="tagged",
        artist="Harbor Lane",
        title="Dawn",
        album="Signal Garden",
        duration=1,
        codec="pcm",
        metadata_complete=True,
        **identity,
        **extra,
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


def test_playback_answers_storage_offline_when_library_folder_missing(tmp_path, monkeypatch):
    root = tmp_path / "Music"
    track = root / "Harbor Lane" / "Signal Garden" / "01 Dawn.wav"
    _seed(tmp_path / "library.db", track)

    client, headers = _make_client(tmp_path, monkeypatch, [root])
    response = client.get("/api/playback/local", params={"path": str(track)}, headers=headers)

    assert response.status_code == 503, response.text
    assert response.json() == {"reason": "storage_offline"}

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    try:
        row = db.get(str(track))
    finally:
        db.close()
    assert row is not None
    assert row["missing_since"] is None


def test_playback_outside_configured_folder_stays_403_while_offline(tmp_path, monkeypatch):
    root = tmp_path / "Music"
    outside = tmp_path / "Elsewhere" / "01 Dawn.wav"
    _seed(tmp_path / "library.db", outside)

    client, headers = _make_client(tmp_path, monkeypatch, [root])
    for path in ("/etc/passwd", str(outside)):
        response = client.get("/api/playback/local", params={"path": path}, headers=headers)
        assert response.status_code == 403, (path, response.text)


@pytest.mark.parametrize(
    ("heal_status", "expected"),
    [("started", 202), ("already_running", 409), ("forbidden", 403)],
)
def test_missing_song_in_reachable_folder_keeps_today_behaviour(
    tmp_path, monkeypatch, heal_status, expected,
):
    from tidal_dl.gui.api import library as library_api

    root = tmp_path / "Music"
    _write_wav(root / "Harbor Lane" / "Other.wav")
    track = root / "Harbor Lane" / "Gone.wav"
    _seed(tmp_path / "library.db", track)

    client, headers = _make_client(tmp_path, monkeypatch, [root])
    monkeypatch.setattr(
        library_api,
        "request_playback_path_heal",
        lambda path: {"status": heal_status},
    )
    response = client.get("/api/playback/local", params={"path": str(track)}, headers=headers)
    assert response.status_code == expected, response.text


def test_empty_mount_point_is_offline_when_library_has_songs(tmp_path, monkeypatch):
    root = tmp_path / "Music"
    root.mkdir()
    track = root / "Harbor Lane" / "01 Dawn.wav"
    _seed(tmp_path / "library.db", track)

    client, headers = _make_client(tmp_path, monkeypatch, [root])
    playback = client.get("/api/playback/local", params={"path": str(track)}, headers=headers)
    assert playback.status_code == 503, playback.text
    assert playback.json() == {"reason": "storage_offline"}

    storage = client.get("/api/library/storage", headers=headers)
    assert storage.status_code == 200
    assert storage.json() == {"folders": [{"path": str(root), "online": False}]}


def test_library_storage_lists_each_configured_folder_online_flag(tmp_path, monkeypatch):
    online_root = tmp_path / "Local"
    _write_wav(online_root / "01 Dawn.wav")
    offline_root = tmp_path / "Share"

    client, headers = _make_client(tmp_path, monkeypatch, [online_root, offline_root])
    response = client.get("/api/library/storage", headers=headers)

    assert response.status_code == 200
    assert response.json() == {
        "folders": [
            {"path": str(online_root), "online": True},
            {"path": str(offline_root), "online": False},
        ]
    }


def test_reconcile_does_not_mark_rows_missing_for_empty_mount_point(tmp_path):
    from tidal_dl.helper.library_reconcile import PathReconciler

    root = tmp_path / "Music"
    track = _write_wav(root / "01 Dawn.wav")
    db_path = tmp_path / "library.db"
    _seed(db_path, track)

    db = LibraryDB(db_path)
    db.open()
    try:
        reconciler = PathReconciler(db, [root], read_metadata=lambda path: None)
        reconciler.reconcile(force=True)
        track.unlink()  # the share dropped; its mount point stays behind empty
        result = reconciler.reconcile(force=True)
        row = db.get(str(track))
    finally:
        db.close()

    assert result.marked_missing == []
    assert row is not None
    assert row["missing_since"] is None


def test_scan_does_not_mark_rows_missing_for_empty_mount_point(tmp_path, monkeypatch):
    from tests.library_scan_support import index_test_handle
    from tidal_dl.gui.services import db as shared_db

    root = tmp_path / "Music"
    root.mkdir()
    track = root / "01 Dawn.wav"
    _seed(tmp_path / "library.db", track)

    library_api = index_test_handle()

    class FakeSettings:
        data = SimpleNamespace(download_base_path=str(root), scan_paths="")

    monkeypatch.setattr(library_api, "Settings", FakeSettings)
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(shared_db, "path_config_base", lambda: str(tmp_path))
    shared_db.invalidate_library_db()
    library_api._scan_running = True
    library_api._background_scan(False)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    try:
        row = db.get(str(track))
    finally:
        db.close()
    assert row is not None
    assert row["missing_since"] is None
