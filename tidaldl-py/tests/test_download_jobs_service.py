import asyncio
import logging
import threading
import time
from pathlib import Path

import pytest

from tidal_dl.model.downloader import DownloadOutcome


def _service(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    return DownloadJobService(db_path=Path(tmp_path) / "library.db", autostart=False)


def test_job_models_normalize_db_row():
    from tidal_dl.gui.services.job_models import DownloadJob, JobKind, JobStatus

    job = DownloadJob.from_row(
        {
            "id": 1,
            "kind": "download",
            "status": "queued",
            "track_id": 123,
            "name": "Track",
            "artist": None,
            "album": None,
            "cover_url": None,
            "quality": None,
            "progress": 0,
            "error": None,
            "old_path": None,
            "new_path": None,
            "metadata_json": None,
            "created_at": 1.0,
            "started_at": None,
            "finished_at": None,
        }
    )

    assert job.kind == JobKind.DOWNLOAD
    assert job.status == JobStatus.QUEUED
    assert job.track_id == 123


def test_event_hub_broadcasts_to_subscribers():
    from tidal_dl.gui.services.job_events import JobEventHub

    async def run():
        hub = JobEventHub(max_clients=2)
        queue = hub.subscribe()
        hub.set_event_loop(asyncio.get_running_loop())
        hub.broadcast({"type": "ping"})
        assert await asyncio.wait_for(queue.get(), timeout=1) == {"type": "ping"}
        hub.unsubscribe(queue)

    asyncio.run(run())


def test_event_hub_rejects_too_many_clients():
    from tidal_dl.gui.services.job_events import JobEventHub

    hub = JobEventHub(max_clients=1)
    first = hub.subscribe()
    try:
        try:
            hub.subscribe()
        except RuntimeError as exc:
            assert str(exc) == "too_many_clients"
        else:
            raise AssertionError("expected too_many_clients")
    finally:
        hub.unsubscribe(first)


def test_worker_preserves_quality_mismatch_reason(tmp_path, caplog):
    from tidal_dl.download.streams import QualityMismatchError
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    reason = "Quality mismatch: requested HI_RES_LOSSLESS but received HIGH with codec aac."

    class LocalTrack:
        id = 118
        name = "Song"
        full_name = "Song"
        artists = ()
        album = None

    class LocalTidal:
        session = type("Session", (), {"track": lambda _self, _track_id: LocalTrack()})()

    class LocalSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "downloads"),
                "skip_existing": True,
                "format_track": "{track_title}",
                "quality_audio": "HI_RES_LOSSLESS",
            },
        )()

    class RaisingDownload:
        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            raise QualityMismatchError(reason)

    def dependencies():
        return LocalSettings, LocalTidal, RaisingDownload

    async def run_worker():
        service = DownloadJobService(
            db_path=tmp_path / "library.db",
            autostart=False,
            dependency_provider=dependencies,
        )
        queue = service.events.subscribe()
        service.events.set_event_loop(asyncio.get_running_loop())
        try:
            assert service.enqueue_download([118]) == {"status": "queued", "count": 1}
            service.start_worker()
            events = [await asyncio.wait_for(queue.get(), timeout=1) for _ in range(3)]
        finally:
            service.stop_worker()
            service.events.unsubscribe(queue)

        event = events[-1]
        history = service.history(limit=10)["downloads"]
        status = service.job_status_for_track(118)
        assert event["type"] == "error"
        assert event["error"] == reason
        assert status == {
            "job_id": "118",
            "status": "error",
            "progress": 0.0,
            "title": "Song",
            "artist": "",
            "started_at": status["started_at"],
            "finished_at": status["finished_at"],
            "error": reason,
        }
        assert history[0]["status"] == "error"
        assert history[0]["error"] == reason
        assert not any(item["type"] == "complete" for item in events)

    asyncio.run(run_worker())

    matching_records = [
        record
        for record in caplog.records
        if record.name == "music-dl.gui" and record.levelno == logging.ERROR and record.getMessage() == reason
    ]
    assert len(matching_records) == 1


def test_service_enqueue_suppresses_duplicate_active_jobs(tmp_path):
    service = _service(tmp_path)

    result = service.enqueue_download([10, 10])
    duplicate = service.enqueue_download([10])

    assert result == {"status": "queued", "count": 1}
    assert duplicate == {"status": "already_queued", "count": 0}
    assert service.queue_state()["active_count"] == 1


def test_service_startup_recovery_keeps_queued_and_interrupts_running(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1, 2])
    claimed = service.claim_next_for_test()
    assert claimed is not None

    recovered = service.recover_on_startup()

    assert recovered == 1
    snapshot = service.snapshot()
    assert snapshot["queued_count"] == 1


def test_service_pause_resume_and_cancel_queued(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1, 2])

    assert service.pause() == {"status": "paused"}
    assert service.queue_state()["paused"] is True
    assert service.resume() == {"status": "running"}

    result = service.cancel([1])
    assert result == {"status": "cancelled", "count": 1, "active_count": 1}


def test_service_cancel_all_while_paused_clears_queued_jobs(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1])
    service.pause()

    result = service.cancel()

    assert result == {"status": "cancelled", "count": 1, "active_count": 0}
    assert service.queue_state() == {
        "paused": False,
        "cancelled": False,
        "active_count": 0,
    }
    assert service.snapshot() == {
        "active": [],
        "queued_count": 0,
        "active_count": 0,
        "paused": False,
    }


def test_service_cancel_all_clears_claimed_jobs_from_snapshot(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1])
    assert service.claim_next_for_test() is not None

    result = service.cancel()

    assert result["active_count"] == 0
    assert service.snapshot()["queued_count"] == 0
    assert service.snapshot()["active"] == []
    assert service.queue_state()["active_count"] == 0


def test_service_cancels_claimed_job_at_safe_checkpoint(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1])
    job = service.claim_next_for_test()

    result = service.cancel([1])

    assert result == {"status": "cancelled", "count": 0, "active_count": 1}
    assert service.is_cancelled_for_test(job.track_id) is True


def test_service_initial_events_include_running_jobs_and_queue_summary(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1, 2])
    running = service.claim_next_for_test()
    assert running is not None

    events = service.initial_events()

    assert events == [
        {
            "type": "progress",
            "track_id": 1,
            "name": "Track 1",
            "artist": "",
            "album": "",
            "cover_url": "",
            "quality": running.quality,
            "status": "running",
            "progress": 0.0,
            "job_id": running.id,
            "kind": "download",
        },
        {
            "type": "batch_queued",
            "count": 1,
            "queued_count": 1,
            "active_count": 2,
            "paused": False,
        },
    ]


def test_enqueue_batch_queued_reports_remaining_queue(tmp_path):
    service = _service(tmp_path)
    events = []
    service.events.broadcast = events.append

    service.enqueue_download([1])
    service.claim_next_for_test()
    service.enqueue_download([2, 3])

    batch = [event for event in events if event["type"] == "batch_queued"]
    assert batch[-1]["count"] == 2
    assert batch[-1]["queued_count"] == 2
    assert batch[-1]["active_count"] == 3


@pytest.mark.parametrize(
    "download_outcome",
    [DownloadOutcome.DOWNLOADED, DownloadOutcome.COPIED, DownloadOutcome.SKIPPED],
)
def test_worker_executes_download_job_and_records_history(
    tmp_path, monkeypatch, download_outcome
):
    service = _service(tmp_path)
    song_path = _write_valid_flac(tmp_path / "Song.flac")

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

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            return download_outcome, song_path

    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)

    service.enqueue_download([123])
    job = service.claim_next_for_test()
    service.execute_job_for_test(job)

    expected_status = "skipped" if download_outcome == DownloadOutcome.SKIPPED else "done"
    history = service.history(limit=10)["downloads"]
    assert history[0]["track_id"] == 123
    assert history[0]["status"] == expected_status


def test_worker_failed_outcome_records_error_without_complete(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.enqueue_download([123])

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

    download_path = tmp_path / "downloads"

    class FakeSettingsData:
        download_base_path = str(download_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            return DownloadOutcome.FAILED, ""

    events = []
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)
    service.events.broadcast = events.append

    job = service.claim_next_for_test()
    service.execute_job_for_test(job)

    stored = service.get_job(job.id)
    history = service.history(limit=10)["downloads"]
    assert stored.status.value == "error"
    assert [entry["status"] for entry in history].count("error") == 1
    assert not any(entry["status"] == "done" for entry in history)
    assert any(event["type"] == "error" for event in events)
    assert not any(event["type"] == "complete" for event in events)
    assert not download_path.exists()


def test_worker_terminalizes_cancelled_claimed_job_without_success_history(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.enqueue_download([123])
    job = service.claim_next_for_test()
    service.cancel([123])
    events = []
    service.events.broadcast = events.append

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)

    service.execute_job_for_test(job)

    stored = service.get_job(job.id)
    history = service.history(limit=10)["downloads"]
    assert stored.status.value == "cancelled"
    assert history == []
    assert any(event["type"] == "cancelled" for event in events)
    assert not any(event["type"] == "complete" for event in events)


def test_service_enqueue_upgrade_uses_shared_active_suppression(tmp_path):
    from tidal_dl.gui.services.job_models import UpgradeJobInput

    service = _service(tmp_path)
    service.enqueue_download([123])

    result = service.enqueue_upgrade(
        [
            UpgradeJobInput(
                track_id=123,
                old_path="/music/old.flac",
                quality="HI_RES_LOSSLESS",
            ),
            UpgradeJobInput(
                track_id=456,
                old_path="/music/other.flac",
                quality="HI_RES_LOSSLESS",
            ),
        ]
    )

    assert result == {"status": "queued", "count": 1, "skipped": 1}


def test_worker_executes_upgrade_job_and_marks_new_path(tmp_path, monkeypatch):
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    old_path = tmp_path / "old.flac"
    old_path.write_bytes(b"old audio")
    new_path = tmp_path / "new.flac"
    _write_valid_hires_flac(new_path)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    db.record(
        str(old_path),
        status="tagged",
        isrc="US-TST-00-00001",
        artist="Test Artist",
        title="Song",
        album="Album",
        quality="44100Hz/16bit",
        fmt="FLAC",
    )
    db.set_probe("US-TST-00-00001", 999, "LOSSLESS")
    db.commit()
    db.close()

    service = _service(tmp_path)
    service.enqueue_upgrade(
        [
            UpgradeJobInput(
                track_id=123,
                old_path=str(old_path),
                quality="HI_RES_LOSSLESS",
            )
        ]
    )

    class FakeArtist:
        name = "Test Artist"

    class FakeAlbum:
        name = "Album"

        def image(self, size):
            return f"https://img.example.com/{size}.jpg"

    class FakeTrack:
        id = 123
        name = "Song"
        full_name = "Song"
        artists = (FakeArtist(),)
        album = FakeAlbum()

    class FakeSession:
        def track(self, track_id):
            assert track_id == 123
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"
        upgrade_target_quality = "HI_RES_LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            assert kwargs["duplicate_action_override"] == "redownload"
            return "downloaded", new_path

    class FakeDownloadOutcome:
        DOWNLOADED = "downloaded"
        COPIED = "copied"

    events = []
    registered = []

    def fake_register(path):
        registered.append(path)
        reg_db = LibraryDB(tmp_path / "library.db")
        reg_db.open()
        try:
            reg_db.record(str(path), status="tagged", artist="Test Artist", title="Song", album="Album", fmt="FLAC")
            reg_db.commit()
        finally:
            reg_db.close()

    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)
    monkeypatch.setattr(
        "tidal_dl.gui.services.download_job_service.DownloadOutcome",
        FakeDownloadOutcome,
        raising=False,
    )
    monkeypatch.setattr(
        "tidal_dl.gui.services.download_job_service.register_downloaded_track",
        fake_register,
        raising=False,
    )
    monkeypatch.setattr(
        "tidal_dl.gui.services.download_job_service.cleanup_replaced_track_files",
        lambda *args, **kwargs: [str(old_path)],
        raising=False,
    )
    service.events.broadcast = events.append

    job = service.claim_next_for_test()
    service.execute_job_for_test(job)

    stored = service.get_job(job.id)
    complete_events = [event for event in events if event["type"] == "upgrade_complete"]

    assert stored.status.value == "done"
    assert stored.new_path == str(new_path)
    assert registered == [new_path]
    assert complete_events
    assert complete_events[0]["old_path"] == str(old_path)
    assert complete_events[0]["new_path"] == str(new_path)
    assert complete_events[0]["removed_paths"] == [str(old_path)]

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    try:
        assert db.get_probe("US-TST-00-00001") is None
    finally:
        db.close()


def test_worker_upgrade_renames_replacement_to_original_path_after_cleanup(tmp_path, monkeypatch):
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    album_dir = tmp_path / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    old_path = album_dir / "Song.flac"
    duplicate_path = album_dir / "Song 2.flac"
    replacement_path = album_dir / "Song_01.flac"
    for path, writer in (
        (old_path, b"old"),
        (duplicate_path, b"duplicate"),
    ):
        path.write_bytes(writer)
    _write_valid_hires_flac(replacement_path)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    for path in (old_path, duplicate_path, replacement_path):
        db.record(
            str(path),
            status="tagged",
            isrc="US-TST-00-00002",
            artist="Test Artist",
            title="Song",
            album="Album",
            quality="96000Hz/24bit" if path == replacement_path else "44100Hz/16bit",
            duration=193 if path == replacement_path else 181,
            fmt="FLAC",
        )
    db.commit()
    db.close()

    service = _service(tmp_path)
    service.enqueue_upgrade(
        [
            UpgradeJobInput(
                track_id=123,
                old_path=str(old_path),
                quality="HI_RES_LOSSLESS",
            )
        ]
    )

    class FakeArtist:
        name = "Test Artist"

    class FakeAlbum:
        name = "Album"

        def image(self, size):
            return f"https://img.example.com/{size}.jpg"

    class FakeTrack:
        id = 123
        name = "Song"
        full_name = "Song"
        artists = (FakeArtist(),)
        album = FakeAlbum()

    class FakeSession:
        def track(self, track_id):
            assert track_id == 123
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"
        upgrade_target_quality = "HI_RES_LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            assert kwargs["duplicate_action_override"] == "redownload"
            return "downloaded", replacement_path

    class FakeDownloadOutcome:
        DOWNLOADED = "downloaded"
        COPIED = "copied"

    events = []
    registered = []
    trashed = []

    def fake_trash(path: str) -> None:
        trashed.append(path)
        Path(path).unlink(missing_ok=True)

    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)
    monkeypatch.setattr(
        "tidal_dl.gui.services.download_job_service.DownloadOutcome",
        FakeDownloadOutcome,
        raising=False,
    )
    monkeypatch.setattr(
        "tidal_dl.gui.services.download_job_service.register_downloaded_track",
        registered.append,
        raising=False,
    )
    monkeypatch.setattr("tidal_dl.gui.services.upgrade_jobs.trash_file", fake_trash)
    service.events.broadcast = events.append

    job = service.claim_next_for_test()
    service.execute_job_for_test(job)

    complete_events = [event for event in events if event["type"] == "upgrade_complete"]
    stored = service.get_job(job.id)

    assert old_path.exists()
    assert not replacement_path.exists()
    assert not duplicate_path.exists()
    assert registered == [old_path]
    assert complete_events
    assert complete_events[0]["old_path"] == str(old_path)
    assert complete_events[0]["new_path"] == str(old_path)
    assert set(complete_events[0]["removed_paths"]) == {str(old_path), str(duplicate_path)}
    assert set(trashed) == {str(old_path), str(duplicate_path)}
    assert stored.status.value == "done"
    assert stored.new_path == str(old_path)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    try:
        row = db.get(str(old_path))
        assert row is not None
        assert row["artist"] == "Test Artist"
        assert row["title"] == "Song"
        assert row["album"] == "Album"
        assert row["quality"] == "96000Hz/24bit"
        assert int(row["duration"] or 0) == 193
        assert db.has_live_isrc("US-TST-00-00002")
    finally:
        db.close()


def test_claim_progress_event_includes_remaining_queue_counts(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.enqueue_download([1, 2])
    events = []
    service.events.broadcast = events.append

    class FakeTrack:
        id = 1
        name = "Song"
        full_name = "Song"
        duration = 1
        artists = ()
        album = None

    class FakeSession:
        def track(self, track_id):
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(tmp_path / "Song.flac")

    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)

    job = service.claim_next_for_test()
    service.execute_job_for_test(job)

    progress = [event for event in events if event["type"] == "progress"]
    assert progress
    assert progress[0]["queued_count"] == 1
    assert progress[0]["active_count"] == 2
    assert progress[0]["paused"] is False


def test_update_job_does_not_resurrect_cancelled_status(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1])
    job = service.claim_next_for_test()

    service.cancel()
    service._update_job(job, status="running", name="Song")

    stored = service.get_job(job.id)
    assert stored.status.value == "cancelled"
    assert service.snapshot()["active"] == []
    assert service.snapshot()["queued_count"] == 0


def test_mark_retrying_after_cancel_all_does_not_broadcast_progress(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1])
    job = service.claim_next_for_test()
    service.cancel()
    events = []
    service.events.broadcast = events.append

    service._mark_retrying(job, 1, 3)

    stored = service.get_job(job.id)
    assert stored.status.value == "cancelled"
    assert service.snapshot()["active"] == []
    assert not any(event["type"] == "progress" for event in events)


def test_cancel_all_during_metadata_does_not_emit_downloading_progress(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.enqueue_download([123])
    job = service.claim_next_for_test()
    events = []
    service.events.broadcast = events.append

    class FakeTrack:
        id = 123
        name = "Song"
        full_name = "Song"
        duration = 1
        artists = ()
        album = None

    class FakeSession:
        def track(self, track_id):
            service.cancel()
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            raise AssertionError("download should not start after cancel-all")

    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)

    service.execute_job_for_test(job)

    stored = service.get_job(job.id)
    assert stored.status.value == "cancelled"
    assert service.snapshot()["active"] == []
    assert not any(event["type"] == "progress" for event in events)
    assert any(event["type"] == "queue_cancelled" for event in events)
    assert not any(event["type"] == "cancelled" for event in events)


