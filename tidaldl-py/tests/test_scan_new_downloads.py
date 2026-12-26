"""Post-download indexing must not walk NAS trash or lie about job status."""

from __future__ import annotations

import os
import shutil
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from mutagen.flac import FLAC

from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_scanner import is_skipped_scan_dir, path_has_skipped_scan_dir
from tidal_dl.model.downloader import DownloadOutcome


def _write_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(3)
        audio.setframerate(96000)
        audio.writeframes(b"\x00\x00\x00" * 100)


def _settings(library_dir: Path):
    return SimpleNamespace(data=SimpleNamespace(download_base_path=str(library_dir)))


def _write_tagged_flac(path: Path, *, spaced_album_artist: bool = False) -> Path:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.05",
            "-ac",
            "1",
            "-ar",
            "44100",
            "-sample_fmt",
            "s16",
            "-c:a",
            "flac",
            "-y",
            str(path),
        ],
        check=True,
    )
    audio = FLAC(path)
    audio["TITLE"] = "Harbor Light"
    audio["ARTIST"] = "Juniper Vale"
    audio["ALBUM"] = "Night Letters"
    audio["ISRC"] = "USESK0000269"
    if spaced_album_artist:
        audio["ALBUM ARTIST"] = "Nia Coltrane; Juniper Vale"
    else:
        audio["ALBUMARTIST"] = "Nia Coltrane; Juniper Vale"
    audio.save()
    return path


def _library_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    library_dir = tmp_path / "music"
    new_file = library_dir / "Horizon Chase" / "Soundtrack" / "01 Top Gear.wav"
    recycle = library_dir / "#recycle" / "Soundtrack" / "08 Menu Groove Edit.wav"
    trash = library_dir / ".Trash" / "deleted" / "old.wav"
    _write_wav(new_file)
    _write_wav(recycle)
    _write_wav(trash)
    return library_dir, new_file, recycle


def _track_directory_descent(monkeypatch) -> list[Path]:
    visited: list[Path] = []
    real_scandir = os.scandir

    def tracking_scandir(path):
        visited.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", tracking_scandir)
    return visited


def _descended_into_skipped(visited: list[Path]) -> bool:
    return any(
        is_skipped_scan_dir(path.name) or path_has_skipped_scan_dir(path / "dummy")
        for path in visited
    )


class TestScanNewDownloadsSkipsTrash:
    def test_indexes_new_file_without_descending_into_recycle(self, tmp_path, monkeypatch):
        from tidal_dl.gui.services.download_job_service import scan_new_downloads

        library_dir, new_file, recycle = _library_fixture(tmp_path)
        trash = library_dir / ".Trash" / "deleted" / "old.wav"
        visited = _track_directory_descent(monkeypatch)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        scan_new_downloads(db, _settings(library_dir), paths=[new_file])
        paths = db.known_paths()
        db.close()

        assert str(new_file) in paths
        assert str(recycle) not in paths
        assert str(trash) not in paths
        assert not _descended_into_skipped(visited)

    def test_fallback_walk_prunes_recycle_and_still_indexes_new_file(
        self, tmp_path, monkeypatch
    ):
        from tidal_dl.gui.services.download_job_service import scan_new_downloads

        library_dir, new_file, recycle = _library_fixture(tmp_path)
        trash = library_dir / ".Trash" / "deleted" / "old.wav"
        visited = _track_directory_descent(monkeypatch)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        scan_new_downloads(db, _settings(library_dir))
        paths = db.known_paths()
        db.close()

        assert str(new_file) in paths
        assert str(recycle) not in paths
        assert str(trash) not in paths
        assert not _descended_into_skipped(visited)


def _download_fakes(tmp_path: Path, output_path: Path, *, on_item=None):
    class FakeTrack:
        id = 123
        name = "Song"
        full_name = "Song"
        duration = 1
        artists = ()
        album = None

    class FakeSession:
        def track(self, track_id):
            assert track_id == 123
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettings:
        data = SimpleNamespace(
            download_base_path=str(tmp_path / "music"),
            skip_existing=True,
            format_track="{track_title}",
            quality_audio="LOSSLESS",
        )

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            if on_item is not None:
                on_item()
            return DownloadOutcome.DOWNLOADED, output_path

    return FakeSettings, FakeTidal, FakeDownload


