"""Reproduce SQLite writer-lock deaths between library grouping and the worker."""

from __future__ import annotations

import sqlite3
import threading
import wave
from pathlib import Path
from types import SimpleNamespace

from tidal_dl.gui.services.download_job_service import DownloadJobService
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.model.downloader import DownloadOutcome


def _seed_compatible_albums(db: LibraryDB, *, count: int = 3) -> None:
    suffixes = ("", " (Live)", " (Deluxe)", " (Remastered)")
    for index in range(count):
        album = "Album" + suffixes[index]
        prefix = chr(ord("a") + index)
        for track in range(1, 5):
            db.record(
                f"/music/{prefix}{track}.flac",
                status="tagged",
                artist="Artist",
                album_artist="Artist",
                title=f"Song {track}",
                album=album,
                duration=180 + track,
                isrc=f"USAAA20{track:05d}",
                track_number=track,
                track_total=10,
                disc_number=1,
                disc_total=1,
                art_available=False,
            )
    db.commit()


def _write_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(44100)
        audio.writeframes(b"\x00\x00" * 100)


def _claim_with_short_busy(db_path: Path):
    db = LibraryDB(db_path)
    db.open()
    assert db._conn is not None
    db._conn.execute("PRAGMA busy_timeout=50")
    try:
        return db.claim_next_download_job()
    finally:
        db.close()


def _download_fakes(output_path: Path):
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
            download_base_path=str(output_path.parent),
            skip_existing=True,
            format_track="{track_title}",
            quality_audio="LOSSLESS",
        )

    class FakeDownload:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **kwargs):
            pass

        def item(self, **kwargs):
            return DownloadOutcome.DOWNLOADED, output_path

    return FakeSettings, FakeTidal, FakeDownload


def test_worker_begin_immediate_survives_overlapping_album_card_write(tmp_path, monkeypatch):
    """A full regroup must not hold the writer lock across remaining pair assessments.

    Mac gate: worker died at BEGIN IMMEDIATE while library API grouping wrote.
    The second assess_pair is the overlapping CPU window after the first persist.
    """
    from tidal_dl.helper import album_grouping
    from tidal_dl.helper.release_gallery import ReleaseGallery

    db_path = tmp_path / "library.db"
    db = LibraryDB(db_path)
    db.open()
    _seed_compatible_albums(db, count=3)
    job_id = db.create_download_job_if_not_active(kind="download", track_id=123)
    db.close()
    assert job_id is not None

    second_assess_started = threading.Event()
    claim_finished = threading.Event()
    claim_result: dict[str, object] = {}
    assess_calls = 0
    real_assess = album_grouping.assess_pair

    def hooked_assess(*args, **kwargs):
        nonlocal assess_calls
        assess_calls += 1
        result = real_assess(*args, **kwargs)
        if assess_calls == 2:
            second_assess_started.set()
            assert claim_finished.wait(timeout=5)
        return result

    monkeypatch.setattr(album_grouping, "assess_pair", hooked_assess)

    def claim_while_grouping() -> None:
        assert second_assess_started.wait(timeout=5)
        try:
            claim_result["row"] = _claim_with_short_busy(db_path)
        except sqlite3.OperationalError as exc:
            claim_result["error"] = exc
        finally:
            claim_finished.set()

    claimer = threading.Thread(target=claim_while_grouping)
    claimer.start()
    grouping_db = LibraryDB(db_path)
    grouping_db.open()
    try:
        cards = ReleaseGallery(grouping_db).regroup()
    finally:
        grouping_db.close()
        if not claim_finished.is_set():
            claim_finished.set()
        claimer.join(timeout=5)

    assert assess_calls >= 2
    assert "error" not in claim_result, repr(claim_result.get("error"))
    claimed = claim_result.get("row")
    assert isinstance(claimed, dict)
    assert claimed["id"] == job_id
    assert claimed["status"] == "running"
    assert len(cards) >= 1

    output = tmp_path / "music" / "Song.wav"
    _write_wav(output)
    service = DownloadJobService(db_path=db_path, autostart=False)
    fakes = _download_fakes(output)
    job_mod = __import__(
        "tidal_dl.gui.services.download_job_service", fromlist=["Settings"]
    )
    monkeypatch.setattr(job_mod, "Settings", fakes[0])
    monkeypatch.setattr(job_mod, "Tidal", fakes[1])
    monkeypatch.setattr(job_mod, "Download", fakes[2])
    from tidal_dl.gui.services.job_models import DownloadJob

    service.execute_job_for_test(DownloadJob.from_row(claimed))
    stored = service.get_job(job_id)
    assert stored is not None
    assert stored.status.value == "done"


