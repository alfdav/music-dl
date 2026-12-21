"""Tag-stripped streaming audio-payload BLAKE2b and digest comparison tests."""

from __future__ import annotations

import struct
import subprocess
import wave
from pathlib import Path

from mutagen.apev2 import APEv2
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TIT2, TPE1
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE

from tidal_dl.helper.audio_digest import compare_digests, stream_blake2b

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _ffmpeg_encode(path: Path, *, codec_args: list[str], freq: int = 440) -> Path:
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
            *codec_args,
            "-y",
            str(path),
        ],
        check=True,
    )
    return path


class TestStreamBlake2bFlac:
    def test_ignores_vorbis_tags_and_cover_art_but_detects_audio_change(self, tmp_path):
        track_a = _ffmpeg_encode(tmp_path / "a.flac", codec_args=["-sample_fmt", "s16", "-c:a", "flac"], freq=440)
        track_b = _ffmpeg_encode(tmp_path / "b.flac", codec_args=["-sample_fmt", "s16", "-c:a", "flac"], freq=880)

        before_bytes = track_a.read_bytes()
        before_mtime = track_a.stat().st_mtime_ns
        digest_initial = stream_blake2b(track_a)
        assert digest_initial is not None
        assert len(digest_initial) == 64
        assert track_a.read_bytes() == before_bytes
        assert track_a.stat().st_mtime_ns == before_mtime

        # Edit Vorbis comments and embed cover art
        audio = FLAC(track_a)
        audio["TITLE"] = "Edited Title"
        audio["ARTIST"] = "Different Artist"
        pic = Picture()
        pic.type = 3
        pic.mime = "image/png"
        pic.data = _PNG_1X1
        audio.add_picture(pic)
        audio.save()

        digest_retagged = stream_blake2b(track_a)
        assert digest_retagged == digest_initial

        digest_other = stream_blake2b(track_b)
        assert digest_other is not None
        assert digest_other != digest_initial


class TestStreamBlake2bMp3:
    def test_ignores_id3v2_id3v1_apev2_and_cover_art_but_detects_audio_change(self, tmp_path):
        track_a = _ffmpeg_encode(tmp_path / "a.mp3", codec_args=["-c:a", "libmp3lame", "-b:a", "128k"], freq=440)
        track_b = _ffmpeg_encode(tmp_path / "b.mp3", codec_args=["-c:a", "libmp3lame", "-b:a", "128k"], freq=880)

        digest_initial = stream_blake2b(track_a)
        assert digest_initial is not None

        # Add ID3v2 + APIC cover art + ID3v1
        id3 = ID3(track_a)
        id3.add(TIT2(encoding=3, text="Track A"))
        id3.add(TPE1(encoding=3, text="Artist A"))
        id3.add(APIC(encoding=3, mime="image/png", type=3, desc="Cover", data=_PNG_1X1))
        id3.save(track_a, v2_version=3, v1=2)

        assert stream_blake2b(track_a) == digest_initial

        # Also add APEv2 tag alongside ID3v1/ID3v2
        ape = APEv2()
        ape["ALBUM"] = "Ape Album"
        ape["COMMENT"] = "Extra metadata"
        ape.save(track_a)

        before_bytes = track_a.read_bytes()
        before_mtime = track_a.stat().st_mtime_ns
        assert stream_blake2b(track_a) == digest_initial
        assert track_a.read_bytes() == before_bytes
        assert track_a.stat().st_mtime_ns == before_mtime

        # Different audio stream yields different digest
        digest_b = stream_blake2b(track_b)
        assert digest_b is not None
        assert digest_b != digest_initial

    def test_skips_id3v2_with_footer_flag(self, tmp_path):
        # Synthetic MPEG frames preceded by ID3v2.4 header + footer (0x10)
        mpeg_payload = b"\xff\xfb\x90\x00" + b"\x11\x22\x33\x44" * 32
        raw_mp3 = tmp_path / "raw.mp3"
        raw_mp3.write_bytes(mpeg_payload)

        # Build ID3v2.4 tag with footer flag 0x10 and 10-byte body
        body = b"TIT2\x00\x00\x00\x02\x00\x00"
        header = b"ID3\x04\x00\x10\x00\x00\x00\x0a"
        footer = b"3DI\x04\x00\x10\x00\x00\x00\x0a"
        with_footer = tmp_path / "footer.mp3"
        with_footer.write_bytes(header + body + footer + mpeg_payload)

        assert stream_blake2b(raw_mp3) is not None
        assert stream_blake2b(with_footer) == stream_blake2b(raw_mp3)


