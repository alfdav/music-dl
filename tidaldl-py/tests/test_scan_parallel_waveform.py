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
