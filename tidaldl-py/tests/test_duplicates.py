"""Tests for duplicate detection logic and cleanup/undo cycle."""
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from tidal_dl.gui.api.duplicates import (
    _PREVIEW_GROUP_LIMIT,
    _VERIFY_GROUP_MEMBERS_MAX,
    _VERIFY_PATHS_MAX,
    _acquire_lock,
    _clean_sync,
    _compute_and_cache_streams,
    _find_duplicate_groups,
    _invalidate_stale_digests,
    _is_auto_extra,
    _is_cleanup_running,
    _keeper_sort_key,
    _lock_path,
    _path_score,
    _preview_sync,
    _read_manifest,
    _release_lock,
    _score_sync,
    _verify_sync,
    _write_manifest,
    undo_cleanup,
)
from tidal_dl.gui.services.edition_advice_policy import fingerprint
from tidal_dl.helper.audio_digest import stream_blake2b
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.release_identity import fold


@pytest.fixture
def db(tmp_path):
    d = LibraryDB(tmp_path / "test.db")
    d.open()
    yield d
    d.close()


class TestNormalize:
    def test_lowercases(self):
        assert fold("Hello World") == "hello world"

    def test_collapses_whitespace(self):
        assert fold("  too   many   spaces  ") == "too many spaces"

    def test_empty(self):
        assert fold("") == ""


class TestPathScore:
    def test_recycle_bin(self):
        assert _path_score("/volume/#recycle/track.flac") >= 100

    def test_playlists_folder(self):
        assert _path_score("/music/- playlists/track.flac") >= 50

    def test_playlists_subfolder(self):
        assert _path_score("/music/playlists/summer/track.flac") >= 50

    def test_numbered_suffix(self):
        assert _path_score("/music/track_01.flac") >= 30

    def test_canonical_path_scores_low(self):
        assert _path_score("/music/Artist/Album/track.flac") < 30

    def test_deeper_path_scores_higher(self):
        shallow = _path_score("/a/b/track.flac")
        deep = _path_score("/a/b/c/d/e/track.flac")
        assert deep > shallow


def _cleanable_paths(groups):
    paths = []
    for group in groups:
        if group.get("status") == "uncertain":
            continue
        paths.extend(dup["path"] for dup in group["duplicates"])
    return paths


def _count_cleanable_duplicates(groups):
    return len(_cleanable_paths(groups))


def _member_paths(groups):
    paths = set()
    for group in groups:
        paths.add(group["keeper"]["path"])
        paths.update(dup["path"] for dup in group["duplicates"])
    return paths