class TestWorkerPostDownloadIndexing:
    def test_worker_indexes_output_file_skips_recycle_and_reaches_done(
        self, tmp_path, monkeypatch
    ):
        from tidal_dl.gui.services import download_job_service as job_mod
        from tidal_dl.gui.services.download_job_service import DownloadJobService

        library_dir, new_file, recycle = _library_fixture(tmp_path)
        trash = library_dir / ".Trash" / "deleted" / "old.wav"
        visited = _track_directory_descent(monkeypatch)
        service = DownloadJobService(db_path=tmp_path / "library.db", autostart=False)
        service.enqueue_download([123])
        scan_calls = []
        real_scan = job_mod.scan_new_downloads

        def tracking_scan(db, settings, paths=None):
            scan_calls.append(paths)
            return real_scan(db, settings, paths)

        fakes = _download_fakes(tmp_path, new_file)
        monkeypatch.setattr(job_mod, "Settings", fakes[0])
        monkeypatch.setattr(job_mod, "Tidal", fakes[1])
        monkeypatch.setattr(job_mod, "Download", fakes[2])
        monkeypatch.setattr(job_mod, "scan_new_downloads", tracking_scan)

        job = service.claim_next_for_test()
        service.execute_job_for_test(job)

        stored = service.get_job(job.id)
        history = service.history(limit=10)["downloads"]
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        paths = db.known_paths()
        db.close()

        assert scan_calls == [[new_file]]
        assert stored.status.value == "done"
        assert history[0]["status"] == "done"
        assert str(new_file) in paths
        assert str(recycle) not in paths
        assert str(trash) not in paths
        assert not _descended_into_skipped(visited)

    def test_worker_exposes_indexing_status_before_terminal_done(
        self, tmp_path, monkeypatch
    ):
        from tidal_dl.gui.services import download_job_service as job_mod
        from tidal_dl.gui.services.download_job_service import DownloadJobService

        _library_dir, new_file, _recycle = _library_fixture(tmp_path)
        service = DownloadJobService(db_path=tmp_path / "library.db", autostart=False)
        service.enqueue_download([123])
        events = []
        service.events.broadcast = events.append
        seen_during_index = {}
        real_scan = job_mod.scan_new_downloads

        def tracking_scan(*args, **kwargs):
            seen_during_index["job"] = service.get_job(job.id)
            seen_during_index["api"] = service.job_status_for_track(123)
            seen_during_index["snapshot"] = service.snapshot()
            seen_during_index["history"] = [
                row["status"] for row in service.history(limit=10)["downloads"]
            ]
            return real_scan(*args, **kwargs)

        fakes = _download_fakes(tmp_path, new_file)
        monkeypatch.setattr(job_mod, "Settings", fakes[0])
        monkeypatch.setattr(job_mod, "Tidal", fakes[1])
        monkeypatch.setattr(job_mod, "Download", fakes[2])
        monkeypatch.setattr(job_mod, "scan_new_downloads", tracking_scan)

        job = service.claim_next_for_test()
        service.execute_job_for_test(job)

        assert seen_during_index["job"].status.value == "indexing"
        assert seen_during_index["api"]["status"] == "indexing"
        assert seen_during_index["snapshot"]["active"]
        assert seen_during_index["snapshot"]["active"][0]["status"] == "indexing"
        assert "done" not in seen_during_index["history"]
        assert any(
            event.get("type") == "progress" and event.get("status") == "indexing"
            for event in events
        )
        stored = service.get_job(job.id)
        assert stored.status.value == "done"
        assert service.history(limit=10)["downloads"][0]["status"] == "done"

    def test_cancel_during_indexing_does_not_mark_done(self, tmp_path, monkeypatch):
        from tidal_dl.gui.services import download_job_service as job_mod
        from tidal_dl.gui.services.download_job_service import DownloadJobService

        _library_dir, new_file, _recycle = _library_fixture(tmp_path)
        service = DownloadJobService(db_path=tmp_path / "library.db", autostart=False)
        service.enqueue_download([123])
        events = []
        service.events.broadcast = events.append
        real_scan = job_mod.scan_new_downloads

        def cancel_during_scan(*args, **kwargs):
            service.cancel()
            return real_scan(*args, **kwargs)

        fakes = _download_fakes(tmp_path, new_file)
        monkeypatch.setattr(job_mod, "Settings", fakes[0])
        monkeypatch.setattr(job_mod, "Tidal", fakes[1])
        monkeypatch.setattr(job_mod, "Download", fakes[2])
        monkeypatch.setattr(job_mod, "scan_new_downloads", cancel_during_scan)

        job = service.claim_next_for_test()
        service.execute_job_for_test(job)

        stored = service.get_job(job.id)
        history = service.history(limit=10)["downloads"]
        assert stored.status.value == "cancelled"
        assert history == []
        assert any(event["type"] == "queue_cancelled" for event in events)
        assert not any(event["type"] == "cancelled" for event in events)
        assert not any(event["type"] == "complete" for event in events)