def test_scan_metadata_io_does_not_block_worker_begin_immediate(tmp_path):
    """Post-download indexing must not hold the writer lock while reading tags."""
    from tidal_dl.gui.services.download_job_service import scan_new_downloads
    from tidal_dl.helper.library_scanner import read_metadata

    library_dir = tmp_path / "music"
    first = library_dir / "a.wav"
    second = library_dir / "b.wav"
    _write_wav(first)
    _write_wav(second)

    db_path = tmp_path / "library.db"
    db = LibraryDB(db_path)
    db.open()
    job_id = db.create_download_job_if_not_active(kind="download", track_id=321)
    db.close()
    assert job_id is not None

    second_read_started = threading.Event()
    claim_finished = threading.Event()
    claim_result: dict[str, object] = {}
    reads = 0

    def hooked_read(path, roots):
        nonlocal reads
        result = read_metadata(path, roots)
        reads += 1
        if reads == 2:
            second_read_started.set()
            assert claim_finished.wait(timeout=5)
        return result

    def claim_while_scanning() -> None:
        assert second_read_started.wait(timeout=5)
        try:
            claim_result["row"] = _claim_with_short_busy(db_path)
        except sqlite3.OperationalError as exc:
            claim_result["error"] = exc
        finally:
            claim_finished.set()

    claimer = threading.Thread(target=claim_while_scanning)
    claimer.start()
    scan_db = LibraryDB(db_path)
    scan_db.open()
    try:
        scan_new_downloads(
            scan_db,
            SimpleNamespace(data=SimpleNamespace(download_base_path=str(library_dir))),
            metadata_reader=hooked_read,
        )
    finally:
        scan_db.close()
        if not claim_finished.is_set():
            claim_finished.set()
        claimer.join(timeout=5)

    assert reads >= 2
    assert "error" not in claim_result, repr(claim_result.get("error"))
    claimed = claim_result.get("row")
    assert isinstance(claimed, dict)
    assert claimed["id"] == job_id
    assert claimed["status"] == "running"


def test_upgrade_cleanup_trash_io_does_not_block_worker_begin_immediate(tmp_path, monkeypatch):
    """Upgrade cleanup must trash files before opening a reserved write."""
    from tidal_dl.gui.services import upgrade_jobs

    album_dir = tmp_path / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    old_path = album_dir / "old.flac"
    sibling = album_dir / "sibling.flac"
    new_path = album_dir / "new.flac"
    for path in (old_path, sibling, new_path):
        path.write_bytes(b"audio")

    db_path = tmp_path / "library.db"
    db = LibraryDB(db_path)
    db.open()
    for path in (old_path, sibling, new_path):
        db.record(
            str(path),
            status="tagged",
            isrc="USAAA2199999",
            artist="Artist",
            title="Song",
            album="Album",
        )
    db.commit()
    job_id = db.create_download_job_if_not_active(kind="download", track_id=654)
    db.close()
    assert job_id is not None

    second_trash_started = threading.Event()
    claim_finished = threading.Event()
    claim_result: dict[str, object] = {}
    trashes = 0

    def hooked_trash(path: str) -> None:
        nonlocal trashes
        # This test measures database locks, not Finder integration; removing
        # the file directly keeps the interleaving deterministic.
        Path(path).unlink(missing_ok=True)
        trashes += 1
        if trashes == 2:
            second_trash_started.set()
            assert claim_finished.wait(timeout=5)

    monkeypatch.setattr(upgrade_jobs, "trash_file", hooked_trash)

    def claim_while_trashing() -> None:
        assert second_trash_started.wait(timeout=5)
        try:
            claim_result["row"] = _claim_with_short_busy(db_path)
        except sqlite3.OperationalError as exc:
            claim_result["error"] = exc
        finally:
            claim_finished.set()

    claimer = threading.Thread(target=claim_while_trashing)
    claimer.start()
    cleanup_db = LibraryDB(db_path)
    cleanup_db.open()
    try:
        removed = upgrade_jobs.cleanup_replaced_track_files(
            cleanup_db,
            old_path=str(old_path),
            new_path=str(new_path),
        )
    finally:
        cleanup_db.close()
        if not claim_finished.is_set():
            claim_finished.set()
        claimer.join(timeout=5)

    assert trashes >= 2
    assert set(removed) == {str(old_path), str(sibling)}
    assert "error" not in claim_result, repr(claim_result.get("error"))
    claimed = claim_result.get("row")
    assert isinstance(claimed, dict)
    assert claimed["id"] == job_id
    assert claimed["status"] == "running"


