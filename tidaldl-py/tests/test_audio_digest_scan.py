"""Scan-time FLAC STREAMINFO MD5 capture and stat-change digest invalidation."""

from __future__ import annotations

import os
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

from mutagen.flac import FLAC

from tidal_dl.download.registry import register_downloaded_track
from tidal_dl.gui.services.download_job_service import scan_new_downloads
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_reconcile import PathReconciler
from tidal_dl.helper.library_scanner import read_metadata


def _write_flac(
    path: Path,
    *,
    zero_md5: bool = False,
    leading_zero_md5: bool = False,
    freq: int = 440,
) -> Path:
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
            f"sine=frequency={freq}:duration=0.05",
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
    if zero_md5 or leading_zero_md5:
        data = bytearray(path.read_bytes())
        assert data[:4] == b"fLaC"
        # STREAMINFO block starts at offset 4 (4-byte header + 34-byte body);
        # MD5 signature occupies the last 16 bytes of STREAMINFO (offsets 26..42).
        if zero_md5:
            data[26:42] = b"\x00" * 16
        else:
            data[26:42] = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        path.write_bytes(bytes(data))
    audio = FLAC(path)
    audio["TITLE"] = "Harbor Light"
    audio["ARTIST"] = "Juniper Vale"
    audio["ALBUM"] = "Night Letters"
    audio["ISRC"] = "USESK0000269"
    audio.save()
    return path


def _write_wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(44100)
        audio.writeframes(b"\x00\x00" * 100)
    return path


class TestReadMetadataAudioDigest:
    def test_nonzero_flac_streaminfo_md5_is_captured_with_zero_padding(self, tmp_path):
        flac_path = _write_flac(
            tmp_path / "Juniper Vale" / "Night Letters" / "01 Harbor Light.flac",
            leading_zero_md5=True,
        )
        before_bytes = flac_path.read_bytes()
        before_mtime_ns = flac_path.stat().st_mtime_ns

        meta = read_metadata(flac_path, [tmp_path])

        assert meta is not None
        assert meta["audio_digest"] == "000102030405060708090a0b0c0d0e0f"
        assert meta["audio_digest_kind"] == "flac_md5"
        assert len(meta["audio_digest"]) == 32
        assert meta["audio_digest"] == meta["audio_digest"].lower()
        assert flac_path.read_bytes() == before_bytes
        assert flac_path.stat().st_mtime_ns == before_mtime_ns

    def test_real_ffmpeg_flac_captures_streaminfo_md5(self, tmp_path):
        flac_path = _write_flac(tmp_path / "Artist" / "Album" / "01 Track.flac")
        expected = f"{FLAC(flac_path).info.md5_signature:032x}"
        assert expected != "0" * 32

        meta = read_metadata(flac_path, [tmp_path])

        assert meta is not None
        assert meta["audio_digest"] == expected
        assert meta["audio_digest_kind"] == "flac_md5"

    def test_zero_md5_flac_and_non_flac_leave_digest_none(self, tmp_path):
        zero_flac = _write_flac(tmp_path / "Artist" / "Album" / "01 Zero.flac", zero_md5=True)
        wav_path = _write_wav(tmp_path / "Artist" / "Album" / "02 Track.wav")
        assert FLAC(zero_flac).info.md5_signature == 0

        zero_meta = read_metadata(zero_flac, [tmp_path])
        wav_meta = read_metadata(wav_path, [tmp_path])

        assert zero_meta is not None
        assert zero_meta["audio_digest"] is None
        assert zero_meta["audio_digest_kind"] is None
        assert wav_meta is not None
        assert wav_meta["audio_digest"] is None
        assert wav_meta["audio_digest_kind"] is None