class TestScanPersistsAlbumArtist:
    def test_scan_new_downloads_persists_album_artist_from_tags(self, tmp_path):
        from tidal_dl.gui.services.download_job_service import scan_new_downloads

        library_dir = tmp_path / "music"
        tagged = _write_tagged_flac(
            library_dir / "Nia Coltrane" / "Night Letters" / "04 Harbor Light.flac",
            spaced_album_artist=True,
        )
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        scan_new_downloads(db, _settings(library_dir), paths=[tagged])
        row = db.get(str(tagged))
        db.close()

        assert row is not None
        assert row["artist"] == "Juniper Vale"
        assert row["album"] == "Night Letters"
        assert row["album_artist"]
        assert "Nia Coltrane" in row["album_artist"]

    def test_register_downloaded_track_persists_album_artist_from_tags(self, tmp_path, monkeypatch):
        from tidal_dl.download import registry as registry_mod

        monkeypatch.setattr(registry_mod, "path_config_base", lambda: str(tmp_path / "config"))
        tagged = _write_tagged_flac(
            tmp_path / "music" / "Nia Coltrane" / "Night Letters" / "04 Harbor Light.flac",
            spaced_album_artist=True,
        )
        registry_mod.register_downloaded_track(tagged)

        db = LibraryDB(tmp_path / "config" / "library.db")
        db.open()
        row = db.get(str(tagged))
        db.close()

        assert row is not None
        assert row["album_artist"]
        assert "Nia Coltrane" in row["album_artist"]

    def test_indexing_failure_preserves_valid_media_and_exposes_retryable_reason(self, tmp_path):
        import asyncio
        import sqlite3

        from tidal_dl.gui.services.download_job_service import DownloadJobService

        music_dir = tmp_path / "music"
        valid_file = music_dir / "Nia Coltrane" / "Night Letters" / "04 Harbor Light.flac"

        db_path = tmp_path / "library.db"
        setup_db = LibraryDB(db_path)
        setup_db.open()
        with setup_db.write_transaction():
            setup_db._conn.execute(
                """CREATE TRIGGER block_scanned_insert
                   BEFORE INSERT ON scanned
                   BEGIN
                       SELECT RAISE(ABORT, 'simulated scanned index failure');
                   END"""
            )
        setup_db.close()

        class FakeTrack:
            id = 888
            name = "Harbor Light"
            full_name = "Harbor Light"
            artists = ()
            album = None

        class FakeTidal:
            class session:
                @staticmethod
                def track(_track_id):
                    return FakeTrack()

        class FakeSettings:
            data = SimpleNamespace(
                download_base_path=str(music_dir),
                skip_existing=True,
                format_track="{track_title}",
                quality_audio="LOSSLESS",
                download_delay=False,
                downloads_concurrent_max=1,
            )

        class FakeDownload:
            last_delivered_quality = "LOSSLESS"

            def __init__(self, **_kwargs):
                pass

            def item(self, **_kwargs):
                _write_tagged_flac(valid_file)
                return DownloadOutcome.DOWNLOADED, valid_file

        service = DownloadJobService(
            db_path=db_path,
            autostart=False,
            dependency_provider=lambda: (FakeSettings, FakeTidal, FakeDownload),
        )
        service.enqueue_download([888])
        job = service.claim_next_for_test()

        async def run():
            service.events.set_event_loop(asyncio.get_running_loop())
            queue = service.events.subscribe()
            try:
                try:
                    await asyncio.to_thread(service.execute_job_for_test, job)
                except sqlite3.IntegrityError:
                    pass
                await asyncio.sleep(0)
            finally:
                service.events.unsubscribe(queue)
            collected = []
            while not queue.empty():
                collected.append(queue.get_nowait())
            return collected

        events = asyncio.run(run())

        stored = service.get_job(job.id)
        assert valid_file.is_file() and valid_file.stat().st_size > 0
        assert stored.status.value == "error"
        assert "index" in (stored.error or "").lower() or "retry" in (stored.error or "").lower()
        assert not any(e.get("type") == "complete" for e in events)

    def test_targeted_scan_repairs_previously_missing_file(self, tmp_path):
        from tidal_dl.gui.services.download_job_service import scan_new_downloads

        music_dir = tmp_path / "music"
        restored = _write_tagged_flac(
            music_dir / "Nia Coltrane" / "Night Letters" / "04 Harbor Light.flac"
        )
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        db.record(str(restored), status="unreadable", artist="Old", title="Old", album="Old")
        db.mark_missing(str(restored), since=100)
        db.commit()

        scan_new_downloads(db, _settings(music_dir), paths=[restored])
        row = db.get(str(restored))
        db.close()

        assert row is not None
        assert row["missing_since"] is None
        assert row["status"] == "tagged"
        assert row["artist"] == "Juniper Vale"