def test_worker_loop_survives_transient_lock_and_reaches_done(tmp_path, monkeypatch):
    """A held writer must fail BEGIN IMMEDIATE once; the worker thread must stay alive."""
    from tidal_dl.gui.services import download_job_service as job_mod

    db_path = tmp_path / "library.db"
    output = tmp_path / "music" / "Song.wav"
    _write_wav(output)
    service = DownloadJobService(db_path=db_path, autostart=False)
    queued = service.enqueue_download([123])
    assert queued["status"] == "queued"
    inspect_db = LibraryDB(db_path)
    inspect_db.open()
    assert inspect_db._conn is not None
    job_row = inspect_db._conn.execute("SELECT id FROM download_jobs").fetchone()
    inspect_db.close()
    assert job_row is not None
    job_id = int(job_row["id"])
    fakes = _download_fakes(output)
    monkeypatch.setattr(job_mod, "Settings", fakes[0])
    monkeypatch.setattr(job_mod, "Tidal", fakes[1])
    monkeypatch.setattr(job_mod, "Download", fakes[2])

    real_open = LibraryDB.open

    def short_busy_open(self) -> None:
        real_open(self)
        assert self._conn is not None
        self._conn.execute("PRAGMA busy_timeout=50")

    monkeypatch.setattr(LibraryDB, "open", short_busy_open)

    real_claim = LibraryDB.claim_next_download_job
    first_lock = threading.Event()
    lock_errors: list[BaseException] = []

    def tracking_claim(self, *args, **kwargs):
        try:
            return real_claim(self, *args, **kwargs)
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                lock_errors.append(exc)
                first_lock.set()
            raise

    monkeypatch.setattr(LibraryDB, "claim_next_download_job", tracking_claim)

    writer_ready = threading.Event()
    release_writer = threading.Event()
    writer_errors: list[BaseException] = []

    def hold_writer() -> None:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            writer_ready.set()
            assert release_writer.wait(timeout=10)
        except (sqlite3.Error, AssertionError) as exc:  # pragma: no cover
            writer_errors.append(exc)
        finally:
            conn.rollback()
            conn.close()

    writer = threading.Thread(target=hold_writer)
    writer.start()
    assert writer_ready.wait(timeout=5), writer_errors

    try:
        service.start_worker()
        assert first_lock.wait(timeout=5), "worker never hit a lock error"
        assert service._worker_thread is not None
        assert service._worker_thread.is_alive()
    finally:
        release_writer.set()
        writer.join(timeout=5)

    deadline = threading.Event()
    finished = False
    for _ in range(40):
        stored = service.get_job(job_id)
        if stored is not None and stored.status.value == "done":
            finished = True
            break
        deadline.wait(0.05)

    service.stop_worker(join_timeout=2.0)
    assert not writer_errors
    assert lock_errors
    assert finished
    history = service.history(limit=10)["downloads"]
    assert history and history[0]["status"] == "done"


_TINY_FLAC_B64 = (
    "ZkxhQwAAACIBuQG5AAANAAANCsRA8AAAAbnl+CiEcM+L0UCXUFCB5jQfBAAALg0AAABMYXZm"
    "NjMuMTYuMTAwAQAAABUAAABlbmNvZGVyPUxhdmY2My4xNi4xMDCBAAAA//h5CAABuFUAAACMQw=="
)