def test_cancel_all_during_retryable_failure_does_not_mark_retrying(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.enqueue_download([123])
    job = service.claim_next_for_test()
    events = []
    service.events.broadcast = events.append

    class FakeTrack:
        id = 123
        name = "Song"
        full_name = "Song"
        duration = 1
        artists = ()
        album = None

    class FakeSession:
        def track(self, track_id):
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            service.cancel()
            raise ConnectionError("network dropped")

    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.time.sleep", lambda *_args: None)

    service.execute_job_for_test(job)

    stored = service.get_job(job.id)
    assert stored.status.value == "cancelled"
    assert service.snapshot()["active"] == []
    assert not any(event.get("status") == "retrying" for event in events)
    assert not any(
        event["type"] == "progress" and event.get("status") == "retrying" for event in events
    )


def test_mark_retrying_cancels_when_update_job_refuses_active_status(tmp_path):
    service = _service(tmp_path)
    service.enqueue_download([1])
    job = service.claim_next_for_test()
    service.cancel()
    service._cancel_all = False
    events = []
    service.events.broadcast = events.append

    scheduled = service._mark_retrying(job, 1, 3)

    stored = service.get_job(job.id)
    assert scheduled is False
    assert stored.status.value == "cancelled"
    assert not any(event["type"] == "cancelled" for event in events)
    assert not any(event["type"] == "progress" for event in events)


def test_refused_retry_update_finishes_cancel_without_backoff(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.enqueue_download([123])
    job = service.claim_next_for_test()
    events = []
    item_calls = []
    slept = []
    service.events.broadcast = events.append

    class FakeTrack:
        id = 123
        name = "Song"
        full_name = "Song"
        duration = 1
        artists = ()
        album = None

    class FakeSession:
        def track(self, track_id):
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            item_calls.append(1)
            raise ConnectionError("network dropped")

    original_update = service._update_job

    def refuse_retrying(job_to_update, **fields):
        if fields.get("status") == "retrying":
            return False
        return original_update(job_to_update, **fields)

    service._update_job = refuse_retrying
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)
    monkeypatch.setattr(
        "tidal_dl.gui.services.download_job_service.time.sleep",
        lambda seconds: slept.append(seconds),
    )

    service.execute_job_for_test(job)

    stored = service.get_job(job.id)
    assert stored.status.value == "cancelled"
    assert item_calls == [1]
    assert slept == []
    assert any(event["type"] == "cancelled" for event in events)
    assert not any(event.get("status") == "retrying" for event in events)


def test_cancel_all_stays_set_while_peer_worker_is_in_flight(tmp_path, monkeypatch):
    """Idle workers must not clear cancel-all while another worker is inside item()."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    item_entered = threading.Event()
    release_item = threading.Event()
    events: list[dict] = []

    class FakeTrack:
        id = 123
        name = "Song"
        full_name = "Song"
        duration = 1
        artists = ()
        album = None

    class FakeSession:
        def track(self, track_id):
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"
        download_delay = False
        downloads_concurrent_max = 2

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            item_entered.set()
            assert release_item.wait(timeout=5)
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(tmp_path / "song.flac")

    def dependencies():
        return FakeSettings, FakeTidal, FakeDownload

    service = DownloadJobService(
        db_path=tmp_path / "library.db",
        autostart=False,
        dependency_provider=dependencies,
    )
    service.events.broadcast = events.append
    assert service.enqueue_download([123]) == {"status": "queued", "count": 1}
    service.start_worker()
    try:
        assert item_entered.wait(timeout=5)
        in_flight = service.get_job(1)
        assert in_flight is not None

        result = service.cancel()
        assert result["status"] == "cancelled"
        # Idle worker loops every 0.25s and used to clear the flag immediately.
        time.sleep(0.8)
        assert service._cancel_all is True
        assert service._is_cancel_requested(in_flight) is True
        assert service.queue_state()["cancelled"] is True
    finally:
        release_item.set()
        service.stop_worker(join_timeout=5)

    stored = service.get_job(1)
    assert stored.status.value == "cancelled"
    assert not any(event["type"] == "complete" for event in events)
    assert any(event["type"] == "queue_cancelled" for event in events)
    assert not any(event["type"] == "cancelled" for event in events)


def test_cancel_all_clears_only_after_all_workers_acknowledge(tmp_path, monkeypatch):
    """After every worker has seen cancel-all and no job is in-flight, new work can start."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    first_entered = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    item_calls: list[int] = []

    class FakeTrack:
        def __init__(self, track_id):
            self.id = track_id
            self.name = f"Song {track_id}"
            self.full_name = self.name
            self.duration = 1
            self.artists = ()
            self.album = None

    class FakeSession:
        def track(self, track_id):
            return FakeTrack(int(track_id))

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "LOSSLESS"
        download_delay = False
        downloads_concurrent_max = 2

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            media = kwargs.get("media")
            track_id = getattr(media, "id", None)
            item_calls.append(track_id)
            if track_id == 123:
                first_entered.set()
                assert release_first.wait(timeout=5)
            else:
                second_started.set()
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(tmp_path / f"{track_id}.flac")

    def dependencies():
        return FakeSettings, FakeTidal, FakeDownload

    service = DownloadJobService(
        db_path=tmp_path / "library.db",
        autostart=False,
        dependency_provider=dependencies,
    )
    assert service.enqueue_download([123]) == {"status": "queued", "count": 1}
    service.start_worker()
    try:
        assert first_entered.wait(timeout=5)
        service.cancel()
        time.sleep(0.4)
        assert service._cancel_all is True
        release_first.set()
        deadline = time.time() + 5
        while service._cancel_all and time.time() < deadline:
            time.sleep(0.05)
        assert service._cancel_all is False

        assert service.enqueue_download([456]) == {"status": "queued", "count": 1}
        assert second_started.wait(timeout=5)
        deadline = time.time() + 5
        stored = None
        while time.time() < deadline:
            stored = service.get_job(2)
            if stored is not None and stored.status.value == "done":
                break
            time.sleep(0.05)
        assert stored is not None
        assert stored.status.value == "done"
        assert 456 in item_calls
    finally:
        release_first.set()
        service.stop_worker(join_timeout=5)


def test_history_records_delivered_quality_when_session_falls_back(tmp_path, monkeypatch):
    service = _service(tmp_path)
    events = []
    service.events.broadcast = events.append

    class FakeTrack:
        id = 66024828
        name = "If I Didn't Have Your Love"
        full_name = "If I Didn't Have Your Love"
        duration = 1
        artists = ()
        album = None

    class FakeSession:
        def track(self, track_id):
            return FakeTrack()

    class FakeTidal:
        session = FakeSession()

    class FakeSettingsData:
        download_base_path = str(tmp_path)
        skip_existing = True
        format_track = "{track_title}"
        quality_audio = "HI_RES_LOSSLESS"
        download_delay = False

    class FakeSettings:
        data = FakeSettingsData()

    class FakeDownload:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(tmp_path / "cohen.flac")

    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Tidal", FakeTidal)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Settings", FakeSettings)
    monkeypatch.setattr("tidal_dl.gui.services.download_job_service.Download", FakeDownload)

    service.enqueue_download([66024828])
    job = service.claim_next_for_test()
    service.execute_job_for_test(job)

    stored = service.get_job(job.id)
    history = service.history(limit=10)["downloads"]
    complete = [event for event in events if event["type"] == "complete"]
    assert stored.quality == "LOSSLESS"
    assert history[0]["quality"] == "LOSSLESS"
    assert complete[0]["quality"] == "LOSSLESS"


_TINY_HIRES_FLAC_B64 = (
    "ZkxhQwAAACIDwAPAAAAOAAAOF3ABcAAAA8C0oRkidX4QeiwQMGhn9SYBBAAALg0AAABMYXZm"
    "NjMuMTYuMTAwAQAAABUAAABlbmNvZGVyPUxhdmY2My4xNi4xMDCBAAAA//h7DAADv/YAAAAAwC4="
)
_TINY_FLAC_B64 = (
    "ZkxhQwAAACIBuQG5AAANAAANCsRA8AAAAbnl+CiEcM+L0UCXUFCB5jQfBAAALg0AAABMYXZm"
    "NjMuMTYuMTAwAQAAABUAAABlbmNvZGVyPUxhdmY2My4xNi4xMDCBAAAA//h5CAABuFUAAACMQw=="
)
_TINY_MP3_B64 = (
    "SUQzBAAAAAAAI1RTU0UAAAAPAAADTGF2ZjYzLjE2LjEwMAAAAAAAAAAAAAAA//tAxAAAAAAA"
    "AAAAAAAAAAAAAAAASW5mbwAAAA8AAAADAAADKAB7e3t7e3t7e3t7e3t7e3t7e3t7e3t7e3t7"
    "e3t7e3u9vb29vb29vb29vb29vb29vb29vb29vb29vb29vb29vb3/////////////////////"
    "//////////////////////8AAAAATGF2YzYzLjI0AAAAAAAAAAAAAAAAJAKjAAAAAAAAAyh9"
    "+fqeAAAAAAD/+1DEAAPAAAGkAAAAIAAANIAAAARMQU1FNC4wVVVVVVVVVVVVVVVVVVVVVVVV"
    "VVVVVVVVVVVVVVVVVVVVVVVVVVVVTEFNRTQuMFVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVV"
    "VVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVV"
    "//tSxF2DwAABpAAAACAAADSAAAAEVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVV"
    "VVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVV"
    "VVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVX/+1LEoYPAAAGkAAAAI"
    "AAANIAAAARVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVV"
    "VVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVV"
    "VVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVVQ=="
)


def _write_valid_hires_flac(path: Path) -> Path:
    import base64

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(_TINY_HIRES_FLAC_B64))
    return path


def _write_valid_flac(path: Path) -> Path:
    import base64

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(_TINY_FLAC_B64))
    return path


def _write_valid_mp3(path: Path) -> Path:
    import base64

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(_TINY_MP3_B64))
    return path


def _run_with_events(service, fn):
    """Execute *fn* inside an event loop and collect real JobEventHub events without patching."""

    async def runner():
        loop = asyncio.get_running_loop()
        service.events.set_event_loop(loop)
        queue = service.events.subscribe()
        try:
            await asyncio.to_thread(fn)
            await asyncio.sleep(0)
        finally:
            service.events.unsubscribe(queue)
        items = []
        while not queue.empty():
            items.append(queue.get_nowait())
        return items

    return asyncio.run(runner())


def _real_deps(music_dir: Path, state: dict):
    class RealTrack:
        def __init__(self, track_id: int):
            self.id = track_id
            self.name = f"Track {track_id}"
            self.full_name = f"Track {track_id}"
            self.duration = 1
            self.artists = (type("A", (), {"name": "Artist"})(),)
            self.album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class RealTidal:
        class session:
            @staticmethod
            def track(track_id: int):
                return RealTrack(track_id)

    class _DynamicSettingsData:
        download_base_path = str(music_dir)
        skip_existing = True
        format_track = "{track_title}"
        download_delay = False
        downloads_concurrent_max = 1

        @property
        def quality_audio(self):
            return state["quality"]

    class RealSettings:
        def __init__(self):
            self.data = _DynamicSettingsData()

    class DoubleDownload:
        last_delivered_quality = None

        def __init__(self, **_kwargs):
            pass

        def item(self, *, quality_audio=None, **_kwargs):
            state["calls"] += 1
            state["requested_at_exec"] = getattr(quality_audio, "value", str(quality_audio))
            if state.get("delivered_quality") is not None:
                self.last_delivered_quality = state["delivered_quality"]
            writer = state.get("writer")
            target = state.get("output_path")
            if callable(writer) and target is not None:
                writer(target)
            return state["outcome"], target

    return lambda: (RealSettings, RealTidal, DoubleDownload)