def test_download_service_and_registry_do_not_import_gui_api():
    """Verify worker & download registry have zero imports from FastAPI route modules."""
    import ast

    pkg_root = Path(__file__).resolve().parents[1] / "tidal_dl"
    for rel_path in (
        Path("gui/services/download_job_service.py"),
        Path("download/registry.py"),
    ):
        tree = ast.parse((pkg_root / rel_path).read_text(encoding="utf-8"), filename=str(rel_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("tidal_dl.gui.api"), (
                        f"{rel_path} must not import {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("tidal_dl.gui.api"), (
                    f"{rel_path} must not import from {node.module}"
                )


def test_extension_sets_preserve_separate_policies():
    """ISRC scanner and GUI library extensions stay independent immutable policies."""
    from tidal_dl.gui.api.library import _AUDIO_EXTENSIONS
    from tidal_dl.helper.library_scanner import LIBRARY_AUDIO_EXTENSIONS, SCAN_EXTENSIONS

    assert isinstance(SCAN_EXTENSIONS, frozenset)
    assert isinstance(LIBRARY_AUDIO_EXTENSIONS, frozenset)
    assert SCAN_EXTENSIONS == frozenset({".flac", ".mp3", ".m4a", ".mp4", ".ogg"})
    assert LIBRARY_AUDIO_EXTENSIONS == frozenset(
        {".flac", ".mp3", ".m4a", ".ogg", ".wav", ".aac"}
    )
    assert set(_AUDIO_EXTENSIONS) == set(LIBRARY_AUDIO_EXTENSIONS)
    assert ".mp4" in SCAN_EXTENSIONS and ".mp4" not in LIBRARY_AUDIO_EXTENSIONS
    assert ".wav" in LIBRARY_AUDIO_EXTENSIONS and ".wav" not in SCAN_EXTENSIONS
    assert ".aac" in LIBRARY_AUDIO_EXTENSIONS and ".aac" not in SCAN_EXTENSIONS


def test_scan_new_downloads_and_library_route_metadata_parity(tmp_path):
    """Shared scanner helpers must preserve exact row metadata and API output."""
    from fastapi.testclient import TestClient

    from tidal_dl.config import Settings
    from tidal_dl.gui import create_app
    from tidal_dl.gui.services.download_job_service import scan_new_downloads
    from tidal_dl.helper.library_scanner import read_metadata
    from tidal_dl.helper.path import path_config_base

    music_dir = Path(path_config_base()) / "music_parity"
    settings = Settings()
    settings.data.download_base_path = str(music_dir)
    settings.save()
    flac_file = _write_tagged_flac(
        music_dir / "Nia Coltrane" / "Night Letters" / "01 Harbor Light.flac"
    )
    wav_file = music_dir / "Nia Coltrane" / "Night Letters" / "02 Harbor Sketch.wav"
    _write_wav(wav_file)

    flac_meta = read_metadata(flac_file, [music_dir])
    expected_flac_md5 = f"{FLAC(flac_file).info.md5_signature:032x}"
    assert flac_meta == {
        "path": str(flac_file),
        "name": "Harbor Light",
        "artist": "Juniper Vale",
        "album": "Night Letters",
        "album_artist": "Nia Coltrane; Juniper Vale",
        "release_date": None,
        "track_number": None,
        "track_total": None,
        "disc_number": None,
        "disc_total": None,
        "musicbrainz_release_id": None,
        "musicbrainz_release_group_id": None,
        "provider_namespace": None,
        "provider_album_id": None,
        "barcode": None,
        "duration": 0,
        "isrc": "USESK0000269",
        "genre": None,
        "quality": "44100Hz/16bit",
        "format": "FLAC",
        "codec": "flac",
        "audio_digest": expected_flac_md5,
        "audio_digest_kind": "flac_md5",
        "metadata_complete": True,
        "metadata_source": "embedded",
        "is_local": True,
        "art_available": False,
    }
    wav_meta = read_metadata(wav_file, [music_dir])
    assert wav_meta == {
        "path": str(wav_file),
        "name": "Harbor Sketch",
        "artist": "Nia Coltrane",
        "album": "Night Letters",
        "album_artist": None,
        "release_date": None,
        "track_number": None,
        "track_total": None,
        "disc_number": None,
        "disc_total": None,
        "musicbrainz_release_id": None,
        "musicbrainz_release_group_id": None,
        "provider_namespace": None,
        "provider_album_id": None,
        "barcode": None,
        "duration": 0,
        "isrc": "",
        "genre": None,
        "quality": "96000Hz/24bit",
        "format": "WAV",
        "codec": "pcm",
        "audio_digest": None,
        "audio_digest_kind": None,
        "metadata_complete": True,
        "metadata_source": "inferred",
        "is_local": True,
        "art_available": False,
    }

    db_path = Path(path_config_base()) / "library.db"
    db_worker = LibraryDB(db_path)
    db_worker.open()
    scan_new_downloads(db_worker, _settings(music_dir))
    worker_rows = {
        Path(p).name: dict(db_worker.get(p))
        for p in db_worker.known_paths()
    }
    db_worker.close()

    assert set(worker_rows) == {"01 Harbor Light.flac", "02 Harbor Sketch.wav"}
    assert worker_rows["01 Harbor Light.flac"]["title"] == "Harbor Light"
    assert worker_rows["01 Harbor Light.flac"]["album_artist"] == "Nia Coltrane; Juniper Vale"

    # API route returns identical metadata for both scanned tracks
    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    with TestClient(app) as client:
        resp = client.get("/api/library?limit=10", headers={"host": "localhost:8765"})
    assert resp.status_code == 200
    tracks_by_name = {Path(t["path"]).name: t for t in resp.json()["tracks"]}
    assert set(tracks_by_name) == {"01 Harbor Light.flac", "02 Harbor Sketch.wav"}
    assert tracks_by_name["01 Harbor Light.flac"]["name"] == "Harbor Light"
    assert tracks_by_name["01 Harbor Light.flac"]["artist"] == "Juniper Vale"
    assert tracks_by_name["01 Harbor Light.flac"]["album"] == "Night Letters"


def test_flush_record_batch_rolls_back_atomically_on_failure(tmp_path):
    """Mid-batch DB error must roll back the entire batch with zero partial rows."""
    import pytest

    from tidal_dl.helper.library_scanner import flush_record_batch

    db = LibraryDB(tmp_path / "rollback.db")
    db.open()
    batch = [
        {"path": "/music/ok.flac", "status": "tagged", "artist": "A", "title": "T1", "album": "Al"},
        {"path": "/music/bad.flac"},  # missing required `status` raises TypeError inside transaction
    ]
    with pytest.raises(TypeError):
        flush_record_batch(db, batch)
    assert db.known_paths() == set()
    db.close()


def test_targeted_scan_clears_missing_on_unicode_nfd_and_nfc_paths(tmp_path):
    """Targeted scan without premature clear_missing must clear missing_since across NFC/NFD twins."""
    import unicodedata

    from tidal_dl.gui.services.download_job_service import scan_new_downloads

    music_dir = tmp_path / "music"
    nfc_rel = unicodedata.normalize("NFC", "Café/01 Canción.flac")
    nfd_rel = unicodedata.normalize("NFD", "Café/01 Canción.flac")
    disk_file = _write_tagged_flac(music_dir / nfd_rel)
    nfc_path = str(music_dir / nfc_rel)

    db = LibraryDB(tmp_path / "unicode.db")
    db.open()
    db.record(nfc_path, status="unreadable", artist="Old", title="Old", album="Old")
    db.mark_missing(nfc_path, since=100)
    db.commit()

    scan_new_downloads(db, _settings(music_dir), paths=[disk_file])
    row = db.get(nfc_path) or db.get(str(disk_file))
    db.close()

    assert row is not None
    assert row["missing_since"] is None
    assert row["status"] == "tagged"
    assert row["title"] == "Harbor Light"


def test_library_scanner_imports_cleanly_in_both_orders():
    """Fresh subprocesses importing library_scanner or library_db first must not hit ImportError."""
    import sys

    pkg_dir = Path(__file__).resolve().parents[1]
    for code in (
        (
            "from tidal_dl.helper.library_scanner import read_metadata; "
            "from tidal_dl.helper.library_db import LibraryDB; "
            "assert callable(read_metadata)"
        ),
        (
            "from tidal_dl.helper.library_db import LibraryDB; "
            "from tidal_dl.helper.library_scanner import read_metadata; "
            "assert callable(read_metadata)"
        ),
    ):
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"cold import failed ({code}): {proc.stderr}"
