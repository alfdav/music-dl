"""Scan and reconcile stay metadata-only; waveforms extract lazily on playback."""

from __future__ import annotations

from pathlib import Path

from tests.library_scan_support import write_wav
from tidal_dl.helper.library_db import LibraryDB


def _forbid_waveform(monkeypatch):
    def fail(path: Path):
        raise AssertionError(f"scan must not extract waveform for {path}")

    monkeypatch.setattr("tidal_dl.helper.waveform.extract_both", fail)


def _assert_rows_without_waveform(db: LibraryDB, paths: list[Path]) -> None:
    for path in paths:
        row = db.get(str(path))
        assert row is not None
        assert row["waveform"] is None
        assert row["waveform_hires"] is None
        assert row["title"]


def test_background_scan_skips_waveform_extraction(library_scan_env, monkeypatch) -> None:
    lib, root, tmp_path = library_scan_env
    paths = [root / "Artist" / "Album" / f"{i}.wav" for i in range(3)]
    for path in paths:
        write_wav(path, 8)
    _forbid_waveform(monkeypatch)

    lib.run_scan_blocking()

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _assert_rows_without_waveform(db, paths)
    db.close()


def test_reconcile_skips_waveform_extraction(library_scan_env, monkeypatch) -> None:
    lib, root, tmp_path = library_scan_env
    paths = [root / "Artist" / "Album" / f"{i}.wav" for i in range(3)]
    for path in paths:
        write_wav(path, 8)
    _forbid_waveform(monkeypatch)

    lib.run_heal_blocking(force=True)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _assert_rows_without_waveform(db, paths)
    db.close()


def test_waveform_cache_rejects_changed_file(tmp_path) -> None:
    from tidal_dl.gui.api.playback import _waveform_cache_fresh

    track = tmp_path / "Song.flac"
    track.write_bytes(b"new")
    st = track.stat()
    assert _waveform_cache_fresh(
        {"file_size": st.st_size, "file_mtime": int(st.st_mtime)}, track
    )
    assert not _waveform_cache_fresh(
        {"file_size": st.st_size + 1, "file_mtime": int(st.st_mtime)}, track
    )
    assert not _waveform_cache_fresh({}, track)


def test_record_clears_waveform_when_file_identity_changes(tmp_path) -> None:
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    track = tmp_path / "Song.flac"
    track.write_bytes(b"first")
    db.record(
        str(track),
        status="tagged",
        title="Song",
        file_size=5,
        file_mtime=10,
    )
    db.set_waveform(str(track), "[1]", "[1]")

    db.record(
        str(track),
        status="tagged",
        title="Song",
        file_size=6,
        file_mtime=20,
    )
    row = db.get(str(track))
    assert row is not None
    assert row["waveform"] is None
    assert row["waveform_hires"] is None
    db.close()


def test_record_clears_legacy_waveform_when_identity_is_first_set(tmp_path) -> None:
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    track = tmp_path / "Song.flac"
    track.write_bytes(b"first")
    db.record(str(track), status="tagged", title="Song")
    db.set_waveform(str(track), "[1]", "[1]")

    db.record(
        str(track),
        status="tagged",
        title="Song",
        file_size=5,
        file_mtime=10,
    )
    row = db.get(str(track))
    assert row is not None
    assert row["waveform"] is None
    assert row["waveform_hires"] is None

    db.set_waveform(
        str(track),
        "[2]",
        "[2]",
        file_size=5,
        file_mtime=10,
    )
    row = db.get(str(track))
    assert row is not None
    assert row["file_size"] == 5
    assert row["file_mtime"] == 10
    assert row["waveform"] == "[2]"
    db.close()
