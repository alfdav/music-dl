"""Tests for verified cross-device file copy and move (issue #239)."""

from __future__ import annotations

import errno
import hashlib
import logging
from pathlib import Path
from threading import Event, Lock

import pytest
from tidalapi import Track

from tidal_dl.download import Download
from tidal_dl.download.files import safe_copy_file, safe_move_file
from tidal_dl.model.cfg import Settings as CfgSettings
from tidal_dl.model.downloader import DownloadSegmentResult, HiFiStreamManifest


def test_safe_copy_file_copies_large_payload_with_matching_digest(tmp_path: Path) -> None:
    src = tmp_path / "src" / "track.flac"
    dst = tmp_path / "dest" / "Artist" / "Album" / "track.flac"
    src.parent.mkdir(parents=True)
    payload = b"fLaC" + (b"\x11\x22\x33\x44\x55\x66\x77\x88" * 300_000)
    src.write_bytes(payload)

    returned = safe_copy_file(src, dst, verify=True, chunk_size=65536)

    assert returned == dst
    assert dst.is_file()
    assert dst.read_bytes() == payload
    assert list(dst.parent.glob(".*.part")) == []


def test_safe_copy_file_fails_closed_on_smb_zero_fill_corruption(tmp_path: Path) -> None:
    """Silent zero-fill after write must raise OSError and leave no corrupt destination."""
    src = tmp_path / "src.flac"
    dst = tmp_path / "smb" / "corrupt.flac"
    payload = b"fLaC" + (b"\xab\xcd\xef\x01" * 16_384)
    src.write_bytes(payload)

    def simulate_smb_zero_fill(staged: Path) -> None:
        size = staged.stat().st_size
        staged.write_bytes(b"\x00" * size)

    with pytest.raises(OSError, match="digest mismatch"):
        safe_copy_file(src, dst, verify=True, write_hook=simulate_smb_zero_fill)

    assert not dst.exists()
    assert list(dst.parent.glob(".*.part")) == []
    assert src.read_bytes() == payload


def test_safe_copy_file_fails_closed_on_size_mismatch(tmp_path: Path) -> None:
    src = tmp_path / "src.bin"
    dst = tmp_path / "dst" / "out.bin"
    src.write_bytes(b"fLaC" + b"abcd" * 1024)

    def truncate_staged(staged: Path) -> None:
        staged.write_bytes(b"\x00" * 10)

    with pytest.raises(OSError, match="size mismatch"):
        safe_copy_file(src, dst, verify=True, write_hook=truncate_staged)

    assert not dst.exists()
    assert list(dst.parent.glob(".*.part")) == []


def test_safe_move_file_exdev_fallback_preserves_source_on_corruption(tmp_path: Path) -> None:
    src = tmp_path / "staging" / "track.flac"
    dst = tmp_path / "mount" / "track.flac"
    src.parent.mkdir(parents=True)
    payload = b"fLaC" + (b"\x42\x99\x00\xff" * 8192)
    src.write_bytes(payload)

    def raise_exdev(_s: Path, _d: Path) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def corrupting_copy(s: Path, d: Path, *, verify: bool = True) -> Path:
        return safe_copy_file(
            s,
            d,
            verify=verify,
            write_hook=lambda staged: staged.write_bytes(b"\x00" * staged.stat().st_size),
        )

    with pytest.raises(OSError, match="digest mismatch"):
        safe_move_file(src, dst, verify=True, replace_fn=raise_exdev, copy_fn=corrupting_copy)

    assert src.read_bytes() == payload
    assert not dst.exists()

    # Successful cross-device move copies verified bytes and removes staging source.
    safe_move_file(src, dst, verify=True, replace_fn=raise_exdev)
    assert not src.exists()
    assert hashlib.sha256(dst.read_bytes()).hexdigest() == hashlib.sha256(payload).hexdigest()