def _write_valid_flac(path: Path) -> Path:
    import base64

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(_TINY_FLAC_B64))
    return path


def _contention_provider(music_dir: Path, calls: dict[str, int], *, output_path: Path):
    class _Track:
        id = 777
        name = "Contended Track"
        full_name = "Contended Track"
        duration = 12
        artists = (type("A", (), {"name": "Artist"})(),)
        album = type("Alb", (), {"name": "Album", "image": staticmethod(lambda _s: "")})()

    class _Tidal:
        class session:
            @staticmethod
            def track(_track_id: int):
                return _Track()

    class _Settings:
        data = SimpleNamespace(
            download_base_path=str(music_dir),
            skip_existing=False,
            format_track="{track_title}",
            quality_audio="LOSSLESS",
            download_delay=False,
            downloads_concurrent_max=1,
        )

    class _Download:
        last_delivered_quality = "LOSSLESS"

        def __init__(self, **_kwargs):
            pass

        def item(self, **_kwargs):
            calls["n"] += 1
            return DownloadOutcome.DOWNLOADED, _write_valid_flac(output_path)

    return lambda: (_Settings, _Tidal, _Download)


def test_two_connection_writer_lock_during_claim_resumes_without_duplicate(tmp_path):
    """Two-connection writer lock held during claim must resume and execute once."""
    import asyncio

    db_path = tmp_path / "claim_lock.db"
    music_dir = tmp_path / "music"
    output = music_dir / "Artist" / "Album" / "Contended.flac"
    calls = {"n": 0}
    service = DownloadJobService(
        db_path=db_path,
        autostart=False,
        dependency_provider=_contention_provider(music_dir, calls, output_path=output),
    )
    assert service.enqueue_download([777], quality="LOSSLESS") == {"status": "queued", "count": 1}

    conn2 = sqlite3.connect(str(db_path))
    conn2.execute("BEGIN IMMEDIATE")
    done_event = threading.Event()
    events: list[dict] = []

    async def collect():
        service.events.set_event_loop(asyncio.get_running_loop())
        q = service.events.subscribe()
        service.start_worker()
        try:
            await asyncio.sleep(0.25)
            assert all(t.is_alive() for t in service._worker_threads)
            assert calls["n"] == 0
            conn2.rollback()
            conn2.close()
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=5.0)
                events.append(ev)
                if ev.get("type") == "complete":
                    done_event.set()
                    break
        finally:
            if conn2:
                try:
                    conn2.rollback()
                    conn2.close()
                except sqlite3.Error:
                    pass
            service.stop_worker(join_timeout=2.0)
            service.events.unsubscribe(q)

    asyncio.run(collect())
    assert done_event.is_set()
    assert calls["n"] == 1
    assert service.job_status_for_track(777)["status"] == "done"
    history = service.history(limit=10)["downloads"]
    assert len(history) == 1
    assert history[0]["status"] == "done"
    assert len([e for e in events if e.get("type") == "complete"]) == 1