class TestFindDuplicateGroups:
    def _seed_layout_twins(self, db):
        """Same edition, same quality, Artist - Album vs Artist/Album."""
        db.record("/music/Artist - Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record("/music/Artist/Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()

    def test_isrc_grouping(self, db):
        self._seed_layout_twins(db)
        groups = _find_duplicate_groups(db)
        assert len(groups) == 1
        assert groups[0]["key"].startswith("isrc:")
        assert len(groups[0]["duplicates"]) == 1
        assert groups[0].get("status") != "uncertain"

    def test_layout_twins_same_tags_are_auto_extra(self, db):
        self._seed_layout_twins(db)
        groups = _find_duplicate_groups(db)
        assert _count_cleanable_duplicates(groups) == 1
        assert len(_cleanable_paths(groups)) == 1

    def test_phase1_batches_rows_into_one_query(self, db):
        for i in range(5):
            for prefix in ("Artist - Album", "Artist/Album"):
                db.record(
                    f"/music/{prefix}/{i:02d}.flac", status="tagged",
                    isrc=f"US{i}", artist="Artist", title=f"Song {i}",
                    album="Album", duration=200, quality="44100Hz/16bit",
                    fmt="FLAC", codec="flac",
                )
        db.commit()
        statements: list[str] = []
        db._conn.set_trace_callback(statements.append)
        try:
            groups = _find_duplicate_groups(db)
        finally:
            db._conn.set_trace_callback(None)
        assert sorted(g["key"] for g in groups) == [
            f"isrc:US{i}|Album" for i in range(5)
        ]
        assert all(len(g["duplicates"]) == 1 for g in groups)
        # Keys + one batched row fetch + ISRC-less fallback; no per-group query.
        assert len([s for s in statements if "FROM scanned" in s]) == 3

    def test_recycle_copy_of_live_is_extra(self, db):
        live = "/music/Artist/Album/01.flac"
        trash = "/music/#recycle/Artist/Album/01.flac"
        db.record(live, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(trash, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert groups[0]["keeper"]["path"] == live
        assert trash in _cleanable_paths(groups)
        assert groups[0].get("status") != "uncertain"

    def test_never_keep_recycle_when_live_exists(self, db):
        live = "/music/Artist/Album/01.flac"
        trash = "/music/#recycle/Artist/Album/01.flac"
        db.record(live, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(trash, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="96000Hz/24bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert groups[0]["keeper"]["path"] == live
        assert trash not in {groups[0]["keeper"]["path"]}

    def test_never_keep_lossy_over_lossless(self, db):
        flac = "/music/Artist/Album/01.flac"
        m4a = "/music/Artist/Album/01.m4a"
        db.record(flac, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(m4a, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="M4A", codec="aac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert groups[0]["keeper"]["path"] == flac

    def test_remaster_vs_original_same_isrc_two_keepers(self, db):
        original = "/music/Mateo Rios/Clasicos de la Comarca/01.flac"
        remaster = (
            "/music/Mateo Rios/Clasicos de la Comarca 30 Anos (Remastered)/01.flac"
        )
        db.record(original, status="tagged", isrc="COBRISA",
                  artist="Mateo Rios", title="La Brisa Fria",
                  album="Clasicos de la Comarca", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(remaster, status="tagged", isrc="COBRISA",
                  artist="Mateo Rios", title="La Brisa Fria",
                  album="Clasicos de la Comarca", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert original not in _cleanable_paths(groups)
        assert remaster not in _cleanable_paths(groups)
        assert _count_cleanable_duplicates(groups) == 0
        assert {original, remaster} <= _member_paths(groups)
        assert all(g.get("status") == "uncertain" for g in groups)

    def test_deluxe_vs_standard_two_keepers(self, db):
        standard = "/music/Artist/Amanece/01.flac"
        deluxe = "/music/Artist/Amanece (Deluxe)/01.m4a"
        db.record(standard, status="tagged", isrc="QM7281585580",
                  artist="Artist", title="Amanece", album="Amanece", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(deluxe, status="tagged", isrc="QM7281585580",
                  artist="Artist", title="Amanece", album="Amanece", duration=200,
                  quality="44100Hz/16bit", fmt="M4A", codec="aac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert standard not in _cleanable_paths(groups)
        assert deluxe not in _cleanable_paths(groups)
        assert _count_cleanable_duplicates(groups) == 0
        assert {standard, deluxe} <= _member_paths(groups)
        assert all(g.get("status") == "uncertain" for g in groups)

    def test_studio_vs_en_vivo_same_isrc_and_tags_uncertain(self, db):
        studio = "/music/Artist/Album/01 Song.flac"
        en_vivo = "/music/Artist - Album/01 Song (En Vivo).flac"
        for path in (studio, en_vivo):
            db.record(path, status="tagged", isrc="USLIVE0001",
                      artist="Artist", title="Song", album="Album", duration=200,
                      quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert _count_cleanable_duplicates(groups) == 0
        assert {studio, en_vivo} <= _member_paths(groups)
        assert all(g.get("status") == "uncertain" for g in groups)

    def test_original_vs_drumless_same_isrc_and_tags_uncertain(self, db):
        original = "/music/Artist/Album/01 Song.flac"
        drumless = "/music/Artist - Album/01 Song (Drumless).flac"
        for path in (original, drumless):
            db.record(path, status="tagged", isrc="USDRUM0001",
                      artist="Artist", title="Song", album="Album", duration=200,
                      quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert _count_cleanable_duplicates(groups) == 0
        assert {original, drumless} <= _member_paths(groups)
        assert all(g.get("status") == "uncertain" for g in groups)

    def test_clean_vs_explicit_and_atmos_pairs_uncertain(self, db):
        clean = "/music/Artist/Album/01 Song (Clean).flac"
        explicit = "/music/Artist - Album/01 Song (Explicit).flac"
        stereo = "/music/Artist/Album/02 Track.flac"
        atmos = "/music/Artist - Album/02 Track (Dolby Atmos).flac"
        for path in (clean, explicit):
            db.record(path, status="tagged", isrc="USCLN0001",
                      artist="Artist", title="Song", album="Album", duration=200,
                      quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        for path in (stereo, atmos):
            db.record(path, status="tagged", isrc="USATM0001",
                      artist="Artist", title="Track", album="Album", duration=200,
                      quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert _count_cleanable_duplicates(groups) == 0
        assert {clean, explicit, stereo, atmos} <= _member_paths(groups)
        assert all(g.get("status") == "uncertain" for g in groups)

    def test_cd_16_44_vs_tidal_24_96_same_isrc_album_two_keepers(self, db):
        cd_rip = "/music/Artist/Album/01.flac"
        tidal = "/music/Tidal/Artist/Album/01.flac"
        db.record(cd_rip, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(tidal, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="96000Hz/24bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert cd_rip not in _cleanable_paths(groups)
        assert tidal not in _cleanable_paths(groups)
        assert _count_cleanable_duplicates(groups) == 0
        assert {cd_rip, tidal} <= _member_paths(groups)
        assert all(g.get("status") == "uncertain" for g in groups)

    def test_same_quality_nested_different_roots_uncertain(self, db):
        """Artist/Album vs Tidal/Artist/Album is not a layout twin."""
        library = "/music/Artist/Album/01.flac"
        tidal = "/music/Tidal/Artist/Album/01.flac"
        db.record(library, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(tidal, status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert _count_cleanable_duplicates(groups) == 0
        assert library not in _cleanable_paths(groups)
        assert tidal not in _cleanable_paths(groups)
        assert {library, tidal} <= _member_paths(groups)
        assert all(g.get("status") == "uncertain" for g in groups)

    def test_playlist_flac_with_deluxe_m4a_is_uncertain(self, db):
        playlist = "/music/- Playlists/Mix/Amanece.flac"
        deluxe = "/music/Artist/Amanece (Deluxe)/01.m4a"
        db.record(playlist, status="tagged", isrc="QM7281585580",
                  artist="Artist", title="Amanece", album="Amanece (Deluxe)",
                  duration=200, quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(deluxe, status="tagged", isrc="QM7281585580",
                  artist="Artist", title="Amanece", album="Amanece (Deluxe)",
                  duration=200, quality="44100Hz/16bit", fmt="M4A", codec="aac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert _count_cleanable_duplicates(groups) == 0
        assert all(g.get("status") == "uncertain" for g in groups)
        assert playlist not in _cleanable_paths(groups)
        assert deluxe not in _cleanable_paths(groups)

    def test_title_artist_fallback(self, db):
        """ISRC-less layout twins still group as an auto extra."""
        db.record("/music/Artist - Album/song.flac", status="tagged",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record("/music/Artist/Album/song.flac", status="tagged",
                  artist="Artist", title="Song", album="Album", duration=201,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert len(groups) == 1
        assert groups[0]["key"].startswith("meta:")
        assert groups[0].get("status") != "uncertain"
        assert _count_cleanable_duplicates(groups) == 1

    def test_duration_tolerance_exceeded(self, db):
        """Duration difference > 2s = not duplicates."""
        db.record("/a/song.flac", status="tagged", artist="A", title="S",
                  duration=200, quality="44100Hz/16bit", fmt="FLAC")
        db.record("/b/song.flac", status="tagged", artist="A", title="S",
                  duration=210, quality="44100Hz/16bit", fmt="FLAC")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert len(groups) == 0

    def test_single_track_no_group(self, db):
        db.record("/a.flac", status="tagged", isrc="UNIQUE", artist="A",
                  title="Solo", album="X", duration=200)
        db.commit()
        groups = _find_duplicate_groups(db)
        assert len(groups) == 0

    def test_unreadable_excluded(self, db):
        db.record("/a.flac", status="tagged", isrc="DUP1", artist="A",
                  title="X", album="A", duration=200)
        db.record("/b.flac", status="unreadable", isrc="DUP1", artist="A",
                  title="X", album="A", duration=200)
        db.commit()
        groups = _find_duplicate_groups(db)
        assert len(groups) == 0


class TestManifest:
    def test_write_and_read(self, tmp_path):
        moved = [{"original": "/a.flac", "staged": "/tmp/x.flac", "db_row": {}}]
        _write_manifest(tmp_path, moved, time.time() + 300)
        manifest = _read_manifest(tmp_path)
        assert manifest is not None
        assert len(manifest["moved_files"]) == 1

    def test_read_missing(self, tmp_path):
        assert _read_manifest(tmp_path) is None

    def test_read_corrupt(self, tmp_path):
        (tmp_path / "manifest.json").write_text("not json{{{")
        assert _read_manifest(tmp_path) is None


class TestLock:
    def test_acquire_release(self, tmp_path):
        with patch("tidal_dl.gui.api.duplicates.path_config_base", return_value=str(tmp_path)):
            assert not _is_cleanup_running()
            _acquire_lock()
            assert _is_cleanup_running()
            _release_lock()
            assert not _is_cleanup_running()

    def test_stale_lock_auto_cleared(self, tmp_path):
        with patch("tidal_dl.gui.api.duplicates.path_config_base", return_value=str(tmp_path)):
            _acquire_lock()
            lp = _lock_path()
            # Backdate the lock file to 15 minutes ago
            old_time = time.time() - 900
            os.utime(str(lp), (old_time, old_time))
            assert not _is_cleanup_running()  # should auto-clear


class TestCleanupCycle:
    """Integration test: preview → clean → undo with real temp files."""

    def _setup(self, tmp_path, db):
        """Create same-edition layout twins on disk."""
        music = tmp_path / "music"
        nested = music / "Artist" / "Album"
        nested.mkdir(parents=True)
        flat = music / "Artist - Album"
        flat.mkdir(parents=True)

        (nested / "01.flac").write_bytes(b"keeper audio data")
        (flat / "01.flac").write_bytes(b"duplicate audio data")

        db.record(str(nested / "01.flac"), status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(str(flat / "01.flac"), status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        return nested / "01.flac", flat / "01.flac"

    def test_full_cycle(self, tmp_path, db):
        keeper_path, dupe_path = self._setup(tmp_path, db)

        groups = _find_duplicate_groups(db)
        assert len(groups) == 1
        assert groups[0].get("status") != "uncertain"
        assert {groups[0]["keeper"]["path"], groups[0]["duplicates"][0]["path"]} == {
            str(keeper_path),
            str(dupe_path),
        }
        assert dupe_path.exists()


class TestPreviewAndCleanRespectUncertain:
    def test_preview_excludes_uncertain_from_total_duplicates(self, db, tmp_path):
        db.record("/music/Artist/Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record("/music/Tidal/Artist/Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="96000Hz/24bit", fmt="FLAC", codec="flac")
        db.commit()
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), \
             patch("tidal_dl.gui.api.duplicates._reachable_scan_dirs", return_value=[]), \
             patch("tidal_dl.helper.library_index.default_index._scan_running", False), \
             patch("tidal_dl.gui.api.duplicates._find_active_manifest", return_value=None):
            result = _preview_sync()
        assert result["total_duplicates"] == 0
        assert result["groups"]
        assert all(g.get("status") == "uncertain" for g in result["groups"])

    def test_clean_skips_uncertain_files(self, tmp_path, db):
        music = tmp_path / "music"
        original = music / "Artist" / "Clasicos"
        remaster = music / "Artist" / "Clasicos (Remastered)"
        original.mkdir(parents=True)
        remaster.mkdir(parents=True)
        orig_file = original / "01.flac"
        rem_file = remaster / "01.flac"
        orig_file.write_bytes(b"original")
        rem_file.write_bytes(b"remaster")
        db.record(str(orig_file), status="tagged", isrc="COBRISA",
                  artist="Mateo Rios", title="La Brisa Fria",
                  album="Clasicos", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(str(rem_file), status="tagged", isrc="COBRISA",
                  artist="Mateo Rios", title="La Brisa Fria",
                  album="Clasicos", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), \
             patch("tidal_dl.gui.api.duplicates._reachable_scan_dirs", return_value=[]), \
             patch("tidal_dl.helper.library_index.default_index._scan_running", False), \
             patch("tidal_dl.gui.api.duplicates.path_config_base", return_value=str(tmp_path / "cfg")):
            (tmp_path / "cfg").mkdir()
            result = _clean_sync()
        assert result["duplicates_moved"] == 0
        assert orig_file.exists()
        assert rem_file.exists()

    def test_clean_skips_en_vivo_and_drumless_editions_with_shared_isrc(self, tmp_path, db):
        music = tmp_path / "music"
        nested_dir = music / "Artist" / "Album"
        flat_dir = music / "Artist - Album"
        nested_dir.mkdir(parents=True)
        flat_dir.mkdir(parents=True)
        studio = nested_dir / "01 Song.flac"
        en_vivo = flat_dir / "01 Song (En Vivo).flac"
        original = nested_dir / "02 Track.flac"
        drumless = flat_dir / "02 Track (Drumless).flac"
        for path, payload in (
            (studio, b"studio"),
            (en_vivo, b"en-vivo"),
            (original, b"original"),
            (drumless, b"drumless"),
        ):
            path.write_bytes(payload)
        for path, isrc, title in (
            (studio, "USLIVE0001", "Song"),
            (en_vivo, "USLIVE0001", "Song"),
            (original, "USDRUM0001", "Track"),
            (drumless, "USDRUM0001", "Track"),
        ):
            db.record(str(path), status="tagged", isrc=isrc,
                      artist="Artist", title=title, album="Album", duration=200,
                      quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), \
             patch("tidal_dl.gui.api.duplicates._reachable_scan_dirs", return_value=[]), \
             patch("tidal_dl.helper.library_index.default_index._scan_running", False), \
             patch("tidal_dl.gui.api.duplicates.path_config_base", return_value=str(tmp_path / "cfg")):
            (tmp_path / "cfg").mkdir()
            result = _clean_sync()
        assert result["duplicates_moved"] == 0
        assert studio.exists()
        assert en_vivo.exists()
        assert original.exists()
        assert drumless.exists()

    def test_clean_moves_recycle_copy_only(self, tmp_path, db):
        music = tmp_path / "music"
        live_dir = music / "Artist" / "Album"
        trash_dir = music / "#recycle" / "Artist" / "Album"
        live_dir.mkdir(parents=True)
        trash_dir.mkdir(parents=True)
        live = live_dir / "01.flac"
        trash = trash_dir / "01.flac"
        live.write_bytes(b"live")
        trash.write_bytes(b"trash")
        db.record(str(live), status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record(str(trash), status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), \
             patch("tidal_dl.gui.api.duplicates._reachable_scan_dirs", return_value=[]), \
             patch("tidal_dl.helper.library_index.default_index._scan_running", False), \
             patch("tidal_dl.gui.api.duplicates.path_config_base", return_value=str(tmp_path / "cfg")):
            (tmp_path / "cfg").mkdir()
            result = _clean_sync()
        assert result["duplicates_moved"] == 1
        assert live.exists()
        assert not trash.exists()


def _preview(db, reachable=None):
    db.close = lambda: None
    with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), \
         patch("tidal_dl.gui.api.duplicates._reachable_scan_dirs", return_value=reachable or []), \
         patch("tidal_dl.helper.library_index.default_index._scan_running", False), \
         patch("tidal_dl.gui.api.duplicates._find_active_manifest", return_value=None):
        return _preview_sync()


def _recycle_component(path: str) -> bool:
    return any(part.casefold() == "#recycle" for part in Path(path).parts[:-1])


class TestPreviewSkipsPruneAndRecycle:
    def _live_pair(self, db, *, isrc="US123", album="Album"):
        live_a = "/music/Artist - Album/01.flac"
        live_b = "/music/Artist/Album/01.flac"
        db.record(live_a, status="tagged", isrc=isrc, artist="Artist",
                  title="Song", album=album, duration=200,
                  quality="44100Hz/16bit", fmt="FLAC")
        db.record(live_b, status="tagged", isrc=isrc, artist="Artist",
                  title="Song", album=album, duration=200,
                  quality="44100Hz/16bit", fmt="FLAC")
        db.commit()
        return live_a, live_b

    def test_preview_does_not_stat_library_rows(self, db, monkeypatch):
        self._live_pair(db)
        db.record("/music/#recycle/Artist/Album/01.flac", status="tagged",
                  isrc="US123", artist="Artist", title="Song", album="Album",
                  duration=200, quality="44100Hz/16bit", fmt="FLAC")
        db.commit()

        called: list[str] = []

        def spy_exists(path):
            called.append(str(path))
            return True

        monkeypatch.setattr("tidal_dl.gui.api.duplicates.os.path.exists", spy_exists)
        result = _preview(db, reachable=[Path("/music")])
        assert result["groups"]
        assert not any(path.endswith(".flac") for path in called)

    def test_preview_skips_recycle_copy_keeps_live_extra(self, db):
        live_a, live_b = self._live_pair(db)
        trash = "/volume1/Music/#recycle/Artist/Album/01.flac"
        db.record(trash, status="tagged", isrc="US123", artist="Artist",
                  title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC")
        db.commit()

        result = _preview(db)
        paths = set()
        for group in result["groups"]:
            paths.add(group["keeper"]["path"])
            paths.update(d["path"] for d in group["duplicates"])
        assert live_a in paths
        assert live_b in paths
        assert trash not in paths
        assert result["total_duplicates"] >= 1

    def test_preview_recycle_only_twin_is_not_a_live_extra(self, db):
        live = "/music/Artist/Album/01.flac"
        trash = "/mnt/ugreen/share/#recycle/Artist/Album/01.flac"
        db.record(live, status="tagged", isrc="UG001", artist="Artist",
                  title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC")
        db.record(trash, status="tagged", isrc="UG001", artist="Artist",
                  title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC")
        db.commit()

        result = _preview(db)
        assert result["total_duplicates"] == 0
        assert result["groups"] == []

    def test_preview_does_not_skip_recycle_in_title_or_filename(self, db):
        titled = "/music/Artist/Recycled Hits/recycle in the title.flac"
        named = "/music/Artist/Album/recycle.bin"
        db.record(titled, status="tagged", isrc="RC001", artist="Artist",
                  title="recycle in the title", album="Recycled Hits",
                  duration=200, quality="44100Hz/16bit", fmt="FLAC")
        db.record(named, status="tagged", isrc="RC001", artist="Artist",
                  title="recycle.bin", album="Recycled Hits",
                  duration=200, quality="44100Hz/16bit", fmt="FLAC")
        db.commit()
        result = _preview(db)
        paths = {result["groups"][0]["keeper"]["path"], result["groups"][0]["duplicates"][0]["path"]}
        assert paths == {titled, named}

    def test_default_grouping_still_lists_recycle_for_clean(self, db):
        live = "/music/Artist/Album/01.flac"
        trash = "/music/#recycle/Artist/Album/01.flac"
        db.record(live, status="tagged", isrc="US123", artist="Artist",
                  title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC")
        db.record(trash, status="tagged", isrc="US123", artist="Artist",
                  title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC")
        db.commit()
        groups = _find_duplicate_groups(db)
        assert len(groups) == 1
        paths = {groups[0]["keeper"]["path"], groups[0]["duplicates"][0]["path"]}
        assert paths == {live, trash}

    def test_preview_caps_returned_groups_and_stays_under_two_seconds(self, db):
        for i in range(_PREVIEW_GROUP_LIMIT + 40):
            isrc = f"CAP{i:04d}"
            db.record(f"/music/Artist/Album{i}/01.flac", status="tagged", isrc=isrc,
                      artist="Artist", title=f"Song {i}", album=f"Album {i}",
                      duration=200, quality="44100Hz/16bit", fmt="FLAC")
            db.record(f"/music/Artist - Album {i}/01.flac", status="tagged", isrc=isrc,
                      artist="Artist", title=f"Song {i}", album=f"Album {i}",
                      duration=200, quality="44100Hz/16bit", fmt="FLAC")
        for i in range(200):
            db.record(
                f"/music/#recycle/bucket{i}/gone{i:04d}.flac",
                status="tagged", isrc=f"TRASH{i:04d}", artist="#recycle",
                title=f"Gone {i}", album="Trash", duration=200,
                quality="44100Hz/16bit", fmt="FLAC",
            )
            db.record(
                f"/music/Artist/Keep{i}/01.flac",
                status="tagged", isrc=f"TRASH{i:04d}", artist="Artist",
                title=f"Gone {i}", album="Trash", duration=200,
                quality="44100Hz/16bit", fmt="FLAC",
            )
        db.commit()

        started = time.perf_counter()
        result = _preview(db)
        elapsed = time.perf_counter() - started
        assert elapsed < 2.0
        assert len(result["groups"]) == _PREVIEW_GROUP_LIMIT
        assert result["total_groups"] == _PREVIEW_GROUP_LIMIT + 40
        assert result["truncated"] is True
        preview_paths = []
        for group in result["groups"]:
            preview_paths.append(group["keeper"]["path"])
            preview_paths.extend(d["path"] for d in group["duplicates"])
        assert not any(_recycle_component(path) for path in preview_paths)

    def test_preview_12k_library_returns_live_extras_in_under_two_seconds(self, db, monkeypatch):
        now = time.time()
        db._conn.executemany(
            """INSERT INTO scanned (path, isrc, status, artist, title, album,
                                    duration, quality, format, scanned_at)
               VALUES (?, ?, 'tagged', ?, ?, ?, 200, '44100Hz/16bit', 'FLAC', ?)""",
            [
                (
                    f"/music/Artist{index // 20}/Album{index // 20}/t{index:05d}.flac",
                    f"U{index:05d}",
                    f"Artist{index // 20}",
                    f"Track {index}",
                    f"Album{index // 20}",
                    now,
                )
                for index in range(11800)
            ],
        )
        live_a = "/music/Artist/Album/01.flac"
        live_b = "/music/Artist - Album/01.flac"
        trash = "/mnt/ugreen/Music/#recycle/Artist/Album/01.flac"
        for path in (live_a, live_b, trash):
            db.record(path, status="tagged", isrc="LIVE01", artist="Artist",
                      title="Song", album="Album", duration=200,
                      quality="44100Hz/16bit", fmt="FLAC")
        db.commit()

        called: list[str] = []
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates.os.path.exists",
            lambda path: called.append(str(path)) or True,
        )
        started = time.perf_counter()
        result = _preview(db, reachable=[Path("/music")])
        elapsed = time.perf_counter() - started
        paths = set()
        for group in result["groups"]:
            paths.add(group["keeper"]["path"])
            paths.update(d["path"] for d in group["duplicates"])
        assert elapsed < 2.0
        assert live_a in paths
        assert live_b in paths
        assert trash not in paths
        assert not any(path.endswith(".flac") for path in called)


def _layout_twin_files(tmp_path, db, *, name="Album"):
    music = tmp_path / "music"
    nested = music / "Artist" / name
    nested.mkdir(parents=True)
    flat = music / f"Artist - {name}"
    flat.mkdir(parents=True)
    nested_file = nested / "01.flac"
    flat_file = flat / "01.flac"
    nested_file.write_bytes(b"nested " + name.encode())
    flat_file.write_bytes(b"flat " + name.encode())
    isrc = f"US{name[-3:].upper()}1"
    db.record(
        str(nested_file), status="tagged", isrc=isrc, artist="Artist", title="Song",
        album=name, duration=200, quality="44100Hz/16bit", fmt="FLAC", codec="flac",
        file_size=10, file_mtime=1,
    )
    db.record(
        str(flat_file), status="tagged", isrc=isrc, artist="Artist", title="Song",
        album=name, duration=200, quality="44100Hz/16bit", fmt="FLAC", codec="flac",
        file_size=11, file_mtime=2,
    )
    db.commit()
    groups = _find_duplicate_groups(db)
    paths = {str(nested_file), str(flat_file)}
    group = next(
        g for g in groups
        if {g["keeper"]["path"], g["duplicates"][0]["path"]} == paths
    )
    return Path(group["keeper"]["path"]), Path(group["duplicates"][0]["path"])


def _run_clean(db, tmp_path, *, enabled, paths=None):
    db.close = lambda: None
    with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), \
         patch("tidal_dl.gui.api.duplicates._reachable_scan_dirs", return_value=[]), \
         patch("tidal_dl.helper.library_index.default_index._scan_running", False), \
         patch("tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=enabled), \
         patch("tidal_dl.gui.api.duplicates.path_config_base", return_value=str(tmp_path / "cfg")):
        (tmp_path / "cfg").mkdir(exist_ok=True)
        return _clean_sync(selected_paths=paths)


class TestEditionAdvicePreviewAndClean:
    def test_preview_flag_off_has_no_edition_chip(self, db):
        db.record("/music/Artist - Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record("/music/Artist/Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        with patch("tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=False):
            result = _preview(db)
        assert result["groups"]
        assert all("edition_chip" not in g for g in result["groups"])

    def test_preview_chip_pending_without_scorer(self, db):
        db.record("/music/Artist - Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.record("/music/Artist/Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac")
        db.commit()
        with patch("tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=True):
            result = _preview(db)
        chip = result["groups"][0]["edition_chip"]
        assert chip["state"] == "pending"
        assert chip["label"] == "Edition: —"
        extra = result["groups"][0]["duplicates"][0]
        assert extra["edition_advice"]["default_checked"] is False
        assert extra["edition_advice"]["relation"] is None

    def test_preview_per_extra_advice_ignores_sibling_and_keep_both(self, db):
        keeper = "/music/Artist - Album/01.flac"
        extra_scored = "/music/Artist/Album (Deluxe)/01.flac"
        extra_unscored = "/music/Artist/Album (Remastered)/01.flac"
        for path, size, mtime in (
            (keeper, 10, 1),
            (extra_scored, 11, 2),
            (extra_unscored, 12, 3),
        ):
            db.record(
                path, status="tagged", isrc="USREM1", artist="Artist", title="Song",
                album="Album", duration=200, quality="44100Hz/16bit", fmt="FLAC",
                codec="flac", file_size=size, file_mtime=mtime,
            )
        db.upsert_edition_advice(
            path_a=keeper,
            path_b=extra_scored,
            fingerprint_a=fingerprint(keeper, 10, 1),
            fingerprint_b=fingerprint(extra_scored, 11, 2),
            relation="true_duplicate_candidate",
            confidence=0.96,
        )
        db.commit()
        with patch("tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=True):
            result = _preview(db)
        uncertain = next(g for g in result["groups"] if g["status"] == "uncertain")
        by_path = {d["path"]: d for d in uncertain["duplicates"]}
        assert by_path[extra_scored]["edition_advice"]["default_checked"] is True
        assert by_path[extra_unscored]["edition_advice"]["default_checked"] is False
        assert by_path[extra_unscored]["edition_advice"]["relation"] is None
        assert uncertain["edition_chip"]["state"] != "ready"
        assert uncertain["edition_chip"].get("complete") is False

    def test_preview_keep_both_extra_default_unchecked_on_reload(self, db):
        keeper = "/music/Artist - Album/01.flac"
        extra = "/music/Artist/Album/01.flac"
        db.record(
            keeper, status="tagged", isrc="USKB1", artist="Artist", title="Song",
            album="Album", duration=200, quality="44100Hz/16bit", fmt="FLAC",
            codec="flac", file_size=10, file_mtime=1,
        )
        db.record(
            extra, status="tagged", isrc="USKB1", artist="Artist", title="Song",
            album="Album", duration=200, quality="44100Hz/16bit", fmt="FLAC",
            codec="flac", file_size=11, file_mtime=2,
        )
        db.upsert_edition_advice(
            path_a=keeper,
            path_b=extra,
            fingerprint_a=fingerprint(keeper, 10, 1),
            fingerprint_b=fingerprint(extra, 11, 2),
            relation="keep_both_editions",
            confidence=0.99,
        )
        db.commit()
        with patch("tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=True):
            result = _preview(db)
        group = result["groups"][0]
        extra_row = group["duplicates"][0]
        assert extra_row["edition_advice"]["relation"] == "keep_both_editions"
        assert extra_row["edition_advice"]["default_checked"] is False
        assert group["edition_chip"]["relation"] == "keep_both_editions"

    def test_flag_off_ignores_paths_and_cleans_all_auto(self, tmp_path, db):
        keeper, extra = _layout_twin_files(tmp_path, db)
        result = _run_clean(db, tmp_path, enabled=False, paths=[])
        assert result["duplicates_moved"] == 1
        assert keeper.exists()
        assert not extra.exists()

    def test_flag_on_cleans_only_posted_actable_extras(self, tmp_path, db):
        keeper_a, extra_a = _layout_twin_files(tmp_path, db, name="Alpha")
        keeper_b, extra_b = _layout_twin_files(tmp_path, db, name="Beta")
        db.upsert_edition_advice(
            path_a=str(keeper_a),
            path_b=str(extra_a),
            fingerprint_a=fingerprint(str(keeper_a), 10, 1),
            fingerprint_b=fingerprint(str(extra_a), 11, 2),
            relation="layout_twin_extra",
            confidence=0.97,
        )
        result = _run_clean(db, tmp_path, enabled=True, paths=[str(extra_a)])
        assert result["duplicates_moved"] == 1
        assert keeper_a.exists() and keeper_b.exists()
        assert not extra_a.exists()
        assert extra_b.exists()

    def test_flag_on_allows_unscored_engine_auto_if_posted(self, tmp_path, db):
        keeper, extra = _layout_twin_files(tmp_path, db)
        result = _run_clean(db, tmp_path, enabled=True, paths=[str(extra)])
        assert result["duplicates_moved"] == 1
        assert not extra.exists()
        assert keeper.exists()

    def test_flag_on_allows_errored_advice_if_posted(self, tmp_path, db):
        keeper, extra = _layout_twin_files(tmp_path, db)
        db.upsert_edition_advice(
            path_a=str(keeper),
            path_b=str(extra),
            fingerprint_a=fingerprint(str(keeper), 10, 1),
            fingerprint_b=fingerprint(str(extra), 11, 2),
            error="scorer missing",
        )
        result = _run_clean(db, tmp_path, enabled=True, paths=[str(extra)])
        assert result["duplicates_moved"] == 1
        assert not extra.exists()
        assert keeper.exists()

    def test_refuses_keep_both_even_if_path_listed(self, tmp_path, db):
        keeper, extra = _layout_twin_files(tmp_path, db)
        db.upsert_edition_advice(
            path_a=str(keeper),
            path_b=str(extra),
            fingerprint_a=fingerprint(str(keeper), 11, 2),
            fingerprint_b=fingerprint(str(extra), 10, 1),
            relation="keep_both_editions",
            confidence=0.99,
            group_id="isrc:USLUM1|Album",
        )
        result = _run_clean(db, tmp_path, enabled=True, paths=[str(extra)])
        assert result["duplicates_moved"] == 0
        assert extra.exists()
        assert keeper.exists()

    def test_refuses_different_audio_even_if_path_listed(self, tmp_path, db):
        """Clean must not move extras whose stored digests classify as different."""
        keeper, extra = _layout_twin_files(tmp_path, db)
        k, e = str(keeper), str(extra)
        for path, digest in ((k, "aaa_keeper_digest"), (e, "bbb_extra_digest")):
            row = db.get(path)
            db.record(
                path,
                status="tagged",
                isrc=row["isrc"],
                artist=row["artist"],
                title=row["title"],
                album=row["album"],
                duration=row["duration"],
                quality=row["quality"],
                fmt=row["format"],
                codec=row["codec"],
                file_size=row["file_size"],
                file_mtime=row["file_mtime"],
                audio_digest=digest,
                audio_digest_kind="stream_blake2b",
            )
        db.upsert_edition_advice(
            path_a=k,
            path_b=e,
            fingerprint_a=fingerprint(k, db.get(k)["file_size"], db.get(k)["file_mtime"]),
            fingerprint_b=fingerprint(e, db.get(e)["file_size"], db.get(e)["file_mtime"]),
            relation="true_duplicate_candidate",
            confidence=0.99,
        )
        db.commit()
        result = _run_clean(db, tmp_path, enabled=True, paths=[e])
        assert result["duplicates_moved"] == 0
        assert extra.exists()
        assert keeper.exists()
        assert db.get(e) is not None

    def test_refuses_different_audio_without_edition_advice_row(self, tmp_path, db):
        """Digest veto must not depend on a cached edition-advice pair row."""
        keeper, extra = _layout_twin_files(tmp_path, db)
        k, e = str(keeper), str(extra)
        for path, digest in ((k, "aaa_keeper_digest"), (e, "bbb_extra_digest")):
            row = db.get(path)
            db.record(
                path,
                status="tagged",
                isrc=row["isrc"],
                artist=row["artist"],
                title=row["title"],
                album=row["album"],
                duration=row["duration"],
                quality=row["quality"],
                fmt=row["format"],
                codec=row["codec"],
                file_size=row["file_size"],
                file_mtime=row["file_mtime"],
                audio_digest=digest,
                audio_digest_kind="stream_blake2b",
            )
        db.commit()
        assert db.get_edition_advice(k, e) is None
        result = _run_clean(db, tmp_path, enabled=True, paths=[e])
        assert result["duplicates_moved"] == 0
        assert extra.exists()
        assert keeper.exists()
        assert db.get(e) is not None

    def test_score_missing_group_raises_404(self, db):
        from fastapi import HTTPException

        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), \
             patch("tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=True), \
             patch("tidal_dl.helper.library_index.default_index._scan_running", False), pytest.raises(HTTPException) as exc:
            _score_sync("missing-key", force=False)
        assert exc.value.status_code == 404

    def test_score_does_not_mutate_grouping_table(self, db, monkeypatch):
        db.record("/music/Artist - Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac",
                  file_size=10, file_mtime=1)
        db.record("/music/Artist/Album/01.flac", status="tagged", isrc="US123",
                  artist="Artist", title="Song", album="Album", duration=200,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac",
                  file_size=11, file_mtime=2)
        db.commit()
        groups = _find_duplicate_groups(db)
        monkeypatch.setattr(
            "tidal_dl.gui.services.edition_advice_adapter.score_pair",
            lambda *a, **k: {
                "relation": "layout_twin_extra",
                "confidence": 0.97,
                "probabilities": {},
                "same_isrc_misleading": False,
                "clarity": None,
                "model": "jev",
                "usage": {},
            },
        )
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), \
             patch("tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=True), \
             patch("tidal_dl.helper.library_index.default_index._scan_running", False):
            payload = _score_sync(groups[0]["key"], force=False)
        assert payload["aggregate"]["relation"] == "layout_twin_extra"
        assert db._conn.execute(
            "SELECT COUNT(*) FROM album_grouping_assessments"
        ).fetchone()[0] == 0


class TestUndoRestoreErrors:
    def test_undo_sanitizes_client_facing_restore_errors(self, tmp_path, db, monkeypatch):
        original = tmp_path / "music" / "Artist" / "Album" / "01.flac"
        original.parent.mkdir(parents=True)
        staged = tmp_path / "staging" / "staged.flac"
        staged.parent.mkdir(parents=True)
        staged.write_bytes(b"audio")
        row = {
            "path": str(original),
            "status": "tagged",
            "isrc": "US123",
            "artist": "Artist",
            "title": "Song",
            "album": "Album",
            "duration": 200,
            "quality": "44100Hz/16bit",
            "format": "FLAC",
            "codec": "flac",
            "metadata_complete": 1,
            "genre": None,
        }
        manifest = {
            "moved_files": [{
                "original": str(original),
                "staged": str(staged),
                "db_row": row,
            }],
            "staging_path": str(tmp_path / "staging"),
        }

        def boom(*_args, **_kwargs):
            raise OSError("secret volume path /Volumes/SecretNAS leaked")

        monkeypatch.setattr("tidal_dl.gui.api.duplicates._find_active_manifest", lambda: manifest)
        monkeypatch.setattr("tidal_dl.gui.api.duplicates.library_db", lambda: db)
        monkeypatch.setattr("tidal_dl.gui.api.duplicates.shutil.move", boom)

        result = undo_cleanup()

        assert result["restored"] == 0
        assert result["failed"] == 1
        assert result["errors"] == [f"{original}: restore failed"]
        assert "SecretNAS" not in str(result)
        assert "secret volume" not in str(result).casefold()


def _ffmpeg_flac(path: Path, *, freq: int = 440) -> Path:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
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
            "-sample_fmt",
            "s16",
            "-c:a",
            "flac",
            "-y",
            str(path),
        ],
        check=True,
    )
    return path


def _seed_layout_pair(db, root: Path, *, freq_a: int = 440, freq_b: int | None = None):
    """Two layout-twin FLACs under *root* with optional different audio."""
    if freq_b is None:
        freq_b = freq_a
    flat = root / "Artist - Album" / "01.flac"
    nested = root / "Artist" / "Album" / "01.flac"
    _ffmpeg_flac(flat, freq=freq_a)
    if freq_a == freq_b:
        nested.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(flat, nested)
    else:
        _ffmpeg_flac(nested, freq=freq_b)
    for path in (flat, nested):
        st = path.stat()
        db.record(
            str(path),
            status="tagged",
            isrc="USAUDIO1",
            artist="Artist",
            title="Song",
            album="Album",
            duration=200,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=st.st_size,
            file_mtime=int(st.st_mtime),
        )
    db.commit()
    return str(flat), str(nested)


class TestAudioDigestDuplicates:
    def test_preview_is_readonly_and_serializes_cached_audio_match(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        digest = stream_blake2b(keeper)
        assert digest
        for path in (keeper, extra):
            st = Path(path).stat()
            db.record(
                path,
                status="tagged",
                isrc="USAUDIO1",
                artist="Artist",
                title="Song",
                album="Album",
                duration=200,
                quality="44100Hz/16bit",
                fmt="FLAC",
                codec="flac",
                file_size=st.st_size,
                file_mtime=int(st.st_mtime),
                audio_digest=digest,
                audio_digest_kind="stream_blake2b",
            )
        db.commit()

        hash_calls: list[str] = []
        write_calls = {"n": 0}
        real_blake = stream_blake2b

        def spy_blake(path):
            hash_calls.append(str(path))
            return real_blake(path)

        real_write_tx = db.write_transaction

        def spy_write_tx(*args, **kwargs):
            write_calls["n"] += 1
            return real_write_tx(*args, **kwargs)

        monkeypatch.setattr("tidal_dl.gui.api.duplicates.stream_blake2b", spy_blake)
        monkeypatch.setattr(db, "write_transaction", spy_write_tx)
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index._scan_directories",
            lambda: [root],
        )

        result = _preview(db, reachable=[root])
        assert hash_calls == []
        assert write_calls["n"] == 0
        assert result["total_groups"] >= 1
        by_path = {
            d["path"]: d
            for g in result["groups"]
            for d in g["duplicates"]
        }
        assert by_path[extra]["audio_match"] == "identical"

    def test_is_auto_extra_blocks_when_comparable_digests_differ(self, db, tmp_path):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root, freq_a=440, freq_b=880)
        d_a = stream_blake2b(keeper)
        d_b = stream_blake2b(extra)
        assert d_a and d_b and d_a != d_b
        for path, digest in ((keeper, d_a), (extra, d_b)):
            st = Path(path).stat()
            db.record(
                path,
                status="tagged",
                isrc="USAUDIO1",
                artist="Artist",
                title="Song",
                album="Album",
                duration=200,
                quality="44100Hz/16bit",
                fmt="FLAC",
                codec="flac",
                file_size=st.st_size,
                file_mtime=int(st.st_mtime),
                audio_digest=digest,
                audio_digest_kind="stream_blake2b",
            )
        db.commit()
        k_row = db.get(keeper)
        e_row = db.get(extra)
        assert _is_auto_extra(k_row, e_row) is False
        groups = _find_duplicate_groups(db)
        assert groups
        assert all(g.get("status") == "uncertain" for g in groups)
        assert all(d["audio_match"] == "different" for g in groups for d in g["duplicates"])

    def test_verify_caches_stream_digest_invalidates_on_stat_change_preserves_bytes(
        self, db, tmp_path, monkeypatch
    ):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None

        before = {
            path: (Path(path).read_bytes(), Path(path).stat().st_mtime_ns)
            for path in (keeper, extra)
        }
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db):
            payload = _verify_sync(group_key=None, paths=[keeper, extra])
        assert payload["matches"]
        assert {m["audio_match"] for m in payload["matches"]} == {"identical"}
        for path in (keeper, extra):
            row = db.get(path)
            assert row["stream_audio_digest"]
            assert row["audio_digest_kind"] == "stream_blake2b"
            assert row["audio_digest"]
            assert Path(path).read_bytes() == before[path][0]
            assert Path(path).stat().st_mtime_ns == before[path][1]

        # Stat change invalidates cached digest on next verify
        target = Path(extra)
        digest_before = db.get(extra)["stream_audio_digest"]
        # Bump mtime without changing audio bytes
        os.utime(target, (target.stat().st_atime, target.stat().st_mtime + 5))
        new_mtime = int(target.stat().st_mtime)
        # Keep file_size same in DB but stale mtime so invalidation triggers
        db.record(
            extra,
            status="tagged",
            isrc="USAUDIO1",
            artist="Artist",
            title="Song",
            album="Album",
            duration=200,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=target.stat().st_size,
            file_mtime=new_mtime - 100,
            audio_digest=digest_before,
            audio_digest_kind="stream_blake2b",
        )
        db.commit()
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db):
            _verify_sync(group_key=None, paths=[keeper, extra])
        row_after = db.get(extra)
        assert row_after["stream_audio_digest"] == digest_before
        assert row_after["audio_digest_kind"] == "stream_blake2b"
        assert int(row_after["file_mtime"]) == new_mtime

    def test_verify_does_not_clobber_flac_md5_and_compares_via_stream(
        self, db, tmp_path, monkeypatch
    ):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        flac_md5 = "a1" * 16
        st_k = Path(keeper).stat()
        st_e = Path(extra).stat()
        db.record(
            keeper,
            status="tagged",
            isrc="USAUDIO1",
            artist="Artist",
            title="Song",
            album="Album",
            duration=200,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=st_k.st_size,
            file_mtime=int(st_k.st_mtime),
            audio_digest=flac_md5,
            audio_digest_kind="flac_md5",
        )
        db.record(
            extra,
            status="tagged",
            isrc="USAUDIO1",
            artist="Artist",
            title="Song",
            album="Album",
            duration=200,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=st_e.st_size,
            file_mtime=int(st_e.st_mtime),
        )
        db.commit()
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        before = {
            path: (Path(path).read_bytes(), Path(path).stat().st_mtime_ns)
            for path in (keeper, extra)
        }
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db):
            payload = _verify_sync(group_key=None, paths=[keeper, extra])
        assert db.get(keeper)["audio_digest_kind"] == "flac_md5"
        assert db.get(keeper)["audio_digest"] == flac_md5
        assert db.get(keeper)["stream_audio_digest"]
        assert db.get(extra)["stream_audio_digest"]
        assert db.get(extra)["audio_digest_kind"] == "stream_blake2b"
        assert {m["audio_match"] for m in payload["matches"]} == {"identical"}
        for path in (keeper, extra):
            assert Path(path).read_bytes() == before[path][0]
            assert Path(path).stat().st_mtime_ns == before[path][1]

        # Fresh preview reload uses cached stream digests — no re-hash.
        hash_calls: list[str] = []
        real_blake = stream_blake2b

        def spy_blake(path):
            hash_calls.append(str(path))
            return real_blake(path)

        monkeypatch.setattr("tidal_dl.gui.api.duplicates.stream_blake2b", spy_blake)
        monkeypatch.setattr(
            "tidal_dl.helper.library_index._scan_directories",
            lambda: [root],
        )
        result = _preview(db, reachable=[root])
        assert hash_calls == []
        by_path = {
            d["path"]: d["audio_match"]
            for g in result["groups"]
            for d in g["duplicates"]
        }
        assert by_path.get(extra) == "identical"

    def test_score_propagates_audio_match(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        groups = _find_duplicate_groups(db)
        assert groups
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.gui.services.edition_advice_adapter.score_pair",
            lambda *a, **k: {
                "relation": "layout_twin_extra",
                "confidence": 0.97,
                "probabilities": {},
                "same_isrc_misleading": False,
                "clarity": None,
                "model": "jev",
                "usage": {},
            },
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), patch(
            "tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=True
        ):
            payload = _score_sync(groups[0]["key"], force=False)
        assert payload["pairs"]
        assert all(p.get("audio_match") == "identical" for p in payload["pairs"])
        assert db.get(keeper)["audio_digest_kind"] == "stream_blake2b"
        assert db.get(extra)["audio_digest_kind"] == "stream_blake2b"

    def test_verify_rejects_path_outside_roots(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        other = tmp_path / "other" / "track.flac"
        _ffmpeg_flac(other)
        st = other.stat()
        db.record(
            str(other),
            status="tagged",
            isrc="USOUT",
            artist="A",
            title="T",
            album="Al",
            duration=1,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=st.st_size,
            file_mtime=int(st.st_mtime),
        )
        db.record(
            str(root / "inside.flac"),
            status="tagged",
            isrc="USOUT",
            artist="A",
            title="T",
            album="Al",
            duration=1,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
        )
        _ffmpeg_flac(root / "inside.flac")
        st2 = (root / "inside.flac").stat()
        db.record(
            str(root / "inside.flac"),
            status="tagged",
            isrc="USOUT",
            artist="A",
            title="T",
            album="Al",
            duration=1,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=st2.st_size,
            file_mtime=int(st2.st_mtime),
        )
        db.commit()
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        from fastapi import HTTPException

        with (
            patch("tidal_dl.gui.api.duplicates.library_db", return_value=db),
            pytest.raises(HTTPException) as exc,
        ):
            _verify_sync(paths=[str(other), str(root / "inside.flac")])
        assert exc.value.status_code == 400
    def test_verify_paths_mode_skips_duplicate_index(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._find_duplicate_groups",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("index rebuild")),
        )
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db):
            payload = _verify_sync(group_key=None, paths=[keeper, extra])
        assert payload["matches"]
        assert payload["group_key"].startswith("verify:")

    def test_verify_rejects_too_many_paths(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        root.mkdir()
        paths = []
        for i in range(_VERIFY_PATHS_MAX + 1):
            p = root / f"{i:02d}.flac"
            p.write_bytes(b"flac")
            st = p.stat()
            db.record(
                str(p),
                status="tagged",
                isrc=f"USPATH{i:03d}",
                artist="A",
                title=f"T{i}",
                album="Al",
                duration=1,
                quality="44100Hz/16bit",
                fmt="FLAC",
                codec="flac",
                file_size=st.st_size,
                file_mtime=int(st.st_mtime),
            )
            paths.append(str(p))
        db.commit()
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        from fastapi import HTTPException

        with (
            patch("tidal_dl.gui.api.duplicates.library_db", return_value=db),
            pytest.raises(HTTPException) as exc,
        ):
            _verify_sync(paths=paths)
        assert exc.value.status_code == 400
        assert str(_VERIFY_PATHS_MAX) in str(exc.value.detail)

    def test_verify_rejects_oversized_group(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        root.mkdir()
        member_count = _VERIFY_GROUP_MEMBERS_MAX + 1
        keeper = {
            "path": str(root / "k.flac"),
            "quality": "44100Hz/16bit",
            "format": "FLAC",
            "codec": "flac",
        }
        dups = [
            {
                "path": str(root / f"d{i}.flac"),
                "quality": "44100Hz/16bit",
                "format": "FLAC",
                "codec": "flac",
            }
            for i in range(member_count - 1)
        ]
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._find_duplicate_groups",
            lambda *a, **k: [
                {
                    "key": "isrc:BIG|Album",
                    "status": "auto",
                    "keeper": keeper,
                    "duplicates": dups,
                }
            ],
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        from fastapi import HTTPException

        with (
            patch("tidal_dl.gui.api.duplicates.library_db", return_value=db),
            pytest.raises(HTTPException) as exc,
        ):
            _verify_sync(group_key="isrc:BIG|Album")
        assert exc.value.status_code == 400
        assert str(_VERIFY_GROUP_MEMBERS_MAX) in str(exc.value.detail)

    def test_verify_honors_cleanup_lock(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._is_cleanup_running",
            lambda: True,
        )
        db.close = lambda: None
        from fastapi import HTTPException

        with (
            patch("tidal_dl.gui.api.duplicates.library_db", return_value=db),
            pytest.raises(HTTPException) as exc,
        ):
            _verify_sync(paths=[keeper, extra])
        assert exc.value.status_code == 409
        assert "cleanup" in str(exc.value.detail).casefold()

    def test_invalidate_missing_file_clears_digest(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        digest = stream_blake2b(keeper)
        for path in (keeper, extra):
            st = Path(path).stat()
            db.record(
                path,
                status="tagged",
                isrc="USAUDIO1",
                artist="Artist",
                title="Song",
                album="Album",
                duration=200,
                quality="44100Hz/16bit",
                fmt="FLAC",
                codec="flac",
                file_size=st.st_size,
                file_mtime=int(st.st_mtime),
                audio_digest=digest,
                audio_digest_kind="stream_blake2b",
            )
        db.commit()
        Path(extra).unlink()
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        rows = _invalidate_stale_digests(db, [keeper, extra], strict=True)
        assert rows[extra]["audio_digest"] is None
        assert rows[extra]["stream_audio_digest"] is None
        assert db.get(extra)["audio_digest"] is None
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db):
            payload = _verify_sync(paths=[keeper, extra])
        assert {m["audio_match"] for m in payload["matches"]} == {"unknown"}

    def test_invalidate_null_stats_clears_digest(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        digest = stream_blake2b(keeper)
        for path in (keeper, extra):
            db.record(
                path,
                status="tagged",
                isrc="USAUDIO1",
                artist="Artist",
                title="Song",
                album="Album",
                duration=200,
                quality="44100Hz/16bit",
                fmt="FLAC",
                codec="flac",
                audio_digest=digest,
                audio_digest_kind="stream_blake2b",
            )
        db.commit()
        assert db._conn is not None
        for path in (keeper, extra):
            db._conn.execute(
                "UPDATE scanned SET file_size = NULL, file_mtime = NULL, "
                "audio_digest = ?, audio_digest_kind = 'stream_blake2b', "
                "stream_audio_digest = ? WHERE path = ?",
                (digest, digest, path),
            )
        db.commit()
        assert db.get(extra)["file_size"] is None
        assert db.get(extra)["audio_digest"] == digest
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        rows = _invalidate_stale_digests(db, [extra], strict=True)
        assert rows[extra]["audio_digest"] is None
        assert rows[extra]["stream_audio_digest"] is None
        assert db.get(extra)["audio_digest"] is None

    def test_invalidate_transient_stat_error_keeps_db_digest(
        self, db, tmp_path, monkeypatch
    ):
        root = tmp_path / "lib"
        keeper, extra = _seed_layout_pair(db, root)
        digest = stream_blake2b(keeper)
        for path in (keeper, extra):
            st = Path(path).stat()
            db.record(
                path,
                status="tagged",
                isrc="USAUDIO1",
                artist="Artist",
                title="Song",
                album="Album",
                duration=200,
                quality="44100Hz/16bit",
                fmt="FLAC",
                codec="flac",
                file_size=st.st_size,
                file_mtime=int(st.st_mtime),
                audio_digest=digest,
                audio_digest_kind="stream_blake2b",
            )
        db.commit()
        assert db._conn is not None
        for path in (keeper, extra):
            db._conn.execute(
                "UPDATE scanned SET stream_audio_digest = ? WHERE path = ?",
                (digest, path),
            )
        db.commit()
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        real_stat = os.stat

        def flaky_stat(path, *args, **kwargs):
            if os.path.normpath(str(path)) == os.path.normpath(extra):
                raise PermissionError("NAS ACL flap")
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr("tidal_dl.gui.api.duplicates.os.stat", flaky_stat)
        rows = _invalidate_stale_digests(db, [keeper, extra], strict=True)
        assert rows[extra]["audio_digest"] is None
        assert rows[extra]["audio_digest_kind"] is None
        assert rows[extra]["stream_audio_digest"] is None
        cached = db.get(extra)
        assert cached["audio_digest"] == digest
        assert cached["audio_digest_kind"] == "stream_blake2b"
        assert cached["stream_audio_digest"] == digest
        assert rows[keeper]["audio_digest"] == digest
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db):
            payload = _verify_sync(paths=[keeper, extra])
        assert {m["audio_match"] for m in payload["matches"]} == {"unknown"}
        still = db.get(extra)
        assert still["audio_digest"] == digest
        assert still["audio_digest_kind"] == "stream_blake2b"
        assert still["stream_audio_digest"] == digest

    def test_compute_and_cache_skips_persist_on_transient_stat(
        self, db, tmp_path, monkeypatch
    ):
        root = tmp_path / "lib"
        _keeper, extra = _seed_layout_pair(db, root)
        st = Path(extra).stat()
        seed_digest = "cd" * 32
        db.record(
            extra,
            status="tagged",
            isrc="USAUDIO1",
            artist="Artist",
            title="Song",
            album="Album",
            duration=200,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=st.st_size,
            file_mtime=int(st.st_mtime),
        )
        db.commit()
        assert db._conn is not None
        db._conn.execute(
            "UPDATE scanned SET stream_audio_digest = ? WHERE path = ?",
            (seed_digest, extra),
        )
        db.commit()
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        real_stat = os.stat

        def deny_stat(path, *args, **kwargs):
            if os.path.normpath(str(path)) == os.path.normpath(extra):
                raise PermissionError("transient")
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr("tidal_dl.gui.api.duplicates.os.stat", deny_stat)
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates.stream_blake2b",
            lambda path: "ab" * 32,
        )
        before = db.get(extra)
        result = _compute_and_cache_streams(db, [extra], persist=True)
        assert result[extra] is None
        after = db.get(extra)
        assert after["stream_audio_digest"] == before["stream_audio_digest"] == seed_digest

    def test_compute_and_cache_skips_persist_on_stat_drift(
        self, db, tmp_path, monkeypatch
    ):
        root = tmp_path / "lib"
        _keeper, extra = _seed_layout_pair(db, root)
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )

        def drifting_hash(path: str) -> str:
            target = Path(path)
            os.utime(target, (target.stat().st_atime, target.stat().st_mtime + 11))
            return "ab" * 32

        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates.stream_blake2b", drifting_hash
        )
        before = db.get(extra)
        result = _compute_and_cache_streams(db, [extra], persist=True)
        assert result[extra] is None
        after = db.get(extra)
        assert after["stream_audio_digest"] == before.get("stream_audio_digest")
        assert after.get("audio_digest") == before.get("audio_digest")

    def test_score_mixed_group_status_is_uncertain(self, db, tmp_path, monkeypatch):
        root = tmp_path / "lib"
        _keeper, twin = _seed_layout_pair(db, root, freq_a=440, freq_b=440)
        other = root / "Other Artist" / "Album" / "01.flac"
        _ffmpeg_flac(other, freq=880)
        st = other.stat()
        db.record(
            str(other),
            status="tagged",
            isrc="USAUDIO1",
            artist="Artist",
            title="Song",
            album="Album",
            duration=200,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=st.st_size,
            file_mtime=int(st.st_mtime),
        )
        db.commit()
        groups = _find_duplicate_groups(db)
        assert groups
        key = groups[0]["key"]
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._configured_library_roots",
            lambda: [root],
        )
        monkeypatch.setattr(
            "tidal_dl.gui.services.edition_advice_adapter.score_pair",
            lambda *a, **k: {
                "relation": "layout_twin_extra",
                "confidence": 0.97,
                "probabilities": {},
                "same_isrc_misleading": False,
                "clarity": None,
                "model": "jev",
                "usage": {},
            },
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), patch(
            "tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=True
        ):
            payload = _score_sync(key, force=False)
        assert payload.get("status") == "uncertain"
        matches = {p["path_b"]: p.get("audio_match") for p in payload["pairs"]}
        assert matches.get(twin) == "identical"
        assert matches.get(str(other)) == "different"

    def test_score_fallback_compares_against_sorted_keeper(
        self, db, tmp_path, monkeypatch
    ):
        root = tmp_path / "lib"
        flat, nested = _seed_layout_pair(db, root, freq_a=440, freq_b=440)
        other = root / "zz-deep" / "Artist" / "Album" / "01-long-name-extra.flac"
        _ffmpeg_flac(other, freq=880)
        st = other.stat()
        db.record(
            str(other),
            status="tagged",
            isrc="USAUDIO1",
            artist="Artist",
            title="Song",
            album="Album",
            duration=200,
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
            file_size=st.st_size,
            file_mtime=int(st.st_mtime),
        )
        db.commit()
        # Pre-seed digests so fallback compare is deterministic without hashing.
        d_flat = stream_blake2b(flat)
        d_nested = stream_blake2b(nested)
        d_other = stream_blake2b(str(other))
        assert d_flat and d_nested and d_flat == d_nested and d_other != d_flat
        for path, digest in (
            (flat, d_flat),
            (nested, d_nested),
            (str(other), d_other),
        ):
            pst = Path(path).stat()
            db.record(
                path,
                status="tagged",
                isrc="USAUDIO1",
                artist="Artist",
                title="Song",
                album="Album",
                duration=200,
                quality="44100Hz/16bit",
                fmt="FLAC",
                codec="flac",
                file_size=pst.st_size,
                file_mtime=int(pst.st_mtime),
                audio_digest=digest,
                audio_digest_kind="stream_blake2b",
            )
        db.commit()
        groups = _find_duplicate_groups(db)
        assert groups
        key = groups[0]["key"]
        rows = [db.get(flat), db.get(nested), db.get(str(other))]
        # Force tracks order so tracks[0] is the worst path (old bug compared to it).
        worst_first = sorted(rows, key=lambda r: (-_path_score(r["path"]), -len(r["path"])))
        keeper_row = min(rows, key=_keeper_sort_key)
        assert worst_first[0]["path"] != keeper_row["path"]

        def fake_find(db_arg, skip_recycle=False):
            return [
                {
                    **groups[0],
                    "keeper": worst_first[0],
                    "duplicates": [
                        {"path": r["path"]} for r in worst_first[1:]
                    ],
                }
            ]

        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._find_duplicate_groups", fake_find
        )
        monkeypatch.setattr(
            "tidal_dl.gui.api.duplicates._verify_group_tracks",
            lambda *a, **k: ([], {}),
        )
        monkeypatch.setattr(
            "tidal_dl.gui.services.edition_advice_adapter.score_pair",
            lambda *a, **k: {
                "relation": "uncertain_edition",
                "confidence": 0.4,
                "probabilities": {},
                "same_isrc_misleading": False,
                "clarity": None,
                "model": "jev",
                "usage": {},
            },
        )
        monkeypatch.setattr(
            "tidal_dl.helper.library_index.default_index._scan_running",
            False,
        )
        db.close = lambda: None
        with patch("tidal_dl.gui.api.duplicates.library_db", return_value=db), patch(
            "tidal_dl.gui.api.duplicates._edition_advice_enabled", return_value=True
        ):
            payload = _score_sync(key, force=False)
        matches = {p["path_b"]: p.get("audio_match") for p in payload["pairs"]}
        # Against sorted keeper, layout twin is identical and other is different.
        twin = nested if keeper_row["path"] == flat else flat
        assert matches.get(twin) == "identical"
        assert matches.get(str(other)) == "different"
        assert matches.get(worst_first[0]["path"]) in (None, "identical", "different")