class TestAudioDigestPersistenceAndInvalidation:
    def test_record_persists_and_clears_stale_digest_when_stats_change(self, tmp_path):
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            path = "/music/Artist/Album/01 Track.flac"
            db.record(
                path,
                status="tagged",
                artist="Artist",
                title="Track",
                album="Album",
                codec="flac",
                file_size=1000,
                file_mtime=1700000000,
                audio_digest="a" * 32,
                audio_digest_kind="flac_md5",
            )
            row = db.get(path)
            assert row["audio_digest"] == "a" * 32
            assert row["audio_digest_kind"] == "flac_md5"

            # Same stats with omitted digest (e.g. ISRC-only update) preserves cached digest
            db.record(
                path,
                status="tagged",
                isrc="US1234567890",
                artist="Artist",
                title="Track",
                album="Album",
                codec="flac",
                file_size=1000,
                file_mtime=1700000000,
            )
            row = db.get(path)
            assert row["audio_digest"] == "a" * 32
            assert row["audio_digest_kind"] == "flac_md5"

            # Replacing with a zero-MD5 FLAC or MP3 changes file_size -> clears stale digest
            db.record(
                path,
                status="tagged",
                artist="Artist",
                title="Track",
                album="Album",
                codec="flac",
                file_size=2000,
                file_mtime=1700000000,
                audio_digest=None,
                audio_digest_kind=None,
            )
            row = db.get(path)
            assert row["audio_digest"] is None
            assert row["audio_digest_kind"] is None

            # Store a new digest and change only file_mtime -> clears stale digest
            db.record(
                path,
                status="tagged",
                artist="Artist",
                title="Track",
                album="Album",
                codec="flac",
                file_size=2000,
                file_mtime=1700000000,
                audio_digest="b" * 64,
                audio_digest_kind="stream_blake2b",
            )
            db.record(
                path,
                status="tagged",
                artist="Artist",
                title="Track",
                album="Album",
                codec="mp3",
                file_size=2000,
                file_mtime=1700000500,
            )
            row = db.get(path)
            assert row["audio_digest"] is None
            assert row["audio_digest_kind"] is None

            # Refreshing to a new non-zero digest replaces the old one
            db.record(
                path,
                status="tagged",
                artist="Artist",
                title="Track",
                album="Album",
                codec="flac",
                file_size=3000,
                file_mtime=1700000900,
                audio_digest="c" * 32,
                audio_digest_kind="flac_md5",
            )
            row = db.get(path)
            assert row["audio_digest"] == "c" * 32
            assert row["audio_digest_kind"] == "flac_md5"

            # Unreadable status clears digest even without stat change
            db.record(
                path,
                status="unreadable",
                codec="unknown",
                file_size=3000,
                file_mtime=1700000900,
            )
            row = db.get(path)
            assert row["audio_digest"] is None
            assert row["audio_digest_kind"] is None
        finally:
            db.close()

    def test_migrate_path_preserves_digest_for_unchanged_file_and_clears_on_stat_change(self, tmp_path):
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            old_path = "/music/Old/01 Track.flac"
            moved_path = "/music/New/01 Track.flac"
            changed_path = "/music/Changed/01 Track.flac"
            db.record(
                old_path,
                status="tagged",
                artist="Artist",
                title="Track",
                album="Album",
                codec="flac",
                file_size=1000,
                file_mtime=1700000000,
                audio_digest="d" * 32,
                audio_digest_kind="flac_md5",
            )
            db.commit()
            with db.write_transaction():
                assert db.migrate_path(
                    old_path,
                    moved_path,
                    file_size=1000,
                    file_mtime=1700000000,
                )
            row = db.get(moved_path)
            assert row["audio_digest"] == "d" * 32
            assert row["audio_digest_kind"] == "flac_md5"

            # Moving with a changed file_mtime invalidates cached digest
            with db.write_transaction():
                assert db.migrate_path(
                    moved_path,
                    changed_path,
                    file_size=1000,
                    file_mtime=1700000999,
                )
            row2 = db.get(changed_path)
            assert row2["audio_digest"] is None
            assert row2["audio_digest_kind"] is None

            # Same-key retarget with changed file_size also invalidates cached digest
            db.record(
                changed_path,
                status="tagged",
                artist="Artist",
                title="Track",
                album="Album",
                codec="flac",
                file_size=1000,
                file_mtime=1700000999,
                audio_digest="e" * 32,
                audio_digest_kind="flac_md5",
            )
            db.commit()
            with db.write_transaction():
                assert db.migrate_path(
                    changed_path,
                    changed_path,
                    file_size=1500,
                    file_mtime=1700000999,
                )
            row3 = db.get(changed_path)
            assert row3["audio_digest"] is None
            assert row3["audio_digest_kind"] is None

            # Filling NULL file_size/file_mtime during identity backfill preserves digest
            legacy_path = "/music/Legacy/01 Track.flac"
            db.record(
                legacy_path,
                status="tagged",
                artist="Artist",
                title="Track",
                album="Album",
                codec="flac",
                audio_digest="f" * 32,
                audio_digest_kind="flac_md5",
            )
            db.commit()
            with db.write_transaction():
                assert db.migrate_path(
                    legacy_path,
                    legacy_path,
                    file_size=1234,
                    file_mtime=1700000123,
                )
            row_legacy = db.get(legacy_path)
            assert row_legacy["audio_digest"] == "f" * 32
            assert row_legacy["audio_digest_kind"] == "flac_md5"
        finally:
            db.close()