def test_two_connection_writer_lock_during_finalization_commits_without_redownload(tmp_path):
    """Writer lock during finalization retries DB commit without re-downloading media."""
    import asyncio
    import time

    # Part A: direct _finalize_terminal_job contention recovery across two connections.
    db_path = tmp_path / "final_lock.db"
    service = DownloadJobService(db_path=db_path, autostart=False)
    service.enqueue_download([778], quality="LOSSLESS")
    job = service.claim_next_for_test()
    assert job is not None

    conn2 = sqlite3.connect(str(db_path))
    conn2.execute("BEGIN IMMEDIATE")
    committed_holder: dict[str, bool] = {}

    def finalize_call():
        committed_holder["ok"] = service._finalize_terminal_job(
            job,
            job_status="done",
            history_status="done",
            progress=100.0,
            finished_at=time.time(),
            quality="LOSSLESS",
            new_path=str(tmp_path / "Song.flac"),
        )

    t = threading.Thread(target=finalize_call)
    t.start()
    time.sleep(0.25)
    assert "ok" not in committed_holder
    conn2.rollback()
    conn2.close()
    t.join(timeout=5.0)

    assert committed_holder.get("ok") is True
    assert service.job_status_for_track(778)["status"] == "done"
    assert len(service.history(limit=10)["downloads"]) == 1

    # Part B: full worker run synchronized at 'indexing' SSE event while conn2 holds lock.
    worker_db = tmp_path / "worker_final_lock.db"
    music_dir = tmp_path / "music2"
    output = music_dir / "Artist" / "Album" / "ContendedFinal.flac"
    calls = {"n": 0}
    worker_svc = DownloadJobService(
        db_path=worker_db,
        autostart=False,
        dependency_provider=_contention_provider(music_dir, calls, output_path=output),
    )
    assert worker_svc.enqueue_download([777], quality="LOSSLESS") == {"status": "queued", "count": 1}

    async def run_worker_final_lock():
        worker_svc.events.set_event_loop(asyncio.get_running_loop())
        q = worker_svc.events.subscribe()
        conn_lock = sqlite3.connect(str(worker_db))
        try:
            worker_svc.start_worker()
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=5.0)
                if ev.get("status") == "indexing":
                    try:
                        conn_lock.execute("BEGIN IMMEDIATE")
                    except sqlite3.OperationalError:
                        # Lock might momentarily be busy during scan_new_downloads; wait briefly then acquire.
                        await asyncio.sleep(0.01)
                        conn_lock.execute("BEGIN IMMEDIATE")
                    break
            await asyncio.sleep(0.25)
            conn_lock.rollback()
            conn_lock.close()
            while True:
                ev = await asyncio.wait_for(q.get(), timeout=5.0)
                if ev.get("type") == "complete":
                    break
        finally:
            try:
                conn_lock.close()
            except sqlite3.Error:
                pass
            worker_svc.stop_worker(join_timeout=2.0)
            worker_svc.events.unsubscribe(q)

    asyncio.run(run_worker_final_lock())
    assert calls["n"] == 1
    assert worker_svc.job_status_for_track(777)["status"] == "done"
    assert len(worker_svc.history(limit=10)["downloads"]) == 1


def test_open_closes_connection_when_pragma_fails_under_lock(tmp_path):
    """Failed LibraryDB.open() must close and clear _conn without leaking a handle."""
    db_path = tmp_path / "locked_open.db"
    # Pre-create non-WAL DB and hold an EXCLUSIVE lock so switching to WAL raises OperationalError immediately.
    locker = sqlite3.connect(str(db_path), timeout=0.05)
    locker.execute("CREATE TABLE t (id INTEGER)")
    locker.execute("BEGIN EXCLUSIVE")
    try:
        db = LibraryDB(db_path)
        import pytest

        with pytest.raises(sqlite3.OperationalError):
            db.open()
        assert db._conn is None
    finally:
        locker.rollback()
        locker.close()


def test_dead_worker_cannot_wedge_cancel_all(tmp_path):
    """_release_cancel_all_if_quiesced_locked must ignore exited worker threads."""
    db_path = tmp_path / "dead_worker.db"
    svc = DownloadJobService(db_path=db_path, autostart=False)
    dead_thread = threading.Thread(target=lambda: None)
    dead_thread.start()
    dead_thread.join(timeout=1.0)
    assert not dead_thread.is_alive()

    alive_stop = threading.Event()
    alive_thread = threading.Thread(target=lambda: alive_stop.wait(timeout=2.0))
    alive_thread.start()
    try:
        svc._worker_threads = [dead_thread, alive_thread]
        svc._cancel_all = True
        svc._in_flight = 0
        svc._cancel_acks = {alive_thread.ident}
        with svc._cancel_lock:
            svc._release_cancel_all_if_quiesced_locked()
        assert svc._cancel_all is False
    finally:
        alive_stop.set()
        alive_thread.join(timeout=2.0)


