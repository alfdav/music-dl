"""Stale scanned rows outside music roots must drop on open.

Vanished in-root files stay in the ledger so reconcile can migrate
identity via missing_since. This module must not DELETE those rows.
"""

from __future__ import annotations

import wave
from pathlib import Path
from types import SimpleNamespace

from tidal_dl.helper import library_scanner
from tidal_dl.helper.library_db import LibraryDB


def _write_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(44100)
        audio.writeframes(b"\x00\x00" * 8)


def _seed(db: LibraryDB, path: Path | str, *, artist: str, title: str, album: str = "Album") -> None:
    db.record(
        str(path),
        status="tagged",
        artist=artist,
        title=title,
        album=album,
        duration=1,
        quality="FLAC",
        fmt="FLAC",
        codec="flac",
        metadata_complete=True,
    )


def test_path_under_music_roots_rejects_qa_cache_path(tmp_path: Path) -> None:
    music = tmp_path / "Volumes" / "Music"
    music.mkdir(parents=True)
    qa = tmp_path / "Users" / "example" / ".cache" / "qa-cache" / "music-dl-pr149-qa"
    leftover = qa / "Rowan" / "The Long Tide.flac"

    assert library_scanner.path_under_music_roots(music / "Rowan" / "keep.flac", [music]) is True
    assert library_scanner.path_under_music_roots(leftover, [music]) is False


def test_drop_stale_keeps_missing_file_under_root_and_play_history(tmp_path: Path) -> None:
    music = tmp_path / "music"
    keep = music / "Artist" / "Album" / "keep.flac"
    missing = music / "Artist" / "Album" / "gone.flac"
    _write_wav(keep)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Artist", title="Keep")
    _seed(db, missing, artist="Artist", title="Gone")
    db.log_play_event(path=str(missing), artist="Artist", duration=1, played_at=200)
    db.commit()

    dropped = library_scanner.drop_stale_library_rows(db, [music])
    paths = db.known_paths()
    row = db.get(str(missing))
    plays = db._conn.execute(
        "SELECT COUNT(*) FROM play_events WHERE path = ?", (str(missing),)
    ).fetchone()[0]
    db.close()

    assert dropped == 0
    assert str(keep) in paths
    assert str(missing) in paths
    assert row is not None
    assert row.get("missing_since") is None
    assert plays == 1
    assert keep.is_file()


def test_drop_stale_removes_path_outside_root_and_leaves_disk_file(tmp_path: Path) -> None:
    music = tmp_path / "Volumes" / "Music"
    music.mkdir(parents=True)
    qa = tmp_path / "Users" / "example" / ".cache" / "qa-cache" / "music-dl-pr149-qa"
    leftover = qa / "Rowan" / "The Long Tide (Live at the Town Hall).flac"
    _write_wav(leftover)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(
        db,
        leftover,
        artist="Rowan",
        title="Night Harbor",
        album="The Long Tide (Live at the Town Hall)",
    )
    db.commit()

    dropped = library_scanner.drop_stale_library_rows(db, [music])
    paths = db.known_paths()
    db.close()

    assert dropped == 1
    assert str(leftover) not in paths
    assert leftover.is_file()


def test_drop_stale_keeps_missing_row_when_root_is_unmounted(tmp_path: Path) -> None:
    music = tmp_path / "Volumes" / "Music"
    missing = music / "Rowan" / "Night Harbor.flac"

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, missing, artist="Rowan", title="Night Harbor")
    db.commit()

    dropped = library_scanner.drop_stale_library_rows(db, [music])
    paths = db.known_paths()
    db.close()

    assert dropped == 0
    assert str(missing) in paths


