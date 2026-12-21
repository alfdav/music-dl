"""Tests for metadata read-failure resilience, fallback resolution, sorting, and grouping."""

from __future__ import annotations

import errno
import sqlite3
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import mutagen
import pytest
from mutagen.flac import FLAC
from mutagen.id3 import TALB, TIT2, TPE1, TPE2

from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_reconcile import PathReconciler, canon_path
from tidal_dl.helper.library_scanner import (
    _extract_os_error,
    _parse_untagged_filename,
    read_metadata,
    resolve_local_metadata,
    resolve_local_metadata_with_source,
    structured_path_metadata,
)


def _write_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(44100)
        audio.writeframes(b"\x00\x00" * 100)


def _write_tagged_wav(
    path: Path,
    *,
    title: str | None = None,
    artist: str | None = None,
    album: str | None = None,
    album_artist: str | None = None,
) -> None:
    _write_wav(path)
    audio = mutagen.File(path)
    assert audio is not None
    audio.add_tags()
    if title is not None:
        audio.tags.add(TIT2(encoding=3, text=title))
    if artist is not None:
        audio.tags.add(TPE1(encoding=3, text=artist))
    if album is not None:
        audio.tags.add(TALB(encoding=3, text=album))
    if album_artist is not None:
        audio.tags.add(TPE2(encoding=3, text=album_artist))
    audio.save()


def _write_flac(
    path: Path,
    *,
    title: str = "Sample Song",
    artist: str | None = "Sample Artist",
    album: str = "Sample Album",
    album_artist: str | None = None,
) -> None:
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
            "2",
            "-ar",
            "44100",
            "-c:a",
            "flac",
            "-y",
            str(path),
        ],
        check=True,
    )
    flac = FLAC(path)
    flac["title"] = [title]
    if artist is not None:
        flac["artist"] = [artist]
    flac["album"] = [album]
    if album_artist is not None:
        flac["albumartist"] = [album_artist]
    flac.save()


def _write_mp4_as_flac(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_m4a = path.with_suffix(".tmp.m4a")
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
            "-c:a",
            "aac",
            "-y",
            str(tmp_m4a),
        ],
        check=True,
    )
    tmp_m4a.replace(path)


def _configure_library_api(monkeypatch, library_dir: Path, config_dir: Path):
    from tests.library_scan_support import index_test_handle

    library_api = index_test_handle()

    class FakeSettings:
        data = SimpleNamespace(download_base_path=str(library_dir), scan_paths="")

    monkeypatch.setattr(library_api, "Settings", FakeSettings)
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(config_dir))
    monkeypatch.setattr(
        "tidal_dl.helper.release_enrichment.schedule_album_enrichment",
        lambda: None,
    )
    monkeypatch.setattr(library_api, "library_db", lambda: _open_api_db(config_dir))
    library_api.invalidate_library_db()
    return library_api


def _open_api_db(config_dir: Path) -> LibraryDB:
    db = LibraryDB(config_dir / "library.db")
    db.open()
    return db


