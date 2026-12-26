"""ISRC extraction is cached per (path, mtime_ns, size) so sibling scans parse once."""

from __future__ import annotations

import os

import pytest

from tidal_dl.helper import library_scanner
from tidal_dl.helper.recording_identity import extract_audio_isrc


@pytest.fixture(autouse=True)
def _clear_isrc_cache():
    library_scanner._read_isrc_cached.cache_clear()
    yield
    library_scanner._read_isrc_cached.cache_clear()


def test_repeated_extract_parses_once_and_mtime_change_reparses(monkeypatch, tmp_path):
    track = tmp_path / "track.flac"
    track.write_bytes(b"x")
    calls: list[str] = []

    def fake_read(path):
        calls.append(str(path))
        return "USESK0000269"

    monkeypatch.setattr(library_scanner, "_read_isrc", fake_read)

    assert extract_audio_isrc(track) == "USESK0000269"
    assert extract_audio_isrc(track) == "USESK0000269"
    assert len(calls) == 1

    stat = track.stat()
    os.utime(track, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    assert extract_audio_isrc(track) == "USESK0000269"
    assert len(calls) == 2