def test_run_db_op_retries_lock_during_connection_open_on_finalization(tmp_path):
    """_run_db_op must retry transient SQLite lock errors occurring inside _open_db()."""
    import time

    db_path = tmp_path / "open_retry.db"
    open_attempts = 0
    real_lock_conn = None

    class ContendedOpenService(DownloadJobService):
        def _open_db(self) -> LibraryDB:
            nonlocal open_attempts
            open_attempts += 1
            if open_attempts == 1:
                raise sqlite3.OperationalError("database is locked")
            return super()._open_db()

    svc = ContendedOpenService(db_path=db_path, autostart=False)
    # Seed queued & claimed job using real DB before testing open-time contention.
    seed_db = super(ContendedOpenService, svc)._open_db()
    try:
        seed_db.create_download_job_if_not_active(
            kind="download", track_id=779, name="Open Retry", quality="LOSSLESS"
        )
        claimed_row = seed_db.claim_next_download_job()
    finally:
        seed_db.close()

    assert claimed_row is not None
    from tidal_dl.gui.services.job_models import DownloadJob

    job = DownloadJob.from_row(claimed_row)

    # Also hold a brief second-connection writer lock released before the retry attempt finishes.
    real_lock_conn = sqlite3.connect(str(db_path))
    real_lock_conn.execute("BEGIN IMMEDIATE")
    open_attempts = 0  # Reset right before _finalize_terminal_job

    committed_holder: dict[str, bool] = {}

    def run_finalize():
        committed_holder["ok"] = svc._finalize_terminal_job(
            job,
            job_status="done",
            history_status="done",
            progress=100.0,
            finished_at=time.time(),
            quality="LOSSLESS",
            new_path=str(tmp_path / "OpenRetry.flac"),
        )

    t = threading.Thread(target=run_finalize)
    t.start()
    time.sleep(0.15)
    real_lock_conn.rollback()
    real_lock_conn.close()
    t.join(timeout=5.0)

    assert open_attempts >= 2
    assert committed_holder.get("ok") is True
    assert svc.job_status_for_track(779)["status"] == "done"
    assert len(svc.history(limit=10)["downloads"]) == 1


def test_targeted_scan_metadata_io_does_not_block_worker_begin_immediate(tmp_path):
    """Targeted scan refreshing missing paths must not hold the writer lock during metadata I/O."""
    from tidal_dl.gui.services.download_job_service import scan_new_downloads
    from tidal_dl.helper.library_scanner import read_metadata

    library_dir = tmp_path / "music"
    first = library_dir / "a.wav"
    second = library_dir / "b.wav"
    _write_wav(first)
    _write_wav(second)

    db_path = tmp_path / "library.db"
    db = LibraryDB(db_path)
    db.open()
    db.record(str(first), status="tagged", artist="Artist", title="A", album="Album")
    db.mark_missing(str(first), since=100)
    db.commit()
    job_id = db.create_download_job_if_not_active(kind="download", track_id=322)
    db.close()
    assert job_id is not None

    second_read_started = threading.Event()
    claim_finished = threading.Event()
    claim_result: dict[str, object] = {}
    reads = 0

    def hooked_read(path, roots):
        nonlocal reads
        result = read_metadata(path, roots)
        reads += 1
        if reads == 2:
            second_read_started.set()
            assert claim_finished.wait(timeout=5)
        return result

    def claim_while_scanning() -> None:
        assert second_read_started.wait(timeout=5)
        try:
            claim_result["row"] = _claim_with_short_busy(db_path)
        except sqlite3.OperationalError as exc:
            claim_result["error"] = exc
        finally:
            claim_finished.set()

    claimer = threading.Thread(target=claim_while_scanning)
    claimer.start()
    scan_db = LibraryDB(db_path)
    scan_db.open()
    try:
        scan_new_downloads(
            scan_db,
            SimpleNamespace(data=SimpleNamespace(download_base_path=str(library_dir))),
            paths=[first, second],
            metadata_reader=hooked_read,
        )
    finally:
        if not claim_finished.is_set():
            claim_finished.set()
        claimer.join(timeout=5)
        scan_db.close()

    assert reads >= 2
    assert "error" not in claim_result, repr(claim_result.get("error"))
    claimed = claim_result.get("row")
    assert isinstance(claimed, dict)
    assert claimed["id"] == job_id
    assert claimed["status"] == "running"

    verify_db = LibraryDB(db_path)
    verify_db.open()
    try:
        first_row = verify_db.get(str(first))
        second_row = verify_db.get(str(second))
        assert first_row is not None and first_row["missing_since"] is None
        assert second_row is not None and second_row["missing_since"] is None
    finally:
        verify_db.close()
