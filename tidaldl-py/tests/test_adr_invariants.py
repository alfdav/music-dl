"""Named executable regression tests for ADR 0003-0006 invariants.

Each test quotes the invariant it enforces and names the ADR it comes from.
"""

from __future__ import annotations

import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_reconcile import PathReconciler
from tidal_dl.helper.release_gallery import IncompleteStamps, ReleaseGallery


def _write_wav(path: Path, frames: int = 100) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x00\x00" * frames)


def _seed_album_pair(db: LibraryDB) -> None:
    """Two Local Album Groups that Grouping Assessment flags for review."""
    for album, folder in (
        ("Album", "/music/Artist/Album"),
        ("Album [FLAC]", "/music/Artist - Album"),
    ):
        for track in range(1, 5):
            db.record(
                f"{folder}/{track}.flac",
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


def _spy_writes(db: LibraryDB, monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    real_write = db.write_transaction

    def spy_write(*args, **kwargs):
        calls.append((args, kwargs))
        return real_write(*args, **kwargs)

    monkeypatch.setattr(db, "write_transaction", spy_write)
    return calls


class TestAdr0003TransientReadErrorsNeverSettleMetadata:
    """docs/adr/0003-transient-read-errors-never-settle-metadata.md"""

    def test_adr0003_existing_incomplete_row_untouched_on_transient_os_error(
        self, tmp_path, monkeypatch,
    ):
        """Consequences: "Any error path that unwraps an OSError must abort indexing
        for that new file (and withhold its directory signature) or leave an existing
        row untouched with metadata_complete = 0."
        """
        import tidal_dl.helper.library_scanner as scanner_mod
        from tests.library_scan_support import index_test_handle

        library_dir = tmp_path / "Music"
        track = library_dir / "Unknown Artist" / "Unknown Album" / "Track 01.wav"
        _write_wav(track)

        library_api = index_test_handle()

        class FakeSettings:
            data = SimpleNamespace(download_base_path=str(library_dir), scan_paths="")

        monkeypatch.setattr(library_api, "Settings", FakeSettings)
        monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
        monkeypatch.setattr(
            "tidal_dl.helper.release_enrichment.schedule_album_enrichment",
            lambda: None,
        )

        def _open_db(_config_dir):
            handle = LibraryDB(tmp_path / "library.db")
            handle.open()
            return handle

        monkeypatch.setattr(library_api, "library_db", _open_db)
        library_api.invalidate_library_db()

        seed = LibraryDB(tmp_path / "library.db")
        seed.open()
        seed.record(
            str(track),
            status="needs_isrc",
            artist="Unknown Artist",
            title="Track 01",
            album="Unknown Album",
            duration=321,
            codec="pcm",
            metadata_complete=False,
        )
        seed.commit()
        before = seed.get(str(track))
        assert before is not None
        assert before["metadata_complete"] == 0
        assert seed.metadata_repair_worklist()
        seed.close()

        def flaky_read(path, scan_dirs=None):
            if Path(path) == track:
                raise OSError("transient NAS read failure")
            return scanner_mod.read_metadata(path, scan_dirs)

        monkeypatch.setattr(scanner_mod, "MutagenFile", flaky_read)
        monkeypatch.setattr(library_api, "_read_metadata", flaky_read)

        library_api._scan_running = True
        library_api._background_scan(False)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            after = db.get(str(track))
        finally:
            db.close()

        assert after == before

    def test_adr0003_non_io_parse_failure_settles_unreadable_with_current_stats(
        self, tmp_path,
    ):
        """First paragraph: "Any other metadata read failure that is not an I/O error
        ... settles once as status = 'unreadable' with metadata_complete = 1 and the
        current file_size/file_mtime when stat is available."
        """
        music_dir = tmp_path / "music"
        track = music_dir / "Artist" / "Album" / "01 Track.flac"
        _write_wav(track)
        stat = track.stat()

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            reconciler = PathReconciler(db, [music_dir], read_metadata=lambda _p: None)
            result = reconciler.reconcile()

            assert str(track) in result.indexed
            row = db.get(str(track))
            assert row is not None
            assert row["status"] == "unreadable"
            assert row["metadata_complete"] == 1
            assert row["file_size"] == stat.st_size
            assert row["file_mtime"] == int(stat.st_mtime)
            assert db.metadata_repair_worklist() == []
        finally:
            db.close()


class TestAdr0004ReleaseGalleryReadsNeverWrite:
    """docs/adr/0004-release-gallery-reads-never-write.md"""

    def test_adr0004_page_raises_incomplete_stamps_on_cold_db_without_writing(
        self, tmp_path, monkeypatch,
    ):
        """Invariant: "read paths call it only through an explicit cold-regroup step,
        never as a side effect of page" and the module "serves Release cards from
        stored assessments and release stamps without mutating the library database".
        """
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            _seed_album_pair(db)
            assert db.release_stamps_complete() is False
            writes = _spy_writes(db, monkeypatch)

            with pytest.raises(IncompleteStamps):
                ReleaseGallery(db).page()

            assert writes == []
            assert db.release_stamps_complete() is False
            assert db.list_grouping_assessments() == []
            assert all(row["release_id"] is None for row in db.all_tracks())
        finally:
            db.close()

    def test_adr0004_page_read_never_writes_after_regroup_commit_point(
        self, tmp_path, monkeypatch,
    ):
        """Invariant: "regroup is the only operation that runs Grouping Assessment,
        writes assessments, and stamps release ids"; page serves stored stamps
        without mutating the library database.
        """
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            _seed_album_pair(db)
            gallery = ReleaseGallery(db)
            regrouped = [card.to_dict() for card in gallery.regroup()]
            assert regrouped
            assert db.release_stamps_complete() is True

            writes = _spy_writes(db, monkeypatch)
            page = gallery.page()

            assert writes == []
            # page() hydrates from stored stamps without per-card track rows or
            # the regroup-time scan stamp.
            skip = {"tracks", "recent_at"}
            served = [
                {key: value for key, value in card.to_dict().items() if key not in skip}
                for card in page.cards
            ]
            committed = [
                {key: value for key, value in card.items() if key not in skip}
                for card in regrouped
            ]
            assert served == committed
        finally:
            db.close()

    def test_adr0004_cards_read_path_never_writes(self, tmp_path, monkeypatch):
        """Invariant: the Release gallery module "serves Release cards from stored
        assessments and release stamps without mutating the library database."
        """
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            _seed_album_pair(db)
            writes = _spy_writes(db, monkeypatch)

            cards = ReleaseGallery(db).cards(db.all_tracks())

            assert cards
            assert writes == []
            assert db.list_grouping_assessments() == []
            assert all(row["release_id"] is None for row in db.all_tracks())
        finally:
            db.close()


class TestAdr0005LibraryAccessNeverPurgesOnRead:
    """docs/adr/0005-library-access-never-purges-on-read.md"""

    def test_adr0005_library_db_never_purges_or_drops_rows(self, tmp_path, monkeypatch):
        """Invariant: "The GUI library access seam yields a live LibraryDB handle and
        never mutates rows. Skipped-row purge and out-of-root stale-row drops are
        explicit maintenance run at startup and after scans, not side effects of
        obtaining a connection."
        """
        from tidal_dl.gui.services import db as shared_db
        from tidal_dl.helper.library_scanner import reset_purged_skipped_cache

        music = tmp_path / "music"
        keep = music / "Artist" / "Album" / "keep.flac"
        skipped = music / "#recycle" / "Artist" / "Album" / "gone.flac"
        unrooted = tmp_path / "qa-cache" / "Rowan" / "Night Harbor.flac"
        music.mkdir(parents=True)

        seed = LibraryDB(tmp_path / "library.db")
        seed.open()
        for path, title in ((keep, "Keep"), (skipped, "Gone"), (unrooted, "Night Harbor")):
            seed.record(
                str(path),
                status="tagged",
                artist="Artist",
                title=title,
                album="Album",
                metadata_complete=True,
            )
        seed.commit()
        seed.close()

        class FakeSettings:
            data = SimpleNamespace(
                download_base_path=str(music),
                scan_paths="",
            )

        monkeypatch.setattr(shared_db, "path_config_base", lambda: str(tmp_path))
        reset_purged_skipped_cache()
        shared_db.invalidate_library_db()
        try:
            handle = shared_db.library_db()
            assert handle._conn is not None
            # Same thread-cached live handle on the next call.
            assert shared_db.library_db() is handle

            paths = handle.known_paths()
            assert str(keep) in paths
            assert str(skipped) in paths
            assert str(unrooted) in paths

            # Explicit maintenance is the only thing that drops these rows.
            shared_db.run_library_maintenance(handle, settings_cls=FakeSettings)
            after = handle.known_paths()
            assert str(keep) in after
            assert str(skipped) not in after
            assert str(unrooted) not in after
        finally:
            shared_db.invalidate_library_db()
            reset_purged_skipped_cache()


class TestAdr0006TwoTierLazyAudioDigest:
    """docs/adr/0006-two-tier-lazy-audio-digest.md"""

    def test_adr0006_get_browse_paths_read_cached_digest_without_hashing(
        self, tmp_path, monkeypatch,
    ):
        """Invariant: "GET preview and library browse paths stay strictly read-only
        and read only cached audio_digest and audio_digest_kind columns." Also:
        Tier 1 stream_blake2b is computed "lazily only behind explicit POST actions".
        """
        from tidal_dl.gui.api import library as library_api

        music = tmp_path / "music"
        track = music / "Artist" / "Album" / "01 Song.flac"
        _write_wav(track)
        stat = track.stat()

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            db.record(
                str(track),
                status="tagged",
                artist="Artist",
                album_artist="Artist",
                title="Song",
                album="Album",
                duration=1,
                isrc="USAAA2000001",
                track_number=1,
                track_total=1,
                disc_number=1,
                disc_total=1,
                codec="flac",
                art_available=False,
                file_size=stat.st_size,
                file_mtime=int(stat.st_mtime),
                audio_digest="ab" * 16,
                audio_digest_kind="flac_md5",
            )
            db.commit()
            # Warm the release stamps once so the browse read is the read path only.
            ReleaseGallery(db).regroup()

            def forbidden_hash(_path):
                raise AssertionError("GET browse path must never compute stream_blake2b")

            monkeypatch.setattr("tidal_dl.gui.api.duplicates.stream_blake2b", forbidden_hash)
            monkeypatch.setattr("tidal_dl.helper.audio_digest.stream_blake2b", forbidden_hash)
            monkeypatch.setattr(library_api, "library_db", lambda: db)
            writes = _spy_writes(db, monkeypatch)

            albums = json.loads(library_api.all_albums(q="", limit=None, offset=None).body)
            tracks = library_api.library_search(q="Song", type="tracks", limit=20)
            album_hits = library_api.library_search(q="Album", type="albums", limit=20)

            assert albums["total"] == 1
            assert tracks["total"] == 1
            assert album_hits["total"] == 1
            assert writes == []
            row = db.get(str(track))
            assert row["audio_digest"] == "ab" * 16
            assert row["audio_digest_kind"] == "flac_md5"
            assert row["stream_audio_digest"] is None
        finally:
            db.close()

    def test_adr0006_full_library_scan_never_hashes_audio_payload(
        self, monkeypatch, tmp_path,
    ):
        """Title/invariant: "Two-tier lazy Audio Digest; never hash on GET or
        full-library scan" — Tier 1 stream_blake2b runs only behind explicit POST
        actions, never during a scan.
        """
        from tests.library_scan_support import index_test_handle

        library_api = index_test_handle()
        music_dir = tmp_path / "music"
        music_dir.mkdir()

        class FakeSettings:
            data = SimpleNamespace(download_base_path=str(music_dir), scan_paths="")

        monkeypatch.setattr(library_api, "Settings", FakeSettings)
        monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
        monkeypatch.setattr(
            "tidal_dl.helper.release_enrichment.schedule_album_enrichment",
            lambda: None,
        )
        monkeypatch.setattr(
            "tidal_dl.helper.release_gallery.ReleaseGallery.regroup",
            lambda *args, **kwargs: (),
        )
        monkeypatch.setattr("tidal_dl.helper.waveform.extract_both", lambda path: None)
        monkeypatch.setattr(library_api, "_has_local_art", lambda path: False)

        def forbidden_hash(_path):
            raise AssertionError("library scan must never compute stream_blake2b")

        monkeypatch.setattr("tidal_dl.gui.api.duplicates.stream_blake2b", forbidden_hash)
        monkeypatch.setattr("tidal_dl.helper.audio_digest.stream_blake2b", forbidden_hash)

        track = music_dir / "Artist" / "Album" / "01 Track.wav"
        _write_wav(track)

        library_api.run_scan_blocking(rescan=False)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            row = db.get(str(track))
            assert row is not None
            # WAV has no STREAMINFO MD5; Tier 1 stays NULL until explicit verify.
            assert row["audio_digest"] is None
            assert row["audio_digest_kind"] is None
            assert row["stream_audio_digest"] is None
        finally:
            db.close()