class TestStreamBlake2bMp4:
    def test_ignores_mp4_tags_and_cover_art_but_detects_audio_change(self, tmp_path):
        track_a = _ffmpeg_encode(tmp_path / "a.m4a", codec_args=["-c:a", "aac", "-b:a", "128k"], freq=440)
        track_b = _ffmpeg_encode(tmp_path / "b.m4a", codec_args=["-c:a", "aac", "-b:a", "128k"], freq=880)

        digest_initial = stream_blake2b(track_a)
        assert digest_initial is not None

        mp4 = MP4(track_a)
        mp4["\xa9nam"] = ["Retagged Song"]
        mp4["\xa9ART"] = ["Retagged Artist"]
        mp4["covr"] = [MP4Cover(_PNG_1X1, imageformat=MP4Cover.FORMAT_PNG)]
        mp4.save()

        before_bytes = track_a.read_bytes()
        before_mtime = track_a.stat().st_mtime_ns
        assert stream_blake2b(track_a) == digest_initial
        assert track_a.read_bytes() == before_bytes
        assert track_a.stat().st_mtime_ns == before_mtime

        digest_b = stream_blake2b(track_b)
        assert digest_b is not None
        assert digest_b != digest_initial


class TestStreamBlake2bWav:
    def test_ignores_list_and_id3_chunks_but_detects_audio_change(self, tmp_path):
        wav_a = tmp_path / "a.wav"
        wav_b = tmp_path / "b.wav"
        for target, frame_bytes in ((wav_a, b"\x01\x02" * 200), (wav_b, b"\x03\x04" * 200)):
            with wave.open(str(target), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(44100)
                handle.writeframes(frame_bytes)

        digest_initial = stream_blake2b(wav_a)
        assert digest_initial is not None

        # Append an odd-sized LIST/INFO metadata chunk and update RIFF size
        raw = bytearray(wav_a.read_bytes())
        info_payload = b"INFOINAM\x05\x00\x00\x00Track\x00"  # odd subchunk padded inside LIST
        list_chunk = b"LIST" + struct.pack("<I", len(info_payload)) + info_payload
        if len(info_payload) % 2 == 1:
            list_chunk += b"\x00"
        raw.extend(list_chunk)
        raw[4:8] = struct.pack("<I", len(raw) - 8)
        wav_a.write_bytes(bytes(raw))

        assert stream_blake2b(wav_a) == digest_initial

        # Also add ID3 chunk via mutagen.wave
        w = WAVE(wav_a)
        w.add_tags()
        w.tags.add(TIT2(encoding=3, text="WAV Title"))
        w.save()

        before_bytes = wav_a.read_bytes()
        before_mtime = wav_a.stat().st_mtime_ns
        assert stream_blake2b(wav_a) == digest_initial
        assert wav_a.read_bytes() == before_bytes
        assert wav_a.stat().st_mtime_ns == before_mtime

        digest_b = stream_blake2b(wav_b)
        assert digest_b is not None
        assert digest_b != digest_initial


class TestStreamBlake2bFallback:
    def test_unrecognized_and_corrupt_containers_return_none(self, tmp_path):
        ogg = tmp_path / "track.ogg"
        ogg.write_bytes(b"OggS\x00\x02" + b"\x00" * 64)
        garbage_mp3 = tmp_path / "garbage.mp3"
        garbage_mp3.write_bytes(b"NOT_AN_MP3_STREAM" * 4)
        empty = tmp_path / "empty.flac"
        empty.write_bytes(b"")

        assert stream_blake2b(ogg) is None
        assert stream_blake2b(garbage_mp3) is None
        assert stream_blake2b(empty) is None
        assert stream_blake2b(tmp_path / "missing.flac") is None


class TestCompareDigests:
    def test_compares_only_matching_non_empty_kinds(self):
        a = {"audio_digest": "AA" * 16, "audio_digest_kind": "flac_md5"}
        b = {"audio_digest": "aa" * 16, "audio_digest_kind": "flac_md5"}
        c = {"audio_digest": "bb" * 16, "audio_digest_kind": "flac_md5"}
        d = {"audio_digest": "aa" * 16, "audio_digest_kind": "stream_blake2b"}
        empty = {"audio_digest": None, "audio_digest_kind": None}

        assert compare_digests(a, b) == "identical"
        assert compare_digests(a, c) == "different"
        assert compare_digests(a, d) == "unknown"
        assert compare_digests(a, empty) == "unknown"
        assert compare_digests(empty, empty) == "unknown"

    def test_stream_audio_digest_overrides_cross_kind_primary(self):
        flac_side = {
            "audio_digest": "aa" * 16,
            "audio_digest_kind": "flac_md5",
            "stream_audio_digest": "11" * 32,
        }
        unset_side = {
            "audio_digest": None,
            "audio_digest_kind": None,
            "stream_audio_digest": "11" * 32,
        }
        other = {
            "audio_digest": "bb" * 16,
            "audio_digest_kind": "flac_md5",
            "stream_audio_digest": "22" * 32,
        }
        assert compare_digests(flac_side, unset_side) == "identical"
        assert compare_digests(flac_side, other) == "different"


class TestSetStreamBlake2bDb:
    def test_set_stream_does_not_clobber_flac_md5(self, tmp_path):
        from tidal_dl.helper.library_db import LibraryDB

        db = LibraryDB(tmp_path / "digest.db")
        db.open()
        path = str(tmp_path / "track.flac")
        db.record(
            path,
            status="tagged",
            artist="A",
            title="T",
            album="Al",
            audio_digest="ab" * 16,
            audio_digest_kind="flac_md5",
            file_size=10,
            file_mtime=1,
        )
        db.commit()
        assert db.set_stream_blake2b(path, "cd" * 32, file_size=10, file_mtime=1) is True
        row = db.get(path)
        assert row["audio_digest"] == "ab" * 16
        assert row["audio_digest_kind"] == "flac_md5"
        assert row["stream_audio_digest"] == "cd" * 32

        # Size/mtime drift must not rebind stale flac_md5 to new identity.
        assert db.set_stream_blake2b(path, "aa" * 32, file_size=99, file_mtime=9) is True
        drifted = db.get(path)
        assert drifted["audio_digest"] == "aa" * 32
        assert drifted["audio_digest_kind"] == "stream_blake2b"
        assert drifted["stream_audio_digest"] == "aa" * 32
        assert drifted["file_size"] == 99
        assert drifted["file_mtime"] == 9

        db.clear_audio_digest(path)
        assert db.set_stream_blake2b(path, "ef" * 32, file_size=11, file_mtime=2) is True
        row2 = db.get(path)
        assert row2["audio_digest"] == "ef" * 32
        assert row2["audio_digest_kind"] == "stream_blake2b"
        assert row2["stream_audio_digest"] == "ef" * 32
        assert row2["file_size"] == 11
        assert row2["file_mtime"] == 2
        db.close()

    def test_unbound_flac_md5_null_stored_stats_promotes_stream(self, tmp_path):
        """NULL stored size/mtime: do not rebind flac_md5 to incoming stats."""
        from tidal_dl.helper.library_db import LibraryDB

        db = LibraryDB(tmp_path / "digest.db")
        db.open()
        path = str(tmp_path / "unbound.flac")
        db.record(
            path,
            status="tagged",
            artist="A",
            title="T",
            album="Al",
            audio_digest="ab" * 16,
            audio_digest_kind="flac_md5",
            file_size=None,
            file_mtime=None,
        )
        db.commit()
        assert db.set_stream_blake2b(path, "cd" * 32, file_size=10, file_mtime=1) is True
        row = db.get(path)
        assert row["audio_digest"] == "cd" * 32
        assert row["audio_digest_kind"] == "stream_blake2b"
        assert row["stream_audio_digest"] == "cd" * 32
        assert row["file_size"] == 10
        assert row["file_mtime"] == 1
        db.close()

    def test_flac_md5_incoming_null_stats_promotes_stream(self, tmp_path):
        """Incoming NULL stats: promote stream; leave stored stats unchanged."""
        from tidal_dl.helper.library_db import LibraryDB

        db = LibraryDB(tmp_path / "digest.db")
        db.open()
        path = str(tmp_path / "bound.flac")
        db.record(
            path,
            status="tagged",
            artist="A",
            title="T",
            album="Al",
            audio_digest="ab" * 16,
            audio_digest_kind="flac_md5",
            file_size=10,
            file_mtime=1,
        )
        db.commit()
        assert db.set_stream_blake2b(path, "cd" * 32, file_size=None, file_mtime=None) is True
        row = db.get(path)
        assert row["audio_digest"] == "cd" * 32
        assert row["audio_digest_kind"] == "stream_blake2b"
        assert row["stream_audio_digest"] == "cd" * 32
        assert row["file_size"] == 10
        assert row["file_mtime"] == 1
        db.close()


class _ShortReadFile:
    """File wrapper that truncates reads after ``max_total`` payload bytes past open."""

    def __init__(self, inner, max_total: int):
        self._inner = inner
        self._max_total = max_total
        self._read_total = 0

    def seek(self, offset, whence=0):
        return self._inner.seek(offset, whence)

    def tell(self):
        return self._inner.tell()

    def read(self, size: int = -1):
        if self._read_total >= self._max_total:
            return b""
        data = self._inner.read(size)
        if not data:
            return data
        remain = self._max_total - self._read_total
        if len(data) > remain:
            data = data[:remain]
        self._read_total += len(data)
        return data


class TestFailClosedShortReads:
    def test_truncated_file_after_stat_returns_none(self, tmp_path):
        """FLAC that shrinks below claimed metadata range must not hash a prefix."""
        track = _ffmpeg_encode(
            tmp_path / "short.flac", codec_args=["-sample_fmt", "s16", "-c:a", "flac"], freq=440
        )
        full = track.read_bytes()
        assert stream_blake2b(track) is not None
        # Keep fLaC + STREAMINFO header but chop audio frames
        track.write_bytes(full[:48])
        assert stream_blake2b(track) is None

    def test_short_read_wrapper_hash_range_returns_none(self, tmp_path):
        from tidal_dl.helper import audio_digest as ad

        track = _ffmpeg_encode(
            tmp_path / "wrap.flac", codec_args=["-sample_fmt", "s16", "-c:a", "flac"], freq=440
        )
        size = track.stat().st_size
        with track.open("rb") as raw:
            span = ad._flac_audio_range(raw, size, start=0)
            assert span is not None
            start, end = span
            need = end - start
            assert need > 8
        # Fresh handle: budget only covers a fraction of the audio range after seek.
        with track.open("rb") as raw:
            # Count only bytes returned from read(); seek does not consume budget.
            # After seek(start), first reads should exhaust before full range.
            wrapped = _ShortReadFile(raw, max_total=max(1, need // 4))
            assert ad._hash_range(wrapped, start, end) is None
        with track.open("rb") as raw:
            wrapped = _ShortReadFile(raw, max_total=max(1, need // 4))
            assert ad._feed_range(wrapped, ad._new_stream_hasher(), start, end) is None


class TestId3PrefixedFlac:
    def test_id3v2_before_flac_matches_bare_flac(self, tmp_path):
        bare = _ffmpeg_encode(
            tmp_path / "bare.flac", codec_args=["-sample_fmt", "s16", "-c:a", "flac"], freq=440
        )
        bare_digest = stream_blake2b(bare)
        assert bare_digest is not None

        flac_bytes = bare.read_bytes()
        # Minimal ID3v2.3 tag: 10-byte header, synchsafe size 0 body
        id3_hdr = b"ID3\x03\x00\x00\x00\x00\x00\x00"
        prefixed = tmp_path / "id3.flac"
        prefixed.write_bytes(id3_hdr + flac_bytes)
        assert stream_blake2b(prefixed) == bare_digest

        # Non-empty ID3 body with TIT2-like padding size
        body = b"\x00" * 64
        size = len(body)
        synch = bytes(
            [
                (size >> 21) & 0x7F,
                (size >> 14) & 0x7F,
                (size >> 7) & 0x7F,
                size & 0x7F,
            ]
        )
        id3_big = b"ID3\x03\x00\x00" + synch + body
        prefixed2 = tmp_path / "id3b.flac"
        prefixed2.write_bytes(id3_big + flac_bytes)
        assert stream_blake2b(prefixed2) == bare_digest


class TestLeadingApev2Mp3:
    def test_leading_apev2_matches_bare_mp3(self, tmp_path):
        mpeg_payload = b"\xff\xfb\x90\x00" + b"\x11\x22\x33\x44" * 64
        bare = tmp_path / "bare.mp3"
        bare.write_bytes(mpeg_payload)
        bare_digest = stream_blake2b(bare)
        assert bare_digest is not None

        # APEv2 item: key + null + value
        item_key = b"Title"
        item_val = b"Leading"
        item = struct.pack("<I", len(item_val)) + struct.pack("<I", 0) + item_key + b"\x00" + item_val
        # size field = items + footer (32), excluding header
        tag_size = len(item) + 32
        version = struct.pack("<I", 2000)
        count = struct.pack("<I", 1)
        # header flags: bit29 header, bit31 has header, bit30 no footer optional
        flags_hdr = struct.pack("<I", (1 << 29) | (1 << 31) | (1 << 30))
        flags_ftr = struct.pack("<I", (1 << 31) | (1 << 30))  # footer without header bit29
        reserved = b"\x00" * 8
        header = b"APETAGEX" + version + struct.pack("<I", tag_size) + count + flags_hdr + reserved
        # no footer when bit30 set — total = 32 + tag_size would double-count footer.
        # With no-footer flag, size still includes the 32-byte terminating structure?
        # Hydrogenaudio: "size of the tag including footer but not header".
        # With "tag has no footer", size is just items. Be conservative: include footer.
        flags_hdr = struct.pack("<I", (1 << 29) | (1 << 31))  # header + has header, has footer
        flags_ftr = struct.pack("<I", (0 << 29) | (1 << 31))  # footer + has header
        header = b"APETAGEX" + version + struct.pack("<I", tag_size) + count + flags_hdr + reserved
        footer = b"APETAGEX" + version + struct.pack("<I", tag_size) + count + flags_ftr + reserved
        ape = header + item + footer
        assert len(ape) == 32 + tag_size

        leading = tmp_path / "ape_lead.mp3"
        leading.write_bytes(ape + mpeg_payload)
        assert stream_blake2b(leading) == bare_digest