def test_perform_actual_download_fails_closed_when_destination_write_fails(tmp_path: Path) -> None:
    """When moving into destination fails at items.py:661, download fails closed with error."""
    music = tmp_path / "music"
    music.mkdir()
    src_flac = tmp_path / "sample.flac"
    src_flac.write_bytes(b"fLaC\x00\x00\x00\x22" + b"\x00" * 34)

    class _Track(Track):
        id = 23901
        name = "SMB Corruption Check"
        full_name = "SMB Corruption Check"
        duration = 10
        track_num = 1
        volume_num = 1
        isrc = "US-SMB-00-00239"
        explicit = False
        allow_streaming = True
        artists = (type("A", (), {"name": "Artist"})(),)
        artist = artists[0]
        album = type(
            "Alb",
            (),
            {
                "name": "Album",
                "num_tracks": 1,
                "num_volumes": 1,
                "release_date": None,
                "artist": None,
                "artists": (),
                "image": staticmethod(lambda _s: ""),
            },
        )()

        def __init__(self) -> None:
            pass

    dest = music / "Artist" / "Album" / "01 - SMB Corruption Check.flac"
    dest.parent.mkdir(parents=True, exist_ok=True)

    class _FailingMoveDownload(Download):
        def _download(self, *, media, stream_manifest, path_file, event_stop=None):
            safe_copy_file(src_flac, path_file, verify=True)
            return True, path_file

        def _handle_metadata_and_extras(
            self, media, tmp_path_file, path_media_dst, is_parent_album, media_stream
        ):
            # Simulate an un-writable / conflicting destination directory right at final move.
            path_media_dst.mkdir(parents=True, exist_ok=True)

    cfg = CfgSettings()
    cfg.quality_audio = "LOSSLESS"
    cfg.skip_existing = False
    cfg.skip_duplicate_isrc = False
    cfg.download_delay = False
    tidal_obj = type("T", (), {"settings": type("S", (), {"data": cfg})(), "session": object()})()
    dl = _FailingMoveDownload(
        tidal_obj=tidal_obj,
        path_base=str(music),
        fn_logger=logging.getLogger("test_safe_file_transfer"),
        skip_existing=False,
        event_abort=Event(),
        event_run=Event(),
    )
    dl.event_run.set()
    dl.lock_tracks = Lock()

    manifest = HiFiStreamManifest(
        urls=["https://example.invalid/lossless"],
        file_extension=".flac",
        codecs="flac",
        audio_quality="LOSSLESS",
        bit_depth=16,
        sample_rate=44100,
    )
    ok, _out = dl._perform_actual_download(
        media=_Track(),
        path_media_dst=dest,
        stream_manifest=manifest,
        do_flac_extract=False,
        is_parent_album=False,
        media_stream=None,
    )
    assert ok is False
    assert "OSError:" in dl._take_item_failure(_Track())

    # Segment merge also flushes & writes valid concatenated bytes cleanly.
    seg1 = tmp_path / "seg1.part"
    seg2 = tmp_path / "seg2.part"
    merged = tmp_path / "merged.bin"
    seg1.write_bytes(b"fLaC\x00\x00")
    seg2.write_bytes(b"\x01\x02\x03")
    res = [
        DownloadSegmentResult(result=True, url="u1", path_segment=seg1, id_segment=1, error=None),
        DownloadSegmentResult(result=True, url="u2", path_segment=seg2, id_segment=2, error=None),
    ]
    assert dl._segments_merge(merged, res) is True
    assert merged.read_bytes() == b"fLaC\x00\x00\x01\x02\x03"
    assert not seg1.exists() and not seg2.exists()

    # If fsync fails, _segments_merge must return False and preserve segments.
    seg_a = tmp_path / "sega.part"
    seg_b = tmp_path / "segb.part"
    failed_merged = tmp_path / "failed_merged.bin"
    seg_a.write_bytes(b"fLaC")
    seg_b.write_bytes(b"\x01\x02")
    fail_res = [
        DownloadSegmentResult(result=True, url="u1", path_segment=seg_a, id_segment=1, error=None),
        DownloadSegmentResult(result=True, url="u2", path_segment=seg_b, id_segment=2, error=None),
    ]

    def _raise_fsync(_fd: int) -> None:
        raise OSError("fsync failed")

    assert dl._segments_merge(failed_merged, fail_res, fsync_fn=_raise_fsync) is False
    assert seg_a.exists() and seg_b.exists()