def test_library_search_and_recents_drop_unrooted_without_sync(tmp_path: Path, monkeypatch) -> None:
    import tidal_dl.gui.api.home as home_api
    import tidal_dl.gui.api.library as library_api

    music = tmp_path / "Volumes" / "Music"
    keep = music / "Local" / "Album" / "keep.flac"
    missing = music / "Local" / "Album" / "gone.flac"
    leftover = (
        tmp_path / "Users" / "example" / ".cache" / "qa-cache" / "music-dl-pr149-qa"
        / "Rowan" / "The Long Tide (Live at the Town Hall).flac"
    )
    _write_wav(keep)
    leftover.parent.mkdir(parents=True, exist_ok=True)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Local", title="Keep")
    _seed(db, missing, artist="Local", title="Gone Night Harbor")
    _seed(
        db,
        leftover,
        artist="Rowan",
        title="Night Harbor",
        album="The Long Tide (Live at the Town Hall)",
    )
    db.log_play_event(path=str(leftover), artist="Rowan", duration=1, played_at=200)
    db.log_play_event(path=str(keep), artist="Local", duration=1, played_at=100)
    db.log_play_event(path=str(missing), artist="Local", duration=1, played_at=50)
    db.commit()
    db.close()

    class FakeSettings:
        data = SimpleNamespace(download_base_path=str(music), scan_paths=str(music))

    monkeypatch.setattr(library_api, "Settings", FakeSettings)
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    from tidal_dl.gui.services.db import invalidate_library_db, run_library_maintenance

    invalidate_library_db()
    run_library_maintenance(settings_cls=FakeSettings)

    recents = home_api.recent_plays(limit=20)
    recent_paths = {track["path"] for track in recents["tracks"]}
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    after_recents = db.known_paths()
    missing_plays = db._conn.execute(
        "SELECT COUNT(*) FROM play_events WHERE path = ?", (str(missing),)
    ).fetchone()[0]
    db.close()

    assert str(leftover) not in recent_paths
    assert str(leftover) not in after_recents
    assert str(missing) in after_recents
    assert str(keep) in after_recents
    assert missing_plays == 1

    search = library_api.library_search(q="Night Harbor", type="tracks", limit=20)
    search_titles = {track["name"] for track in search["tracks"]}
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    paths = db.known_paths()
    db.close()

    assert "Night Harbor" not in search_titles
    assert str(keep) in paths
    assert str(missing) in paths
    assert str(leftover) not in paths
    assert keep.is_file()


def test_drop_stale_skips_mass_unrooted_when_library_looks_remounted(tmp_path: Path) -> None:
    music = tmp_path / "Volumes" / "Music"
    other = tmp_path / "Volumes" / "Music 1"
    music.mkdir(parents=True)
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    for index in range(150):
        _seed(db, other / f"track{index:03d}.flac", artist="A", title=f"T{index}")
    db.commit()

    dropped = library_scanner.drop_stale_library_rows(db, [music])
    paths = db.known_paths()
    db.close()

    assert dropped == 0
    assert len(paths) == 150


def test_drop_stale_does_not_wipe_empty_mount_in_root_rows(tmp_path: Path) -> None:
    music = tmp_path / "music"
    music.mkdir()
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    for index in range(150):
        _seed(db, music / f"track{index:03d}.flac", artist="A", title=f"T{index}")
    db.commit()

    dropped = library_scanner.drop_stale_library_rows(db, [music])
    paths = db.known_paths()
    db.close()

    assert dropped == 0
    assert len(paths) == 150


def test_drop_stale_treats_isdir_oserror_as_unmounted(tmp_path: Path, monkeypatch) -> None:
    music = tmp_path / "music"
    keep = music / "Artist" / "Album" / "keep.flac"
    missing = music / "Artist" / "Album" / "gone.flac"
    leftover = tmp_path / "qa-cache" / "Rowan" / "Night Harbor.flac"
    _write_wav(keep)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Artist", title="Keep")
    _seed(db, missing, artist="Artist", title="Gone")
    _seed(db, leftover, artist="Rowan", title="Night Harbor")
    db.commit()

    def boom(_self) -> bool:
        raise OSError("nas flaked")

    monkeypatch.setattr(Path, "is_dir", boom)
    dropped = library_scanner.drop_stale_library_rows(db, [music])
    paths = db.known_paths()
    db.close()

    assert dropped == 1
    assert str(keep) in paths
    assert str(missing) in paths
    assert str(leftover) not in paths