def test_unavailable_after_prior_success_records_unavailable_and_updates_status_lookup(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    db_path = tmp_path / "library.db"
    seed = LibraryDB(db_path)
    seed.open()
    with seed.write_transaction():
        seed.record_download(
            track_id=501,
            name="Old Success",
            artist="Artist",
            status="done",
            finished_at=100.0,
            quality="LOSSLESS",
        )
    seed.close()

    state = {"quality": "LOSSLESS", "outcome": DownloadOutcome.UNAVAILABLE, "output_path": "", "calls": 0}
    service = DownloadJobService(
        db_path=db_path, autostart=False, dependency_provider=_real_deps(tmp_path / "music", state)
    )
    service.enqueue_download([501])
    job = service.claim_next_for_test()
    events = _run_with_events(service, lambda: service.execute_job_for_test(job))

    stored = service.get_job(job.id)
    history = service.history(limit=10)["downloads"]
    status = service.job_status_for_track(501)
    assert stored.status.value == "unavailable"
    assert stored.error
    assert history[0]["status"] == "unavailable"
    assert history[0]["error"]
    assert status is not None
    assert status["status"] == "unavailable"
    assert not any(e.get("type") == "complete" for e in events)


def test_missing_and_invalid_audio_outputs_fail_without_success(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    music = tmp_path / "music"
    music.mkdir()
    missing_path = music / "missing.flac"
    state_missing = {"quality": "LOSSLESS", "outcome": DownloadOutcome.DOWNLOADED, "output_path": missing_path, "calls": 0}
    svc1 = DownloadJobService(
        db_path=tmp_path / "missing.db", autostart=False, dependency_provider=_real_deps(music, state_missing)
    )
    svc1.enqueue_download([502])
    j1 = svc1.claim_next_for_test()
    events1 = _run_with_events(svc1, lambda: svc1.execute_job_for_test(j1))
    assert svc1.get_job(j1.id).status.value == "error"
    assert "missing" in (svc1.get_job(j1.id).error or "").lower()
    assert svc1.history(limit=5)["downloads"][0]["status"] == "error"
    assert not any(e.get("type") == "complete" for e in events1)

    bad_file = music / "corrupt.flac"
    bad_file.write_bytes(b"not-valid-flac-data")
    state_bad = {"quality": "LOSSLESS", "outcome": DownloadOutcome.DOWNLOADED, "output_path": bad_file, "calls": 0}
    svc2 = DownloadJobService(
        db_path=tmp_path / "bad.db", autostart=False, dependency_provider=_real_deps(music, state_bad)
    )
    svc2.enqueue_download([503])
    j2 = svc2.claim_next_for_test()
    _run_with_events(svc2, lambda: svc2.execute_job_for_test(j2))
    assert svc2.get_job(j2.id).status.value == "error"
    assert svc2.history(limit=5)["downloads"][0]["status"] == "error"


def test_unknown_quality_tier_and_codec_mismatch_rejected(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    music = tmp_path / "music"
    music.mkdir()
    state_unknown = {"quality": "ULTRA_FAKE", "outcome": DownloadOutcome.DOWNLOADED, "output_path": music / "x.flac", "calls": 0}
    from tidal_dl.download.streams import QualityMismatchError

    svc1 = DownloadJobService(
        db_path=tmp_path / "unknown.db", autostart=False, dependency_provider=_real_deps(music, state_unknown)
    )
    with pytest.raises(QualityMismatchError):
        svc1.enqueue_download([504])
    assert state_unknown["calls"] == 0

    lossy_file = music / "Artist" / "Album" / "track.mp3"
    state_mismatch = {
        "quality": "LOSSLESS",
        "outcome": DownloadOutcome.DOWNLOADED,
        "output_path": lossy_file,
        "writer": _write_valid_mp3,
        "calls": 0,
    }
    svc2 = DownloadJobService(
        db_path=tmp_path / "mismatch.db", autostart=False, dependency_provider=_real_deps(music, state_mismatch)
    )
    svc2.enqueue_download([505])
    j2 = svc2.claim_next_for_test()
    events2 = _run_with_events(svc2, lambda: svc2.execute_job_for_test(j2))
    assert svc2.get_job(j2.id).status.value == "error"
    assert "mismatch" in (svc2.get_job(j2.id).error or "").lower()
    assert not any(e.get("type") == "complete" for e in events2)


def test_skipped_valid_existing_file_distinguishable_from_new_download(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    music = tmp_path / "music"
    existing = _write_valid_flac(music / "Artist" / "Album" / "Existing.flac")
    state = {"quality": "LOSSLESS", "outcome": DownloadOutcome.SKIPPED, "output_path": existing, "calls": 0}
    svc = DownloadJobService(
        db_path=tmp_path / "skip.db", autostart=False, dependency_provider=_real_deps(music, state)
    )
    svc.enqueue_download([506])
    job = svc.claim_next_for_test()
    events = _run_with_events(svc, lambda: svc.execute_job_for_test(job))

    assert svc.get_job(job.id).status.value == "skipped"
    assert svc.history(limit=5)["downloads"][0]["status"] == "skipped"
    assert any(e.get("type") == "skipped" for e in events)
    assert not any(e.get("type") == "complete" for e in events)


def test_quality_captured_at_enqueue_ignores_later_setting_change(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    music = tmp_path / "music"
    out = music / "Artist" / "Album" / "Captured.flac"
    state = {
        "quality": "HI_RES_LOSSLESS",
        "outcome": DownloadOutcome.DOWNLOADED,
        "output_path": out,
        "writer": _write_valid_hires_flac,
        "calls": 0,
        "requested_at_exec": None,
    }
    svc = DownloadJobService(
        db_path=tmp_path / "qcap.db", autostart=False, dependency_provider=_real_deps(music, state)
    )
    svc.enqueue_download([507])
    state["quality"] = "LOW"
    job = svc.claim_next_for_test()
    assert job.quality == "HI_RES_LOSSLESS"
    svc.execute_job_for_test(job)
    assert state["requested_at_exec"] == "HI_RES_LOSSLESS"
    assert svc.get_job(job.id).status.value == "done"


def test_hires_requested_cd_flac_and_unknown_delivery_rejected(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    music = tmp_path / "music"
    cd_file = music / "Artist" / "Album" / "cd.flac"
    state_hires_cd = {
        "quality": "HI_RES_LOSSLESS",
        "delivered_quality": "HI_RES_LOSSLESS",
        "outcome": DownloadOutcome.DOWNLOADED,
        "output_path": cd_file,
        "writer": _write_valid_flac,
        "calls": 0,
    }
    svc1 = DownloadJobService(
        db_path=tmp_path / "hires_cd.db", autostart=False, dependency_provider=_real_deps(music, state_hires_cd)
    )
    svc1.enqueue_download([601])
    j1 = svc1.claim_next_for_test()
    events1 = _run_with_events(svc1, lambda: svc1.execute_job_for_test(j1))
    assert svc1.get_job(j1.id).status.value == "error"
    assert "44100hz/16bit" in (svc1.get_job(j1.id).error or "").lower()
    assert not any(e.get("type") == "complete" for e in events1)

    state_unknown_deliv = {
        "quality": "LOSSLESS",
        "delivered_quality": "MYSTERY_TIER",
        "outcome": DownloadOutcome.DOWNLOADED,
        "output_path": _write_valid_flac(music / "Artist" / "Album" / "ok.flac"),
        "calls": 0,
    }
    svc2 = DownloadJobService(
        db_path=tmp_path / "unk_deliv.db", autostart=False, dependency_provider=_real_deps(music, state_unknown_deliv)
    )
    svc2.enqueue_download([602])
    j2 = svc2.claim_next_for_test()
    svc2.execute_job_for_test(j2)
    assert svc2.get_job(j2.id).status.value == "error"
    assert "unknown delivered" in (svc2.get_job(j2.id).error or "").lower()

    # Unknown (None) delivery on Hi-Res request with 16/44.1 FLAC must NOT assume Hi-Res
    state_none_deliv = {
        "quality": "HI_RES_LOSSLESS",
        "delivered_quality": None,
        "outcome": DownloadOutcome.DOWNLOADED,
        "output_path": _write_valid_flac(music / "Artist" / "Album" / "cd2.flac"),
        "calls": 0,
    }
    svc3 = DownloadJobService(
        db_path=tmp_path / "none_deliv.db", autostart=False, dependency_provider=_real_deps(music, state_none_deliv)
    )
    svc3.enqueue_download([603])
    j3 = svc3.claim_next_for_test()
    svc3.execute_job_for_test(j3)
    assert svc3.get_job(j3.id).status.value == "error"


def test_invalid_or_cancelled_upgrade_preserves_original_file(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    music = tmp_path / "music"
    original = _write_valid_flac(music / "Artist" / "Album" / "orig.flac")
    bad_replacement = _write_valid_flac(music / "Artist" / "Album" / "cd_not_hires.flac")

    db_path = tmp_path / "library.db"
    seed = LibraryDB(db_path)
    seed.open()
    seed.record(str(original), status="tagged", artist="Artist", title="Track 604", album="Album", fmt="FLAC")
    seed.commit()
    seed.close()

    # Verify upgrade service preserves original when replacement fails Hi-Res verification
    svc = DownloadJobService(db_path=db_path, autostart=False)
    # Use _verify_audio_output directly with allow_cd_fallback=False as upgrade gate requires
    with pytest.raises(Exception, match="Quality mismatch"):
        svc._verify_audio_output(
            bad_replacement,
            requested_quality="HI_RES_LOSSLESS",
            delivered_quality="LOSSLESS",
            allow_cd_fallback=False,
        )
    assert original.is_file() and original.stat().st_size > 0

    # Mark job cancelled before completion / cleanup cannot overwrite committed cancellation
    svc.enqueue_upgrade([UpgradeJobInput(track_id=604, old_path=str(original), quality="HI_RES_LOSSLESS")])
    job = svc.claim_next_for_test()
    assert svc._mark_cancelled(job) is True
    assert svc._finalize_terminal_job(
        job, job_status="done", history_status="done", progress=100.0, finished_at=time.time()
    ) is False
    assert svc.get_job(job.id).status.value == "cancelled"
    assert original.is_file()


def test_exception_after_committed_completion_emits_no_contradictory_error(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    svc = DownloadJobService(db_path=tmp_path / "post_commit.db", autostart=False)
    svc.enqueue_download([605])
    job = svc.claim_next_for_test()
    assert svc._finalize_terminal_job(
        job, job_status="done", history_status="done", progress=100.0, finished_at=time.time()
    ) is True

    # Simulate _worker_loop exception handler running after commit already finalized
    exc = RuntimeError("post-commit transient event failure")
    events = _run_with_events(
        svc,
        lambda: svc._mark_job_error(job, exc) and svc._broadcast_error(job, exc),
    )
    assert svc.get_job(job.id).status.value == "done"
    assert not any(e.get("type") == "error" for e in events)
    assert svc._mark_cancelled(job) is False
    assert svc.get_job(job.id).status.value == "done"


def test_unavailable_then_successful_retry_and_clear_failed(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    db_path = tmp_path / "retry_unavail.db"
    music = tmp_path / "music"
    state = {"quality": "LOSSLESS", "outcome": DownloadOutcome.UNAVAILABLE, "output_path": "", "calls": 0}
    svc = DownloadJobService(
        db_path=db_path, autostart=False, dependency_provider=_real_deps(music, state)
    )
    svc.enqueue_download([606])
    j1 = svc.claim_next_for_test()
    svc.execute_job_for_test(j1)
    assert svc.job_status_for_track(606)["status"] == "unavailable"

    # Now retry succeeds on the same track_id
    out = music / "Artist" / "Album" / "RetryOk.flac"
    state["outcome"] = DownloadOutcome.DOWNLOADED
    state["output_path"] = out
    state["writer"] = _write_valid_flac
    svc.enqueue_download([606])
    j2 = svc.claim_next_for_test()
    svc.execute_job_for_test(j2)

    assert svc.job_status_for_track(606)["status"] == "done"
    hist = svc.history(limit=10)["downloads"]
    assert hist[0]["status"] == "done"
    assert hist[1]["status"] == "unavailable"

    db = LibraryDB(db_path)
    db.open()
    try:
        deleted = db.clear_download_history("error")
        assert deleted == 1
        remaining = db.download_history(limit=10)
        assert [r["status"] for r in remaining] == ["done"]
    finally:
        db.close()


def _upgrade_provider(
    music_dir: Path,
    db_path: Path,
    state: dict,
    *,
    artist_name: str = "Artist",
):
    """Build an explicit upgrade dependency provider without monkeypatching."""
    from tidal_dl.helper.library_db import LibraryDB

    class _Track:
        def __init__(self, track_id: int):
            self.id = track_id
            self.name = f"Track {track_id}"
            self.full_name = f"Track {track_id}"
            self.duration = 120
            self.isrc = "US-TST-00-00701"
            self.artists = (type("A", (), {"name": artist_name})(),)
            self.album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class _Tidal:
        class session:
            @staticmethod
            def track(track_id: int):
                return _Track(track_id)

            @staticmethod
            def search(*_args, **_kwargs):
                return {"albums": []}

    class _Settings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music_dir),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "HI_RES_LOSSLESS",
                "upgrade_target_quality": "HI_RES_LOSSLESS",
                "download_delay": False,
            },
        )()

    class _Download:
        last_delivered_quality = None

        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            hook = state.get("on_item")
            if callable(hook):
                hook()
            if state.get("delivered_quality") is not None:
                self.last_delivered_quality = state["delivered_quality"]
            target = Path(state["new_path"])
            writer = state.get("writer")
            if callable(writer):
                writer(target)
            return state.get("outcome", DownloadOutcome.DOWNLOADED), target

    def _register(path: Path | str) -> bool:
        state["register_calls"] = state.get("register_calls", 0) + 1
        if state.get("fail_register"):
            return False
        # Faithful to production register_downloaded_track: it records file
        # identity, which is how the service proves registration ran.
        from tidal_dl.helper.library_db.utils import sqlite_int64

        indexed = Path(path)
        stat = indexed.stat()
        reg_db = LibraryDB(db_path)
        reg_db.open()
        try:
            reg_db.record(
                str(indexed),
                status="tagged",
                isrc="US-TST-00-00701",
                artist=artist_name,
                title="Song",
                album="Album",
                fmt="FLAC",
                quality="96000Hz/24bit",
                metadata_complete=True,
                file_size=stat.st_size,
                file_mtime=int(stat.st_mtime),
                file_inode=sqlite_int64(stat.st_ino),
                file_device=sqlite_int64(stat.st_dev),
            )
            reg_db.commit()
        finally:
            reg_db.close()
        on_register = state.get("on_register")
        if callable(on_register):
            on_register(path)
        return True

    return lambda: (_Settings, _Tidal, _Download, DownloadOutcome, _register)


def test_upgrade_invalid_or_cd_fallback_replacement_preserves_original(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    for label, writer, delivered in (
        ("corrupt", lambda p: (p.parent.mkdir(parents=True, exist_ok=True), p.write_bytes(b"corrupt-not-flac")), "HI_RES_LOSSLESS"),
        ("cd_fallback", _write_valid_flac, "LOSSLESS"),
    ):
        case_dir = tmp_path / label
        music = case_dir / "music"
        old_path = _write_valid_flac(music / "Artist" / "Album" / "Original.flac")
        new_path = music / "Artist" / "Album" / "Replacement.flac"
        db_path = case_dir / "library.db"

        seed = LibraryDB(db_path)
        seed.open()
        seed.record(
            str(old_path),
            status="tagged",
            isrc="US-TST-00-00701",
            artist="Artist",
            title="Song",
            album="Album",
            fmt="FLAC",
            quality="44100Hz/16bit",
        )
        seed.commit()
        seed.close()

        state = {"new_path": new_path, "writer": writer, "delivered_quality": delivered}
        svc = DownloadJobService(
            db_path=db_path,
            autostart=False,
            upgrade_dependency_provider=_upgrade_provider(music, db_path, state),
        )
        svc.enqueue_upgrade([UpgradeJobInput(track_id=701, old_path=str(old_path), quality="HI_RES_LOSSLESS")])
        job = svc.claim_next_for_test()

        def run_catching(service=svc, target_job=job):
            try:
                service.execute_job_for_test(target_job)
            except Exception as exc:  # noqa: BLE001
                if service._mark_job_error(target_job, exc):
                    service._broadcast_error(target_job, exc)

        events = _run_with_events(svc, run_catching)
        assert old_path.is_file() and old_path.stat().st_size > 0
        check = LibraryDB(db_path)
        check.open()
        try:
            assert check.get(str(old_path)) is not None
        finally:
            check.close()
        stored = svc.get_job(job.id)
        assert stored is not None and stored.status.value == "error"
        assert not any(e.get("type") in ("complete", "upgrade_complete") for e in events)


def test_upgrade_cancelled_before_cleanup_preserves_original(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    music = tmp_path / "music"
    old_path = _write_valid_flac(music / "Artist" / "Album" / "Original.flac")
    new_path = music / "Artist" / "Album" / "Replacement.flac"
    db_path = tmp_path / "library.db"

    seed = LibraryDB(db_path)
    seed.open()
    seed.record(
        str(old_path),
        status="tagged",
        isrc="US-TST-00-00701",
        artist="Artist",
        title="Song",
        album="Album",
        fmt="FLAC",
    )
    seed.commit()
    seed.close()

    svc_holder: dict[str, DownloadJobService] = {}
    state = {
        "new_path": new_path,
        "writer": _write_valid_hires_flac,
        "delivered_quality": "HI_RES_LOSSLESS",
        "on_item": lambda: svc_holder["svc"].cancel([702]),
    }
    svc = DownloadJobService(
        db_path=db_path,
        autostart=False,
        upgrade_dependency_provider=_upgrade_provider(music, db_path, state),
    )
    svc_holder["svc"] = svc
    svc.enqueue_upgrade([UpgradeJobInput(track_id=702, old_path=str(old_path), quality="HI_RES_LOSSLESS")])
    job = svc.claim_next_for_test()
    events = _run_with_events(svc, lambda: svc.execute_job_for_test(job))

    assert old_path.is_file()
    check = LibraryDB(db_path)
    check.open()
    try:
        assert check.get(str(old_path)) is not None
    finally:
        check.close()
    assert svc.get_job(job.id).status.value == "cancelled"
    assert not any(e.get("type") in ("complete", "upgrade_complete") for e in events)


def test_upgrade_registration_failure_preserves_new_file_and_fails_without_complete(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    music = tmp_path / "music"
    old_path = _write_valid_flac(music / "Artist" / "Album" / "Original.flac")
    new_path = music / "Artist" / "Album" / "Original_01.flac"
    db_path = tmp_path / "library.db"

    seed = LibraryDB(db_path)
    seed.open()
    seed.record(
        str(old_path),
        status="tagged",
        isrc="US-TST-00-00701",
        artist="Artist",
        title="Song",
        album="Album",
        fmt="FLAC",
    )
    seed.commit()
    seed.close()

    state = {
        "new_path": new_path,
        "writer": _write_valid_hires_flac,
        "delivered_quality": "HI_RES_LOSSLESS",
        "fail_register": True,
    }
    svc = DownloadJobService(
        db_path=db_path,
        autostart=False,
        upgrade_dependency_provider=_upgrade_provider(music, db_path, state),
    )
    svc.enqueue_upgrade([UpgradeJobInput(track_id=703, old_path=str(old_path), quality="HI_RES_LOSSLESS")])
    job = svc.claim_next_for_test()

    def run_catching():
        try:
            svc.execute_job_for_test(job)
        except Exception as exc:  # noqa: BLE001
            if svc._mark_job_error(job, exc):
                svc._broadcast_error(job, exc)

    events = _run_with_events(svc, run_catching)
    assert state.get("register_calls") == 1
    assert old_path.is_file()  # adopt_original_name renamed replacement onto Original.flac cleanly
    stored = svc.get_job(job.id)
    assert stored is not None and stored.status.value == "error"
    assert "registration failed" in (stored.error or "").lower()
    assert not any(e.get("type") in ("complete", "upgrade_complete") for e in events)


def test_verify_audio_output_rejects_lossy_flac_unverifiable_lossy_and_strict_lossless(tmp_path):
    from tidal_dl.download.streams import QualityMismatchError
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    svc = DownloadJobService(db_path=tmp_path / "verify.db", autostart=False)
    flac_file = _write_valid_flac(tmp_path / "cd.flac")
    hires_file = _write_valid_hires_flac(tmp_path / "hires.flac")
    mp3_file = _write_valid_mp3(tmp_path / "low.mp3")

    with pytest.raises(QualityMismatchError, match="flac"):
        svc._verify_audio_output(flac_file, requested_quality="HIGH", delivered_quality="HIGH")

    # _TINY_MP3_B64 is low-bitrate (~64kbps), so unknown HIGH delivery must be rejected.
    with pytest.raises(QualityMismatchError, match="HIGH"):
        svc._verify_audio_output(mp3_file, requested_quality="HIGH", delivered_quality=None)

    with pytest.raises(QualityMismatchError, match="LOSSLESS"):
        svc._verify_audio_output(
            hires_file,
            requested_quality="LOSSLESS",
            delivered_quality="HI_RES_LOSSLESS",
            allow_cd_fallback=False,
        )


def test_enqueue_download_rejects_unreadable_or_invalid_quality(tmp_path):
    from tidal_dl.download.streams import QualityMismatchError
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    class BrokenSettings:
        @property
        def data(self):
            raise OSError("settings unreadable")

    class EmptySettings:
        data = type("Data", (), {"quality_audio": None})()

    svc_broken = DownloadJobService(
        db_path=tmp_path / "broken.db",
        autostart=False,
        dependency_provider=lambda: (BrokenSettings, object, object),
    )
    with pytest.raises(QualityMismatchError, match="enqueue time"):
        svc_broken.enqueue_download([710])

    svc_empty = DownloadJobService(
        db_path=tmp_path / "empty.db",
        autostart=False,
        dependency_provider=lambda: (EmptySettings, object, object),
    )
    with pytest.raises(QualityMismatchError, match="empty setting"):
        svc_empty.enqueue_download([711])

    with pytest.raises(QualityMismatchError, match="Unknown"):
        svc_empty.enqueue_download([712], quality="NOT_A_TIER")

    db = LibraryDB(tmp_path / "empty.db")
    db.open()
    try:
        assert db.active_download_job_count() == 0
    finally:
        db.close()


def test_targeted_cancel_after_committed_done_emits_no_cancelled_event(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    svc = DownloadJobService(db_path=tmp_path / "cancel_done.db", autostart=False)
    svc.enqueue_download([720], quality="LOSSLESS")
    job = svc.claim_next_for_test()
    assert svc._finalize_terminal_job(
        job, job_status="done", history_status="done", progress=100.0, finished_at=time.time()
    ) is True

    result_box: dict = {}
    events = _run_with_events(svc, lambda: result_box.setdefault("res", svc.cancel([720])))
    assert result_box["res"] == {"status": "cancelled", "count": 0, "active_count": 0}
    assert svc.get_job(job.id).status.value == "done"
    assert svc.is_cancelled_for_test(720) is False
    assert not any(e.get("type") == "cancelled" for e in events)


def _retry_service(tmp_path: Path, music: Path, db_name: str, *, fail_first_attempt: bool = True):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    attempt_started = threading.Event()
    calls = {"n": 0}
    second_started = threading.Event()

    class _Track:
        id = 801
        name = "Retry Song"
        full_name = "Retry Song"
        duration = 10
        artists = (type("A", (), {"name": "Artist"})(),)
        album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class _Tidal:
        class session:
            @staticmethod
            def track(_track_id):
                return _Track()

    class _Settings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class _Download:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                attempt_started.set()
                if fail_first_attempt:
                    raise ConnectionError("simulated transient network drop")
            else:
                second_started.set()
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(music / "Artist" / "Album" / "Retry Song.flac")

    svc = DownloadJobService(
        db_path=tmp_path / db_name,
        autostart=False,
        dependency_provider=lambda: (_Settings, _Tidal, _Download),
    )
    return svc, calls, attempt_started, second_started


def test_pause_resume_and_cancel_and_shutdown_during_retry_wait(tmp_path):
    # 1. Pause holds retry beyond backoff, resume completes it cleanly.
    music1 = tmp_path / "m1"
    svc1, calls1, _, second_started1 = _retry_service(tmp_path, music1, "pause_retry.db")

    async def run_pause_case():
        svc1.events.set_event_loop(asyncio.get_running_loop())
        q = svc1.events.subscribe()
        try:
            svc1.enqueue_download([801], quality="LOSSLESS")
            svc1.start_worker()
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=3.0)
                if ev.get("status") == "retrying":
                    break
            svc1.pause()
            # 2s backoff expires in 2.0s; pausing must still block attempt 2 beyond 2.4s.
            await asyncio.sleep(2.4)
            assert calls1["n"] == 1
            assert not second_started1.is_set()
            svc1.resume()
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=5.0)
                if ev.get("type") == "complete":
                    break
        finally:
            svc1.stop_worker(join_timeout=2.0)
            svc1.events.unsubscribe(q)

    asyncio.run(run_pause_case())
    assert calls1["n"] == 2
    assert svc1.job_status_for_track(801)["status"] == "done"

    # 2. Targeted cancel during retry wait exits promptly without running attempt 2.
    music2 = tmp_path / "m2"
    svc2, calls2, _, _ = _retry_service(tmp_path, music2, "cancel_retry.db")

    async def run_cancel_case():
        svc2.events.set_event_loop(asyncio.get_running_loop())
        q = svc2.events.subscribe()
        try:
            svc2.enqueue_download([801], quality="LOSSLESS")
            svc2.start_worker()
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=3.0)
                if ev.get("status") == "retrying":
                    break
            t0 = time.monotonic()
            svc2.cancel([801])
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=1.5)
                if ev.get("type") == "cancelled":
                    break
            assert (time.monotonic() - t0) < 1.0
        finally:
            svc2.stop_worker(join_timeout=2.0)
            svc2.events.unsubscribe(q)

    asyncio.run(run_cancel_case())
    assert calls2["n"] == 1
    assert svc2.job_status_for_track(801)["status"] == "cancelled"

    # 3. Shutdown during retry wait joins workers promptly before exit.
    music3 = tmp_path / "m3"
    svc3, calls3, _, _ = _retry_service(tmp_path, music3, "stop_retry.db")

    async def run_stop_case():
        svc3.events.set_event_loop(asyncio.get_running_loop())
        q = svc3.events.subscribe()
        try:
            svc3.enqueue_download([801], quality="LOSSLESS")
            svc3.start_worker()
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=3.0)
                if ev.get("status") == "retrying":
                    break
            t0 = time.monotonic()
            svc3.stop_worker(join_timeout=1.5)
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0
            assert all(not t.is_alive() for t in svc3._worker_threads)
        finally:
            svc3.stop_worker(join_timeout=1.5)
            svc3.events.unsubscribe(q)

    asyncio.run(run_stop_case())
    assert calls3["n"] == 1


def test_idle_worker_wakes_immediately_on_enqueue(tmp_path):
    music = tmp_path / "wake"
    svc, calls, _, _ = _retry_service(tmp_path, music, "wake.db", fail_first_attempt=False)

    async def run_wake():
        svc.events.set_event_loop(asyncio.get_running_loop())
        q = svc.events.subscribe()
        try:
            svc.start_worker()
            await asyncio.sleep(0.25)  # Worker enters 5.0s idle _wake.wait
            t0 = time.monotonic()
            svc.enqueue_download([801], quality="LOSSLESS")
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=2.0)
                if ev.get("type") == "complete":
                    break
            assert (time.monotonic() - t0) < 1.5
        finally:
            svc.stop_worker(join_timeout=2.0)
            svc.events.unsubscribe(q)

    asyncio.run(run_wake())
    assert calls["n"] == 1
    assert svc.job_status_for_track(801)["status"] == "done"


def test_restart_recovery_across_all_worker_boundaries(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    # Boundary 1: interrupted after file creation, before indexing; queued sibling survives & reuses file cleanly.
    b1_dir = tmp_path / "b1"
    b1_db = b1_dir / "library.db"
    music1 = b1_dir / "music"
    existing = _write_valid_flac(music1 / "Artist" / "Album" / "Created.flac")

    s1 = DownloadJobService(db_path=b1_db, autostart=False)
    s1.enqueue_download([901, 902], quality="LOSSLESS")
    j901 = s1.claim_next_for_test()
    assert j901 is not None and j901.track_id == 901

    restarted1 = DownloadJobService(db_path=b1_db, autostart=False)
    assert restarted1.recover_on_startup() == 1
    assert existing.is_file()
    assert restarted1.job_status_for_track(901)["status"] == "interrupted"
    assert restarted1.job_status_for_track(902)["status"] == "queued"
    assert restarted1.history(limit=10)["downloads"] == []

    # Re-enqueueing 901 with existing valid file on disk skips/reuses & indexes cleanly without deleting file.
    class _SkipTrack:
        id = 901
        name = "Created"
        full_name = "Created"
        duration = 10
        artists = ()
        album = None

    class _SkipTidal:
        class session:
            @staticmethod
            def track(_tid):
                return _SkipTrack()

    class _SkipSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music1),
                "skip_existing": True,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
            },
        )()

    class _SkipDownload:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            return DownloadOutcome.SKIPPED, existing

    restarted1_reuse = DownloadJobService(
        db_path=b1_db,
        autostart=False,
        dependency_provider=lambda: (_SkipSettings, _SkipTidal, _SkipDownload),
    )
    assert restarted1_reuse.enqueue_download([901], quality="LOSSLESS") == {"status": "queued", "count": 1}
    assert restarted1_reuse.claim_next_for_test().track_id == 902
    reused = restarted1_reuse.claim_next_for_test()
    assert reused is not None and reused.track_id == 901
    restarted1_reuse.execute_job_for_test(reused)
    assert restarted1_reuse.job_status_for_track(901)["status"] == "skipped"
    chk1 = LibraryDB(b1_db)
    chk1.open()
    try:
        assert chk1.get(str(existing)) is not None
    finally:
        chk1.close()

    # Boundary 2: interrupted during indexing; media preserved, job marked interrupted, queued job survives.
    b2_dir = tmp_path / "b2"
    b2_db = b2_dir / "library.db"
    idx_file = _write_valid_flac(b2_dir / "music" / "Indexing.flac")
    s2 = DownloadJobService(db_path=b2_db, autostart=False)
    s2.enqueue_download([911, 912], quality="LOSSLESS")
    j911 = s2.claim_next_for_test()
    assert s2._update_job(j911, status="indexing", progress=100) is True

    restarted2 = DownloadJobService(db_path=b2_db, autostart=False)
    assert restarted2.recover_on_startup() == 1
    assert idx_file.is_file()
    assert restarted2.job_status_for_track(911)["status"] == "interrupted"
    assert restarted2.job_status_for_track(912)["status"] == "queued"
    assert restarted2.history(limit=10)["downloads"] == []

    # Boundary 3: interrupted after DB commit, before SSE delivery; stays done with single history row.
    b3_dir = tmp_path / "b3"
    b3_db = b3_dir / "library.db"
    done_file = _write_valid_flac(b3_dir / "music" / "Committed.flac")
    s3 = DownloadJobService(db_path=b3_db, autostart=False)
    s3.enqueue_download([921], quality="LOSSLESS")
    j921 = s3.claim_next_for_test()
    assert s3._finalize_terminal_job(
        j921,
        job_status="done",
        history_status="done",
        progress=100.0,
        finished_at=time.time(),
        quality="LOSSLESS",
        new_path=str(done_file),
    ) is True

    restarted3 = DownloadJobService(db_path=b3_db, autostart=False)
    assert restarted3.recover_on_startup() == 0
    assert restarted3.job_status_for_track(921)["status"] == "done"
    hist3 = restarted3.history(limit=10)["downloads"]
    assert len(hist3) == 1
    assert hist3[0]["status"] == "done"


def test_stop_worker_returns_false_when_active_worker_outlives_join_timeout(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    music = tmp_path / "blocked"
    entered = threading.Event()
    release = threading.Event()

    class _BlockedTrack:
        id = 941
        name = "Blocked"
        full_name = "Blocked"
        duration = 10
        artists = ()
        album = None

    class _BlockedTidal:
        class session:
            @staticmethod
            def track(_tid):
                return _BlockedTrack()

    class _BlockedSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class _BlockedDownload:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            entered.set()
            release.wait(timeout=10.0)
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(music / "Blocked.flac")

    svc = DownloadJobService(
        db_path=tmp_path / "stop_timeout.db",
        autostart=False,
        dependency_provider=lambda: (_BlockedSettings, _BlockedTidal, _BlockedDownload),
    )
    svc.enqueue_download([941], quality="LOSSLESS")
    svc.start_worker()
    try:
        assert entered.wait(timeout=3.0)
        assert svc.has_live_workers() is True
        assert svc.stop_worker(join_timeout=0.1) is False
        assert svc.has_live_workers() is True
    finally:
        release.set()

    assert svc.stop_worker(join_timeout=2.0) is True
    assert svc.has_live_workers() is False


def test_upgrade_cancelled_during_verification_preserves_original(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    music = tmp_path / "music"
    old_path = _write_valid_flac(music / "Artist" / "Album" / "Original.flac")
    new_path = music / "Artist" / "Album" / "Replacement.flac"
    db_path = tmp_path / "library.db"

    seed = LibraryDB(db_path)
    seed.open()
    seed.record(
        str(old_path),
        status="tagged",
        isrc="US-TST-00-00701",
        artist="Artist",
        title="Song",
        album="Album",
        fmt="FLAC",
    )
    seed.commit()
    seed.close()

    class CancellingDuringVerifyService(DownloadJobService):
        def _verify_audio_output(self, *args, **kwargs):
            tier = super()._verify_audio_output(*args, **kwargs)
            self.cancel([704])
            return tier

    state = {
        "new_path": new_path,
        "writer": _write_valid_hires_flac,
        "delivered_quality": "HI_RES_LOSSLESS",
    }
    svc = CancellingDuringVerifyService(
        db_path=db_path,
        autostart=False,
        upgrade_dependency_provider=_upgrade_provider(music, db_path, state),
    )
    svc.enqueue_upgrade([UpgradeJobInput(track_id=704, old_path=str(old_path), quality="HI_RES_LOSSLESS")])
    job = svc.claim_next_for_test()
    events = _run_with_events(svc, lambda: svc.execute_job_for_test(job))

    assert old_path.is_file()
    check = LibraryDB(db_path)
    check.open()
    try:
        assert check.get(str(old_path)) is not None
    finally:
        check.close()
    assert svc.get_job(job.id).status.value == "cancelled"
    assert state.get("register_calls") is None
    assert not any(e.get("type") in ("complete", "upgrade_complete") for e in events)


def test_subprocess_kill_during_active_download_recovers_cleanly(tmp_path):
    """Kill a real worker subprocess via SIGKILL mid-download and verify startup recovery."""
    import subprocess
    import sys

    from tidal_dl.gui.services.download_job_service import DownloadJobService

    db_path = tmp_path / "subproc.db"
    music_dir = tmp_path / "music"
    marker = tmp_path / "created.marker"
    out_951 = music_dir / "Artist" / "Album" / "Track951.flac"
    out_952 = music_dir / "Artist" / "Album" / "Track952.flac"

    worker_script = f"""
import base64, threading, time
from pathlib import Path
from tidal_dl.gui.services.download_job_service import DownloadJobService
from tidal_dl.model.downloader import DownloadOutcome

TINY_FLAC = base64.b64decode({_TINY_FLAC_B64!r})

class TrackObj:
    def __init__(self, tid):
        self.id = tid
        self.name = f"Track {{tid}}"
        self.full_name = self.name
        self.duration = 10
        self.artists = ()
        self.album = None

class TidalObj:
    class session:
        @staticmethod
        def track(tid):
            return TrackObj(tid)

class SettingsObj:
    data = type("Data", (), {{
        "download_base_path": {str(music_dir)!r},
        "skip_existing": False,
        "format_track": "{{track_title}}",
        "quality_audio": "LOSSLESS",
        "download_delay": False,
        "downloads_concurrent_max": 1,
    }})()

class DownloadObj:
    last_delivered_quality = "LOSSLESS"
    def __init__(self, **_kw):
        pass
    def item(self, **_kw):
        p = Path({str(out_951)!r})
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(TINY_FLAC)
        Path({str(marker)!r}).write_text("ready")
        threading.Event().wait(30)
        return DownloadOutcome.DOWNLOADED, p

svc = DownloadJobService(
    db_path=Path({str(db_path)!r}),
    autostart=True,
    dependency_provider=lambda: (SettingsObj, TidalObj, DownloadObj),
)
svc.enqueue_download([951, 952], quality="LOSSLESS")
time.sleep(30)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", worker_script],
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if marker.is_file():
                break
            assert proc.poll() is None, "worker subprocess exited unexpectedly before marker"
            time.sleep(0.05)
        assert marker.is_file(), "subprocess worker did not reach file creation boundary"
    finally:
        proc.kill()
        proc.wait(timeout=5.0)

    # Restart cleanly against the same DB
    class _ResumeTrack:
        def __init__(self, tid: int):
            self.id = tid
            self.name = f"Track {tid}"
            self.full_name = self.name
            self.duration = 10
            self.artists = ()
            self.album = None

    class _ResumeTidal:
        class session:
            @staticmethod
            def track(tid: int):
                return _ResumeTrack(tid)

    class _ResumeSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music_dir),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class _ResumeDownload:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kw):
            pass

        def item(self, **_kw):
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(out_952)

    recovered_svc = DownloadJobService(
        db_path=db_path,
        autostart=False,
        dependency_provider=lambda: (_ResumeSettings, _ResumeTidal, _ResumeDownload),
    )
    assert recovered_svc.recover_on_startup() == 1
    assert out_951.is_file()
    assert recovered_svc.job_status_for_track(951)["status"] == "interrupted"
    assert recovered_svc.job_status_for_track(952)["status"] == "queued"
    assert recovered_svc.history(limit=10)["downloads"] == []

    # Execute surviving queued Track 952 to completion
    j952 = recovered_svc.claim_next_for_test()
    assert j952 is not None and j952.track_id == 952
    recovered_svc.execute_job_for_test(j952)
    assert recovered_svc.job_status_for_track(952)["status"] == "done"
    assert recovered_svc.job_status_for_track(951)["status"] == "interrupted"
    assert len(recovered_svc.history(limit=10)["downloads"]) == 1


def test_cancel_after_upgrade_enters_indexing_completes_irrevocably(tmp_path):
    """Cancel/Cancel-All after an upgrade enters INDEXING must not cancel or drop completion."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    music = tmp_path / "music"
    old_path = _write_valid_flac(music / "Artist" / "Album" / "Original.flac")
    new_path = music / "Artist" / "Album" / "Original_01.flac"
    db_path = tmp_path / "library.db"

    seed = LibraryDB(db_path)
    seed.open()
    seed.record(
        str(old_path),
        status="tagged",
        isrc="US-TST-00-00701",
        artist="Artist",
        title="Song",
        album="Album",
        fmt="FLAC",
    )
    seed.commit()
    seed.close()

    svc_holder: dict[str, DownloadJobService] = {}

    def cancel_both(_path):
        svc_holder["svc"].cancel([705])
        svc_holder["svc"].cancel()

    state = {
        "new_path": new_path,
        "writer": _write_valid_hires_flac,
        "delivered_quality": "HI_RES_LOSSLESS",
        "on_register": cancel_both,
    }
    svc = DownloadJobService(
        db_path=db_path,
        autostart=False,
        upgrade_dependency_provider=_upgrade_provider(music, db_path, state),
    )
    svc_holder["svc"] = svc
    svc.enqueue_upgrade([UpgradeJobInput(track_id=705, old_path=str(old_path), quality="HI_RES_LOSSLESS")])
    job = svc.claim_next_for_test()
    events = _run_with_events(svc, lambda: svc.execute_job_for_test(job))

    assert old_path.is_file()
    stored = svc.get_job(job.id)
    assert stored is not None and stored.status.value == "done"
    assert svc.job_status_for_track(705)["status"] == "done"
    assert svc.is_cancelled_for_test(705) is False
    assert any(e.get("type") == "complete" for e in events)
    assert any(e.get("type") == "upgrade_complete" for e in events)
    history = svc.history(limit=10)["downloads"]
    assert len(history) == 1 and history[0]["status"] == "done"


def test_cancel_by_id_defers_instead_of_raising_while_the_database_is_held(tmp_path):
    import time

    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    db_path = tmp_path / "library.db"
    seed = LibraryDB(db_path)
    seed.open()
    assert seed._conn is not None
    seed._conn.execute(
        "INSERT INTO download_jobs (kind, status, track_id, name, created_at) "
        "VALUES ('download', 'queued', 42, 'Track', 0)"
    )
    seed.commit()
    seed.close()

    svc = DownloadJobService(db_path=db_path, autostart=False)
    writer = LibraryDB(db_path)
    writer.open()
    assert writer._conn is not None
    writer._conn.execute("BEGIN IMMEDIATE")
    writer._conn.execute(
        "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    try:
        result = svc.cancel([42])
    finally:
        writer._conn.rollback()
        writer.close()

    assert result == {
        "status": "deferred",
        "count": 0,
        "active_count": 0,
        "deferred": True,
    }
    assert svc.is_cancelled_for_test(42) is True
    assert 1 in svc._cancelled_job_ids

    try:
        status = None
        deadline = time.time() + 6
        while time.time() < deadline:
            check = LibraryDB(db_path)
            check.open()
            try:
                status = check._conn.execute(
                    "SELECT status FROM download_jobs WHERE track_id = 42"
                ).fetchone()[0]
            finally:
                check.close()
            if status == "cancelled":
                break
            time.sleep(0.1)
        assert status == "cancelled"
    finally:
        svc.stop_worker(join_timeout=2.0)


def test_cancel_all_defers_and_keeps_the_intent_while_the_database_is_held(tmp_path):
    import time

    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    db_path = tmp_path / "library.db"
    seed = LibraryDB(db_path)
    seed.open()
    assert seed._conn is not None
    seed._conn.execute(
        "INSERT INTO download_jobs (kind, status, track_id, name, created_at) "
        "VALUES ('download', 'queued', 43, 'Track', 0)"
    )
    seed.commit()
    seed.close()

    svc = DownloadJobService(db_path=db_path, autostart=False)
    writer = LibraryDB(db_path)
    writer.open()
    assert writer._conn is not None
    writer._conn.execute("BEGIN IMMEDIATE")
    writer._conn.execute(
        "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    try:
        result = svc.cancel()
    finally:
        writer._conn.rollback()
        writer.close()

    assert result["status"] == "deferred"
    assert result["deferred"] is True
    assert svc._cancel_all is True
    assert svc._cancel_all_pending is True
    assert svc.queue_state()["cancelled"] is True

    status = None
    deadline = time.time() + 6
    while time.time() < deadline:
        check = LibraryDB(db_path)
        check.open()
        try:
            status = check._conn.execute(
                "SELECT status FROM download_jobs WHERE track_id = 43"
            ).fetchone()[0]
        finally:
            check.close()
        if status == "cancelled":
            break
    assert status == "cancelled"


def test_deferred_targeted_cancel_does_not_leak_into_fresh_retry(tmp_path):
    """Task 1.1: deferred cancel([42]) must cancel only original job, never a fresh retry."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    music_dir = tmp_path / "music"
    db_path = tmp_path / "library.db"
    expected_out = music_dir / "Artist" / "Album" / "Track 42.flac"

    class LocalTrack:
        id = 42
        name = "Track 42"
        full_name = "Track 42"
        duration = 1
        artists = (type("A", (), {"name": "Artist"})(),)
        album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class LocalTidal:
        class session:
            @staticmethod
            def track(track_id):
                assert track_id == 42
                return LocalTrack()

    class LocalSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music_dir),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class LocalDownload:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(expected_out)

    async def run():
        svc = DownloadJobService(
            db_path=db_path,
            autostart=False,
            dependency_provider=lambda: (LocalSettings, LocalTidal, LocalDownload),
        )
        queue = svc.events.subscribe()
        svc.events.set_event_loop(asyncio.get_running_loop())
        try:
            assert svc.enqueue_download([42], quality="LOSSLESS") == {
                "status": "queued",
                "count": 1,
            }
            initial_queued = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert initial_queued["type"] == "batch_queued"
            orig_job = svc.get_job(1)
            assert orig_job is not None

            writer = LibraryDB(db_path)
            writer.open()
            assert writer._conn is not None
            writer._conn.execute("BEGIN IMMEDIATE")
            writer._conn.execute(
                "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
            try:
                resp = await asyncio.to_thread(svc.cancel, [42])
            finally:
                writer._conn.rollback()
                writer.close()

            assert resp == {
                "status": "deferred",
                "count": 0,
                "active_count": 0,
                "deferred": True,
            }

            first_cancelled = await asyncio.wait_for(queue.get(), timeout=5.0)
            assert first_cancelled["type"] == "cancelled"
            assert first_cancelled["track_id"] == 42

            stored_orig = svc.get_job(orig_job.id)
            assert stored_orig is not None
            assert stored_orig.status.value == "cancelled"
            assert svc.history(limit=10)["downloads"] == []

            # Step 3: enqueue track 42 again; must get a new job ID and complete cleanly.
            assert svc.enqueue_download([42], quality="LOSSLESS") == {
                "status": "queued",
                "count": 1,
            }
            # Drain batch_queued from the fresh enqueue.
            queued_ev = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert queued_ev["type"] == "batch_queued"

            retry_job = svc.claim_next_for_test()
            assert retry_job is not None
            assert retry_job.id != orig_job.id
            assert svc.is_cancelled_for_test(42) is False

            await asyncio.to_thread(svc.execute_job_for_test, retry_job)

            events = []
            while not queue.empty():
                events.append(queue.get_nowait())
        finally:
            svc.stop_worker(join_timeout=2.0)
            svc.events.unsubscribe(queue)

        stored_retry = svc.get_job(retry_job.id)
        assert stored_retry is not None
        assert stored_retry.status.value == "done"
        assert expected_out.is_file()
        history = svc.history(limit=10)["downloads"]
        assert len(history) == 1
        assert history[0]["track_id"] == 42
        assert history[0]["status"] == "done"
        complete_events = [e for e in events if e.get("type") == "complete"]
        assert len(complete_events) == 1
        assert complete_events[0]["job_id"] == retry_job.id
        assert not any(e.get("type") == "cancelled" for e in events)

    asyncio.run(run())


def test_cancelled_in_flight_job_hitting_network_error_marks_cancelled_not_error(tmp_path):
    """Reproduces the race in test_cancel_endpoint_reports_deferred_instead_of_500."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    db_path = tmp_path / "library.db"
    track_entered = threading.Event()
    allow_track_fail = threading.Event()

    class FailingTidal:
        class session:
            @staticmethod
            def track(_track_id):
                track_entered.set()
                assert allow_track_fail.wait(timeout=5.0)
                raise ConnectionError("simulated Tidal network failure")

    class LocalSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "music"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class SlowRetryService(DownloadJobService):
        # Keep the deferred cancel-all retry from racing the worker's error handler;
        # the retry emits only queue_cancelled, so whoever writes the DB row first
        # decides which terminal event the subscriber sees.
        _cancel_retry_base_delay = 60.0

    async def run():
        svc = SlowRetryService(
            db_path=db_path,
            autostart=False,
            dependency_provider=lambda: (LocalSettings, FailingTidal, object),
        )
        queue = svc.events.subscribe()
        svc.events.set_event_loop(asyncio.get_running_loop())
        svc.enqueue_download([1], quality="LOSSLESS")
        svc.start_worker()
        try:
            assert await asyncio.to_thread(track_entered.wait, 5.0)
            writer = LibraryDB(db_path)
            writer.open()
            assert writer._conn is not None
            writer._conn.execute("BEGIN IMMEDIATE")
            writer._conn.execute(
                "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
            try:
                resp = await asyncio.to_thread(svc.cancel)
            finally:
                writer._conn.rollback()
                writer.close()

            assert resp["status"] == "deferred"
            allow_track_fail.set()

            terminal_event = None
            while True:
                ev = await asyncio.wait_for(queue.get(), timeout=5.0)
                if ev.get("type") in {"cancelled", "error", "complete"}:
                    terminal_event = ev
                    break
            assert terminal_event is not None
            assert terminal_event["type"] == "cancelled"
            stored = svc.get_job(1)
            assert stored is not None
            assert stored.status.value == "cancelled"
        finally:
            allow_track_fail.set()
            svc.stop_worker(join_timeout=2.0)
            svc.events.unsubscribe(queue)

    asyncio.run(run())


def test_cancel_empty_track_ids_is_noop_without_cancelling_other_tracks(tmp_path):
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    svc = DownloadJobService(db_path=tmp_path / "empty_cancel.db", autostart=False)
    svc.enqueue_download([51], quality="LOSSLESS")

    events = _run_with_events(svc, lambda: None)
    assert events == []
    res = svc.cancel([])

    assert res == {"status": "cancelled", "count": 0, "active_count": 1}
    assert svc.get_job(1).status.value == "queued"
    assert svc._cancel_all is False
    assert svc._cancel_all_pending is False
    assert svc.is_cancelled_for_test(51) is False
    assert svc._cancelled_job_ids == set()


def test_race_writer_unlocks_while_queued_job_becomes_running(tmp_path):
    """Task 1.2 row 1: queued job claimed before delayed retry still stops at checkpoint."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    retry_entered = threading.Event()
    allow_retry = threading.Event()
    retry_done = threading.Event()

    class GatedRetryService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _cancel_job_ids_in_database(self, target_job_ids, *, req_id=None):
            if req_id is not None:
                retry_entered.set()
                assert allow_retry.wait(timeout=5.0)
                try:
                    return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)
                finally:
                    retry_done.set()
            return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)

    class Track101:
        id = 101
        name = "Track 101"
        full_name = "Track 101"
        duration = 1
        artists = ()
        album = None

    class LocalTidal:
        session = type("Session", (), {"track": staticmethod(lambda _tid: Track101())})()

    class LocalSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "music"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class ForbiddenDownload:
        def __init__(self, **_kwargs):
            raise AssertionError("cancelled running job must not start download")

    db_path = tmp_path / "library.db"
    svc = GatedRetryService(
        db_path=db_path,
        autostart=False,
        dependency_provider=lambda: (LocalSettings, LocalTidal, ForbiddenDownload),
    )
    try:
        svc.enqueue_download([101], quality="LOSSLESS")
        writer = LibraryDB(db_path)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc.cancel([101])
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp["status"] == "deferred"
        assert retry_entered.wait(timeout=5.0)

        job = svc.claim_next_for_test()
        assert job is not None
        assert job.status.value == "running"

        allow_retry.set()
        assert retry_done.wait(timeout=5.0)
        assert svc.is_cancelled_for_test(101) is True

        events = _run_with_events(svc, lambda: svc.execute_job_for_test(job))
        assert svc.get_job(job.id).status.value == "cancelled"
        assert svc.history(limit=10)["downloads"] == []
        assert any(e.get("type") == "cancelled" and e.get("job_id") == job.id for e in events)
        assert not any(e.get("type") == "complete" for e in events)
        assert svc.is_cancelled_for_test(101) is False
        assert svc._cancelled_job_ids == set()
    finally:
        allow_retry.set()
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)


def test_race_original_completes_before_delayed_cancel_then_requeues(tmp_path):
    """Task 1.2 row 2: completed original and requeued job are both untouched by delayed cancel."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    retry_entered = threading.Event()
    allow_retry = threading.Event()
    retry_done = threading.Event()
    music_dir = tmp_path / "music"
    expected_out = music_dir / "Artist" / "Album" / "Track 102.flac"

    class GatedRetryService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _cancel_job_ids_in_database(self, target_job_ids, *, req_id=None):
            if req_id is not None:
                retry_entered.set()
                assert allow_retry.wait(timeout=5.0)
                try:
                    return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)
                finally:
                    retry_done.set()
            return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)

    class Track102:
        id = 102
        name = "Track 102"
        full_name = "Track 102"
        duration = 1
        artists = (type("A", (), {"name": "Artist"})(),)
        album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class LocalTidal:
        session = type("Session", (), {"track": staticmethod(lambda _tid: Track102())})()

    class LocalSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music_dir),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class LocalDownload:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(expected_out)

    db_path = tmp_path / "library.db"
    svc = GatedRetryService(
        db_path=db_path,
        autostart=False,
        dependency_provider=lambda: (LocalSettings, LocalTidal, LocalDownload),
    )
    try:
        svc.enqueue_download([102], quality="LOSSLESS")
        writer = LibraryDB(db_path)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc.cancel([102])
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp["status"] == "deferred"
        assert retry_entered.wait(timeout=5.0)

        job1 = svc.claim_next_for_test()
        assert job1 is not None
        assert svc._finalize_terminal_job(
            job1,
            job_status="done",
            history_status="done",
            progress=100.0,
            finished_at=time.time(),
            quality="LOSSLESS",
        ) is True

        def finish_delayed():
            allow_retry.set()
            assert retry_done.wait(timeout=5.0)

        delayed_events = _run_with_events(svc, finish_delayed)
        assert svc.get_job(job1.id).status.value == "done"
        assert not any(e.get("type") == "cancelled" for e in delayed_events)
        assert svc.is_cancelled_for_test(102) is False
        assert svc._cancelled_job_ids == set()

        assert svc.enqueue_download([102], quality="LOSSLESS") == {"status": "queued", "count": 1}
        job2 = svc.claim_next_for_test()
        assert job2 is not None and job2.id != job1.id
        events2 = _run_with_events(svc, lambda: svc.execute_job_for_test(job2))
        assert svc.get_job(job2.id).status.value == "done"
        assert any(e.get("type") == "complete" and e.get("job_id") == job2.id for e in events2)
        assert not any(e.get("type") == "cancelled" for e in events2)
        assert len(svc.history(limit=10)["downloads"]) == 2
    finally:
        allow_retry.set()
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)


def test_race_overlapping_targeted_cancel_requests(tmp_path):
    """Task 1.2 row 3: overlapping cancels emit one transition and preserve valid sibling intent."""
    import sqlite3

    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    # Part A: two deferred cancels for one queued job produce one cancelled event & clean state.
    cond_a = threading.Condition()
    done_a = {"count": 0}

    class OverlapQueuedService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _retry_deferred_cancel_targets(self, req_id, target_job_ids):
            try:
                return super()._retry_deferred_cancel_targets(req_id, target_job_ids)
            finally:
                with cond_a:
                    done_a["count"] += 1
                    cond_a.notify_all()

    db_a = tmp_path / "overlap_a.db"
    svc_a = OverlapQueuedService(db_path=db_a, autostart=False)
    try:
        svc_a.enqueue_download([103], quality="LOSSLESS")
        writer = LibraryDB(db_a)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            r1 = svc_a.cancel([103])
            r2 = svc_a.cancel([103])
        finally:
            writer._conn.rollback()
            writer.close()

        assert r1["status"] == "deferred" and r2["status"] == "deferred"

        def wait_a():
            with cond_a:
                assert cond_a.wait_for(lambda: done_a["count"] == 2, timeout=5.0)

        events_a = _run_with_events(svc_a, wait_a)
        assert svc_a.get_job(1).status.value == "cancelled"
        assert len([e for e in events_a if e.get("type") == "cancelled"]) == 1
        assert svc_a.is_cancelled_for_test(103) is False
        assert svc_a._cancelled_job_ids == set()
        assert svc_a._pending_cancel_requests == {}
    finally:
        assert svc_a.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_a._retry_threads)

    # Part B: one deferred cancel resolves to in-flight, sibling deferred cancel exhausts;
    # sibling exhaustion must NOT clear the valid in-flight intent.
    cond_b = threading.Condition()
    done_b = {"count": 0}
    req1_succeeded = threading.Event()

    class OverlapRunningService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _cancel_job_ids_in_database(self, target_job_ids, *, req_id=None):
            if req_id == 2:
                assert req1_succeeded.wait(timeout=5.0)
                raise sqlite3.OperationalError("database is locked")
            res = super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)
            if req_id == 1:
                req1_succeeded.set()
            return res

        def _retry_deferred_cancel_targets(self, req_id, target_job_ids):
            try:
                return super()._retry_deferred_cancel_targets(req_id, target_job_ids)
            finally:
                with cond_b:
                    done_b["count"] += 1
                    cond_b.notify_all()

    class Track104:
        id = 104
        name = "Track 104"
        full_name = "Track 104"
        duration = 1
        artists = ()
        album = None

    class LocalTidal:
        session = type("Session", (), {"track": staticmethod(lambda _tid: Track104())})()

    class LocalSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "m_b"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class ForbiddenDownload:
        def __init__(self, **_kwargs):
            raise AssertionError("in-flight cancelled job must not download")

    db_b = tmp_path / "overlap_b.db"
    svc_b = OverlapRunningService(
        db_path=db_b,
        autostart=False,
        dependency_provider=lambda: (LocalSettings, LocalTidal, ForbiddenDownload),
    )
    try:
        svc_b.enqueue_download([104], quality="LOSSLESS")
        job = svc_b.claim_next_for_test()
        writer = LibraryDB(db_b)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            b1 = svc_b.cancel([104])
            b2 = svc_b.cancel([104])
        finally:
            writer._conn.rollback()
            writer.close()

        assert b1["status"] == "deferred" and b2["status"] == "deferred"
        with cond_b:
            assert cond_b.wait_for(lambda: done_b["count"] == 2, timeout=5.0)

        assert svc_b.is_cancelled_for_test(104) is True
        assert svc_b._pending_cancel_requests == {}
        events_b = _run_with_events(svc_b, lambda: svc_b.execute_job_for_test(job))
        assert svc_b.get_job(job.id).status.value == "cancelled"
        assert len([e for e in events_b if e.get("type") == "cancelled"]) == 1
        assert svc_b.is_cancelled_for_test(104) is False
        assert svc_b._cancelled_job_ids == set()
    finally:
        req1_succeeded.set()
        assert svc_b.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_b._retry_threads)


