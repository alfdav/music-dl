"""Waveform extraction during scan and reconcile runs ffmpeg concurrently."""

from __future__ import annotations

import threading
from pathlib import Path

from tests.library_scan_support import write_wav
from tidal_dl.helper import library_index
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.waveform import peaks_to_json


def _parallel_extract_both(parties: int, calls: list[str]):
    barrier = threading.Barrier(parties, timeout=5)

    def extract(path: Path):
        calls.append(str(path))
        barrier.wait()
        return [0.5, 1.0], [0.25, 0.5]

    return extract


def _assert_rows_have_waveform(db: LibraryDB, paths: list[Path]) -> None:
    expected = peaks_to_json([0.5, 1.0])
    expected_hires = peaks_to_json([0.25, 0.5])
    for path in paths:
        row = db.get(str(path))
        assert row is not None
        assert row["waveform"] == expected
        assert row["waveform_hires"] == expected_hires


def test_extract_waveform_json_runs_paths_concurrently(monkeypatch, tmp_path) -> None:
    paths = [tmp_path / f"{i}.wav" for i in range(3)]
    calls: list[str] = []
    monkeypatch.setattr(
        "tidal_dl.helper.waveform.extract_both",
        _parallel_extract_both(len(paths), calls),
    )

    result = library_index._extract_waveform_json(paths)

    assert sorted(calls) == sorted(str(path) for path in paths)
    for path in paths:
        assert result[path] == (peaks_to_json([0.5, 1.0]), peaks_to_json([0.25, 0.5]))


def test_extract_waveform_json_keeps_none_results(monkeypatch, tmp_path) -> None:
    paths = [tmp_path / f"{i}.wav" for i in range(3)]
    monkeypatch.setattr(
        "tidal_dl.helper.waveform.extract_both",
        lambda path: None if path.name == "1.wav" else ([0.5, 1.0], [0.25, 0.5]),
    )

    result = library_index._extract_waveform_json(paths)

    assert result[tmp_path / "1.wav"] is None
    assert result[tmp_path / "0.wav"] == (peaks_to_json([0.5, 1.0]), peaks_to_json([0.25, 0.5]))


def test_background_scan_extracts_waveforms_concurrently(library_scan_env, monkeypatch) -> None:
    lib, root, tmp_path = library_scan_env
    paths = [root / "Artist" / "Album" / f"{i}.wav" for i in range(3)]
    for path in paths:
        write_wav(path, 8)
    calls: list[str] = []
    monkeypatch.setattr(
        "tidal_dl.helper.waveform.extract_both",
        _parallel_extract_both(len(paths), calls),
    )

    lib.run_scan_blocking()

    assert sorted(calls) == sorted(str(path) for path in paths)
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _assert_rows_have_waveform(db, paths)
    db.close()


def test_reconcile_extracts_waveforms_concurrently(library_scan_env, monkeypatch) -> None:
    lib, root, tmp_path = library_scan_env
    paths = [root / "Artist" / "Album" / f"{i}.wav" for i in range(3)]
    for path in paths:
        write_wav(path, 8)
    calls: list[str] = []
    monkeypatch.setattr(
        "tidal_dl.helper.waveform.extract_both",
        _parallel_extract_both(len(paths), calls),
    )

    lib.run_heal_blocking(force=True)

    assert sorted(calls) == sorted(str(path) for path in paths)
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _assert_rows_have_waveform(db, paths)
    db.close()