def test_library_search_survives_root_isdir_oserror(tmp_path: Path, monkeypatch) -> None:
    import os

    import tidal_dl.gui.api.library as library_api

    music = tmp_path / "Volumes" / "Music"
    keep = music / "Local" / "Album" / "keep.flac"
    leftover = tmp_path / "qa-cache" / "Rowan" / "Night Harbor.flac"
    _write_wav(keep)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Local", title="Keep")
    _seed(db, leftover, artist="Rowan", title="Night Harbor")
    db.commit()
    db.close()

    class FakeSettings:
        data = SimpleNamespace(download_base_path=str(music), scan_paths=str(music))

    original = Path.is_dir
    music_key = os.path.normpath(str(music))

    def boom(self) -> bool:
        if os.path.normpath(os.path.expanduser(str(self))) == music_key:
            raise OSError("nas flaked")
        return original(self)

    monkeypatch.setattr(library_api, "Settings", FakeSettings)
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(Path, "is_dir", boom)
    from tidal_dl.gui.services.db import invalidate_library_db

    invalidate_library_db()

    search = library_api.library_search(q="Keep", type="tracks", limit=20)
    titles = {track["name"] for track in search["tracks"]}

    assert "Keep" in titles


def test_drop_stale_keeps_row_when_is_file_raises(tmp_path: Path, monkeypatch) -> None:
    music = tmp_path / "music"
    keep = music / "Artist" / "Album" / "keep.flac"
    _write_wav(keep)
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Artist", title="Keep")
    db.commit()

    def boom(_self) -> bool:
        raise OSError("volume flaked")

    monkeypatch.setattr(Path, "is_file", boom)
    dropped = library_scanner.drop_stale_library_rows(db, [music])
    paths = db.known_paths()
    db.close()

    assert dropped == 0
    assert str(keep) in paths


def test_scan_drops_outside_root_without_a_successful_walk(tmp_path: Path, monkeypatch) -> None:
    import os

    music = tmp_path / "music"
    keep = music / "Local" / "Album" / "keep.flac"
    leftover = tmp_path / "qa-cache" / "Rowan" / "Night Harbor.flac"
    _write_wav(keep)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Local", title="Keep")
    _seed(db, leftover, artist="Rowan", title="Night Harbor")
    db.commit()
    db.close()

    class FakeSettings:
        data = SimpleNamespace(download_base_path=str(music), scan_paths="")

    from tests.library_scan_support import index_test_handle

    library_api = index_test_handle()
    monkeypatch.setattr(library_api, "Settings", FakeSettings)
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(
        "tidal_dl.helper.release_enrichment.schedule_album_enrichment",
        lambda: None,
    )

    def explode_walk(*args, **kwargs):
        raise RuntimeError("scan interrupted")

    monkeypatch.setattr(os, "walk", explode_walk)
    library_api._scan_running = True
    try:
        library_api._background_scan(rescan=False)
    finally:
        library_api._scan_running = False

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    paths = db.known_paths()
    db.close()

    assert str(keep) in paths
    assert str(leftover) not in paths


def test_drop_stale_and_library_api_have_no_check_missing() -> None:
    scanner = Path(__file__).resolve().parents[1] / "tidal_dl" / "helper" / "library_scanner.py"
    library = Path(__file__).resolve().parents[1] / "tidal_dl" / "gui" / "api" / "library.py"
    assert "check_missing" not in scanner.read_text()
    assert "check_missing" not in library.read_text()


def test_run_library_maintenance_skips_root_when_is_dir_raises(
    tmp_path: Path, monkeypatch
) -> None:
    """Flaky is_dir() must not abort cleanup or purge rows under that root."""
    import os

    music = tmp_path / "music"
    flaky = tmp_path / "Volumes" / "FlakyNAS"
    keep = music / "Artist" / "Album" / "keep.flac"
    flaky_keep = flaky / "NAS Artist" / "Album" / "nas-keep.flac"
    leftover = tmp_path / "qa-cache" / "Rowan" / "Night Harbor.flac"
    music.mkdir()
    flaky.mkdir(parents=True)
    _write_wav(keep)
    _write_wav(flaky_keep)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Artist", title="Keep")
    _seed(db, flaky_keep, artist="NAS Artist", title="NAS Keep")
    _seed(db, leftover, artist="Rowan", title="Night Harbor")
    db.commit()

    class FakeSettings:
        data = SimpleNamespace(
            download_base_path=str(music),
            scan_paths=str(flaky),
        )

    original = Path.is_dir
    flaky_key = os.path.normpath(str(flaky))

    def selective_is_dir(self) -> bool:
        if os.path.normpath(os.path.expanduser(str(self))) == flaky_key:
            raise OSError("nas flaked")
        return original(self)

    monkeypatch.setattr(Path, "is_dir", selective_is_dir)
    from tidal_dl.gui.services.db import run_library_maintenance

    run_library_maintenance(db, settings_cls=FakeSettings)

    paths = db.known_paths()
    db.close()

    assert str(keep) in paths
    assert str(flaky_keep) in paths
    assert str(leftover) not in paths