def test_race_different_tracks_targeted_together_leaves_unrelated_intact(tmp_path):
    """Task 1.2 row 4: targeted tracks cancel while unrelated queued/running work completes."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    retry_done = threading.Event()
    music_dir = tmp_path / "music"

    class TrackedService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _retry_deferred_cancel_targets(self, req_id, target_job_ids):
            try:
                return super()._retry_deferred_cancel_targets(req_id, target_job_ids)
            finally:
                retry_done.set()

    class LocalTrack:
        def __init__(self, track_id):
            self.id = track_id
            self.name = f"Track {track_id}"
            self.full_name = f"Track {track_id}"
            self.duration = 1
            self.artists = (type("A", (), {"name": "Artist"})(),)
            self.album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class LocalTidal:
        session = type("Session", (), {"track": staticmethod(lambda tid: LocalTrack(tid))})()

    class LocalSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music_dir),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class LocalDownload:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, *, media, **_kwargs):
            assert media.id in {203, 204}
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(
                music_dir / "Artist" / "Album" / f"Track {media.id}.flac"
            )

    db_path = tmp_path / "library.db"
    svc = TrackedService(
        db_path=db_path,
        autostart=False,
        dependency_provider=lambda: (LocalSettings, LocalTidal, LocalDownload),
    )
    try:
        svc.enqueue_download([202, 204, 201, 203], quality="LOSSLESS")
        j202 = svc.claim_next_for_test()
        j204 = svc.claim_next_for_test()
        assert j202.track_id == 202 and j204.track_id == 204

        writer = LibraryDB(db_path)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc.cancel([201, 202])
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp["status"] == "deferred"
        assert retry_done.wait(timeout=5.0)

        assert svc.job_status_for_track(201)["status"] == "cancelled"
        assert svc.is_cancelled_for_test(202) is True
        assert svc.job_status_for_track(203)["status"] == "queued"
        assert svc.is_cancelled_for_test(204) is False

        svc.execute_job_for_test(j202)
        j203 = svc.claim_next_for_test()
        assert j203 is not None and j203.track_id == 203
        svc.execute_job_for_test(j203)
        svc.execute_job_for_test(j204)

        assert svc.get_job(j202.id).status.value == "cancelled"
        assert svc.get_job(j203.id).status.value == "done"
        assert svc.get_job(j204.id).status.value == "done"
        assert svc._cancelled_job_ids == set()
        assert (music_dir / "Artist" / "Album" / "Track 203.flac").is_file()
        assert (music_dir / "Artist" / "Album" / "Track 204.flac").is_file()
    finally:
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)


def _run_targeted_retry_failure_case(tmp_path: Path, label: str, exc_message: str) -> None:
    import sqlite3

    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    retry_done = threading.Event()

    class FailingRetryService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _cancel_job_ids_in_database(self, target_job_ids, *, req_id=None):
            if req_id is not None:
                raise sqlite3.OperationalError(exc_message)
            return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)

        def _retry_deferred_cancel_targets(self, req_id, target_job_ids):
            try:
                return super()._retry_deferred_cancel_targets(req_id, target_job_ids)
            finally:
                retry_done.set()

    db_path = tmp_path / f"{label}.db"
    svc = FailingRetryService(db_path=db_path, autostart=False)
    try:
        svc.enqueue_download([301], quality="LOSSLESS")
        writer = LibraryDB(db_path)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc.cancel([301])
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp["status"] == "deferred"
        events = _run_with_events(svc, lambda: retry_done.wait(timeout=5.0))
        assert retry_done.is_set()
        assert not any(e.get("type") == "cancelled" for e in events)
        assert svc.is_cancelled_for_test(301) is False
        assert svc._pending_cancel_requests == {}
        assert svc._cancelled_job_ids == set()
        assert svc.get_job(1).status.value == "queued"

        cancel_all_res = svc.cancel()
        assert cancel_all_res == {"status": "cancelled", "count": 1, "active_count": 0}
        assert svc.get_job(1).status.value == "cancelled"
    finally:
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)


def test_race_targeted_retry_exhaustion_and_permanent_error_clean_up(tmp_path):
    """Task 1.2 row 5: exhaustion or permanent error cleans markers and honors Cancel All."""
    _run_targeted_retry_failure_case(tmp_path, "exhaustion", "database is locked")
    _run_targeted_retry_failure_case(tmp_path, "permanent_error", "no such table: download_jobs")


def test_race_deferred_cancel_all_worker_early_ack_and_exhaustion(tmp_path):
    """Task 1.2 row 6: _cancel_all_pending survives early worker ack and clears on success/exhaustion."""
    import sqlite3

    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    class IdleSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "m"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    # Subcase A: worker acknowledges early, then deferred DB cancel succeeds -> pending clears.
    ack_cleared = threading.Event()
    allow_retry = threading.Event()
    retry_done = threading.Event()

    class EarlyAckSuccessService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _acknowledge_cancel_all(self):
            super()._acknowledge_cancel_all()
            if not self._cancel_all:
                ack_cleared.set()

        def _cancel_all_in_database(self, *, expected_generation, is_retry):
            if is_retry:
                assert allow_retry.wait(timeout=5.0)
                try:
                    return super()._cancel_all_in_database(
                        expected_generation=expected_generation, is_retry=True
                    )
                finally:
                    retry_done.set()
            return super()._cancel_all_in_database(
                expected_generation=expected_generation, is_retry=False
            )

    db_a2 = tmp_path / "early_ack_ok2.db"
    svc_a2 = EarlyAckSuccessService(
        db_path=db_a2,
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    svc_a2.recover_on_startup()
    svc_a2.start_worker()
    try:
        writer = LibraryDB(db_a2)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc_a2.cancel()
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp["status"] == "deferred"
        assert ack_cleared.wait(timeout=5.0)
        assert svc_a2._cancel_all is False
        assert svc_a2._cancel_all_pending is True
        assert svc_a2.queue_state()["cancelled"] is True

        allow_retry.set()
        assert retry_done.wait(timeout=5.0)
        assert svc_a2._cancel_all_pending is False
        assert svc_a2.queue_state()["cancelled"] is False
    finally:
        allow_retry.set()
        assert svc_a2.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_a2._retry_threads)

    # Subcase B: worker acknowledges early, then deferred Cancel All exhausts -> pending clears.
    ack_b = threading.Event()
    retry_b_done = threading.Event()

    class EarlyAckExhaustService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _acknowledge_cancel_all(self):
            super()._acknowledge_cancel_all()
            if not self._cancel_all:
                ack_b.set()

        def _cancel_all_in_database(self, *, expected_generation, is_retry):
            if is_retry:
                raise sqlite3.OperationalError("database is locked")
            return super()._cancel_all_in_database(
                expected_generation=expected_generation, is_retry=False
            )

        def _retry_deferred_cancel_all(self, generation):
            try:
                return super()._retry_deferred_cancel_all(generation)
            finally:
                retry_b_done.set()

    db_b = tmp_path / "early_ack_exhaust.db"
    svc_b = EarlyAckExhaustService(
        db_path=db_b,
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    svc_b.recover_on_startup()
    svc_b.start_worker()
    try:
        writer = LibraryDB(db_b)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp_b = svc_b.cancel()
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp_b["status"] == "deferred"
        assert ack_b.wait(timeout=5.0)
        assert retry_b_done.wait(timeout=5.0)
        assert svc_b._cancel_all_pending is False
        assert svc_b._cancel_all is False
        assert svc_b.queue_state()["cancelled"] is False
    finally:
        assert svc_b.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_b._retry_threads)

    # Subcase C: non-lock exception during Cancel All must not leave _cancel_all stuck True,
    # and an older generation finishing must not clear a newer generation's _cancel_all_pending.
    class NonLockCancelAllService(DownloadJobService):
        def _cancel_all_in_database(self, *, expected_generation, is_retry):
            raise sqlite3.OperationalError("disk I/O error")

    svc_c = NonLockCancelAllService(db_path=tmp_path / "non_lock.db", autostart=False)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        svc_c.cancel()
    assert svc_c._cancel_all is False
    assert svc_c._cancel_all_pending is False

    # Stale generation check
    with svc_c._cancel_lock:
        svc_c._cancel_generation = 2
        svc_c._cancel_all_pending = True
    svc_c._retry_deferred_cancel_all(1)
    assert svc_c._cancel_all_pending is True


def test_race_cancel_all_worker_quiesces_during_initial_db_attempt_does_not_resurrect(tmp_path):
    """Worker ack during initial DB call must not resurrect _cancel_all on immediate or deferred paths."""
    import sqlite3

    from tidal_dl.gui.services.download_job_service import DownloadJobService

    class IdleSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "m"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    def _run_case(*, defer_with_lock: bool, db_name: str) -> None:
        quiesced = threading.Event()
        retry_done = threading.Event()

        class EarlyQuiesceService(DownloadJobService):
            _cancel_retry_base_delay = 0.005
            _cancel_retry_max_delay = 0.01

            def _acknowledge_cancel_all(self):
                super()._acknowledge_cancel_all()
                if not self._cancel_all:
                    quiesced.set()

            def _cancel_all_in_database(self, *, expected_generation, is_retry):
                if not is_retry:
                    assert quiesced.wait(timeout=5.0)
                    if defer_with_lock:
                        raise sqlite3.OperationalError("database is locked")
                return super()._cancel_all_in_database(
                    expected_generation=expected_generation, is_retry=is_retry
                )

            def _retry_deferred_cancel_all(self, generation):
                try:
                    return super()._retry_deferred_cancel_all(generation)
                finally:
                    retry_done.set()

        svc = EarlyQuiesceService(
            db_path=tmp_path / db_name,
            autostart=False,
            dependency_provider=lambda: (IdleSettings, object, object),
        )
        svc.recover_on_startup()
        svc.start_worker()
        try:
            resp = svc.cancel()
            assert svc._cancel_all is False
            if defer_with_lock:
                assert resp["status"] == "deferred"
                assert retry_done.wait(timeout=5.0)
            else:
                assert resp["status"] == "cancelled"
            assert svc._cancel_all is False
            assert svc._cancel_all_pending is False
            assert svc.queue_state()["cancelled"] is False
        finally:
            assert svc.stop_worker(join_timeout=2.0) is True
            assert all(not t.is_alive() for t in svc._retry_threads)

    _run_case(defer_with_lock=True, db_name="quiesce_deferred.db")
    _run_case(defer_with_lock=False, db_name="quiesce_immediate.db")


def test_race_superseded_cancel_all_retry_cannot_cancel_new_jobs_or_unpause(tmp_path):
    """Superseded Cancel All retry cannot cancel post-Cancel-B jobs, unpause, or emit stale events."""
    import asyncio

    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    class IdleSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "m"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    # Case 1: Retry A blocked before _cancel_all_in_database while Cancel B + enqueue + pause run.
    allow_retry_a = threading.Event()
    retry_a_started = threading.Event()
    retry_a_done = threading.Event()

    class OverlapService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _retry_deferred_cancel_all(self, generation: int) -> None:
            if generation == 1:
                retry_a_started.set()
                assert allow_retry_a.wait(timeout=5.0)
            try:
                return super()._retry_deferred_cancel_all(generation)
            finally:
                if generation == 1:
                    retry_a_done.set()

    db_path = tmp_path / "overlap.db"
    svc = OverlapService(
        db_path=db_path,
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    events: list[dict] = []

    async def _run_overlap() -> None:
        loop = asyncio.get_running_loop()
        svc.events.set_event_loop(loop)
        queue = svc.events.subscribe()
        try:
            def scenario():
                svc.enqueue_download([1001], quality="LOSSLESS")
                writer = LibraryDB(db_path)
                writer.open()
                writer._conn.execute("BEGIN IMMEDIATE")
                writer._conn.execute(
                    "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                )
                try:
                    resp_a = svc.cancel()
                finally:
                    writer._conn.rollback()
                    writer.close()
                assert resp_a["status"] == "deferred"
                assert retry_a_started.wait(timeout=5.0)

                # Cancel B succeeds -> user queues 1002 & pauses -> old Retry A wakes up.
                resp_b = svc.cancel()
                assert resp_b["status"] == "cancelled"
                svc.pause()
                svc.enqueue_download([1002], quality="LOSSLESS")
                allow_retry_a.set()
                assert retry_a_done.wait(timeout=5.0)

            await asyncio.to_thread(scenario)
            await asyncio.sleep(0.05)
            while not queue.empty():
                events.append(queue.get_nowait())
        finally:
            svc.events.unsubscribe(queue)

    try:
        asyncio.run(_run_overlap())
        assert svc._running.is_set() is False
        assert svc._cancel_all_pending is False
        check_db = LibraryDB(db_path)
        check_db.open()
        try:
            rows = check_db._conn.execute(
                "SELECT track_id, status FROM download_jobs ORDER BY id"
            ).fetchall()
            by_track = {int(r["track_id"]): r["status"] for r in rows}
        finally:
            check_db.close()
        assert by_track[1001] == "cancelled"
        assert by_track[1002] == "queued"
        cancelled_events = [e for e in events if e.get("type") == "queue_cancelled"]
        assert len(cancelled_events) == 1
    finally:
        allow_retry_a.set()
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)

    # Case 2: Retry A already entered DB execution right before Cancel B + enqueue + pause complete.
    db2_path = tmp_path / "cutoff_mid_call.db"
    svc2 = DownloadJobService(
        db_path=db2_path,
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    events2: list[dict] = []

    async def _run_cutoff() -> None:
        loop = asyncio.get_running_loop()
        svc2.events.set_event_loop(loop)
        queue = svc2.events.subscribe()
        try:
            def scenario2():
                svc2.enqueue_download([2001], quality="LOSSLESS")
                writer = LibraryDB(db2_path)
                writer.open()
                writer._conn.execute("BEGIN IMMEDIATE")
                writer._conn.execute(
                    "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                )
                try:
                    with svc2._cancel_lock:
                        svc2._cancel_all = True
                        svc2._cancel_generation += 1
                        gen1 = svc2._cancel_generation
                        svc2._cancel_all_cutoffs[gen1] = 1
                        svc2._cancel_all_pause_gens[gen1] = svc2._pause_generation
                finally:
                    writer._conn.rollback()
                    writer.close()

                # Cancel B advances generation, then user pauses & enqueues 2002 (id > cutoff 1).
                resp_b = svc2.cancel()
                assert resp_b["status"] == "cancelled"
                svc2.pause()
                svc2.enqueue_download([2002], quality="LOSSLESS")

                # Stale Retry A now calls _cancel_all_in_database for gen1.
                res = svc2._cancel_all_in_database(expected_generation=gen1, is_retry=True)
                assert res.get("superseded") is True

            await asyncio.to_thread(scenario2)
            await asyncio.sleep(0.05)
            while not queue.empty():
                events2.append(queue.get_nowait())
        finally:
            svc2.events.unsubscribe(queue)

    try:
        asyncio.run(_run_cutoff())
        assert svc2._running.is_set() is False
        check_db2 = LibraryDB(db2_path)
        check_db2.open()
        try:
            rows2 = check_db2._conn.execute(
                "SELECT track_id, status FROM download_jobs ORDER BY id"
            ).fetchall()
            by_track2 = {int(r["track_id"]): r["status"] for r in rows2}
        finally:
            check_db2.close()
        assert by_track2[2001] == "cancelled"
        assert by_track2[2002] == "queued"
        cancelled_events2 = [e for e in events2 if e.get("type") == "queue_cancelled"]
        assert len(cancelled_events2) == 1
    finally:
        assert svc2.stop_worker(join_timeout=2.0) is True


def test_race_cancel_all_acked_worker_death_does_not_mask_unacked_survivor(tmp_path):
    """An acknowledged worker exiting must not satisfy quiescence for an unacknowledged survivor."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    svc = DownloadJobService(db_path=tmp_path / "worker_death_two.db", autostart=False)
    w2_started = threading.Event()
    w1_acked = threading.Event()
    allow_w1_exit = threading.Event()
    allow_w2_ack = threading.Event()
    w2_acked = threading.Event()

    def w1():
        assert w2_started.wait(timeout=5.0)
        with svc._cancel_lock:
            svc._cancel_acks.add(threading.get_ident())
            svc._release_cancel_all_if_quiesced_locked()
        w1_acked.set()
        assert allow_w1_exit.wait(timeout=5.0)
        svc._on_worker_exit()

    def w2():
        w2_started.set()
        assert allow_w2_ack.wait(timeout=5.0)
        with svc._cancel_lock:
            svc._cancel_acks.add(threading.get_ident())
            svc._release_cancel_all_if_quiesced_locked()
        w2_acked.set()

    t1 = threading.Thread(target=w1, daemon=True)
    t2 = threading.Thread(target=w2, daemon=True)
    with svc._cancel_lock:
        svc._worker_threads = [t1, t2]
        svc._cancel_all = True
        svc._cancel_acks.clear()
    t1.start()
    t2.start()

    assert w1_acked.wait(timeout=5.0)
    assert svc._cancel_all is True
    allow_w1_exit.set()
    t1.join(timeout=5.0)
    assert svc._cancel_all is True  # W2 still hasn't acknowledged!

    allow_w2_ack.set()
    assert w2_acked.wait(timeout=5.0)
    t2.join(timeout=5.0)
    assert svc._cancel_all is False


