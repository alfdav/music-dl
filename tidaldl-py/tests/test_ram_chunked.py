"""RAM fixes: chunked decrypt, chunked MP4 FLAC probe, bounded TTLCache."""

from __future__ import annotations

import time
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Util import Counter

from tidal_dl.download.streams import mp4_box_contains_flac
from tidal_dl.helper.cache import TTLCache
from tidal_dl.helper.decryption import _CHUNK_SIZE, decrypt_file


def test_decrypt_file_roundtrip_across_chunks(tmp_path: Path):
    key = b"\xcc" * 16
    nonce = b"\xdd" * 8
    original = bytes(range(256)) * ((_CHUNK_SIZE * 2 + 123) // 256) + b"tail"
    enc_path = tmp_path / "enc.bin"
    dec_path = tmp_path / "dec.bin"
    encryptor = AES.new(key, AES.MODE_CTR, counter=Counter.new(64, prefix=nonce, initial_value=0))
    enc_path.write_bytes(encryptor.encrypt(original))

    decrypt_file(enc_path, dec_path, key, nonce)

    assert dec_path.read_bytes() == original


def test_mp4_box_contains_flac_across_chunk_boundary(tmp_path: Path):
    path = tmp_path / "track.m4a"
    head = b"\x00\x00\x00\x20ftypM4A "
    # Place marker straddling the 1 MiB read boundary.
    offset = 1024 * 1024 - 2
    data = head + b"\x00" * (offset - len(head)) + b"fLaC" + b"\x00" * 16
    path.write_bytes(data)
    assert mp4_box_contains_flac(path) is True

    no_marker = tmp_path / "plain.m4a"
    no_marker.write_bytes(head + b"\x00" * 1024)
    assert mp4_box_contains_flac(no_marker) is False

    not_ftyp = tmp_path / "other.bin"
    not_ftyp.write_bytes(b"\x00\x00\x00\x00junkfLaC")
    assert mp4_box_contains_flac(not_ftyp) is False
    assert mp4_box_contains_flac(tmp_path / "missing.m4a") is False


def test_ttl_cache_evicts_expired_and_oldest_beyond_cap():
    cache = TTLCache(ttl_sec=60, max_entries=2)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    assert cache.size == 2
    assert cache.get("a") is None
    assert cache.get("c") == 3

    expired = TTLCache(ttl_sec=0, max_entries=2)
    expired.set("a", 1)
    expired.set("b", 2)
    time.sleep(0.01)
    expired.set("c", 3)
    assert expired.size == 1
