"""Leftover NAS `#recycle` rows must not be library, search, or album hits.

`#recycle` is a recycle/trash path component on UGreen, Synology, and any NAS
that uses that name. Track *titles* named Recycle stay. Disk files stay.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from tidal_dl.helper.library_scanner import resolve_local_metadata as _resolve_local_metadata
from tidal_dl.gui.api.search import _live_library_row, _serialize_track, _serialize_track_hits
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_scanner import path_has_skipped_scan_dir


def _write_audio(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fLaC")
    return path


def _seed_row(
    db: LibraryDB,
    path: Path | str,
    *,
    artist: str,
    title: str,
    album: str,
    isrc: str | None = None,
) -> None:
    db.record(
        str(path),
        status="tagged",
        artist=artist,
        title=title,
        album=album,
        isrc=isrc,
        duration=1,
        quality="FLAC",
        fmt="FLAC",
        codec="flac",
        metadata_complete=True,
    )


def _recycle_paths(library_dir: Path) -> dict[str, Path]:
    return {
        "untagged": _write_audio(
            library_dir / "#recycle" / "High Bit Rate" / "08 Menu Groove Edit.wav"
        ),
        "brisa_live": _write_audio(
            library_dir / "Mateo Rios" / "Clasicos de la Comarca" / "La Brisa Fria.flac"
        ),
        "brisa_trash": _write_audio(
            library_dir
            / "#recycle"
            / "High Bit Rate"
            / "Mateo Rios"
            / "01 - La Brisa Fria.flac"
        ),
        "garden_live_a": _write_audio(
            library_dir / "Harbor Lane" / "Signal Garden" / "01 Lantern.flac"
        ),
        "garden_live_b": _write_audio(
            library_dir / "Harbor Lane" / "Signal Garden" / "02 Second Street.flac"
        ),
        "titled": _write_audio(library_dir / "SLEEPARCHIVE" / "Recycle" / "Recycle.wav"),
    }


def _seed_recycle_library(db: LibraryDB, paths: dict[str, Path]) -> None:
    _seed_row(
        db,
        paths["untagged"],
        artist="#recycle",
        title="08 Menu Groove Edit",
        album="High Bit Rate",
    )
    _seed_row(
        db,
        paths["brisa_live"],
        artist="Mateo Rios",
        title="La Brisa Fria",
        album="Clasicos de la Comarca",
        isrc="ZZC019300016",
    )
    _seed_row(
        db,
        paths["brisa_trash"],
        artist="Mateo Rios",
        title="La Brisa Fria",
        album="Clasicos de la Comarca",
        isrc="ZZC019300016",
    )
    _seed_row(
        db,
        paths["garden_live_a"],
        artist="Harbor Lane",
        title="Lantern",
        album="Signal Garden",
    )
    _seed_row(
        db,
        paths["garden_live_b"],
        artist="Harbor Lane",
        title="Second Street",
        album="Signal Garden",
    )
    for index in range(36):
        dest = _write_audio(
            paths["garden_live_a"].parents[2]
            / "#recycle"
            / "High Bit Rate"
            / "Signal Garden 20th Anniversary Edition"
            / f"{index + 1:02d} Deluxe {index}.flac"
        )
        _seed_row(
            db,
            dest,
            artist="#recycle" if index % 2 == 0 else "Noah Finch",
            title=f"Deluxe {index}",
            album="Signal Garden",
        )
    _seed_row(
        db,
        paths["titled"],
        artist="SLEEPARCHIVE",
        title="Recycle",
        album="Recycle",
    )
    db.commit()


def _patch_library_api(monkeypatch, tmp_path: Path, library_dir: Path):
    from tests.library_scan_support import index_test_handle

    library_api = index_test_handle()

    class FakeSettings:
        data = SimpleNamespace(download_base_path=str(library_dir), scan_paths="")

    monkeypatch.setattr(library_api, "Settings", FakeSettings)
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(
        "tidal_dl.helper.release_enrichment.schedule_album_enrichment",
        lambda: None,
    )
    library_api.invalidate_library_db()
    from tidal_dl.gui.services.db import run_library_maintenance

    run_library_maintenance(settings_cls=FakeSettings)
    return library_api


class TestRecycleIsNeverAnArtist:
    def test_untagged_wav_under_recycle_does_not_take_folder_as_artist(self, tmp_path):
        root = tmp_path / "Music"
        track = (
            root / "#recycle" / "High Bit Rate" / "Soundtrack" / "08 Menu Groove Edit.wav"
        )

        resolved = _resolve_local_metadata(track, [root], title="", artist="", album="")

        assert resolved["artist"].casefold() != "#recycle"
        assert resolved["album"].casefold() != "#recycle"


    def test_recycle_title_outside_trash_stays(self, tmp_path):
        root = tmp_path / "Music"
        track = root / "SLEEPARCHIVE" / "Recycle" / "Recycle.wav"

        resolved = _resolve_local_metadata(
            track,
            [root],
            title="Recycle",
            artist="SLEEPARCHIVE",
            album="Recycle",
        )

        assert resolved == {
            "name": "Recycle",
            "artist": "SLEEPARCHIVE",
            "album": "Recycle",
        }


class TestRecycleSurfaces:
    """Live 1.7.8 2026-08-31: leftover `#recycle` still served."""

    def test_library_artist_sort_does_not_start_with_recycle(self, tmp_path, monkeypatch):
        library_dir = tmp_path / "Music"
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        paths = _recycle_paths(library_dir)
        _seed_recycle_library(db, paths)
        db.close()

        library_api = _patch_library_api(monkeypatch, tmp_path, library_dir)
        payload = library_api.library(sort="artist", limit=50, offset=0, q="")

        artists = [row["artist"] for row in payload["tracks"]]
        track_paths = [row["path"] for row in payload["tracks"]]
        assert artists
        assert artists[0].casefold() != "#recycle"
        assert "#recycle" not in {name.casefold() for name in artists}
        assert not any(path_has_skipped_scan_dir(path) for path in track_paths)
        assert str(paths["titled"]) in track_paths

    def test_search_prefers_live_brisa_fria_over_recycle_twin(self, tmp_path, monkeypatch):
        from tidal_dl.gui.api import search as search_api
        from tidal_dl.gui.api.search import _serialize_track

        library_dir = tmp_path / "Music"
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        paths = _recycle_paths(library_dir)
        _seed_recycle_library(db, paths)
        db.close()

        library_api = _patch_library_api(monkeypatch, tmp_path, library_dir)
        live_db = library_api.library_db()
        monkeypatch.setattr(search_api, "library_db", lambda: live_db)

        album = SimpleNamespace(id=1, name="Clasicos de la Comarca", image=lambda size: "")
        track = SimpleNamespace(
            id=99,
            name="La Brisa Fria",
            full_name="La Brisa Fria",
            artists=[SimpleNamespace(name="Mateo Rios", id=1)],
            album=album,
            duration=180,
            audio_quality="LOSSLESS",
            isrc="ZZC019300016",
            media_metadata_tags=[],
        )
        result = _serialize_track(track)
        hits = search_api._serialize_track_hits([track])

        assert result["is_local"] is True
        assert result["path"] == str(paths["brisa_live"])
        assert not path_has_skipped_scan_dir(result["path"])
        assert hits[0]["path"] == str(paths["brisa_live"])

        local = library_api.library_search(q="Fria", type="tracks", limit=50)
        local_paths = [row["path"] for row in local["tracks"]]
        assert str(paths["brisa_live"]) in local_paths
        assert str(paths["brisa_trash"]) not in local_paths
        assert local_paths and not path_has_skipped_scan_dir(local_paths[0])

    def test_signal_garden_is_not_various_artists_when_mostly_recycle(
        self, tmp_path, monkeypatch,
    ):
        library_dir = tmp_path / "Music"
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        paths = _recycle_paths(library_dir)
        _seed_recycle_library(db, paths)
        db.close()

        library_api = _patch_library_api(monkeypatch, tmp_path, library_dir)
        albums = library_api.library_db().all_albums()
        garden = [row for row in albums if (row.get("album") or "").casefold() == "signal garden"]
        assert garden
        assert garden[0]["artist"] == "Harbor Lane"
        assert garden[0]["track_count"] == 2
        assert garden[0]["artist"] != "Various Artists"

        from tidal_dl.helper.release_gallery import ReleaseGallery

        cards = [c.to_dict() for c in ReleaseGallery(library_api.library_db()).regroup()]
        garden_cards = [card for card in cards if "signal garden" in card["name"].casefold()]
        assert garden_cards
        for card in garden_cards:
            assert card["artist"] != "Various Artists"
            assert card["track_count"] <= 2
            assert not any(path_has_skipped_scan_dir(row["path"]) for row in card.get("tracks") or [])
            assert all(
                not path_has_skipped_scan_dir(path)
                for path in [card.get("cover_path") or ""]
                if path
            )

    def test_leftover_recycle_rows_hidden_before_any_scan(self, tmp_path, monkeypatch):
        library_dir = tmp_path / "Music"
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        paths = _recycle_paths(library_dir)
        _seed_recycle_library(db, paths)
        known_before = db.known_paths()
        db.close()

        assert any(path_has_skipped_scan_dir(path) for path in known_before)

        library_api = _patch_library_api(monkeypatch, tmp_path, library_dir)
        payload = library_api.library(sort="artist", limit=50, offset=0, q="")
        assert not any(path_has_skipped_scan_dir(row["path"]) for row in payload["tracks"])

        db = LibraryDB(tmp_path / "library.db")
        db.open()
        known = db.known_paths()
        db.close()
        assert str(paths["brisa_live"]) in known
        assert str(paths["titled"]) in known
        assert str(paths["brisa_trash"]) not in known
        assert str(paths["untagged"]) not in known
        assert not any(path_has_skipped_scan_dir(path) for path in known)


class TestUnpurgedRecycleRowsStayHidden:
    """SQL / search ranking must hide leftovers even when rows are still in scanned."""

    def test_tracks_page_and_albums_ignore_leftover_twins(self, tmp_path):
        library_dir = tmp_path / "Music"
        db = LibraryDB(tmp_path / "library.db")
        db.open()
        paths = _recycle_paths(library_dir)
        _seed_recycle_library(db, paths)

        known = db.known_paths()
        assert str(paths["brisa_trash"]) in known
        assert str(paths["untagged"]) in known
        assert any(path_has_skipped_scan_dir(path) for path in known)

        rows, _total = db.tracks_page(sort="artist", limit=50, offset=0)
        artists = [row["artist"] for row in rows]
        assert artists
        assert artists[0].casefold() != "#recycle"
        assert "#recycle" not in {name.casefold() for name in artists}
        assert not any(path_has_skipped_scan_dir(row["path"]) for row in rows)
        assert str(paths["titled"]) in {row["path"] for row in rows}

        isrc_rows = db.tracks_by_isrc("ZZC019300016")
        assert [row["path"] for row in isrc_rows] == [str(paths["brisa_live"])]

        garden = [
            row for row in db.all_albums()
            if (row.get("album") or "").casefold() == "signal garden"
        ]
        assert garden
        assert garden[0]["artist"] == "Harbor Lane"
        assert garden[0]["track_count"] == 2
        assert str(paths["brisa_trash"]) in db.known_paths()
        db.close()

    def test_search_picks_live_when_isrc_list_still_starts_with_recycle(
        self, tmp_path, monkeypatch,
    ):
        from tidal_dl.gui.api import search as search_api

        recycle = _write_audio(
            tmp_path / "Music" / "#recycle" / "High Bit Rate" / "01 - La Brisa Fria.flac"
        )
        live = _write_audio(
            tmp_path / "Music" / "Mateo Rios" / "La Brisa Fria.flac"
        )

        class RecycleFirstDB:
            def tracks_by_isrc(self, isrc):
                return [
                    {"path": str(recycle), "quality": "FLAC", "format": "FLAC", "codec": "flac"},
                    {"path": str(live), "quality": "FLAC", "format": "FLAC", "codec": "flac"},
                ]

        monkeypatch.setattr(search_api, "library_db", lambda: RecycleFirstDB())
        album = SimpleNamespace(id=1, name="Clasicos de la Comarca", image=lambda size: "")
        track = SimpleNamespace(
            id=99,
            name="La Brisa Fria",
            full_name="La Brisa Fria",
            artists=[SimpleNamespace(name="Mateo Rios", id=1)],
            album=album,
            duration=180,
            audio_quality="LOSSLESS",
            isrc="ZZC019300016",
            media_metadata_tags=[],
        )

        picked = _live_library_row(RecycleFirstDB(), "ZZC019300016")
        result = _serialize_track(track)
        hits = _serialize_track_hits([track])

        assert picked["path"] == str(live)
        assert result["path"] == str(live)
        assert hits[0]["path"] == str(live)
        assert not path_has_skipped_scan_dir(result["path"])