def test_race_cancel_all_last_worker_death_releases_quiescence(tmp_path):
    """If the last live worker dies mid-Cancel-All without acking, _on_worker_exit clears _cancel_all."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    svc = DownloadJobService(db_path=tmp_path / "worker_death_last.db", autostart=False)
    worker_started = threading.Event()
    allow_exit = threading.Event()

    def last_worker():
        worker_started.set()
        assert allow_exit.wait(timeout=5.0)
        svc._on_worker_exit()

    t = threading.Thread(target=last_worker, daemon=True)
    with svc._cancel_lock:
        svc._worker_threads = [t]
        svc._cancel_all = True
        svc._cancel_acks.clear()
    t.start()
    assert worker_started.wait(timeout=5.0)
    assert svc._cancel_all is True
    allow_exit.set()
    t.join(timeout=5.0)
    assert svc._cancel_all is False


def test_race_upgrade_before_and_after_irrevocable_indexing(tmp_path):
    """Task 1.2 row 7: deferred cancel before INDEXING preserves original; after INDEXING finishes cleanly."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.gui.services.job_models import UpgradeJobInput
    from tidal_dl.helper.library_db import LibraryDB

    # Part A: deferred targeted cancel before INDEXING preserves original.
    dir_a = tmp_path / "upg_before"
    music_a = dir_a / "music"
    old_a = _write_valid_flac(music_a / "Artist" / "Album" / "Original.flac")
    new_a = music_a / "Artist" / "Album" / "Replacement.flac"
    db_a = dir_a / "library.db"
    seed_a = LibraryDB(db_a)
    seed_a.open()
    seed_a.record(
        str(old_a),
        status="tagged",
        isrc="US-TST-00-00706",
        artist="Artist",
        title="Song",
        album="Album",
        fmt="FLAC",
    )
    seed_a.commit()
    seed_a.close()

    retry_done_a = threading.Event()

    class TrackedUpgradeServiceA(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _retry_deferred_cancel_targets(self, req_id, target_job_ids):
            try:
                return super()._retry_deferred_cancel_targets(req_id, target_job_ids)
            finally:
                retry_done_a.set()

    state_a = {"new_path": new_a, "writer": _write_valid_hires_flac, "delivered_quality": "HI_RES_LOSSLESS"}
    svc_a = TrackedUpgradeServiceA(
        db_path=db_a,
        autostart=False,
        upgrade_dependency_provider=_upgrade_provider(music_a, db_a, state_a),
    )
    try:
        svc_a.enqueue_upgrade([UpgradeJobInput(track_id=706, old_path=str(old_a), quality="HI_RES_LOSSLESS")])
        writer = LibraryDB(db_a)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc_a.cancel([706])
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp["status"] == "deferred"
        assert retry_done_a.wait(timeout=5.0)
        assert svc_a.get_job(1).status.value == "cancelled"
        assert old_a.is_file()
        assert not new_a.exists()
    finally:
        assert svc_a.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_a._retry_threads)

    # Part B: deferred targeted cancel scheduled BEFORE INDEXING applies AFTER INDEXING starts ->
    # retires target cleanly and upgrade finishes done without contradictory cancelled events.
    dir_b = tmp_path / "upg_after"
    music_b = dir_b / "music"
    old_b = _write_valid_flac(music_b / "Artist" / "Album" / "Original.flac")
    new_b = music_b / "Artist" / "Album" / "Original_01.flac"
    db_b = dir_b / "library.db"
    seed_b = LibraryDB(db_b)
    seed_b.open()
    seed_b.record(
        str(old_b),
        status="tagged",
        isrc="US-TST-00-00701",
        artist="Artist",
        title="Song",
        album="Album",
        fmt="FLAC",
    )
    seed_b.commit()
    seed_b.close()

    retry_entered_b = threading.Event()
    allow_retry_b = threading.Event()
    retry_done_b = threading.Event()

    class GatedUpgradeServiceB(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _cancel_job_ids_in_database(self, target_job_ids, *, req_id=None):
            if req_id is not None:
                retry_entered_b.set()
                assert allow_retry_b.wait(timeout=5.0)
                try:
                    return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)
                finally:
                    retry_done_b.set()
            return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)

    def on_register_b(_path):
        assert retry_entered_b.wait(timeout=5.0)
        allow_retry_b.set()
        assert retry_done_b.wait(timeout=5.0)

    state_b = {
        "new_path": new_b,
        "writer": _write_valid_hires_flac,
        "delivered_quality": "HI_RES_LOSSLESS",
        "on_register": on_register_b,
    }
    svc_b = GatedUpgradeServiceB(
        db_path=db_b,
        autostart=False,
        upgrade_dependency_provider=_upgrade_provider(music_b, db_b, state_b),
    )
    try:
        svc_b.enqueue_upgrade([UpgradeJobInput(track_id=707, old_path=str(old_b), quality="HI_RES_LOSSLESS")])
        job_b = svc_b.claim_next_for_test()
        writer = LibraryDB(db_b)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp_b = svc_b.cancel([707])
        finally:
            writer._conn.rollback()
            writer.close()
        assert resp_b["status"] == "deferred"
        assert retry_entered_b.wait(timeout=5.0)

        # Simulate crossing into INDEXING right before retry applies, then execute job.
        # Clear in-memory pending only via the retry executing AFTER INDEXING starts:
        # first clear _pending_cancel_requests check? No, on_register runs AFTER INDEXING DB update,
        # and while executing before INDEXING we temporarily simulate delayed retry arriving after INDEXING!
        db_u = svc_b._open_db()
        try:
            assert db_u.update_download_job_if_active(job_b.id, status="indexing", progress=100) is True
        finally:
            db_u.close()

        allow_retry_b.set()
        assert retry_done_b.wait(timeout=5.0)
        assert svc_b.is_cancelled_for_test(707) is False
        assert svc_b._cancelled_job_ids == set()

        # Reset status to running for normal execution through INDEXING -> DONE and verify no cancelled event.
        # This is a test-only state rollback (indexing -> running is not a legal
        # lifecycle transition), so it bypasses the guarded transition helper.
        db_r = svc_b._open_db()
        try:
            db_r.update_download_job(job_b.id, status="running", progress=0)
        finally:
            db_r.close()
        retry_entered_b.set()  # already done for on_register_b
        events_b = _run_with_events(svc_b, lambda: svc_b.execute_job_for_test(job_b))
        assert svc_b.get_job(job_b.id).status.value == "done"
        assert any(e.get("type") == "complete" for e in events_b)
        assert any(e.get("type") == "upgrade_complete" for e in events_b)
        assert not any(e.get("type") == "cancelled" for e in events_b)
    finally:
        allow_retry_b.set()
        assert svc_b.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_b._retry_threads)