class TestScanAndReconcileIntegration:
    def test_library_index_scan_and_rescan_persists_and_invalidates_flac_md5(self, monkeypatch, tmp_path):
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

        nonzero_flac = _write_flac(music_dir / "Artist" / "Album" / "01 Normal.flac", freq=440)
        zero_flac = _write_flac(music_dir / "Artist" / "Album" / "02 Zero.flac", zero_md5=True, freq=440)
        wav_file = _write_wav(music_dir / "Artist" / "Album" / "03 Wave.wav")

        expected_md5 = f"{FLAC(nonzero_flac).info.md5_signature:032x}"
        before_bytes = {p: p.read_bytes() for p in (nonzero_flac, zero_flac, wav_file)}
        before_mtimes = {p: p.stat().st_mtime_ns for p in (nonzero_flac, zero_flac, wav_file)}

        library_api.run_scan_blocking(rescan=False)

        # File bytes and timestamps must remain completely unchanged
        for p in (nonzero_flac, zero_flac, wav_file):
            assert p.read_bytes() == before_bytes[p]
            assert p.stat().st_mtime_ns == before_mtimes[p]

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            r1 = db.get(str(nonzero_flac))
            r2 = db.get(str(zero_flac))
            r3 = db.get(str(wav_file))
            assert r1["audio_digest"] == expected_md5
            assert r1["audio_digest_kind"] == "flac_md5"
            assert r2["audio_digest"] is None
            assert r2["audio_digest_kind"] is None
            assert r3["audio_digest"] is None
            assert r3["audio_digest_kind"] is None
        finally:
            db.close()

        # Replace 01 Normal.flac with a zero-MD5 FLAC (different freq -> different size) and bump mtime
        _write_flac(nonzero_flac, zero_md5=True, freq=880)
        os.utime(nonzero_flac, ns=(before_mtimes[nonzero_flac] + 5_000_000_000,) * 2)
        # Replace 02 Zero.flac with a non-zero MD5 FLAC and bump mtime
        _write_flac(zero_flac, zero_md5=False, freq=660)
        new_md5 = f"{FLAC(zero_flac).info.md5_signature:032x}"
        os.utime(zero_flac, ns=(before_mtimes[zero_flac] + 5_000_000_000,) * 2)

        library_api.run_scan_blocking(rescan=True)

        db2 = LibraryDB(tmp_path / "library.db")
        db2.open()
        try:
            r1_after = db2.get(str(nonzero_flac))
            r2_after = db2.get(str(zero_flac))
            assert r1_after["audio_digest"] is None
            assert r1_after["audio_digest_kind"] is None
            assert r2_after["audio_digest"] == new_md5
            assert r2_after["audio_digest_kind"] == "flac_md5"
        finally:
            db2.close()

    def test_path_reconciler_persists_flac_md5_on_appeared_and_keeps_on_move(self, tmp_path):
        music_dir = tmp_path / "music"
        track = _write_flac(music_dir / "Artist" / "Album" / "01 Track.flac", freq=440)
        expected_md5 = f"{FLAC(track).info.md5_signature:032x}"

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            reconciler = PathReconciler(
                db,
                [music_dir],
                read_metadata=lambda p: read_metadata(p, [music_dir]),
            )
            res = reconciler.reconcile()
            assert str(track) in res.indexed
            row = db.get(str(track))
            assert row["audio_digest"] == expected_md5
            assert row["audio_digest_kind"] == "flac_md5"

            # Move file to a new folder and reconcile -> audio_digest preserved
            moved = music_dir / "Artist" / "Album Renamed" / "01 Track.flac"
            moved.parent.mkdir(parents=True, exist_ok=True)
            track.rename(moved)
            res2 = reconciler.reconcile()
            assert (str(track), str(moved)) in res2.migrations
            moved_row = db.get(str(moved))
            assert moved_row["audio_digest"] == expected_md5
            assert moved_row["audio_digest_kind"] == "flac_md5"
        finally:
            db.close()

    def test_scan_new_downloads_and_register_downloaded_track_persist_and_invalidate(self, tmp_path):
        music_dir = tmp_path / "music"
        flac_a = _write_flac(music_dir / "Artist" / "Album" / "01 First.flac", freq=440)
        flac_b = _write_flac(music_dir / "Artist" / "Album" / "02 Second.flac", freq=520)
        expected_a = f"{FLAC(flac_a).info.md5_signature:032x}"
        expected_b = f"{FLAC(flac_b).info.md5_signature:032x}"

        settings = SimpleNamespace(data=SimpleNamespace(download_base_path=str(music_dir)))
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            scan_new_downloads(db, settings, paths=[flac_a])
            row_a = db.get(str(flac_a))
            assert row_a["audio_digest"] == expected_a
            assert row_a["audio_digest_kind"] == "flac_md5"

            # Overwrite flac_a with a zero-MD5 FLAC and rescan target path
            old_mtime = flac_a.stat().st_mtime_ns
            _write_flac(flac_a, zero_md5=True, freq=880)
            os.utime(flac_a, ns=(old_mtime + 5_000_000_000,) * 2)
            scan_new_downloads(db, settings, paths=[flac_a])
            row_a_after = db.get(str(flac_a))
            assert row_a_after["audio_digest"] is None
            assert row_a_after["audio_digest_kind"] is None
        finally:
            db.close()

        assert register_downloaded_track(flac_b) is True
        db_reg = LibraryDB(tmp_path / "library.db")
        db_reg.open()
        try:
            row_b = db_reg.get(str(flac_b))
            assert row_b["audio_digest"] == expected_b
            assert row_b["audio_digest_kind"] == "flac_md5"
        finally:
            db_reg.close()

    def test_library_index_reconcile_persists_flac_md5(self, monkeypatch, tmp_path):
        from tests.library_scan_support import index_test_handle

        library_api = index_test_handle()
        music_dir = tmp_path / "music"
        track = _write_flac(music_dir / "Artist" / "Album" / "01 Reconciled.flac", freq=440)
        expected_md5 = f"{FLAC(track).info.md5_signature:032x}"

        class FakeSettings:
            data = SimpleNamespace(download_base_path=str(music_dir), scan_paths="")

        monkeypatch.setattr(library_api, "Settings", FakeSettings)
        monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
        monkeypatch.setattr("tidal_dl.helper.waveform.extract_both", lambda path: None)
        monkeypatch.setattr(library_api, "_has_local_art", lambda path: False)

        # Seed an empty DB first so reconcile sees the new file as appeared
        seed_db = LibraryDB(tmp_path / "library.db")
        seed_db.open()
        seed_db.close()

        library_api.run_heal_blocking(force=True)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        try:
            row = db.get(str(track))
            assert row is not None
            assert row["audio_digest"] == expected_md5
            assert row["audio_digest_kind"] == "flac_md5"
        finally:
            db.close()