def _seed_v13_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE scanned (
            path TEXT PRIMARY KEY,
            isrc TEXT,
            status TEXT NOT NULL,
            artist TEXT,
            title TEXT,
            album TEXT,
            album_artist TEXT,
            release_date TEXT,
            track_number INTEGER,
            track_total INTEGER,
            disc_number INTEGER,
            disc_total INTEGER,
            musicbrainz_release_id TEXT,
            musicbrainz_release_group_id TEXT,
            provider_namespace TEXT,
            provider_album_id TEXT,
            barcode TEXT,
            duration INTEGER,
            quality TEXT,
            format TEXT,
            codec TEXT,
            metadata_complete INTEGER,
            play_count INTEGER DEFAULT 0,
            last_played INTEGER,
            genre TEXT,
            waveform TEXT,
            waveform_hires TEXT,
            art_available INTEGER,
            release_id TEXT,
            file_size INTEGER,
            file_mtime INTEGER,
            file_inode INTEGER,
            file_device INTEGER,
            missing_since INTEGER,
            path_key TEXT,
            scanned_at INTEGER NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE scanned_dirs (
            dir TEXT PRIMARY KEY,
            signature TEXT NOT NULL,
            checked_at INTEGER NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE album_grouping_assessments (
            pair_key TEXT PRIMARY KEY,
            left_signature TEXT NOT NULL,
            right_signature TEXT NOT NULL,
            score INTEGER NOT NULL,
            outcome TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            vetoes_json TEXT NOT NULL,
            contradictions_json TEXT NOT NULL,
            catalog_json TEXT NOT NULL DEFAULT '{}',
            user_decision TEXT,
            canonical_title TEXT,
            evaluated_at REAL NOT NULL,
            coverage REAL
        )"""
    )
    conn.execute("PRAGMA user_version = 13")
    conn.commit()
    conn.close()


class TestTransientReadErrorsAndUnreadableSettling:
    def test_mutagen_wrapped_os_error_propagates_from_read_metadata(self, tmp_path):
        missing = tmp_path / "missing.flac"
        with pytest.raises(OSError):
            read_metadata(missing, [tmp_path])
    def test_extract_os_error_ignores_suppressed_context(self):
        os_err = OSError(errno.EIO, "suppressed")
        parse_err = mutagen.MutagenError("bad tags")
        parse_err.__context__ = os_err
        parse_err.__cause__ = None
        assert _extract_os_error(parse_err) is None

    def test_extract_os_error_follows_explicit_cause(self):
        os_err = OSError(errno.EIO, "cause")
        wrap = mutagen.MutagenError("wrapped")
        wrap.__cause__ = os_err
        assert _extract_os_error(wrap) is os_err

    def test_transient_os_error_during_reconcile_skips_stub_and_recovers_next_sync(
        self, tmp_path, monkeypatch,
    ):
        library_dir = tmp_path / "Music"
        track = library_dir / "Artist A" / "Album A" / "01-artist_a-song_one-repack.flac"
        _write_flac(track, title="Song One", artist="Artist A", album="Album A")
        library_api = _configure_library_api(monkeypatch, library_dir, tmp_path)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        db.close()

        original_mutagen = library_api.MutagenFile

        def flaky_mutagen(path, *args, **kwargs):
            if Path(path) == track:
                raise mutagen.MutagenError(OSError(errno.EIO, "transient SMB read failure"))
            return original_mutagen(path, *args, **kwargs)

        import tidal_dl.helper.library_scanner as scanner_mod

        monkeypatch.setattr(scanner_mod, "MutagenFile", flaky_mutagen)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        reconciler = library_api._path_reconciler(db, [library_dir])
        reconciler.reconcile()
        db.commit()

        assert db.get(str(track)) is None
        assert canon_path(str(track.parent)) not in db.dir_signatures()

        monkeypatch.setattr(scanner_mod, "MutagenFile", original_mutagen)
        reconciler.reconcile()
        db.commit()

        healed = db.get(str(track))
        assert healed is not None
        assert healed["artist"] == "Artist A"
        assert healed["album"] == "Album A"
        assert healed["title"] == "Song One"
        assert healed["metadata_source"] == "embedded"
        assert healed["metadata_complete"] == 1
        assert canon_path(str(track.parent)) in db.dir_signatures()
        db.close()

    def test_transient_os_error_during_background_scan_skips_stub_and_retries(
        self, tmp_path, monkeypatch,
    ):
        library_dir = tmp_path / "Music"
        track = library_dir / "Artist B" / "Album B" / "01 Song.flac"
        _write_flac(track, title="Song", artist="Artist B", album="Album B")
        library_api = _configure_library_api(monkeypatch, library_dir, tmp_path)

        original_read = library_api._read_metadata

        def flaky_read(path, scan_dirs=None):
            if Path(path) == track:
                raise OSError(errno.EIO, "nas hiccup")
            return original_read(path, scan_dirs)

        monkeypatch.setattr(library_api, "_read_metadata", flaky_read)
        library_api._scan_running = True
        library_api._background_scan(False)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        assert db.get(str(track)) is None
        assert canon_path(str(track.parent)) not in db.dir_signatures()
        db.close()

        monkeypatch.setattr(library_api, "_read_metadata", original_read)
        library_api._scan_running = True
        library_api._background_scan(False)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        row = db.get(str(track))
        assert row is not None
        assert row["artist"] == "Artist B"
        assert row["title"] == "Song"
        assert row["metadata_source"] == "embedded"
        db.close()

    def test_moved_file_oserror_preserves_identity_via_inode(
        self, tmp_path, monkeypatch,
    ):
        """Transient tag I/O on the new path must still migrate play data."""
        library_dir = tmp_path / "Music"
        old_path = library_dir / "Artist" / "Album" / "01 Song.flac"
        new_path = library_dir / "Artist" / "Album Remaster" / "01 Song.flac"
        _write_flac(old_path, title="Song", artist="Artist", album="Album")

        library_api = _configure_library_api(monkeypatch, library_dir, tmp_path)
        library_api._scan_running = True
        library_api._background_scan(False)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        # Play history stays attached to the canonical path through migrate_path.
        with db.write_transaction():
            db._conn.execute(
                "UPDATE scanned SET play_count = 7, last_played = 12345 WHERE path = ?",
                (str(old_path),),
            )
        db.commit()
        assert db.get(str(old_path)) is not None
        db.close()

        new_path.parent.mkdir(parents=True, exist_ok=True)
        old_path.rename(new_path)

        original_read = library_api._read_metadata

        def flaky_new_path(path, scan_dirs=None):
            if Path(path) == new_path:
                raise OSError(errno.EIO, "nas hiccup on moved file")
            return original_read(path, scan_dirs)

        monkeypatch.setattr(library_api, "_read_metadata", flaky_new_path)
        library_api._scan_running = True
        library_api._background_scan(False)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        assert db.get(str(old_path)) is None
        moved = db.get(str(new_path))
        assert moved is not None
        assert moved["play_count"] == 7
        assert moved["last_played"] == 12345
        # COALESCE on migrate keeps prior identity when the new-path read fails.
        assert moved["artist"] == "Artist"
        assert moved["title"] == "Song"
        assert moved["album"] == "Album"
        db.close()

    def test_reconcile_oserror_keeps_appeared_stat_identity(
        self, tmp_path, monkeypatch,
    ):
        library_dir = tmp_path / "Music"
        old_path = library_dir / "A" / "Alb" / "track.flac"
        new_dir = library_dir / "B" / "Alb"
        new_path = new_dir / "track.flac"
        _write_flac(old_path, title="Track", artist="A", album="Alb")

        library_api = _configure_library_api(monkeypatch, library_dir, tmp_path)
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        reconciler = library_api._path_reconciler(db, [library_dir])
        reconciler.reconcile()
        with db.write_transaction():
            db._conn.execute(
                "UPDATE scanned SET play_count = 3 WHERE path = ?",
                (str(old_path),),
            )
        db.commit()

        new_dir.mkdir(parents=True, exist_ok=True)
        old_path.rename(new_path)

        original_read = library_api._read_metadata

        def flaky(path, scan_dirs=None):
            if Path(path) == new_path:
                raise OSError(errno.EIO, "transient")
            return original_read(path, scan_dirs)

        monkeypatch.setattr(library_api, "_read_metadata", flaky)
        # Rebind reconciler so read_metadata picks up the monkeypatch.
        reconciler = library_api._path_reconciler(db, [library_dir])
        result = reconciler.reconcile()
        db.commit()

        assert (str(old_path), str(new_path)) in set(result.migrations)
        moved = db.get(str(new_path))
        assert moved is not None
        assert moved["play_count"] == 3
        assert moved["artist"] == "A"
        assert moved["title"] == "Track"
        assert db.get(str(old_path)) is None
        # Appeared path must not be re-indexed as a NULL stub after migrate.
        assert moved["status"] != "unreadable" or moved["artist"] == "A"
        db.close()

    def test_extension_mismatched_flac_settles_unreadable_until_stat_changes(
        self, tmp_path, monkeypatch,
    ):
        library_dir = tmp_path / "Music"
        broken = library_dir / "Bad Artist" / "Bad Album" / "01 - Mismatched.flac"
        _write_mp4_as_flac(broken)
        library_api = _configure_library_api(monkeypatch, library_dir, tmp_path)

        reads: list[str] = []
        original_read = library_api._read_metadata

        def tracking_read(path, scan_dirs=None):
            reads.append(str(path))
            return original_read(path, scan_dirs)

        monkeypatch.setattr(library_api, "_read_metadata", tracking_read)

        library_api._scan_running = True
        library_api._background_scan(False)

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        row = db.get(str(broken))
        assert row is not None
        assert row["status"] == "unreadable"
        assert row["metadata_complete"] == 1
        assert db.metadata_repair_worklist() == []
        assert len(reads) == 1
        db.close()

        # Subsequent normal sync and rescan must not re-open settled unreadable files.
        library_api._scan_running = True
        library_api._background_scan(True, force=False)
        assert len(reads) == 1

        # Replacing the file on disk with a valid FLAC updates size/mtime and heals on rescan.
        _write_flac(broken, title="Mismatched Fixed", artist="Fixed Artist", album="Fixed Album")
        library_api._scan_running = True
        library_api._background_scan(True, force=False)
        assert len(reads) == 2

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        healed = db.get(str(broken))
        assert healed["status"] == "needs_isrc"
        assert healed["artist"] == "Fixed Artist"
        assert healed["title"] == "Mismatched Fixed"
        assert healed["metadata_source"] == "embedded"
        db.close()


class TestMigrationSelfHealAndLibraryApi:
    def test_v13_to_v14_self_heals_poisoned_and_untagged_rows_on_unchanged_dirs(
        self, tmp_path, monkeypatch, client,
    ):
        library_dir = tmp_path / "Music"
        healthy = library_dir / "Alpha" / "First Album" / "01 Healthy.flac"
        poisoned = library_dir / "Paul Artist" / "The Album" / "01-paul_artist-obvious_child-repack.flac"
        buried = library_dir / "Journey Band" / "Essential" / "15 - Escape.flac"
        soundtrack = library_dir / "Soundtrack Galaxy" / "Forgotten Places.wav"
        mismatched = library_dir / "Broken Band" / "Broken" / "01 - Broken.flac"

        _write_flac(healthy, title="Healthy", artist="Alpha", album="First Album")
        _write_flac(poisoned, title="Obvious Child", artist="Paul Artist", album="The Album")
        _write_flac(buried, title="Escape", artist="Journey Band", album="Essential")
        _write_wav(soundtrack)
        _write_mp4_as_flac(mismatched)

        before_bytes = {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for p in (healthy, poisoned, buried, soundtrack, mismatched)
        }

        db_path = tmp_path / "library.db"
        _seed_v13_db(db_path)

        # Compute current directory signatures so the fast path matches!
        temp_rec = PathReconciler(None, [library_dir], read_metadata=lambda p: None)
        current_dirs, _ = temp_rec.walk_dirs()

        conn = sqlite3.connect(str(db_path))
        for dir_key, info in current_dirs.items():
            conn.execute(
                "INSERT INTO scanned_dirs (dir, signature, checked_at) VALUES (?, ?, 1000)",
                (dir_key, info.signature),
            )
        conn.execute(
            """INSERT INTO scanned (
                   path, status, artist, title, album, format, codec,
                   metadata_complete, file_size, file_mtime, file_inode, file_device, scanned_at
               ) VALUES (?, 'tagged', 'Alpha', 'Healthy', 'First Album', 'FLAC', 'flac',
                         1, ?, ?, ?, ?, 1000)""",
            (
                str(healthy),
                healthy.stat().st_size,
                int(healthy.stat().st_mtime),
                healthy.stat().st_ino,
                healthy.stat().st_dev,
            ),
        )
        conn.execute(
            """INSERT INTO scanned (
                   path, status, artist, title, album, format, codec,
                   metadata_complete, file_size, file_mtime, file_inode, file_device, scanned_at
               ) VALUES (?, 'needs_isrc', NULL, NULL, NULL, NULL, 'unknown', 1, ?, ?, ?, ?, 1000)""",
            (
                str(poisoned),
                poisoned.stat().st_size,
                int(poisoned.stat().st_mtime),
                poisoned.stat().st_ino,
                poisoned.stat().st_dev,
            ),
        )
        conn.execute(
            """INSERT INTO scanned (
                   path, status, artist, title, album, format, codec,
                   metadata_complete, file_size, file_mtime, file_inode, file_device, scanned_at
               ) VALUES (?, 'unreadable', NULL, NULL, NULL, NULL, 'unknown', 1, ?, ?, ?, ?, 1000)""",
            (
                str(buried),
                buried.stat().st_size,
                int(buried.stat().st_mtime),
                buried.stat().st_ino,
                buried.stat().st_dev,
            ),
        )
        conn.execute(
            """INSERT INTO scanned (
                   path, status, artist, title, album, format, codec,
                   metadata_complete, file_size, file_mtime, file_inode, file_device, scanned_at
               ) VALUES (?, 'needs_isrc', 'Unknown Artist', 'Forgotten Places',
                         'Unknown Album', 'WAV', 'pcm', 1, ?, ?, ?, ?, 1000)""",
            (
                str(soundtrack),
                soundtrack.stat().st_size,
                int(soundtrack.stat().st_mtime),
                soundtrack.stat().st_ino,
                soundtrack.stat().st_dev,
            ),
        )
        conn.execute(
            """INSERT INTO scanned (
                   path, status, artist, title, album, format, codec,
                   metadata_complete, file_size, file_mtime, file_inode, file_device, scanned_at
               ) VALUES (?, 'unreadable', NULL, NULL, NULL, NULL, 'unknown', 1, ?, ?, ?, ?, 1000)""",
            (
                str(mismatched),
                mismatched.stat().st_size,
                int(mismatched.stat().st_mtime),
                mismatched.stat().st_ino,
                mismatched.stat().st_dev,
            ),
        )
        conn.commit()
        conn.close()

        library_api = _configure_library_api(monkeypatch, library_dir, tmp_path)
        opened: list[str] = []
        original_read = library_api._read_metadata

        def tracking_read(path, scan_dirs=None):
            opened.append(str(path))
            return original_read(path, scan_dirs)

        monkeypatch.setattr(library_api, "_read_metadata", tracking_read)

        # Normal scan hits unchanged-dir-signature fast path, yet drains repair worklist.
        library_api._scan_running = True
        library_api._background_scan(False)

        assert str(healthy) not in opened
        assert {str(poisoned), str(buried), str(soundtrack), str(mismatched)}.issubset(set(opened))

        db = LibraryDB(db_path)
        db.open()
        assert db.get(str(healthy))["metadata_source"] == "embedded"
        assert db.get(str(poisoned))["artist"] == "Paul Artist"
        assert db.get(str(poisoned))["metadata_source"] == "embedded"
        assert db.get(str(buried))["artist"] == "Journey Band"
        assert db.get(str(buried))["status"] == "needs_isrc"
        assert db.get(str(soundtrack))["album"] == "Soundtrack Galaxy"
        assert db.get(str(soundtrack))["artist"] == "Unknown Artist"
        assert db.get(str(soundtrack))["metadata_source"] == "unresolved"
        assert db.get(str(mismatched))["status"] == "unreadable"
        assert db.get(str(mismatched))["metadata_complete"] == 1
        db.close()

        # Verify sorting through real HTTP API endpoints: Unknown Artist / Unknown Album last.
        by_artist = client.get("/api/library?sort=artist&limit=50", headers=client._host_header)
        assert by_artist.status_code == 200
        artists_order = [t["artist"] for t in by_artist.json()["tracks"]]
        assert artists_order == ["Alpha", "Journey Band", "Paul Artist", "Unknown Artist"]

        artists_resp = client.get("/api/library/artists", headers=client._host_header)
        assert artists_resp.status_code == 200
        assert [a["name"] for a in artists_resp.json()["artists"]] == [
            "Alpha",
            "Journey Band",
            "Paul Artist",
            "Unknown Artist",
        ]

        for p, expected in before_bytes.items():
            assert (p.read_bytes(), p.stat().st_mtime_ns) == expected

    def test_wav_raw_id3_and_albumartist_fallback_and_sorting_and_grouping(
        self, tmp_path, monkeypatch, client,
    ):
        library_dir = tmp_path / "Music"
        wav_track = library_dir / "Folder Ignored" / "01 - Raw Wav.wav"
        aa_track = library_dir / "Various" / "Collab Album" / "01 - Duet.flac"
        loose_a = library_dir / "Loose One.wav"
        loose_b = library_dir / "Loose Two.wav"

        _write_tagged_wav(wav_track, title="WAV Title", artist="Zebra WAV", album="WAV Album")
        _write_flac(aa_track, title="Duet", artist=None, album="Collab Album", album_artist="Album Artist Only")
        _write_wav(loose_a)
        _write_wav(loose_b)

        library_api = _configure_library_api(monkeypatch, library_dir, tmp_path)
        library_api._scan_running = True
        library_api._background_scan(False)

        # Also insert a literal NULL-artist row to prove NULL sorts alongside Unknown Artist at the end.
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        db.record(
            str(library_dir / "Null Row.wav"),
            status="needs_isrc",
            artist=None,
            title="Null Row",
            album=None,
            metadata_complete=True,
        )
        db.commit()

        assert db.get(str(wav_track))["metadata_source"] == "embedded"
        assert db.get(str(aa_track))["artist"] == "Album Artist Only"
        assert db.get(str(aa_track))["metadata_source"] == "embedded"

        # Unknown Artist sorts after Zebra WAV.
        tracks_artist = client.get("/api/library?sort=artist&limit=50", headers=client._host_header).json()["tracks"]
        assert [t["artist"] for t in tracks_artist[:2]] == ["Album Artist Only", "Zebra WAV"]
        assert all(t["artist"] == "Unknown Artist" for t in tracks_artist[2:])

        # Unknown Album sorts after WAV Album.
        tracks_album = client.get("/api/library?sort=album&limit=50", headers=client._host_header).json()["tracks"]
        assert [t["album"] for t in tracks_album[:2]] == ["Collab Album", "WAV Album"]
        assert all(t["album"] == "Unknown Album" for t in tracks_album[2:])

        # Unknown Album must never become a Duplicate Release Candidate.
        from tidal_dl.helper.release_gallery import ReleaseGallery

        cards = [c.to_dict() for c in ReleaseGallery(db).regroup()]
        unknown_cards = [c for c in cards if c["name"] == "Unknown Album"]
        for card in unknown_cards:
            assert card["possible_duplicate"] is False
            assert card["assessments"] == []
        db.close()


class TestIsrcRegistrationPreservesExistingMetadata:
    def test_register_isrc_path_and_cli_record_do_not_clobber_metadata(self, tmp_path):
        track = tmp_path / "Artist" / "Album" / "01 Song.flac"
        track.parent.mkdir(parents=True)
        track.write_bytes(b"")

        db = LibraryDB(tmp_path / "library.db")
        db.open()

        db.record(
            str(track),
            status="needs_isrc",
            artist="Keep Artist",
            title="Keep Title",
            album="Keep Album",
            metadata_complete=True,
            metadata_source="embedded",
        )
        db.register_isrc_path("USABC1234567", track, commit=True)

        preserved = db.get(str(track))
        assert preserved["artist"] == "Keep Artist"
        assert preserved["title"] == "Keep Title"
        assert preserved["album"] == "Keep Album"
        assert preserved["isrc"] == "USABC1234567"
        assert preserved["status"] == "tagged"
        assert preserved["metadata_complete"] == 1
        assert preserved["metadata_source"] == "embedded"

        # CLI tag-isrc conflict path (`preserve_metadata=True`, `metadata_complete=False`).
        db.record(
            str(track),
            status="no_tags",
            metadata_complete=False,
            preserve_metadata=True,
        )
        db.commit()
        after_cli = db.get(str(track))
        assert after_cli["status"] == "tagged"
        assert after_cli["artist"] == "Keep Artist"
        assert after_cli["title"] == "Keep Title"
        assert after_cli["album"] == "Keep Album"
        assert after_cli["metadata_complete"] == 1

        # Brand-new ISRC-only stub stays incomplete so next sync populates full tags.
        fresh = tmp_path / "Artist" / "Album" / "02 Fresh.flac"
        fresh.write_bytes(b"")
        db.register_isrc_path("USXYZ7654321", fresh, commit=True)
        stub = db.get(str(fresh))
        assert stub["status"] == "downloaded"
        assert stub["isrc"] == "USXYZ7654321"
        assert stub["metadata_complete"] == 0
        assert any(r["path"] == stub["path"] for r in db.metadata_repair_worklist())
        db.close()


class TestResolveLocalMetadataMatrix:
    @pytest.mark.parametrize(
        ("rel_path", "tags", "expected", "expected_source"),
        [
            (
                "Loose Song.m4a",
                {"title": "", "artist": "", "album": ""},
                {"name": "Loose Song", "artist": "Unknown Artist", "album": "Unknown Album"},
                "unresolved",
            ),
            (
                "Soundtrack Galaxy/Forgotten Places.mp3",
                {"title": "", "artist": "", "album": ""},
                {"name": "Forgotten Places", "artist": "Unknown Artist", "album": "Soundtrack Galaxy"},
                "unresolved",
            ),
            (
                "Artist Two - Album Two/03 - Track Name.flac",
                {"title": "", "artist": "", "album": ""},
                {"name": "Track Name", "artist": "Artist Two", "album": "Album Two"},
                "inferred",
            ),
            (
                "Folder Artist/Folder Album/01 - Anti-Hero.flac",
                {"title": "", "artist": "", "album": ""},
                {"name": "Anti-Hero", "artist": "Folder Artist", "album": "Folder Album"},
                "inferred",
            ),
            (
                "Compilation/Hits/01 - Guest Artist - Song Title.mp3",
                {"title": "", "artist": "", "album": ""},
                {"name": "Guest Artist - Song Title", "artist": "Compilation", "album": "Hits"},
                "inferred",
            ),
            (
                "Soundtrack Galaxy/01 - Artist Name - Track Title.mp3",
                {"title": "", "artist": "", "album": ""},
                {"name": "Track Title", "artist": "Artist Name", "album": "Soundtrack Galaxy"},
                "inferred",
            ),
            (
                "Sample Artist/The Album/01-sample_artist-the_obvious_child-repack-remastered.flac",
                {"title": "", "artist": "", "album": ""},
                {"name": "The Obvious Child", "artist": "Sample Artist", "album": "The Album"},
                "inferred",
            ),
            (
                "Sample Artist/The Album/13-sample_artist-the_coast_(work-in-progress)_(bonus_track)-repack-remastered.flac",
                {"title": "", "artist": "", "album": ""},
                {
                    "name": "The Coast (Work-In-Progress) (Bonus Track)",
                    "artist": "Sample Artist",
                    "album": "The Album",
                },
                "inferred",
            ),
            (
                "Scene Artist/Petal/01-scene_artist-kiss_me-af989c.flac",
                {"title": "", "artist": "", "album": ""},
                {"name": "Kiss Me", "artist": "Scene Artist", "album": "Petal"},
                "inferred",
            ),
            (
                "#recycle/Soundtrack Galaxy/08 Menu Groove Edit.wav",
                {"title": "", "artist": "", "album": ""},
                {"name": "Menu Groove Edit", "artist": "Unknown Artist", "album": "Unknown Album"},
                "unresolved",
            ),
            (
                "Wrong Folder/Wrong Album/01-wrong_artist-wrong_title-repack.flac",
                {"title": "Real Title", "artist": "Real Artist", "album": "Real Album"},
                {"name": "Real Title", "artist": "Real Artist", "album": "Real Album"},
                "embedded",
            ),
        ],
    )
    def test_fallback_resolution_matrix(
        self, tmp_path, rel_path, tags, expected, expected_source,
    ):
        root = tmp_path / "Music"
        file_path = root / rel_path
        resolved_plain = resolve_local_metadata(file_path, [root], **tags)
        resolved, source = resolve_local_metadata_with_source(file_path, [root], **tags)

        assert resolved_plain == expected
        assert resolved == expected
        assert source == expected_source


class TestSceneSlugTailRequirement:
    def test_descriptive_hyphenated_stem_is_not_split_as_scene(self):
        assert _parse_untagged_filename("01-some_descriptive_title-here") == (
            "",
            "some_descriptive_title-here",
            False,
        )

    def test_single_hyphen_stem_is_not_split_as_scene(self):
        assert _parse_untagged_filename("04 song_name-remix") == (
            "",
            "song_name-remix",
            False,
        )

    def test_resolve_keeps_full_descriptive_title(self, tmp_path):
        root = tmp_path / "Music"
        file_path = root / "Folder Artist" / "Folder Album" / "01-some_descriptive_title-here.flac"
        resolved, source = resolve_local_metadata_with_source(file_path, [root])

        assert resolved == {
            "name": "some_descriptive_title-here",
            "artist": "Folder Artist",
            "album": "Folder Album",
        }
        assert source == "inferred"

    def test_resolve_keeps_full_single_hyphen_title(self, tmp_path):
        root = tmp_path / "Music"
        file_path = root / "04 song_name-remix.flac"
        resolved = resolve_local_metadata(file_path, [root])

        assert resolved["name"] == "song_name-remix"
        assert resolved["artist"] == "Unknown Artist"

    def test_scene_release_tokens_still_split(self):
        assert _parse_untagged_filename("Artist-Someone_Like_You-WEB-REPACK") == (
            "Artist",
            "Someone Like You",
            True,
        )

    def test_scene_hex_hash_tail_still_splits(self):
        assert _parse_untagged_filename("scene_artist-kiss_me-af989c") == (
            "Scene Artist",
            "Kiss Me",
            True,
        )

    def test_hyphenated_numeric_name_is_not_split_as_scene(self):
        assert _parse_untagged_filename("Blink-182-1999") == (
            "",
            "Blink-182-1999",
            False,
        )
    def test_scene_uppercase_hex_tail_splits_and_title_cases(self):
        # Existing hex regex requires digit + a-f; casefold so all-caps CRC tails match.
        assert _parse_untagged_filename("Artist-Some_Song-ABCDEF12") == (
            "Artist",
            "Some Song",
            True,
        )
        assert _parse_untagged_filename("Artist-Some_Song-AF989C") == (
            "Artist",
            "Some Song",
            True,
        )

    def test_scene_all_caps_segments_title_case(self):
        assert _parse_untagged_filename("ADELE-SOMEONE_LIKE_YOU-WEB") == (
            "Adele",
            "Someone Like You",
            True,
        )


class TestDiscFolderAlbumInference:
    def test_multi_disc_subfolder_uses_parent_album(self, tmp_path):
        root = tmp_path / "Music"
        path = root / "Artist" / "Great Album" / "CD1" / "01 track.flac"
        assert structured_path_metadata(path, [root]) == ("Artist", "Great Album")

    def test_disc_folder_without_album_parent_is_empty_album(self, tmp_path):
        root = tmp_path / "Music"
        path = root / "Artist" / "Disc 1" / "01 track.flac"
        assert structured_path_metadata(path, [root]) == ("Artist", "")
        resolved = resolve_local_metadata(path, [root], title="Track")
        assert resolved["album"] == "Unknown Album"
        assert resolved["artist"] == "Artist"

    def test_disk_two_case_insensitive(self, tmp_path):
        root = tmp_path / "Music"
        path = root / "Band" / "LP" / "Disk 2" / "02.flac"
        assert structured_path_metadata(path, [root]) == ("Band", "LP")

    def test_two_level_layout_unchanged(self, tmp_path):
        root = tmp_path / "Music"
        path = root / "Artist - Album" / "01.flac"
        assert structured_path_metadata(path, [root]) == ("Artist", "Album")
    def test_nested_disc_folders_use_album_parent(self, tmp_path):
        root = tmp_path / "Music"
        path = root / "Artist" / "Album" / "CD1" / "CD2" / "01.flac"
        assert structured_path_metadata(path, [root]) == ("Artist", "Album")

    def test_nested_disc_folders_only_yield_empty_album(self, tmp_path):
        root = tmp_path / "Music"
        path = root / "Artist" / "CD1" / "CD2" / "01.flac"
        assert structured_path_metadata(path, [root]) == ("Artist", "")

    def test_disc_separators_underscore_hyphen_dot_are_disc_folders(self, tmp_path):
        root = tmp_path / "Music"
        for disc_name in ("Disc_1", "CD-1", "CD.1", "Disk_02", "CD-1."):
            path = root / "Artist" / "Great Album" / disc_name / "01 track.flac"
            assert structured_path_metadata(path, [root]) == ("Artist", "Great Album"), disc_name

    def test_self_titled_three_level_keeps_album_name(self, tmp_path):
        root = tmp_path / "Music"
        path = root / "Artist" / "Artist" / "01.flac"
        assert structured_path_metadata(path, [root]) == ("Artist", "Artist")
        with_disc = root / "Artist" / "Artist" / "CD1" / "01.flac"
        assert structured_path_metadata(with_disc, [root]) == ("Artist", "Artist")

    def test_disc_only_under_artist_still_empty_album(self, tmp_path):
        root = tmp_path / "Music"
        path = root / "Artist" / "Disc_1" / "01.flac"
        assert structured_path_metadata(path, [root]) == ("Artist", "")
        path_hyphen = root / "Artist" / "CD-1" / "01.flac"
        assert structured_path_metadata(path_hyphen, [root]) == ("Artist", "")