def test_race_cancel_after_done_and_deferred_cancel_during_retry_backoff(tmp_path):
    """Task 1.2 row 8: done remains unchanged; deferred cancel wakes retry backoff promptly."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    # Part A: done before delayed cancel resolves -> done unchanged, no cancelled event.
    retry_entered = threading.Event()
    allow_retry = threading.Event()
    retry_done = threading.Event()

    class GatedService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _cancel_job_ids_in_database(self, target_job_ids, *, req_id=None):
            if req_id is not None:
                retry_entered.set()
                assert allow_retry.wait(timeout=5.0)
                try:
                    return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)
                finally:
                    retry_done.set()
            return super()._cancel_job_ids_in_database(target_job_ids, req_id=req_id)

    db_done = tmp_path / "done_race.db"
    svc_done = GatedService(db_path=db_done, autostart=False)
    try:
        svc_done.enqueue_download([810], quality="LOSSLESS")
        job = svc_done.claim_next_for_test()
        writer = LibraryDB(db_done)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp = svc_done.cancel([810])
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp["status"] == "deferred"
        assert retry_entered.wait(timeout=5.0)
        assert svc_done._finalize_terminal_job(
            job, job_status="done", history_status="done", progress=100.0, finished_at=time.time()
        ) is True

        def finish():
            allow_retry.set()
            assert retry_done.wait(timeout=5.0)

        events = _run_with_events(svc_done, finish)
        assert svc_done.get_job(job.id).status.value == "done"
        assert not any(e.get("type") == "cancelled" for e in events)
        assert svc_done.is_cancelled_for_test(810) is False
        assert svc_done._cancelled_job_ids == set()
    finally:
        allow_retry.set()
        assert svc_done.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_done._retry_threads)

    # Part B: deferred targeted cancel during retry backoff wakes promptly without attempt 2.
    music_b = tmp_path / "backoff_music"
    svc_b, calls_b, _, _ = _retry_service(tmp_path, music_b, "deferred_backoff.db")

    async def run_backoff():
        svc_b.events.set_event_loop(asyncio.get_running_loop())
        q = svc_b.events.subscribe()
        try:
            svc_b.enqueue_download([801], quality="LOSSLESS")
            svc_b.start_worker()
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=3.0)
                if ev.get("status") == "retrying":
                    break

            writer = LibraryDB(tmp_path / "deferred_backoff.db")
            writer.open()
            writer._conn.execute("BEGIN IMMEDIATE")
            writer._conn.execute(
                "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
            t0 = time.monotonic()
            try:
                resp_b = await asyncio.to_thread(svc_b.cancel, [801])
            finally:
                writer._conn.rollback()
                writer.close()
            assert resp_b["status"] == "deferred"

            while True:
                ev = await asyncio.wait_for(q.get(), timeout=2.0)
                if ev.get("type") == "cancelled":
                    break
            assert (time.monotonic() - t0) < 1.5
        finally:
            assert svc_b.stop_worker(join_timeout=2.0) is True
            assert all(not t.is_alive() for t in svc_b._retry_threads)
            svc_b.events.unsubscribe(q)

    asyncio.run(run_backoff())
    assert calls_b["n"] == 1
    assert svc_b.job_status_for_track(801)["status"] == "cancelled"
    assert svc_b.is_cancelled_for_test(801) is False
    assert svc_b._cancelled_job_ids == set()


def test_race_initial_cancel_all_respects_cutoff_pause_and_busy_cutoff(tmp_path):
    """Initial Cancel All honors cutoff, concurrent pause(), and fails closed on busy cutoff."""
    import sqlite3

    from tidal_dl.gui.services.download_job_service import (
        CancelTargetBusyError,
        DownloadJobService,
    )
    from tidal_dl.helper.library_db import LibraryDB

    class IdleSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "m"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    # Subcase A: Initial Cancel A blocked right before SQL mutation; Cancel B -> pause() -> enqueue 1002 -> A resumes.
    gate_entered = threading.Event()
    allow_sql = threading.Event()
    first_call = {"seen": False}

    class GatedDB(LibraryDB):
        def cancel_all_queued_download_jobs(self, *, max_job_id=None):
            if not first_call["seen"]:
                first_call["seen"] = True
                gate_entered.set()
                assert allow_sql.wait(timeout=5.0)
            return super().cancel_all_queued_download_jobs(max_job_id=max_job_id)

    class GatedInitialService(DownloadJobService):
        def _open_db(self):
            db = GatedDB(self._db_path)
            db.open()
            return db

    db_a = tmp_path / "initial_cutoff.db"
    svc_a = GatedInitialService(
        db_path=db_a,
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    events_a: list[dict] = []

    async def _run_subcase_a() -> None:
        loop = asyncio.get_running_loop()
        svc_a.events.set_event_loop(loop)
        queue = svc_a.events.subscribe()
        try:
            def _drive():
                svc_a.enqueue_download([1001], quality="LOSSLESS")
                box_a = {}
                t_a = threading.Thread(
                    target=lambda: box_a.setdefault("res", svc_a.cancel()),
                    daemon=True,
                )
                t_a.start()
                assert gate_entered.wait(timeout=5.0)

                resp_b = svc_a.cancel()
                assert resp_b["status"] == "cancelled"
                svc_a.pause()
                svc_a.enqueue_download([1002], quality="LOSSLESS")

                allow_sql.set()
                t_a.join(timeout=5.0)

            await asyncio.to_thread(_drive)
            await asyncio.sleep(0.05)
            while not queue.empty():
                events_a.append(queue.get_nowait())
        finally:
            svc_a.events.unsubscribe(queue)

    try:
        asyncio.run(_run_subcase_a())
        assert svc_a._running.is_set() is False
        check_a = LibraryDB(db_a)
        check_a.open()
        try:
            rows = check_a._conn.execute(
                "SELECT track_id, status FROM download_jobs ORDER BY id"
            ).fetchall()
            by_track = {int(r["track_id"]): r["status"] for r in rows}
        finally:
            check_a.close()
        assert by_track[1001] == "cancelled"
        assert by_track[1002] == "queued"
        assert len([e for e in events_a if e.get("type") == "queue_cancelled"]) == 1
    finally:
        allow_sql.set()
        assert svc_a.stop_worker(join_timeout=2.0) is True

    # Subcase B: Concurrent pause() during initial Cancel All must not be overwritten.
    gate_b = threading.Event()
    allow_b = threading.Event()
    seen_b = {"flag": False}

    class GatedPauseDB(LibraryDB):
        def cancel_all_queued_download_jobs(self, *, max_job_id=None):
            if not seen_b["flag"]:
                seen_b["flag"] = True
                gate_b.set()
                assert allow_b.wait(timeout=5.0)
            return super().cancel_all_queued_download_jobs(max_job_id=max_job_id)

    class GatedPauseService(DownloadJobService):
        def _open_db(self):
            db = GatedPauseDB(self._db_path)
            db.open()
            return db

    svc_b = GatedPauseService(
        db_path=tmp_path / "initial_pause.db",
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    try:
        svc_b.enqueue_download([2001], quality="LOSSLESS")
        t_b = threading.Thread(target=svc_b.cancel, daemon=True)
        t_b.start()
        assert gate_b.wait(timeout=5.0)
        svc_b.pause()
        allow_b.set()
        t_b.join(timeout=5.0)
        assert svc_b._running.is_set() is False
    finally:
        allow_b.set()
        assert svc_b.stop_worker(join_timeout=2.0) is True

    # Subcase C: Busy error during max_download_job_id() raises CancelTargetBusyError and stays clean.
    class BusyCutoffDB(LibraryDB):
        def max_download_job_id(self, *, busy_timeout_ms: int = 100) -> int:
            raise sqlite3.OperationalError("database is locked")

    class BusyCutoffService(DownloadJobService):
        def _open_db(self):
            db = BusyCutoffDB(self._db_path)
            db.open()
            return db

    db_c = tmp_path / "busy_cutoff.db"
    svc_c = BusyCutoffService(
        db_path=db_c,
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    try:
        svc_c.enqueue_download([3001], quality="LOSSLESS")
        with pytest.raises(CancelTargetBusyError):
            svc_c.cancel()
        assert svc_c._cancel_all is False
        assert svc_c._cancel_all_pending is False
        assert svc_c._cancel_all_cutoff is None
        assert svc_c.job_status_for_track(3001)["status"] == "queued"
    finally:
        assert svc_c.stop_worker(join_timeout=2.0) is True


def test_race_deferred_cancel_all_live_worker_respects_cutoff(tmp_path):
    """Live autostart workers honor the deferred cancel-all cutoff for freshly enqueued jobs."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    music = tmp_path / "music_cutoff_worker"
    db_path = tmp_path / "live_worker_cutoff.db"

    class _Track:
        id = 3001
        name = "Fresh Track"
        full_name = "Fresh Track"
        duration = 10
        artists = (type("A", (), {"name": "Artist"})(),)
        album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class _Tidal:
        class session:
            @staticmethod
            def track(_track_id):
                return _Track()

    class _Settings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class _Download:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(
                music / "Artist" / "Album" / "Fresh Track.flac"
            )

    ack_cleared = threading.Event()
    allow_retry = threading.Event()
    retry_done = threading.Event()

    class LiveCutoffService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _acknowledge_cancel_all(self):
            super()._acknowledge_cancel_all()
            if not self._cancel_all:
                ack_cleared.set()

        def _retry_deferred_cancel_all(self, generation: int) -> None:
            try:
                assert allow_retry.wait(timeout=5.0)
                super()._retry_deferred_cancel_all(generation)
            finally:
                retry_done.set()

    svc = LiveCutoffService(
        db_path=db_path,
        autostart=True,
        dependency_provider=lambda: (_Settings, _Tidal, _Download),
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
        assert ack_cleared.wait(timeout=5.0)
        assert svc._cancel_all is False
        assert svc._cancel_all_pending is True
        assert svc._cancel_all_cutoff == 0

        # Enqueue fresh job BEFORE Retry A executes; real live worker must run and finish it.
        svc.enqueue_download([3001], quality="LOSSLESS")
        deadline = time.monotonic() + 5.0
        status = None
        while time.monotonic() < deadline:
            info = svc.job_status_for_track(3001)
            status = info["status"] if info else None
            if status == "done":
                break
            time.sleep(0.02)
        assert status == "done"

        allow_retry.set()
        assert retry_done.wait(timeout=5.0)
        assert svc._cancel_all_pending is False
        assert svc._cancel_all_cutoff is None
        assert svc.job_status_for_track(3001)["status"] == "done"
    finally:
        allow_retry.set()
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)


