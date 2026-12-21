"""Read-only, tag-stripped Audio Digest computation and comparison.

Stream digests are BLAKE2b-256 over a fixed domain prefix plus the decoded
audio payload range (tags/art stripped). Changing ``_STREAM_DOMAIN`` invalidates
cached ``stream_audio_digest`` values conservatively — recompute rather than
compare across domain versions.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any, Literal

AudioMatch = Literal["identical", "different", "unknown"]

_CHUNK_SIZE = 65536
# Domain separation for stream digests. Bump / change only with a migration plan;
# old hex digests must not be treated as comparable to new ones.
_STREAM_DOMAIN = b"music-dl:stream-audio:v1\0"


def _new_stream_hasher() -> Any:
    hasher = hashlib.blake2b(digest_size=32)
    hasher.update(_STREAM_DOMAIN)
    return hasher


def _feed_range(handle: IO[bytes], hasher: Any, start: int, end: int) -> int | None:
    """Stream bytes in ``[start, end)`` into ``hasher``.

    Returns bytes hashed on full success, or ``None`` if the range cannot be
    read completely (short read / early EOF). Empty ranges return ``0``.
    """
    if end <= start:
        return 0
    handle.seek(start, os.SEEK_SET)
    remaining = end - start
    hashed = 0
    while remaining > 0:
        chunk = handle.read(min(_CHUNK_SIZE, remaining))
        if not chunk:
            return None
        hasher.update(chunk)
        n = len(chunk)
        remaining -= n
        hashed += n
    return hashed


def _hash_range(handle: IO[bytes], start: int, end: int) -> str | None:
    """Return BLAKE2b-256 hex digest for bytes in ``[start, end)``."""
    if end <= start:
        return None
    hasher = _new_stream_hasher()
    fed = _feed_range(handle, hasher, start, end)
    if fed is None or fed == 0:
        return None
    return hasher.hexdigest()


def _id3v2_end(handle: IO[bytes], file_size: int, start: int = 0) -> int | None:
    """Return offset after consecutive leading ID3v2 tag(s) starting at ``start``.

    If no ID3 tag is present at ``start``, returns ``start``. Returns ``None``
    when a tag header is present but malformed or truncated.
    """
    pos = start
    saw_id3 = False
    while pos + 10 <= file_size:
        handle.seek(pos, os.SEEK_SET)
        hdr = handle.read(10)
        if len(hdr) < 10 or hdr[:3] != b"ID3":
            break
        saw_id3 = True
        major, minor, flags = hdr[3], hdr[4], hdr[5]
        size_bytes = hdr[6:10]
        if major == 0xFF or minor == 0xFF or any(b & 0x80 for b in size_bytes):
            return None
        tag_size = (
            ((size_bytes[0] & 0x7F) << 21)
            | ((size_bytes[1] & 0x7F) << 14)
            | ((size_bytes[2] & 0x7F) << 7)
            | (size_bytes[3] & 0x7F)
        )
        total = 10 + tag_size + (10 if (flags & 0x10) else 0)
        if pos + total > file_size:
            return None
        pos += total
    if saw_id3 and pos > file_size:
        return None
    return pos


def _flac_audio_range(
    handle: IO[bytes], file_size: int, start: int = 0
) -> tuple[int, int] | None:
    """Locate the FLAC audio frame range after all metadata blocks.

    ``start`` is the offset of the ``fLaC`` marker (after any leading ID3).
    """
    handle.seek(start, os.SEEK_SET)
    if handle.read(4) != b"fLaC":
        return None
    pos = start + 4
    while pos + 4 <= file_size:
        handle.seek(pos, os.SEEK_SET)
        hdr = handle.read(4)
        if len(hdr) != 4:
            return None
        block_type = hdr[0] & 0x7F
        if block_type == 127:
            return None
        is_last = bool(hdr[0] & 0x80)
        length = int.from_bytes(hdr[1:4], "big")
        pos += 4 + length
        if pos > file_size:
            return None
        handle.seek(pos, os.SEEK_SET)
        if is_last:
            return (pos, file_size)
    return None


def _skip_leading_apev2(handle: IO[bytes], file_size: int, pos: int) -> int | None:
    """If an APEv2 header starts at ``pos``, return offset after the tag; else ``pos``.

    APEv2 header is 32 bytes at the front of a leading tag: magic ``APETAGEX``,
    size field at bytes 12:16 little-endian (includes the 32-byte footer when a
    footer is present, not the header), flags at 20:24.
    """
    if pos + 32 > file_size:
        return pos
    handle.seek(pos, os.SEEK_SET)
    hdr = handle.read(32)
    if len(hdr) != 32 or hdr[:8] != b"APETAGEX":
        return pos
    tag_size = int.from_bytes(hdr[12:16], "little")
    flags = int.from_bytes(hdr[20:24], "little")
    is_header = bool(flags & (1 << 29))
    if not is_header:
        # Footer at start is unexpected for leading tags; do not skip.
        return pos
    # tag_size is body + footer (32); leading layout is header (32) + body + optional footer.
    # Spec: size field = tag body + footer (32), excluding this header when header is present.
    total = 32 + tag_size
    if tag_size < 32 or pos + total > file_size:
        return None
    return pos + total


def _mp3_audio_range(handle: IO[bytes], file_size: int) -> tuple[int, int] | None:
    """Locate MPEG audio frames excluding leading ID3v2/APEv2 and trailing ID3v1/APEv2 tags."""
    pos = _id3v2_end(handle, file_size, 0)
    if pos is None:
        return None

    # Leading APEv2 (header at front) before MPEG sync.
    while True:
        nxt = _skip_leading_apev2(handle, file_size, pos)
        if nxt is None:
            return None
        if nxt == pos:
            break
        pos = nxt
        # ID3 after APE is rare but harmless to strip again.
        after_id3 = _id3v2_end(handle, file_size, pos)
        if after_id3 is None:
            return None
        pos = after_id3

    if pos + 2 > file_size:
        return None
    handle.seek(pos, os.SEEK_SET)
    sync = handle.read(2)
    if len(sync) < 2 or not (sync[0] == 0xFF and (sync[1] & 0xE0) == 0xE0):
        return None

    end = file_size
    while True:
        if end - pos >= 128:
            handle.seek(end - 128, os.SEEK_SET)
            if handle.read(3) == b"TAG":
                end -= 128
                continue
        if end - pos >= 32:
            handle.seek(end - 32, os.SEEK_SET)
            footer = handle.read(32)
            if len(footer) == 32 and footer[:8] == b"APETAGEX":
                tag_size = int.from_bytes(footer[12:16], "little")
                flags = int.from_bytes(footer[20:24], "little")
                is_header = bool(flags & (1 << 29))
                has_header = bool(flags & (1 << 31))
                total_ape = tag_size + (32 if has_header else 0)
                if not is_header and tag_size >= 32 and end - total_ape >= pos:
                    end -= total_ape
                    continue
        break

    return (pos, end) if end > pos else None


def _hash_mp4(handle: IO[bytes], file_size: int) -> str | None:
    """Hash ``mdat`` box payload bytes from an ISO BMFF (MP4/M4A) container."""
    hasher = _new_stream_hasher()
    hashed = 0
    pos = 0
    while pos + 8 <= file_size:
        handle.seek(pos, os.SEEK_SET)
        hdr = handle.read(8)
        if len(hdr) != 8:
            return None
        box_size = int.from_bytes(hdr[0:4], "big")
        box_type = hdr[4:8]
        if box_size == 1:
            if pos + 16 > file_size:
                return None
            total_size = int.from_bytes(handle.read(8), "big")
            hdr_len = 16
            if total_size < 16:
                return None
        elif box_size == 0:
            total_size = file_size - pos
            hdr_len = 8
        else:
            if box_size < 8:
                return None
            total_size = box_size
            hdr_len = 8

        if pos + total_size > file_size:
            return None
        payload_start = pos + hdr_len
        payload_end = pos + total_size
        if box_type == b"mdat" and payload_end > payload_start:
            fed = _feed_range(handle, hasher, payload_start, payload_end)
            if fed is None:
                return None
            hashed += fed
        pos += total_size
    return hasher.hexdigest() if hashed > 0 else None


def _hash_wav(handle: IO[bytes], file_size: int) -> str | None:
    """Hash ``data`` chunk payload bytes from a RIFF/WAVE container."""
    handle.seek(0, os.SEEK_SET)
    riff_hdr = handle.read(12)
    if len(riff_hdr) != 12 or riff_hdr[:4] != b"RIFF" or riff_hdr[8:12] != b"WAVE":
        return None
    riff_size = int.from_bytes(riff_hdr[4:8], "little")
    limit = min(file_size, 8 + riff_size) if riff_size >= 4 else file_size
    hasher = _new_stream_hasher()
    hashed = 0
    pos = 12
    while pos + 8 <= limit:
        handle.seek(pos, os.SEEK_SET)
        ch = handle.read(8)
        if len(ch) != 8:
            return None
        chunk_id = ch[0:4]
        chunk_size = int.from_bytes(ch[4:8], "little")
        payload_start = pos + 8
        payload_end = payload_start + chunk_size
        if payload_end > limit:
            return None
        if chunk_id == b"data" and chunk_size > 0:
            fed = _feed_range(handle, hasher, payload_start, payload_end)
            if fed is None:
                return None
            hashed += fed
        pos = payload_end + (chunk_size % 2)
    return hasher.hexdigest() if hashed > 0 else None


def stream_blake2b(path: str | Path) -> str | None:
    """Compute a read-only BLAKE2b-256 digest of the audio payload, skipping tags/art."""
    file_path = Path(path)
    try:
        file_size = file_path.stat().st_size
        if file_size <= 0:
            return None
        with file_path.open("rb") as handle:
            head = handle.read(12)
            if head[:4] == b"fLaC":
                span = _flac_audio_range(handle, file_size, start=0)
                return _hash_range(handle, span[0], span[1]) if span else None
            if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                return _hash_wav(handle, file_size)
            if len(head) >= 8 and head[4:8] == b"ftyp":
                return _hash_mp4(handle, file_size)
            if head[:3] == b"ID3":
                after_id3 = _id3v2_end(handle, file_size, 0)
                if after_id3 is None or after_id3 + 4 > file_size:
                    return None
                handle.seek(after_id3, os.SEEK_SET)
                magic = handle.read(4)
                if magic == b"fLaC":
                    span = _flac_audio_range(handle, file_size, start=after_id3)
                    return _hash_range(handle, span[0], span[1]) if span else None
                # Fall through to MP3 range (ID3 + MPEG or ID3 + APE + MPEG).
                span = _mp3_audio_range(handle, file_size)
                return _hash_range(handle, span[0], span[1]) if span else None
            if (
                file_path.suffix.lower() == ".mp3"
                and len(head) >= 2
                and head[0] == 0xFF
                and (head[1] & 0xE0) == 0xE0
            ):
                span = _mp3_audio_range(handle, file_size)
                return _hash_range(handle, span[0], span[1]) if span else None
            # Leading APEv2 without ID3 / bare sync may still be .mp3
            if file_path.suffix.lower() == ".mp3" and head[:8] == b"APETAGEX":
                span = _mp3_audio_range(handle, file_size)
                return _hash_range(handle, span[0], span[1]) if span else None
    except OSError:
        return None
    return None


def _stream_digest_value(row: Mapping[str, Any] | None) -> str | None:
    """Return a tag-stripped stream digest when one is cached on the row."""
    if not row:
        return None
    stream = str(row.get("stream_audio_digest") or "").strip().lower()
    if stream:
        return stream
    # Legacy rows may only have stream_blake2b in the primary digest columns.
    if str(row.get("audio_digest_kind") or "").strip() == "stream_blake2b":
        legacy = str(row.get("audio_digest") or "").strip().lower()
        return legacy or None
    return None


def compare_digests(row_a: Mapping[str, Any] | None, row_b: Mapping[str, Any] | None) -> AudioMatch:
    """Compare two rows' Audio Digests.

    Prefer cached ``stream_audio_digest`` (kind-independent tag-stripped BLAKE2b)
    when both sides have one. Otherwise compare primary ``audio_digest`` only
    when ``audio_digest_kind`` values match.
    """
    if not row_a or not row_b:
        return "unknown"
    stream_a = _stream_digest_value(row_a)
    stream_b = _stream_digest_value(row_b)
    if stream_a and stream_b:
        return "identical" if stream_a == stream_b else "different"
    digest_a = str(row_a.get("audio_digest") or "").strip().lower()
    kind_a = str(row_a.get("audio_digest_kind") or "").strip()
    digest_b = str(row_b.get("audio_digest") or "").strip().lower()
    kind_b = str(row_b.get("audio_digest_kind") or "").strip()
    if not digest_a or not kind_a or not digest_b or not kind_b:
        return "unknown"
    if kind_a != kind_b:
        return "unknown"
    return "identical" if digest_a == digest_b else "different"
