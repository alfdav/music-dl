"""Path reconciler transient I/O protection and same-pass recovery."""

from __future__ import annotations

import errno
import wave
from pathlib import Path

from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_reconcile import FileIdentity, PathReconciler, canon_path


def _write_wav(path: Path, *, frames: int = 44100, extra: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(44100)
        audio.writeframes(b"\x00\x00" * frames)
    if extra:
        with path.open("ab") as handle:
            handle.write(extra)
    return path


def _open_db(tmp_path: Path) -> LibraryDB:
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    return db


def _identity_from_path(path: Path, **meta) -> dict:
    st = path.stat()
    return {
        "file_size": st.st_size,
        "file_mtime": int(st.st_mtime),
        "file_inode": st.st_ino,
        "file_device": st.st_dev,
        **meta,
    }


def _seed(
    db: LibraryDB,
    path: Path,
    *,
    artist: str = "Artist",
    title: str = "Song",
    album: str = "Album",
    duration: int = 1,
    with_identity: bool = True,
    **extra,
) -> None:
    identity = _identity_from_path(path) if with_identity and path.is_file() else {}
    db.record(
        str(path),
        status="tagged",
        artist=artist,
        title=title,
        album=album,
        duration=duration,
        quality="WAV",
        fmt="WAV",
        codec="pcm",
        metadata_complete=True,
        **identity,
        **extra,
    )
    db.commit()


def _metadata_for(path: Path, **overrides) -> dict:
    meta = {
        "name": path.stem,
        "artist": "Artist",
        "album": "Album",
        "duration": 1,
        "codec": "pcm",
        "isrc": "",
        "genre": None,
        "quality": "WAV",
        "format": "WAV",
        "album_artist": "Artist",
    }
    meta.update(overrides)
    return meta


def test_io_failure_then_success_indexes_in_same_pass(tmp_path: Path) -> None:
    """A recovered tag read in the same pass must clear the I/O flag and index."""
    root = tmp_path / "Music"
    track = root / "Artist" / "Album" / "01 Song.wav"
    _write_wav(track)
    db = _open_db(tmp_path)

    attempts = {"n": 0}

    def read_metadata(path: Path) -> dict | None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError(errno.EIO, "transient SMB read failure")
        return _metadata_for(path)

    reconciler = PathReconciler(db, [root], read_metadata=read_metadata)
    result = reconciler.reconcile(force=True)
    db.commit()

    assert attempts["n"] >= 2
    assert str(track) in result.indexed
    row = db.get(str(track))
    assert row is not None
    assert row["title"] == "01 Song" or row["title"] == "Song" or row["artist"] == "Artist"
    assert canon_path(str(track)) not in reconciler._io_failed_paths
    assert canon_path(str(track.parent)) not in reconciler._io_failed_dirs
    db.close()


def test_mark_missing_same_size_other_directory_still_marked(tmp_path: Path) -> None:
    """Same-size vanish in another folder is not shielded by a failed I/O dir."""
    root = tmp_path / "Music"
    keep_dir = root / "Keep Artist" / "Keep Album"
    fail_dir = root / "Fail Artist" / "Fail Album"
    vanished = keep_dir / "01 Gone.wav"
    appeared = fail_dir / "01 New.wav"

    _write_wav(vanished, frames=8000)
    db = _open_db(tmp_path)
    _seed(db, vanished, artist="Keep Artist", title="Gone", album="Keep Album")
    # Establish signatures so the next walk sees a real change set.
    PathReconciler(db, [root], read_metadata=lambda p: _metadata_for(p)).reconcile(force=True)
    db.commit()

    size = vanished.stat().st_size
    # Create first so a Linux inode reuse after unlink cannot look like a move.
    _write_wav(appeared, frames=8000)
    assert appeared.stat().st_size == size
    assert appeared.stat().st_ino != vanished.stat().st_ino
    vanished.unlink()

    def fail_appeared(path: Path) -> dict | None:
        if Path(path) == appeared:
            raise OSError(errno.EIO, "nas hiccup")
        return _metadata_for(path)

    reconciler = PathReconciler(db, [root], read_metadata=fail_appeared)
    result = reconciler.reconcile(force=True)
    db.commit()

    assert str(vanished) in result.marked_missing
    assert db.get(str(vanished))["missing_since"] is not None
    assert db.get(str(appeared)) is None
    db.close()


def test_mark_missing_protected_under_failed_directory(tmp_path: Path) -> None:
    """Same-size and NULL-size vanished rows under a failed dir stay unmarked."""
    root = tmp_path / "Music"
    album = root / "Artist" / "Album"
    sized = album / "01 Sized.wav"
    null_id = album / "02 Null.wav"
    appeared = album / "03 Appeared.wav"

    _write_wav(sized, frames=5000)
    _write_wav(null_id, frames=6000)
    db = _open_db(tmp_path)
    _seed(db, sized, title="Sized", with_identity=True)
    _seed(db, null_id, title="Null", with_identity=False)
    PathReconciler(db, [root], read_metadata=lambda p: _metadata_for(p)).reconcile(force=True)
    db.commit()

    # Force NULL identity to stick for the second row after the first reconcile
    # may have backfilled it from the live file.
    with db.write_transaction():
        db._conn.execute(
            "UPDATE scanned SET file_size = NULL, file_mtime = NULL, "
            "file_inode = NULL, file_device = NULL WHERE path = ?",
            (str(null_id),),
        )
    db.commit()

    sized_bytes = sized.read_bytes()
    # Create while the old file still exists so Linux cannot reuse its inode;
    # unlink+create in the same dir often collides and trips the inode ladder.
    appeared.write_bytes(sized_bytes)
    assert appeared.stat().st_ino != sized.stat().st_ino
    sized.unlink()
    null_id.unlink()

    def fail_appeared(path: Path) -> dict | None:
        if Path(path) == appeared:
            raise OSError(errno.EIO, "transient")
        return _metadata_for(path)

    reconciler = PathReconciler(db, [root], read_metadata=fail_appeared)
    result = reconciler.reconcile(force=True)
    db.commit()

    assert str(sized) not in result.marked_missing
    assert str(null_id) not in result.marked_missing
    assert db.get(str(sized))["missing_since"] is None
    assert db.get(str(null_id))["missing_since"] is None
    assert db.get(str(appeared)) is None
    db.close()


def test_mark_missing_none_size_appeared_still_protects_failed_dir(tmp_path: Path) -> None:
    """Failed appeared identity with size None still shields its directory."""
    root = tmp_path / "Music"
    album = root / "Artist" / "Album"
    vanished = album / "01 Old.wav"
    appeared = album / "02 New.wav"

    _write_wav(vanished, frames=4000)
    db = _open_db(tmp_path)
    _seed(db, vanished, title="Old")
    PathReconciler(db, [root], read_metadata=lambda p: _metadata_for(p)).reconcile(force=True)
    db.commit()

    # Create first so a Linux inode reuse after unlink cannot look like a move.
    _write_wav(appeared, frames=4000)
    assert appeared.stat().st_ino != vanished.stat().st_ino
    vanished.unlink()

    real_identity = PathReconciler(
        db, [root], read_metadata=lambda p: _metadata_for(p),
    )._file_identity

    def fail_and_drop_size(path: Path, *, read_tags: bool = False):
        packed = real_identity(path, read_tags=read_tags)
        if packed is None or Path(path) != appeared:
            return packed
        identity, meta = packed
        stub = FileIdentity(
            path=identity.path,
            size=None,
            mtime=identity.mtime,
            inode=identity.inode,
            device=identity.device,
        )
        if read_tags:
            # Simulate the transient failure path, then a size-less stub.
            reconciler._io_failed_paths.add(canon_path(str(path)))
            reconciler._io_failed_dirs.add(canon_path(str(path.parent)))
            return stub, None
        return stub, meta

    reconciler = PathReconciler(db, [root], read_metadata=lambda p: _metadata_for(p))
    reconciler._file_identity = fail_and_drop_size  # type: ignore[method-assign]
    result = reconciler.reconcile(force=True)
    db.commit()

    assert str(vanished) not in result.marked_missing
    assert db.get(str(vanished))["missing_since"] is None
    db.close()