def test_run_library_maintenance_keeps_rows_under_missing_root(tmp_path: Path) -> None:
    """Unmounted root (is_dir False, no exception) must not purge its rows."""
    music = tmp_path / "music"
    missing_root = tmp_path / "Volumes" / "UnmountedNAS"
    keep = music / "Artist" / "Album" / "keep.flac"
    remote_keep = missing_root / "NAS Artist" / "Album" / "nas-keep.flac"
    leftover = tmp_path / "qa-cache" / "Rowan" / "Night Harbor.flac"
    music.mkdir()
    # missing_root intentionally not created — unmounted volume.
    _write_wav(keep)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Artist", title="Keep")
    _seed(db, remote_keep, artist="NAS Artist", title="NAS Keep")
    _seed(db, leftover, artist="Rowan", title="Night Harbor")
    db.commit()

    class FakeSettings:
        data = SimpleNamespace(
            download_base_path=str(music),
            scan_paths=str(missing_root),
        )

    from tidal_dl.gui.services.db import run_library_maintenance

    assert not missing_root.exists()
    run_library_maintenance(db, settings_cls=FakeSettings)

    paths = db.known_paths()
    db.close()

    assert str(keep) in paths
    assert str(remote_keep) in paths
    assert str(leftover) not in paths


def test_run_library_maintenance_skips_stale_drop_when_all_roots_missing(
    tmp_path: Path,
) -> None:
    """No live root: do not drop. A never-created default path must not purge."""
    missing_root = tmp_path / "Volumes" / "UnmountedNAS"
    other_music = tmp_path / "OtherMusic" / "Artist" / "Album" / "track.flac"
    leftover = tmp_path / "qa-cache" / "Rowan" / "Night Harbor.flac"
    # missing_root intentionally absent.
    _write_wav(other_music)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, missing_root / "NAS" / "Album" / "nas.flac", artist="NAS", title="Nas")
    _seed(db, other_music, artist="Other", title="Track")
    _seed(db, leftover, artist="Rowan", title="Night Harbor")
    db.commit()

    class FakeSettings:
        data = SimpleNamespace(
            download_base_path=str(missing_root),
            scan_paths="",
        )

    from tidal_dl.gui.services.db import run_library_maintenance

    assert not missing_root.exists()
    run_library_maintenance(db, settings_cls=FakeSettings)

    paths = db.known_paths()
    db.close()

    assert str(missing_root / "NAS" / "Album" / "nas.flac") in paths
    assert str(other_music) in paths
    assert str(leftover) in paths


def test_run_library_maintenance_drops_root_that_exists_as_file(tmp_path: Path) -> None:
    """A configured root that exists but is not a directory is safe to drop."""
    music = tmp_path / "music"
    file_root = tmp_path / "not-a-dir"
    keep = music / "Artist" / "Album" / "keep.flac"
    under_file_root = file_root / "nested" / "track.flac"
    leftover = tmp_path / "qa-cache" / "Rowan" / "Night Harbor.flac"
    music.mkdir()
    file_root.write_text("I am a file", encoding="utf-8")
    _write_wav(keep)

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed(db, keep, artist="Artist", title="Keep")
    _seed(db, under_file_root, artist="X", title="Nested")
    _seed(db, leftover, artist="Rowan", title="Night Harbor")
    db.commit()

    class FakeSettings:
        data = SimpleNamespace(
            download_base_path=str(music),
            scan_paths=str(file_root),
        )

    from tidal_dl.gui.services.db import run_library_maintenance

    run_library_maintenance(db, settings_cls=FakeSettings)

    paths = db.known_paths()
    db.close()

    assert str(keep) in paths
    assert str(under_file_root) not in paths
    assert str(leftover) not in paths
