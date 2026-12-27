"""Scan metadata reuse: FLAC parses once for metadata and art; MP3/MP4 art detection may fall back to a second raw parse."""

from __future__ import annotations

import subprocess
from pathlib import Path

from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover

from tidal_dl.helper import library_index, library_scanner

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _encode(path: Path, codec_args: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=0.05",
            "-ac", "1", "-ar", "44100", *codec_args, "-y", str(path),
        ],
        check=True,
    )
    return path


def _count_mutagen_calls(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    original = library_scanner.MutagenFile

    def counting(path, *args, **kwargs):
        calls.append((str(path), args, kwargs))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(library_scanner, "MutagenFile", counting)
    return calls


def test_flac_with_picture_parsed_once_and_art_detected(tmp_path, monkeypatch):
    track = _encode(tmp_path / "a.flac", ["-sample_fmt", "s16", "-c:a", "flac"])
    audio = FLAC(track)
    pic = Picture()
    pic.type = 3
    pic.mime = "image/png"
    pic.data = _PNG_1X1
    audio.add_picture(pic)
    audio.save()

    calls = _count_mutagen_calls(monkeypatch)
    meta = library_scanner.read_metadata(track)

    assert meta is not None
    assert meta["art_available"] is True
    assert len(calls) == 1


def test_mp3_apic_art_detected_from_raw_parse(tmp_path, monkeypatch):
    track = _encode(tmp_path / "a.mp3", ["-c:a", "libmp3lame", "-b:a", "128k"])
    id3 = ID3(track)
    id3.add(APIC(encoding=3, mime="image/png", type=3, desc="Cover", data=_PNG_1X1))
    id3.save(track)

    calls = _count_mutagen_calls(monkeypatch)
    meta = library_scanner.read_metadata(track)

    assert meta is not None
    assert meta["art_available"] is True
    assert len(calls) == 2


def test_mp4_covr_art_detected_and_missing_art_false(tmp_path, monkeypatch):
    with_art = _encode(tmp_path / "art.m4a", ["-c:a", "aac", "-b:a", "128k"])
    mp4 = MP4(with_art)
    mp4["covr"] = [MP4Cover(_PNG_1X1, imageformat=MP4Cover.FORMAT_PNG)]
    mp4.save()
    bare = _encode(tmp_path / "bare.m4a", ["-c:a", "aac", "-b:a", "128k"])

    calls = _count_mutagen_calls(monkeypatch)
    assert library_scanner.read_metadata(with_art)["art_available"] is True
    assert library_scanner.read_metadata(bare)["art_available"] is False
    assert {call[0] for call in calls} == {str(with_art), str(bare)}


def test_index_reuses_meta_art_without_reparsing(tmp_path, monkeypatch):
    track = _encode(tmp_path / "a.flac", ["-sample_fmt", "s16", "-c:a", "flac"])
    audio = FLAC(track)
    pic = Picture()
    pic.type = 3
    pic.mime = "image/png"
    pic.data = _PNG_1X1
    audio.add_picture(pic)
    audio.save()

    calls = _count_mutagen_calls(monkeypatch)
    meta = library_scanner.read_metadata(track)

    def fail_if_called(path):
        raise AssertionError("_has_local_art reparsed a file whose metadata was already read")

    assert len(calls) == 1
    monkeypatch.setattr(library_index, "_has_local_art", fail_if_called)
    assert library_index._meta_art(meta, track) is True


def test_has_local_art_still_detects_embedded_and_sibling_art(tmp_path):
    embedded = _encode(tmp_path / "embedded.flac", ["-sample_fmt", "s16", "-c:a", "flac"])
    audio = FLAC(embedded)
    pic = Picture()
    pic.type = 3
    pic.mime = "image/png"
    pic.data = _PNG_1X1
    audio.add_picture(pic)
    audio.save()

    bare = _encode(tmp_path / "sibling" / "bare.flac", ["-sample_fmt", "s16", "-c:a", "flac"])
    (bare.parent / "cover.jpg").write_bytes(_PNG_1X1)

    assert library_index._has_local_art(embedded) is True
    assert library_index._has_local_art(bare) is True