def test_race_overlapping_permanent_error_does_not_orphan_pending_cancel(tmp_path):
    """Overlapping permanent DB error on Cancel B must clear Cancel A's pending ownership cleanly."""
    import sqlite3

    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    allow_retry_a = threading.Event()
    retry_a_done = threading.Event()
    db_path = tmp_path / "orphan_pending.db"

    class _OverlappingErrorDB(LibraryDB):
        fail_non_lock = False

        def cancel_all_queued_download_jobs(self, *, max_job_id=None):
            if _OverlappingErrorDB.fail_non_lock:
                raise sqlite3.OperationalError("disk I/O error")
            return super().cancel_all_queued_download_jobs(max_job_id=max_job_id)

    class OverlappingService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _open_db(self):
            db = _OverlappingErrorDB(self._db_path)
            db.open()
            return db

        def _retry_deferred_cancel_all(self, generation: int) -> None:
            try:
                assert allow_retry_a.wait(timeout=5.0)
                super()._retry_deferred_cancel_all(generation)
            finally:
                retry_a_done.set()

    svc = OverlappingService(db_path=db_path, autostart=False)
    try:
        writer = LibraryDB(db_path)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp_a = svc.cancel()
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp_a["status"] == "deferred"
        assert svc._cancel_all_pending is True

        # Cancel B supersedes A and hits permanent disk I/O error.
        _OverlappingErrorDB.fail_non_lock = True
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            svc.cancel()

        allow_retry_a.set()
        assert retry_a_done.wait(timeout=5.0)

        assert svc._cancel_all is False
        assert svc._cancel_all_pending is False
        assert svc._cancel_all_pending_generation is None
        assert svc._cancel_all_cutoff is None
        assert svc._cancel_all_cutoffs == {}
        assert svc._cancel_all_pause_gens == {}
        svc.enqueue_download([9901], quality="LOSSLESS")
        fresh_job = svc.get_job(1)
        assert fresh_job is not None
        assert svc._is_cancel_requested(fresh_job) is False
    finally:
        allow_retry_a.set()
        assert svc.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc._retry_threads)


def test_race_cancel_all_simultaneous_worker_deaths_release_quiescence(tmp_path):
    """Simultaneous worker exits while Cancel All is active must release quiescence every time."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    svc = DownloadJobService(db_path=tmp_path / "worker_death_simultaneous.db", autostart=False)
    for round_idx in range(10):
        barrier = threading.Barrier(2)
        both_exiting = threading.Event()
        hold_threads = threading.Event()
        exited = {"count": 0}
        exited_lock = threading.Lock()

        def worker(
            _barrier=barrier,
            _exited_lock=exited_lock,
            _exited=exited,
            _both_exiting=both_exiting,
            _hold_threads=hold_threads,
        ):
            _barrier.wait(timeout=5.0)
            svc._on_worker_exit()
            with _exited_lock:
                _exited["count"] += 1
                if _exited["count"] == 2:
                    _both_exiting.set()
            assert _hold_threads.wait(timeout=5.0)

        t1 = threading.Thread(target=worker, daemon=True)
        t2 = threading.Thread(target=worker, daemon=True)
        with svc._cancel_lock:
            svc._exiting_worker_tids.clear()
            svc._worker_threads = [t1, t2]
            svc._cancel_all = True
            svc._cancel_all_cutoff = 10 + round_idx
            svc._cancel_acks.clear()
        t1.start()
        t2.start()
        assert both_exiting.wait(timeout=5.0)
        try:
            assert svc._cancel_all is False
            assert svc._cancel_acks == set()
            assert svc._cancel_all_cutoff is None
        finally:
            hold_threads.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)


def test_race_overlapping_cutoff_reads_cannot_reverse_cancel_order(tmp_path):
    """Overlapping cutoff reads cannot reverse generation order or drop valid pending intent."""
    import sqlite3

    from tidal_dl.gui.services.download_job_service import (
        CancelTargetBusyError,
        DownloadJobService,
    )
    from tidal_dl.helper.library_db import LibraryDB

    class IdleSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "m"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    # Subcase A: Cancel A stalls right after max_download_job_id(); Cancel B reads higher cutoff & defers.
    cutoff_a_done = threading.Event()
    allow_a_resume = threading.Event()
    retry_b_entered = threading.Event()
    allow_retry_b = threading.Event()
    retry_b_done = threading.Event()
    calls = {"n": 0}

    class StalledCutoffDB(LibraryDB):
        def max_download_job_id(self, *, busy_timeout_ms: int = 100) -> int:
            res = super().max_download_job_id(busy_timeout_ms=busy_timeout_ms)
            calls["n"] += 1
            if calls["n"] == 1:
                cutoff_a_done.set()
                assert allow_a_resume.wait(timeout=5.0)
            return res

    class OverlappingCutoffService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _open_db(self):
            db = StalledCutoffDB(self._db_path)
            db.open()
            return db

        def _retry_deferred_cancel_all(self, generation: int) -> None:
            retry_b_entered.set()
            try:
                assert allow_retry_b.wait(timeout=5.0)
                super()._retry_deferred_cancel_all(generation)
            finally:
                retry_b_done.set()

    db_a = tmp_path / "reverse_order.db"
    svc_a = OverlappingCutoffService(
        db_path=db_a,
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    try:
        svc_a.enqueue_download([5001], quality="LOSSLESS")
        res_a: dict[str, dict] = {}
        t_a = threading.Thread(
            target=lambda: res_a.setdefault("val", svc_a.cancel()),
            daemon=True,
        )
        t_a.start()
        assert cutoff_a_done.wait(timeout=5.0)

        svc_a.enqueue_download([5002], quality="LOSSLESS")
        writer = LibraryDB(db_a)
        writer.open()
        writer._conn.execute("BEGIN IMMEDIATE")
        writer._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp_b = svc_a.cancel()
        finally:
            writer._conn.rollback()
            writer.close()

        assert resp_b["status"] == "deferred"
        assert retry_b_entered.wait(timeout=5.0)
        svc_a.pause()

        allow_a_resume.set()
        t_a.join(timeout=5.0)
        assert res_a["val"].get("superseded") is True

        allow_retry_b.set()
        assert retry_b_done.wait(timeout=5.0)

        assert svc_a.job_status_for_track(5001)["status"] == "cancelled"
        assert svc_a.job_status_for_track(5002)["status"] == "cancelled"
        assert svc_a._running.is_set() is False
        assert svc_a._cancel_all_pending is False
        assert svc_a._cancel_all_cutoffs == {}
        assert svc_a._cancel_all is False
        assert svc_a._cancel_all_cutoff is None
        assert svc_a.queue_state()["cancelled"] is False
    finally:
        allow_a_resume.set()
        allow_retry_b.set()
        assert svc_a.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_a._retry_threads)

    # Subcase B: A failed newer cutoff lookup must preserve existing pending cancellation intent.
    allow_retry_1 = threading.Event()
    retry_1_done = threading.Event()

    class FailSecondCutoffDB(LibraryDB):
        fail_cutoff = False

        def max_download_job_id(self, *, busy_timeout_ms: int = 100) -> int:
            if FailSecondCutoffDB.fail_cutoff:
                raise sqlite3.OperationalError("database is locked")
            return super().max_download_job_id(busy_timeout_ms=busy_timeout_ms)

    class PreservePendingService(DownloadJobService):
        _cancel_retry_base_delay = 0.005
        _cancel_retry_max_delay = 0.01

        def _open_db(self):
            db = FailSecondCutoffDB(self._db_path)
            db.open()
            return db

        def _retry_deferred_cancel_all(self, generation: int) -> None:
            try:
                assert allow_retry_1.wait(timeout=5.0)
                super()._retry_deferred_cancel_all(generation)
            finally:
                retry_1_done.set()

    db_b = tmp_path / "preserve_pending.db"
    svc_b = PreservePendingService(
        db_path=db_b,
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    try:
        svc_b.enqueue_download([5101], quality="LOSSLESS")
        writer_b = LibraryDB(db_b)
        writer_b.open()
        writer_b._conn.execute("BEGIN IMMEDIATE")
        writer_b._conn.execute(
            "INSERT INTO library_meta (key, value) VALUES ('held', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        try:
            resp_1 = svc_b.cancel()
        finally:
            writer_b.rollback() if hasattr(writer_b, "rollback") else writer_b._conn.rollback()
            writer_b.close()

        assert resp_1["status"] == "deferred"
        assert svc_b._cancel_all_pending is True
        assert svc_b._cancel_all_cutoff == 1

        FailSecondCutoffDB.fail_cutoff = True
        with pytest.raises(CancelTargetBusyError):
            svc_b.cancel()

        assert svc_b._cancel_all_pending is True
        assert svc_b._cancel_all_cutoff == 1
        assert svc_b._cancel_generation == 1

        allow_retry_1.set()
        assert retry_1_done.wait(timeout=5.0)
        assert svc_b.job_status_for_track(5101)["status"] == "cancelled"
        assert svc_b._cancel_all_pending is False
        assert svc_b._cancel_all_cutoffs == {}
        with svc_b._cancel_lock:
            svc_b._release_cancel_all_if_quiesced_locked()
        assert svc_b._cancel_all is False
        assert svc_b._cancel_all_cutoff is None
    finally:
        allow_retry_1.set()
        assert svc_b.stop_worker(join_timeout=2.0) is True
        assert all(not t.is_alive() for t in svc_b._retry_threads)


def test_race_early_ack_during_initial_db_call_blocks_covered_job_provider_call(tmp_path):
    """Covered queued job must never hit the provider if workers ack while initial DB cancel is still open."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    music = tmp_path / "music_early_ack_provider"
    db_path = tmp_path / "early_ack_provider.db"
    provider_calls: list[int] = []

    class _Track:
        def __init__(self, track_id: int, title: str):
            self.id = track_id
            self.name = title
            self.full_name = title
            self.duration = 10
            self.artists = (type("A", (), {"name": "Artist"})(),)
            self.album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class _Tidal:
        class session:
            @staticmethod
            def track(track_id):
                return _Track(int(track_id), f"Track {track_id}")

    class _Settings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(music),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    class _Download:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, *, media, **_kwargs):
            provider_calls.append(int(media.id))
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(
                music / "Artist" / "Album" / f"{media.name}.flac"
            )

    sql_gate_entered = threading.Event()
    allow_sql = threading.Event()
    ack_cleared = threading.Event()
    gated_sql_once = {"seen": False}

    class GatedCancelDB(LibraryDB):
        def cancel_all_queued_download_jobs(self, *, max_job_id=None):
            if not gated_sql_once["seen"]:
                gated_sql_once["seen"] = True
                sql_gate_entered.set()
                assert allow_sql.wait(timeout=5.0)
            return super().cancel_all_queued_download_jobs(max_job_id=max_job_id)

    class EarlyAckCoveredService(DownloadJobService):
        def _open_db(self):
            db = GatedCancelDB(self._db_path)
            db.open()
            return db

        def _acknowledge_cancel_all(self):
            super()._acknowledge_cancel_all()
            if not self._cancel_all:
                ack_cleared.set()

    svc = EarlyAckCoveredService(
        db_path=db_path,
        autostart=False,
        dependency_provider=lambda: (_Settings, _Tidal, _Download),
    )
    try:
        svc.recover_on_startup()
        svc.pause()
        svc.enqueue_download([6001], quality="LOSSLESS")
        svc.start_worker()

        t_cancel = threading.Thread(target=svc.cancel, daemon=True)
        t_cancel.start()
        assert sql_gate_entered.wait(timeout=5.0)

        svc.resume()
        assert ack_cleared.wait(timeout=5.0)
        assert svc._cancel_all is False
        assert svc._cancel_all_pending is False
        assert svc._cancel_all_cutoff == 1

        # Wait for live worker to process covered job 6001 BEFORE initial DB write completes.
        deadline = time.monotonic() + 5.0
        status_6001 = None
        while time.monotonic() < deadline:
            info = svc.job_status_for_track(6001)
            status_6001 = info["status"] if info else None
            if status_6001 == "cancelled":
                break
            time.sleep(0.02)
        assert status_6001 == "cancelled"
        assert provider_calls == []

        # Enqueue fresh job 6002 (id > cutoff 1) BEFORE initial DB write completes; must download.
        svc.enqueue_download([6002], quality="LOSSLESS")
        deadline2 = time.monotonic() + 5.0
        status_6002 = None
        while time.monotonic() < deadline2:
            info2 = svc.job_status_for_track(6002)
            status_6002 = info2["status"] if info2 else None
            if status_6002 == "done":
                break
            time.sleep(0.02)
        assert status_6002 == "done"

        allow_sql.set()
        t_cancel.join(timeout=5.0)

        assert provider_calls == [6002]
        assert svc.job_status_for_track(6001)["status"] == "cancelled"
        assert svc.job_status_for_track(6002)["status"] == "done"
        assert svc._cancel_all is False
        assert svc._cancel_all_pending is False
        assert svc._cancel_all_cutoff is None
        assert svc._cancel_all_cutoffs == {}
    finally:
        allow_sql.set()
        assert svc.stop_worker(join_timeout=2.0) is True


def test_worker_error_handler_ignores_stale_snapshot_when_refresh_fails(tmp_path):
    """J1: an unreadable DB status must not drive the cancel decision; error marking must run."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService
    from tidal_dl.gui.services.job_models import UpgradeJobInput

    class StaleSnapshotService(DownloadJobService):
        def _safe_get_job(self, job_id):
            return None

        def _execute_job(self, job):
            db = self._open_db()
            try:
                assert db.update_download_job_if_active(
                    job.id, status="indexing", progress=100
                )
            finally:
                db.close()
            with self._cancel_lock:
                self._in_flight_cancelled_job_ids.add(job.id)
            raise RuntimeError("boom after indexing")

    svc = StaleSnapshotService(db_path=tmp_path / "stale.db", autostart=False)
    try:
        svc.enqueue_upgrade(
            [
                UpgradeJobInput(
                    track_id=9,
                    old_path=str(tmp_path / "x.flac"),
                    quality="HI_RES_LOSSLESS",
                )
            ]
        )
        svc.start_worker()
        deadline = time.monotonic() + 5.0
        stored = None
        while time.monotonic() < deadline:
            stored = svc.get_job(1)
            if stored is not None and stored.status.value == "error":
                break
            time.sleep(0.02)
        assert stored is not None
        assert stored.status.value == "error"
        assert stored.error == "boom after indexing"
    finally:
        assert svc.stop_worker(join_timeout=2.0) is True


@pytest.mark.parametrize("mode", ["refused", "raises"])
def test_worker_error_handler_falls_through_when_cancel_fails(tmp_path, mode):
    """J1: a refused or raising cancel must still mark the job error."""
    from tidal_dl.gui.services.download_job_service import DownloadJobService

    class CancelFailsService(DownloadJobService):
        def _execute_job(self, job):
            with self._cancel_lock:
                self._in_flight_cancelled_job_ids.add(job.id)
            raise RuntimeError("boom")

        def _mark_cancelled(self, job):
            if mode == "raises":
                raise RuntimeError("cancel write failed")
            return False

    svc = CancelFailsService(db_path=tmp_path / f"{mode}.db", autostart=False)
    try:
        svc.enqueue_download([11], quality="LOSSLESS")
        svc.start_worker()
        deadline = time.monotonic() + 5.0
        stored = None
        while time.monotonic() < deadline:
            stored = svc.get_job(1)
            if stored is not None and stored.status.value == "error":
                break
            time.sleep(0.02)
        assert stored is not None
        assert stored.status.value == "error"
    finally:
        assert svc.stop_worker(join_timeout=2.0) is True


def test_cancel_all_with_no_live_workers_releases_cancel_all(tmp_path):
    """J3: cancel-all on an autostart=False service leaves no CANCELLING state."""
    from tidal_dl.gui.services.download_job_service import CancelAllState, DownloadJobService

    svc = DownloadJobService(db_path=tmp_path / "no_workers.db", autostart=False)
    svc.enqueue_download([21], quality="LOSSLESS")
    result = svc.cancel()
    assert result["status"] == "cancelled"
    with svc._cancel_lock:
        assert svc._cancel_all_state_locked() is CancelAllState.IDLE
    assert svc._cancel_all is False
    assert svc._cancel_all_cutoff is None
    assert svc.queue_state()["cancelled"] is False


def test_pause_releases_cancel_all_when_queue_quiesces(tmp_path):
    """J2: pausing during cancel-all must not leave CANCELLING with cutoff retained."""
    from tidal_dl.gui.services.download_job_service import CancelAllState, DownloadJobService
    from tidal_dl.helper.library_db import LibraryDB

    class IdleSettings:
        data = type(
            "Data",
            (),
            {
                "download_base_path": str(tmp_path / "m"),
                "skip_existing": False,
                "format_track": "{track_title}",
                "quality_audio": "LOSSLESS",
                "download_delay": False,
                "downloads_concurrent_max": 1,
            },
        )()

    gate_entered = threading.Event()
    allow_sql = threading.Event()
    first_call = {"seen": False}

    class GatedDB(LibraryDB):
        def cancel_all_queued_download_jobs(self, *, max_job_id=None):
            if not first_call["seen"]:
                first_call["seen"] = True
                gate_entered.set()
                assert allow_sql.wait(timeout=5.0)
            return super().cancel_all_queued_download_jobs(max_job_id=max_job_id)

    class GatedService(DownloadJobService):
        def _open_db(self):
            db = GatedDB(self._db_path)
            db.open()
            return db

    svc = GatedService(
        db_path=tmp_path / "pause_release.db",
        autostart=False,
        dependency_provider=lambda: (IdleSettings, object, object),
    )
    svc.recover_on_startup()
    svc.start_worker()
    try:
        svc.pause()
        svc.enqueue_download([31], quality="LOSSLESS")
        box: dict[str, dict] = {}
        cancel_thread = threading.Thread(
            target=lambda: box.setdefault("result", svc.cancel()), daemon=True
        )
        cancel_thread.start()
        assert gate_entered.wait(timeout=5.0)
        svc.pause()
        allow_sql.set()
        cancel_thread.join(timeout=5.0)

        assert box["result"]["status"] == "cancelled"
        assert svc._running.is_set() is False
        with svc._cancel_lock:
            assert svc._cancel_all_state_locked() is CancelAllState.IDLE
        assert svc._cancel_all is False
        assert svc._cancel_all_cutoff is None
        assert svc.queue_state()["cancelled"] is False
        assert svc.job_status_for_track(31)["status"] == "cancelled"
    finally:
        allow_sql.set()
        assert svc.stop_worker(join_timeout=2.0) is True


def test_deferred_targeted_cancel_retry_honors_max_attempts(tmp_path):
    """Minor: deferred targeted cancel retries use _cancel_retry_max_attempts, not a literal."""
    import sqlite3

    from tidal_dl.gui.services.download_job_service import DownloadJobService

    calls: list[list[int]] = []

    class CountingService(DownloadJobService):
        _cancel_retry_base_delay = 0.001
        _cancel_retry_max_delay = 0.002
        _cancel_retry_max_attempts = 2

        def _cancel_job_ids_in_database(self, target_job_ids, *, req_id=None):
            calls.append(list(target_job_ids))
            raise sqlite3.OperationalError("database is locked")

    svc = CountingService(db_path=tmp_path / "retry_cap.db", autostart=False)
    with svc._cancel_lock:
        req_id = svc._record_pending_request_locked([(1, 42)])
    svc._retry_deferred_cancel_targets(req_id, [1])
    assert len(calls) == 2
    with svc._cancel_lock:
        assert req_id not in svc._pending_cancel_requests


def test_mark_cancelled_does_not_rebroadcast_already_cancelled(tmp_path):
    """Minor: _mark_cancelled broadcasts a cancelled event only when it commits the cancel."""
    service = _service(tmp_path)
    service.enqueue_download([1])
    job = service.claim_next_for_test()
    service.cancel()
    events: list[dict] = []
    service.events.broadcast = events.append

    assert service._mark_cancelled(job) is True
    assert events == []

    service.enqueue_download([2])
    active_job = service.claim_next_for_test()
    events.clear()
    assert service._mark_cancelled(active_job) is True
    assert [event["type"] for event in events] == ["cancelled"]
    assert service._mark_cancelled(active_job) is True
    assert [event["type"] for event in events] == ["cancelled"]
