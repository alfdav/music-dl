"""Local album grouping API integration."""

import inspect
import json
import time
from pathlib import Path

from tidal_dl.gui.services.db import invalidate_library_db
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.release_gallery import ReleaseGallery


def _album_payload(response):
    """all_albums returns a pre-encoded JSONResponse; decode it for direct calls."""
    body = getattr(response, "body", None)
    return json.loads(body) if body is not None else response


def _cards(db, rows=None, **kwargs):
    return [card.to_dict() for card in ReleaseGallery(db).regroup(rows, **kwargs)]


def _seed_pair(db: LibraryDB, *, provider_id: str | None = None) -> None:
    for album, folder in (
        ("Album", "/music/Artist/Album"),
        ("Album [FLAC]", "/music/Artist - Album"),
    ):
        for track in range(1, 5):
            db.record(
                f"{folder}/{track}.flac",
                status="tagged",
                artist="Artist",
                album_artist="Artist",
                title=f"Song {track}",
                album=album,
                duration=180 + track,
                isrc=f"USAAA20{track:05d}",
                track_number=track,
                track_total=10,
                disc_number=1,
                disc_total=1,
                provider_namespace="tidal" if provider_id else None,
                provider_album_id=provider_id,
                art_available=False,
            )
    db.commit()


def test_direct_identity_returns_one_stable_release_card(tmp_path):

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_pair(db, provider_id="123")

    cards = _cards(db)

    assert len(cards) == 1
    assert cards[0]["id"].startswith("release:")
    assert cards[0]["members"] == ["Album", "Album [FLAC]"]
    assert cards[0]["track_count"] == 4
    assert cards[0]["possible_duplicate"] is False
    db.close()


def test_albums_gallery_cache_invalidates_on_db_write(tmp_path, monkeypatch):
    from tidal_dl.gui.api import library as library_api

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_album(db, artist="Artist", album="First", tracks=2, prefix="first")
    monkeypatch.setattr(library_api, "library_db", lambda: db)
    ReleaseGallery(db).regroup()

    first = _album_payload(library_api.all_albums())
    assert [a["name"] for a in first["albums"]] == ["First"]

    _seed_album(db, artist="Artist", album="Second", tracks=2, prefix="second")
    ReleaseGallery(db).regroup()
    second = _album_payload(library_api.all_albums())
    assert {a["name"] for a in second["albums"]} == {"First", "Second"}

    # Same row count and rowid: only the data_version bump catches the update.
    for track in range(1, 3):
        db.record(
            f"/music/first/{track}.flac",
            status="tagged",
            artist="Artist",
            album_artist="Artist",
            title=f"Song {track}",
            album="Renamed",
            duration=180,
            track_number=track,
            track_total=2,
            disc_number=1,
            disc_total=1,
            art_available=False,
        )
    db.commit()
    ReleaseGallery(db).regroup()
    third = _album_payload(library_api.all_albums())
    assert {a["name"] for a in third["albums"]} == {"Renamed", "Second"}
    db.close()


def test_play_event_does_not_bump_scanned_revision(tmp_path):
    from tidal_dl.gui.services.db import library_revision

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    db.record("/music/a.flac", status="tagged", artist="A", title="T", album="Al", duration=10)
    db.commit()
    before = library_revision(db, "rev_scanned", "rev_stamps")

    db.increment_play("/music/a.flac")
    db.log_play_event(path="/music/a.flac", artist="A", title="T", duration=10)
    db.commit()
    assert library_revision(db, "rev_scanned", "rev_stamps") == before

    db.record("/music/b.flac", status="tagged", artist="A", title="T2", album="Al", duration=10)
    db.commit()
    assert library_revision(db, "rev_scanned", "rev_stamps") != before
    db.close()


def test_review_cards_expose_explainable_assessment(tmp_path):

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_pair(db)

    cards = _cards(db)

    assert len(cards) == 2
    assert all(card["possible_duplicate"] for card in cards)
    assessment = cards[0]["assessments"][0]
    assert assessment["score"] >= 60
    assert assessment["family_scores"]
    assert assessment["evidence"]
    db.close()


def test_grouping_decision_endpoint_validates_title_and_release_detail(client, tmp_path):

    db = LibraryDB(Path(tmp_path) / "library.db")
    db.open()
    _seed_pair(db)
    cards = _cards(db)
    pair = cards[0]["assessments"][0]
    db.close()
    invalidate_library_db()

    invalid = client.post(
        "/api/library/grouping/decision",
        headers=client._headers,
        json={
            "left_signature": pair["left_signature"],
            "right_signature": pair["right_signature"],
            "decision": "group_together",
            "canonical_title": "Not a member",
        },
    )
    assert invalid.status_code == 422

    accepted = client.post(
        "/api/library/grouping/decision",
        headers=client._headers,
        json={
            "left_signature": pair["left_signature"],
            "right_signature": pair["right_signature"],
            "decision": "group_together",
            "canonical_title": "Album",
        },
    )
    assert accepted.status_code == 200

    albums = client.get("/api/library/albums", headers=client._host_header).json()["albums"]
    assert len(albums) == 1
    detail = client.get(
        "/api/library/releases/" + albums[0]["id"].split(":", 1)[1] + "/tracks",
        headers=client._host_header,
    )
    assert detail.status_code == 200
    assert detail.json()["total"] == 4


def test_new_hard_veto_exposes_why_an_old_grouping_decision_was_superseded(tmp_path):

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    for album, release_id, total in (("Album", "left", 30), ("Album (Live)", "right", 36)):
        for track in range(1, 4):
            db.record(
                f"/{release_id}{track}.flac", status="tagged", artist="Artist",
                album_artist="Artist", title=f"Song {track}", album=album,
                duration=180, track_number=track, track_total=total,
                musicbrainz_release_id=release_id,
            )
    db.commit()
    pair = _cards(db)[0]["assessments"][0]
    assert db.set_grouping_decision(
        pair["left_signature"], pair["right_signature"],
        decision="group_together", canonical_title="Album",
    )
    db.commit()

    cards = _cards(db)

    assert all(card["possible_duplicate"] for card in cards)
    assessment = cards[0]["assessments"][0]
    assert assessment["user_decision_superseded"] is True
    assert {veto["code"] for veto in assessment["vetoes"]} >= {
        "musicbrainz_release_conflict", "track_total_conflict",
    }
    db.close()


def _seed_album(db: LibraryDB, *, artist: str, album: str, tracks: int, prefix: str) -> None:
    for track in range(1, tracks + 1):
        db.record(
            f"/music/{prefix}/{track}.flac",
            status="tagged",
            artist=artist,
            album_artist=artist,
            title=f"Song {track}",
            album=album,
            duration=180,
            track_number=track,
            track_total=tracks,
            disc_number=1,
            disc_total=1,
            art_available=False,
        )
    db.commit()


def _raise_if_whole_library():
    raise AssertionError("single-artist/release reads must not load the whole library")


def test_artist_albums_groups_only_that_artists_rows(tmp_path, monkeypatch):
    from tidal_dl.gui.api import library as library_api
    from tidal_dl.helper import album_grouping

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_album(db, artist="Marlo, VINCE", album="Once More", tracks=9, prefix="marlo")
    for index in range(40):
        _seed_album(
            db,
            artist=f"Unrelated {index}",
            album=f"Other Album {index}",
            tracks=3,
            prefix=f"other{index}",
        )
    monkeypatch.setattr(library_api, "library_db", lambda: db)
    db.all_tracks = _raise_if_whole_library

    grouped_artists: list[set[str]] = []
    real_build = album_grouping.build_local_album_groups

    def spy_build(rows):
        grouped_artists.append({str(row.get("artist") or "") for row in rows})
        return real_build(rows)

    monkeypatch.setattr(album_grouping, "build_local_album_groups", spy_build)

    payload = library_api.artist_albums("Marlo, VINCE")

    assert payload["total"] == 1
    assert payload["albums"][0]["name"] == "Once More"
    assert payload["albums"][0]["track_count"] == 9
    assert payload["albums"][0]["id"].startswith("release:")
    assert grouped_artists
    assert all(artists == {"Marlo, VINCE"} for artists in grouped_artists)
    db.close()


def test_release_tracks_and_unknown_release_do_not_group_unrelated_artists(
    tmp_path, monkeypatch,
):
    from tidal_dl.gui.api import library as library_api
    from tidal_dl.helper import album_grouping

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_album(db, artist="Marlo, VINCE", album="Once More", tracks=9, prefix="marlo")
    for index in range(40):
        _seed_album(
            db,
            artist=f"Unrelated {index}",
            album=f"Other Album {index}",
            tracks=3,
            prefix=f"other{index}",
        )
    monkeypatch.setattr(library_api, "library_db", lambda: db)

    grouped_artists: list[set[str]] = []
    real_build = album_grouping.build_local_album_groups

    def spy_build(rows):
        grouped_artists.append({str(row.get("artist") or "") for row in rows})
        return real_build(rows)

    monkeypatch.setattr(album_grouping, "build_local_album_groups", spy_build)

    ReleaseGallery(db).regroup(db.tracks_for_artist("Marlo, VINCE"))
    albums = library_api.artist_albums("Marlo, VINCE")
    release_hash = albums["albums"][0]["id"].split(":", 1)[1]
    db.all_tracks = _raise_if_whole_library
    grouped_artists.clear()

    detail = library_api.release_tracks(release_hash)

    assert detail["total"] == 9
    assert detail["album"] == "Once More"
    assert detail["id"] == "release:" + release_hash
    assert "cover_url" in detail
    assert grouped_artists
    assert all(artists == {"Marlo, VINCE"} for artists in grouped_artists)
    db.close()


def test_artist_album_tracks_groups_only_that_artists_rows(tmp_path, monkeypatch):
    from tidal_dl.gui.api import library as library_api
    from tidal_dl.helper import album_grouping

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_album(db, artist="Marlo, VINCE", album="Once More", tracks=9, prefix="marlo")
    _seed_album(db, artist="Unrelated", album="Other Album", tracks=3, prefix="other")
    monkeypatch.setattr(library_api, "library_db", lambda: db)
    db.all_tracks = _raise_if_whole_library

    grouped_artists: list[set[str]] = []
    real_build = album_grouping.build_local_album_groups

    def spy_build(rows):
        grouped_artists.append({str(row.get("artist") or "") for row in rows})
        return real_build(rows)

    monkeypatch.setattr(album_grouping, "build_local_album_groups", spy_build)

    payload = library_api.artist_album_tracks("Marlo, VINCE", "Once More")

    assert payload["total"] == 9
    assert grouped_artists
    assert all(artists == {"Marlo, VINCE"} for artists in grouped_artists)
    db.close()


def test_one_artist_and_release_reads_are_cheap_on_a_12k_row_library(tmp_path, monkeypatch):
    import time

    from tidal_dl.gui.api import library as library_api

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_album(db, artist="Marlo, VINCE", album="Once More", tracks=9, prefix="marlo")
    assert db._conn
    db._conn.executemany(
        """INSERT INTO scanned (path, status, artist, title, album, album_artist,
                                duration, track_number, track_total, scanned_at)
           VALUES (?, 'tagged', ?, ?, ?, ?, 180, 1, 1, 0)""",
        [
            (
                f"/music/bulk/{index}.flac",
                f"Unrelated {index // 6}",
                f"Song {index}",
                f"Other Album {index // 6}",
                f"Unrelated {index // 6}",
            )
            for index in range(12_000)
        ],
    )
    db.commit()
    ReleaseGallery(db).regroup(db.tracks_for_artist("Marlo, VINCE"))
    monkeypatch.setattr(library_api, "library_db", lambda: db)
    db.all_tracks = _raise_if_whole_library

    started = time.perf_counter()
    albums = library_api.artist_albums("Marlo, VINCE")
    artist_ms = (time.perf_counter() - started) * 1000
    release_hash = albums["albums"][0]["id"].split(":", 1)[1]

    started = time.perf_counter()
    detail = library_api.release_tracks(release_hash)
    release_ms = (time.perf_counter() - started) * 1000

    assert albums["total"] == 1
    assert detail["total"] == 9
    assert artist_ms < 250
    assert release_ms < 250
    db.close()


def test_artist_scoped_cards_keep_full_library_release_ids(tmp_path, monkeypatch):
    from tidal_dl.gui.api import library as library_api

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_pair(db, provider_id="123")
    _seed_album(db, artist="Unrelated", album="Other Album", tracks=2, prefix="other")
    monkeypatch.setattr(library_api, "library_db", lambda: db)

    full_ids = {card["id"] for card in _cards(db)}
    payload = library_api.artist_albums("Artist")

    assert {album["id"] for album in payload["albums"]} <= full_ids
    assert payload["total"] == 1
    assert payload["albums"][0]["track_count"] == 4
    db.close()


def test_release_tracks_recovers_a_real_hash_when_stamps_are_missing(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from tidal_dl.gui.api import library as library_api
    from tidal_dl.helper import album_grouping

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_album(db, artist="Marlo, VINCE", album="Once More", tracks=9, prefix="marlo")
    _seed_album(db, artist="Unrelated", album="Other Album", tracks=3, prefix="other")
    monkeypatch.setattr(library_api, "library_db", lambda: db)

    release_hash = library_api.artist_albums("Marlo, VINCE")["albums"][0]["id"].split(":", 1)[1]
    db.clear_release_ids()
    db.commit()
    assert db.tracks_for_release("release:" + release_hash) == []

    full_walks = {"count": 0}
    real_all_tracks = db.all_tracks

    def count_all_tracks():
        full_walks["count"] += 1
        return real_all_tracks()

    db.all_tracks = count_all_tracks
    grouped_artists: list[set[str]] = []
    real_build = album_grouping.build_local_album_groups

    def spy_build(rows):
        grouped_artists.append({str(row.get("artist") or "") for row in rows})
        return real_build(rows)

    monkeypatch.setattr(album_grouping, "build_local_album_groups", spy_build)

    detail = library_api.release_tracks(release_hash)

    assert detail["album"] == "Once More"
    assert detail["total"] == 9
    assert detail["id"] == "release:" + release_hash
    assert full_walks["count"] == 1

    grouped_artists.clear()
    db.all_tracks = _raise_if_whole_library
    try:
        library_api.release_tracks("0" * 40)
    except HTTPException as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError("unknown release must 404")
    assert grouped_artists == []
    db.close()


def _seed_mac_like_library(db: LibraryDB, *, tracks: int = 11_974, albums: int = 1_565) -> None:
    """~12k-row / ~1.5k-album fixture matching the live Mac library shape."""
    assert db._conn
    tracks_per_album = 7
    bulk_albums = albums - 1
    rows = []
    scanned_at = 1_700_000_000
    for album_index in range(bulk_albums):
        artist = f"Artist {album_index // 80}"
        album = f"Album {album_index:04d}"
        album_time = scanned_at + album_index
        for track in range(1, tracks_per_album + 1):
            rows.append((
                f"/music/{artist}/{album}/{track:02d}.flac",
                "tagged",
                artist,
                f"Song {track}",
                album,
                artist,
                180,
                track,
                tracks_per_album,
                album_time,
            ))
    remainder = tracks - len(rows)
    for extra in range(max(remainder, 0)):
        rows.append((
            f"/music/pad/{extra}.flac",
            "tagged",
            "Pad Artist",
            f"Pad {extra}",
            "Pad Album",
            "Pad Artist",
            180,
            extra + 1,
            remainder,
            scanned_at,
        ))
    db._conn.executemany(
        """INSERT INTO scanned (path, status, artist, title, album, album_artist,
                                duration, track_number, track_total, scanned_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    db.commit()


def test_recent_albums_groups_only_the_page_not_the_whole_library(tmp_path, monkeypatch):
    from tidal_dl.gui.api import library as library_api
    from tidal_dl.helper import album_grouping

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_album(db, artist="Marlo, VINCE", album="Once More", tracks=9, prefix="marlo")
    assert db._conn
    db._conn.executemany(
        """INSERT INTO scanned (path, status, artist, title, album, album_artist,
                                duration, track_number, track_total, scanned_at)
           VALUES (?, 'tagged', ?, ?, ?, ?, 180, 1, 1, 0)""",
        [
            (
                f"/music/bulk/{index}.flac",
                f"Unrelated {index}",
                f"Song {index}",
                f"Other Album {index}",
                f"Unrelated {index}",
            )
            for index in range(80)
        ],
    )
    db.commit()
    monkeypatch.setattr(library_api, "library_db", lambda: db)
    db.all_tracks = _raise_if_whole_library

    grouped_artists: list[set[str]] = []
    real_build = album_grouping.build_local_album_groups

    def spy_build(rows):
        grouped_artists.append({str(row.get("artist") or "") for row in rows})
        return real_build(rows)

    monkeypatch.setattr(album_grouping, "build_local_album_groups", spy_build)

    expected_id = library_api.artist_albums("Marlo, VINCE")["albums"][0]["id"]
    payload = library_api.library_recent_albums(limit=12, offset=0)
    sandy = next(album for album in payload["albums"] if album["name"] == "Once More")

    assert sandy["id"] == expected_id
    assert payload["total"] >= 12
    assert grouped_artists
    assert all(len(artists) < 80 for artists in grouped_artists)
    db.close()


def test_recent_albums_does_not_expand_page_artists_or_use_art_subquery():
    from tidal_dl.gui.api.library import library_recent_albums
    from tidal_dl.helper.library_db.browse import BrowseMixin

    endpoint = inspect.getsource(library_recent_albums)
    page_sql = inspect.getsource(BrowseMixin.recent_albums_page)

    assert "tracks_for_albums" in endpoint
    assert "tracks_for_artist" not in endpoint
    assert "s2.art_available" not in page_sql
    assert "s2.album" not in page_sql


def test_recent_albums_first_page_is_cheap_on_a_12k_row_library(tmp_path, monkeypatch):
    from tidal_dl.gui.api import library as library_api

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_mac_like_library(db)
    monkeypatch.setattr(library_api, "library_db", lambda: db)
    db.all_tracks = _raise_if_whole_library

    library_api.library_recent_albums(limit=50, offset=0)
    started = time.perf_counter()
    payload = library_api.library_recent_albums(limit=50, offset=0)
    warmed_ms = (time.perf_counter() - started) * 1000

    assert payload["limit"] == 50
    assert len(payload["albums"]) == 50
    assert payload["total"] >= 1_565
    assert all(album["id"].startswith("release:") for album in payload["albums"])
    assert all("cover_url" in album for album in payload["albums"])
    # Was 500–800ms on this fixture (correlated cover-art subquery) and ~3s
    # on the NAS-backed Mac library. After the slim page query: ~16ms for
    # limit=12 and ~36ms for the UI's limit=50. 250ms matches artist/release.
    assert warmed_ms < 250
    db.close()


def test_recent_albums_keeps_ids_flags_order_and_various_artists(tmp_path, monkeypatch):
    from tidal_dl.gui.api import library as library_api
    from tidal_dl.helper import album_grouping

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_pair(db, provider_id="123")
    for track, artist in enumerate(("Comp A", "Comp B"), start=1):
        db.record(
            f"/music/comp/{track}.flac",
            status="tagged",
            artist=artist,
            album_artist="Various Artists",
            title=f"Comp Song {track}",
            album="Hits",
            duration=180,
            track_number=track,
            track_total=2,
        )
    assert db._conn
    db._conn.execute(
        "UPDATE scanned SET scanned_at = 9000000000 WHERE album = 'Hits'"
    )
    for index in range(40):
        _seed_album(
            db,
            artist="Artist",
            album=f"Back Catalog {index}",
            tracks=2,
            prefix=f"back{index}",
        )
    for index in range(20):
        _seed_album(
            db,
            artist="Zzz Filler",
            album=f"Filler {index}",
            tracks=1,
            prefix=f"filler{index}",
        )
    db._conn.execute(
        "UPDATE scanned SET scanned_at = 2 WHERE album LIKE 'Filler %'"
    )
    db._conn.execute(
        "UPDATE scanned SET scanned_at = 1 WHERE album LIKE 'Back Catalog %'"
    )
    db.commit()
    monkeypatch.setattr(library_api, "library_db", lambda: db)

    full_ids = {card["id"] for card in _cards(db)}
    grouped_albums: list[set[str]] = []
    real_build = album_grouping.build_local_album_groups

    def spy_build(rows):
        grouped_albums.append({str(row.get("album") or "") for row in rows})
        return real_build(rows)

    monkeypatch.setattr(album_grouping, "build_local_album_groups", spy_build)

    payload = library_api.library_recent_albums(limit=12, offset=0)
    names = [album["name"] for album in payload["albums"]]
    by_name = {album["name"]: album for album in payload["albums"]}

    assert names[0] == "Hits"
    assert by_name["Hits"]["artist"] == "Various Artists"
    assert {album["id"] for album in payload["albums"]} <= full_ids
    assert "Album" in by_name
    assert by_name["Album"]["id"] in full_ids
    assert payload["total"] >= 12
    assert grouped_albums
    assert all(
        not any(title.startswith("Back Catalog") for title in albums)
        for albums in grouped_albums
    )
    db.close()


def _stamp_unique_album_release_ids(db: LibraryDB) -> None:
    """Pre-stamp one titled release id per album title without a full regroup."""
    assert db._conn
    albums = [
        row["album"]
        for row in db._conn.execute(
            "SELECT DISTINCT album FROM scanned "
            "WHERE album IS NOT NULL AND status != 'unreadable'"
        )
    ]
    db._conn.executemany(
        "UPDATE scanned SET release_id = ? WHERE album = ?",
        [(f"release:{index:040d}", album) for index, album in enumerate(albums)],
    )
    db._conn.executemany(
        """INSERT INTO release_stamps (release_id, name, member_titles_json)
           VALUES (?, ?, '{}')
           ON CONFLICT(release_id) DO UPDATE SET name = excluded.name""",
        [(f"release:{index:040d}", album) for index, album in enumerate(albums)],
    )
    db.commit()


def test_all_albums_is_cheap_on_a_12k_row_library(tmp_path, monkeypatch):
    from tidal_dl.gui.api import library as library_api

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_mac_like_library(db)
    _stamp_unique_album_release_ids(db)
    assert db.release_stamps_complete()
    monkeypatch.setattr(library_api, "library_db", lambda: db)
    db.all_tracks = _raise_if_whole_library

    started = time.perf_counter()
    payload = _album_payload(library_api.all_albums(q=""))
    warmed_ms = (time.perf_counter() - started) * 1000

    assert payload["total"] >= 1_565
    assert len(payload["albums"]) >= 1_565
    assert all(album["id"].startswith("release:") for album in payload["albums"])
    assert all("cover_url" in album for album in payload["albums"])
    # Same <250ms budget as artist/release and warmed recent-albums.
    # Full regroup of this fixture is combinations(~1500, 2) and is too
    # slow for CI; stamps must be the gallery path.
    assert warmed_ms < 250
    db.close()


def test_all_albums_keeps_review_identity_various_artists_and_query(
    tmp_path, monkeypatch,
):
    from tidal_dl.gui.api import library as library_api

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_pair(db)
    for album, suffix in (("Identity", "ia"), ("Identity [FLAC]", "ib")):
        for track in range(1, 5):
            db.record(
                f"/music/{suffix}{track}.flac",
                status="tagged",
                artist="Identity Artist",
                album_artist="Identity Artist",
                title=f"Song {track}",
                album=album,
                duration=180 + track,
                isrc=f"USBBB20{track:05d}",
                track_number=track,
                track_total=10,
                disc_number=1,
                disc_total=1,
                provider_namespace="tidal",
                provider_album_id="identity-1",
                art_available=False,
            )
    for track, artist in enumerate(("Comp A", "Comp B"), start=1):
        db.record(
            f"/music/comp/{track}.flac",
            status="tagged",
            artist=artist,
            album_artist="Various Artists",
            title=f"Comp Song {track}",
            album="Hits",
            duration=180,
            track_number=track,
            track_total=2,
        )
    db.commit()
    _cards(db)
    monkeypatch.setattr(library_api, "library_db", lambda: db)
    db.all_tracks = _raise_if_whole_library

    payload = _album_payload(library_api.all_albums(q=""))
    by_name = {album["name"]: album for album in payload["albums"]}
    review = [album for album in payload["albums"] if album["name"] in {"Album", "Album [FLAC]"}]
    identity = [
        album for album in payload["albums"]
        if album["name"] in {"Identity", "Identity [FLAC]"}
        or "Identity" in album.get("members", [])
    ]

    assert len(review) == 2
    assert all(album["possible_duplicate"] for album in review)
    assert all(album["assessments"] for album in review)
    assert all(album["assessments"][0]["score"] >= 60 for album in review)
    assert len(identity) == 1
    assert identity[0]["possible_duplicate"] is False
    assert by_name["Hits"]["artist"] == "Various Artists"

    filtered = _album_payload(library_api.all_albums(q="Hits"))
    assert filtered["total"] == 1
    assert filtered["albums"][0]["name"] == "Hits"
    assert _album_payload(library_api.all_albums(q="zzzz-no-match"))["total"] == 0
    db.close()


def test_all_albums_does_not_regroup_whole_library_when_stamps_are_complete(
    tmp_path, monkeypatch,
):
    from tidal_dl.gui.api import library as library_api

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_album(db, artist="Marlo, VINCE", album="Once More", tracks=9, prefix="marlo")
    _stamp_unique_album_release_ids(db)
    monkeypatch.setattr(library_api, "library_db", lambda: db)

    calls: list[object] = []
    real = ReleaseGallery.regroup

    def spy(self, rows=None, **kwargs):
        calls.append(rows)
        return real(self, rows, **kwargs)

    monkeypatch.setattr(ReleaseGallery, "regroup", spy)

    payload = _album_payload(library_api.all_albums(q=""))

    assert payload["total"] == 1
    assert calls == []
    db.close()


def _seed_pagination_corpus(db: LibraryDB, *, stamp: bool = True) -> None:
    """Seed duplicate names, VA compilations, canonical groups, and multiple albums."""

    # Duplicate album name + same artist across two distinct releases to verify tie-breaker order.
    for suffix, track_total in (("dup_a", 8), ("dup_b", 12)):
        for track in range(1, 3):
            db.record(
                f"/music/{suffix}/{track}.flac",
                status="tagged",
                artist="Same Artist",
                album_artist="Same Artist",
                title=f"Track {track}",
                album="Same Title",
                duration=200 + track,
                track_number=track,
                track_total=track_total,
                musicbrainz_release_id=f"mb-{suffix}",
                art_available=True,
            )

    # Various Artists compilation.
    for track, artist in enumerate(("VA One", "VA Two"), start=1):
        db.record(
            f"/music/va/{track}.flac",
            status="tagged",
            artist=artist,
            album_artist="Various Artists",
            title=f"Comp {track}",
            album="Shared Hits",
            duration=190,
            track_number=track,
            track_total=2,
            art_available=False,
        )

    # Review duplicate pair (Echoes / Echoes [Copy]) and grouped/separate pairs.
    for album, suffix in (("Echoes", "ea"), ("Echoes [Copy]", "eb")):
        for track in range(1, 4):
            db.record(
                f"/music/{suffix}/{track}.flac",
                status="tagged",
                artist="Echo Artist",
                album_artist="Echo Artist",
                title=f"Echo {track}",
                album=album,
                duration=210 + track,
                isrc=f"USECH20{track:05d}",
                track_number=track,
                track_total=8,
                disc_number=1,
                disc_total=1,
                art_available=False,
            )

    for album, suffix in (("Edition", "ed1"), ("Edition [FLAC]", "ed2")):
        for track in range(1, 4):
            db.record(
                f"/music/{suffix}/{track}.flac",
                status="tagged",
                artist="Edition Artist",
                album_artist="Edition Artist",
                title=f"Edition {track}",
                album=album,
                duration=220 + track,
                isrc=f"USED20{track:05d}",
                track_number=track,
                track_total=8,
                disc_number=1,
                disc_total=1,
                art_available=False,
            )

    for album, suffix in (("Twin Cut", "lc1"), ("Twin Cut [B]", "lc2")):
        for track in range(1, 4):
            db.record(
                f"/music/{suffix}/{track}.flac",
                status="tagged",
                artist="Live Artist",
                album_artist="Live Artist",
                title=f"Live {track}",
                album=album,
                duration=230 + track,
                isrc=f"USLIV20{track:05d}",
                track_number=track,
                track_total=8,
                disc_number=1,
                disc_total=1,
                art_available=False,
            )

    for idx in range(1, 5):
        _seed_album(
            db,
            artist=f"Catalog Artist {idx:02d}",
            album=f"Catalog Album {idx:02d}",
            tracks=3,
            prefix=f"cat_{idx:02d}",
        )
    db.commit()

    if stamp:
        cards = _cards(db)
        by_name = {card["name"]: card for card in cards}
        edition_pair = by_name["Edition"]["assessments"][0]
        assert db.set_grouping_decision(
            edition_pair["left_signature"],
            edition_pair["right_signature"],
            decision="group_together",
            canonical_title="Edition [FLAC]",
        )
        live_pair = by_name["Twin Cut"]["assessments"][0]
        assert db.set_grouping_decision(
            live_pair["left_signature"],
            live_pair["right_signature"],
            decision="keep_separate",
        )
        db.commit()
        _cards(db)


def test_albums_unpaged_preserves_legacy_response_shape(client, tmp_path):

    db = LibraryDB(Path(tmp_path) / "library.db")
    db.open()
    _seed_pagination_corpus(db, stamp=True)
    db.close()
    invalidate_library_db()

    resp = client.get("/api/library/albums", headers=client._host_header)
    assert resp.status_code == 200
    payload = resp.json()
    assert set(payload.keys()) == {"albums", "total"}
    assert payload["total"] == len(payload["albums"])
    assert payload["total"] >= 10


def test_albums_paged_concatenation_matches_unpaged_snapshot_exactly(client, tmp_path):

    db = LibraryDB(Path(tmp_path) / "library.db")
    db.open()
    _seed_pagination_corpus(db, stamp=True)
    db.close()
    invalidate_library_db()

    snapshot = client.get("/api/library/albums", headers=client._host_header).json()

    collected: list[dict] = []
    offset = 0
    limit = 2
    while True:
        page = client.get(
            f"/api/library/albums?limit={limit}&offset={offset}",
            headers=client._host_header,
        )
        assert page.status_code == 200
        data = page.json()
        assert data["limit"] == limit
        assert data["offset"] == offset
        assert data["total"] == snapshot["total"]
        expected_more = (offset + len(data["albums"])) < snapshot["total"]
        assert data["has_more"] is expected_more
        collected.extend(data["albums"])
        if not data["has_more"]:
            break
        offset += limit

    assert collected == snapshot["albums"]
    names = [album["name"] for album in collected]
    assert "Edition [FLAC]" in names
    assert "Edition" not in names
    va_hits = [album for album in collected if album["name"] == "Shared Hits"]
    assert len(va_hits) == 1
    assert va_hits[0]["artist"] == "Various Artists"

    offset_only = client.get("/api/library/albums?offset=3", headers=client._host_header).json()
    assert offset_only["limit"] == 80
    assert offset_only["offset"] == 3
    assert offset_only["has_more"] is False
    assert offset_only["albums"] == snapshot["albums"][3:]


def test_albums_paged_search_empty_and_final_pages(client, tmp_path):

    db = LibraryDB(Path(tmp_path) / "library.db")
    db.open()
    _seed_pagination_corpus(db, stamp=True)
    db.close()
    invalidate_library_db()

    unpaged_echoes = client.get("/api/library/albums?q=Echoes", headers=client._host_header).json()
    p0 = client.get(
        "/api/library/albums?q=Echoes&limit=1&offset=0",
        headers=client._host_header,
    ).json()
    p1 = client.get(
        "/api/library/albums?q=Echoes&limit=1&offset=1",
        headers=client._host_header,
    ).json()
    assert p0["total"] == 2
    assert p0["has_more"] is True
    assert p1["total"] == 2
    assert p1["has_more"] is False
    assert p0["albums"] + p1["albums"] == unpaged_echoes["albums"]

    member_match = client.get(
        "/api/library/albums?q=Edition&limit=5&offset=0",
        headers=client._host_header,
    ).json()
    assert member_match["total"] == 1
    assert member_match["albums"][0]["name"] == "Edition [FLAC]"

    past_end = client.get(
        "/api/library/albums?limit=5&offset=999",
        headers=client._host_header,
    ).json()
    assert past_end["albums"] == []
    assert past_end["has_more"] is False
    assert past_end["total"] >= 10

    empty_search = client.get(
        "/api/library/albums?q=zzzz-no-match&limit=5&offset=0",
        headers=client._host_header,
    ).json()
    assert empty_search == {
        "albums": [],
        "total": 0,
        "limit": 5,
        "offset": 0,
        "has_more": False,
    }


def test_albums_paged_cold_unstamped_db_stamps_and_returns_exact_page(client, tmp_path):

    db_path = Path(tmp_path) / "library.db"
    db = LibraryDB(db_path)
    db.open()
    _seed_pagination_corpus(db, stamp=False)
    assert db.release_stamps_complete() is False
    db.close()
    invalidate_library_db()

    paged_cold = client.get("/api/library/albums?limit=3&offset=2", headers=client._host_header)
    assert paged_cold.status_code == 200
    paged_cold_data = paged_cold.json()
    unpaged_warm = client.get("/api/library/albums", headers=client._host_header).json()
    paged_warm_data = client.get(
        "/api/library/albums?limit=3&offset=2",
        headers=client._host_header,
    ).json()

    assert paged_cold_data["total"] == unpaged_warm["total"]
    assert paged_cold_data["has_more"] is True
    assert [a["id"] for a in paged_cold_data["albums"]] == [
        a["id"] for a in unpaged_warm["albums"][2:5]
    ]
    assert paged_warm_data["albums"] == unpaged_warm["albums"][2:5]

    verify_db = LibraryDB(db_path)
    verify_db.open()
    assert verify_db.release_stamps_complete() is True
    verify_db.close()


def test_albums_paged_validation_rejects_invalid_limit_or_offset(client, tmp_path):

    db = LibraryDB(Path(tmp_path) / "library.db")
    db.open()
    _seed_album(db, artist="Solo", album="Record", tracks=2, prefix="solo")
    db.close()
    invalidate_library_db()

    for query in ("limit=0", "limit=501", "offset=-1"):
        resp = client.get(f"/api/library/albums?{query}", headers=client._host_header)
        assert resp.status_code == 422, query



def _seed_unequal_edition_pair(db: LibraryDB) -> None:
    """One release whose editions hold unequal shares of the track list."""
    for track in range(1, 11):
        db.record(
            f"/music/aurora-full/{track}.flac",
            status="tagged",
            artist="Twin Artist",
            album_artist="Twin Artist",
            title=f"Aurora {track}",
            album="Aurora [FLAC]",
            duration=200,
            isrc=f"USTWN20{track:05d}",
            track_number=track,
            track_total=10,
            disc_number=1,
            disc_total=1,
            musicbrainz_release_id="mb-aurora",
            art_available=False,
        )
    for track in range(1, 4):
        db.record(
            f"/music/aurora/{track}.flac",
            status="tagged",
            artist="Twin Artist",
            album_artist="Twin Artist",
            title=f"Aurora {track}",
            album="Aurora",
            duration=200,
            isrc=f"USTWN20{track:05d}",
            track_number=track,
            track_total=10,
            disc_number=1,
            disc_total=1,
            musicbrainz_release_id="mb-aurora",
            art_available=False,
        )
    db.commit()


def test_albums_cold_and_warm_payloads_identical_for_unequal_editions(client, tmp_path):

    db = LibraryDB(Path(tmp_path) / "library.db")
    db.open()
    _seed_unequal_edition_pair(db)
    db.close()
    invalidate_library_db()

    cold = client.get("/api/library/albums", headers=client._host_header).json()
    warm = client.get("/api/library/albums", headers=client._host_header).json()

    # The complete edition wins the canonical title, which an alphabetical
    # fallback ("Aurora") gets wrong.
    assert cold["albums"][0]["name"] == "Aurora [FLAC]"
    assert cold["albums"][0]["assessments"][0]["coverage"] == 1.0
    assert cold == warm

    collected: list[dict] = []
    offset = 0
    while True:
        page = client.get(
            f"/api/library/albums?limit=1&offset={offset}",
            headers=client._host_header,
        ).json()
        collected.extend(page["albums"])
        if not page["has_more"]:
            break
        offset += len(page["albums"])
    assert collected == cold["albums"]


class _ConcurrentWriterLibraryDB(LibraryDB):
    """Commits a foreign write between the two retrieval stages."""

    doomed: str = ""
    wrote: bool = False

    def stamped_album_summaries(self):
        rows = super().stamped_album_summaries()
        if self.doomed and not self.wrote:
            self.wrote = True
            writer = LibraryDB(self._path)
            writer.open()
            try:
                writer._conn.execute(
                    "UPDATE scanned SET release_id = NULL WHERE release_id = ?",
                    (self.doomed,),
                )
                writer._conn.commit()
            finally:
                writer.close()
        return rows


def test_albums_page_reads_one_snapshot_while_a_release_changes(tmp_path):

    db = _ConcurrentWriterLibraryDB(tmp_path / "library.db")
    db.open()
    _seed_pagination_corpus(db, stamp=True)
    first_page = ReleaseGallery(db).page()
    snapshot = [card.to_dict() for card in first_page.cards]
    snapshot_total = first_page.total

    db.doomed = snapshot[0]["id"]
    second_page = ReleaseGallery(db).page(limit=2, offset=0)
    albums = [card.to_dict() for card in second_page.cards]
    total = second_page.total

    assert db.wrote is True
    assert total == snapshot_total
    assert albums == snapshot[:2]

    fresh = LibraryDB(tmp_path / "library.db")
    fresh.open()
    assert len(fresh.stamped_album_summaries()) == snapshot_total - 1
    fresh.close()
    db.close()


def test_removed_release_stops_contributing_assessments(tmp_path):

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_pair(db)
    cards = _cards(db)
    assert len(cards) == 2
    assert all(card["assessments"] for card in cards)

    survivor, doomed = sorted(cards, key=lambda card: card["name"])
    assert survivor["name"] == "Album"
    doomed_paths = [
        row["path"]
        for row in db._conn.execute(
            "SELECT path FROM scanned WHERE release_id = ?", (doomed["id"],)
        )
    ]
    assert doomed_paths
    for path in doomed_paths:
        db.remove(path)
    db.commit()

    assert db.stamped_album_index()[2].keys() == {survivor["id"]}
    warm = [card.to_dict() for card in ReleaseGallery(db).page().cards]

    assert [card["name"] for card in warm] == ["Album"]
    assert warm[0]["assessments"] == []
    assert warm[0]["possible_duplicate"] is False
    db.close()


def test_release_stamps_without_canonical_names_force_one_regroup(tmp_path):

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_unequal_edition_pair(db)
    db._conn.execute("UPDATE scanned SET release_id = 'release:legacy'")
    db.commit()
    assert db.release_stamps_complete() is False

    _cards(db)

    assert db.release_stamps_complete() is True
    summaries = db.stamped_album_summaries()
    assert [summary["name"] for summary in summaries] == ["Aurora [FLAC]"]
    db.close()


def test_decide_full_library_regroup_restamps_transitive_releases(tmp_path):
    """A pair decision must restamp the whole library, not only the pair's rows.

    A-B then B-C decisions form a transitive component. Regrouping only the
    decided pair leaves the third group's release_id stamp stale while gallery
    reads trust stamps.
    """
    from tidal_dl.helper import album_grouping

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    for album, prefix in (
        ("Album", "a"),
        ("Álbum", "b"),
        ("Album [FLAC]", "c"),
    ):
        for track in range(1, 5):
            db.record(
                f"/music/{prefix}/{track}.flac",
                status="tagged",
                artist="Artist",
                album_artist="Artist",
                title=f"Song {track}",
                album=album,
                duration=180 + track,
                isrc=f"USAAA20{track:05d}",
                track_number=track,
                track_total=10,
                disc_number=1,
                disc_total=1,
                art_available=False,
            )
    db.commit()

    gallery = ReleaseGallery(db)
    gallery.regroup()
    groups = {
        group.title: group
        for group in album_grouping.build_local_album_groups(db.all_tracks())
    }
    assert set(groups) == {"Album", "Álbum", "Album [FLAC]"}

    seen_row_args: list[object] = []
    real_regroup = gallery.regroup

    def spy_regroup(rows=None, *, artwork: bool = False):
        seen_row_args.append(rows)
        return real_regroup(rows, artwork=artwork)

    gallery.regroup = spy_regroup  # type: ignore[method-assign]

    gallery.decide(
        groups["Álbum"].signature,
        groups["Album [FLAC]"].signature,
        "group_together",
        "Álbum",
    )
    gallery.decide(
        groups["Album"].signature,
        groups["Álbum"].signature,
        "group_together",
        "Album",
    )
    # Completing the clique requires the third pair; without a full-library
    # regroup after each decide, the third group keeps a stale B+C stamp while A+B move on.
    gallery.decide(
        groups["Album"].signature,
        groups["Album [FLAC]"].signature,
        "group_together",
        "Album",
    )

    assert seen_row_args == [None, None, None]

    rid_by_path = {
        row["path"]: row["release_id"]
        for row in db.all_tracks()
        if row.get("album")
    }
    assert all(rid_by_path.values()), rid_by_path

    # Every Local Album Group is stamped uniformly.
    refreshed = album_grouping.build_local_album_groups(db.all_tracks())
    group_release_ids = {}
    for group in refreshed:
        rids = {rid_by_path[row["path"]] for row in group.rows}
        assert len(rids) == 1, (group.title, rids)
        group_release_ids[group.title] = next(iter(rids))

    # Complete auto_group clique A-B-C shares one release id (no stale leftover).
    assert len(set(group_release_ids.values())) == 1

    titles, signature_releases, names = db.stamped_album_index()
    shared = next(iter(group_release_ids.values()))
    assert shared in names
    assert names[shared] == "Album"
    assert set(signature_releases.values()) == {shared}
    assert set(signature_releases) == {group.signature for group in refreshed}
    assert set(titles) == set(signature_releases)
    db.close()


def _seed_track(
    db: LibraryDB,
    path: str,
    *,
    album: str,
    track: int,
    title: str | None = None,
    disc_number: int = 1,
    quality: str | None = None,
    isrc: str | None = None,
    audio_digest: str | None = None,
    audio_digest_kind: str | None = None,
    provider_album_id: str | None = None,
    track_total: int = 2,
) -> None:
    db.record(
        path,
        status="tagged",
        artist="Artist",
        album_artist="Artist",
        title=title or f"Song {track}",
        album=album,
        duration=180 + track,
        isrc=isrc,
        track_number=track,
        track_total=track_total,
        disc_number=disc_number,
        disc_total=1,
        quality=quality,
        audio_digest=audio_digest,
        audio_digest_kind=audio_digest_kind,
        provider_namespace="tidal" if provider_album_id else None,
        provider_album_id=provider_album_id,
        art_available=False,
    )


def test_gallery_keeps_bit_depth_editions_and_mixed_rate_discs_apart(tmp_path):
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_track(
        db,
        "/music/Daft Punk/RAM-16/01.flac",
        album="Random Access Memories",
        track=1,
        quality="44100Hz/16bit",
        isrc="USRAM2000001",
        provider_album_id="ram-16",
        audio_digest="11111111111111111111111111111111",
        audio_digest_kind="flac_md5",
    )
    _seed_track(
        db,
        "/music/Daft Punk/RAM-16/02.flac",
        album="Random Access Memories",
        track=2,
        quality="44100Hz/16bit",
        isrc="USRAM2000002",
        provider_album_id="ram-16",
        audio_digest="22222222222222222222222222222222",
        audio_digest_kind="flac_md5",
    )
    _seed_track(
        db,
        "/music/Daft Punk/RAM-24/CD 01/01.flac",
        album="Random Access Memories",
        track=1,
        disc_number=1,
        quality="88200Hz/24bit",
        isrc="USRAM2000001",
        provider_album_id="ram-24",
        audio_digest="33333333333333333333333333333333",
        audio_digest_kind="flac_md5",
        track_total=2,
    )
    _seed_track(
        db,
        "/music/Daft Punk/RAM-24/CD 02/01.flac",
        album="Random Access Memories",
        track=1,
        title="Song 2",
        disc_number=2,
        quality="44100Hz/24bit",
        isrc="USRAM2000002",
        provider_album_id="ram-24",
        audio_digest="44444444444444444444444444444444",
        audio_digest_kind="flac_md5",
        track_total=2,
    )
    db.commit()

    cards = _cards(db)

    assert len(cards) == 2
    assert all(card["name"] == "Random Access Memories" for card in cards)
    assert sorted(card["track_count"] for card in cards) == [2, 2]
    assert len({card["id"] for card in cards}) == 2
    assessments = [item for card in cards for item in card["assessments"]]
    assert assessments
    assert any(
        "bit_depth_tier_conflict" in {veto["code"] for veto in item["vetoes"]}
        for item in assessments
    )
    assert all(item["outcome"] == "separate" for item in assessments)
    # Mixed 88.2k/24 and 44.1k/24 stay one Local Album Group / Release card.
    assert {len(card["members"]) for card in cards} == {1}
    db.close()


def test_gallery_vetoes_edition_tokens_and_positioned_digest_mismatches(tmp_path):
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    for track, isrc in ((1, "USENV2000001"), (2, "USENV2000002")):
        _seed_track(
            db,
            f"/music/Artist/Esto/{track}.flac",
            album="Esto",
            track=track,
            isrc=isrc,
            provider_album_id="esto-studio",
            quality="44100Hz/16bit",
        )
        _seed_track(
            db,
            f"/music/Artist/Esto (En Vivo)/{track}.flac",
            album="Esto (En Vivo)",
            track=track,
            isrc=isrc,
            provider_album_id="esto-live",
            quality="44100Hz/16bit",
        )
    for track, isrc, digest_a, digest_b in (
        (1, "USDRUM000001", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"),
        (2, "USDRUM000002", "cccccccccccccccccccccccccccccccc", "dddddddddddddddddddddddddddddddd"),
    ):
        _seed_track(
            db,
            f"/music/Daft Punk/RAM/{track}.flac",
            album="Random Access Memories",
            track=track,
            isrc=isrc,
            provider_album_id="ram-orig",
            quality="44100Hz/16bit",
            audio_digest=digest_a,
            audio_digest_kind="flac_md5",
        )
        _seed_track(
            db,
            f"/music/Daft Punk/RAM (Drumless Edition)/{track}.flac",
            album="Random Access Memories",
            track=track,
            isrc=isrc,
            provider_album_id="ram-drumless",
            quality="44100Hz/16bit",
            audio_digest=digest_b,
            audio_digest_kind="flac_md5",
        )
    db.commit()

    cards = _cards(db)
    by_name = {card["name"]: card for card in cards}

    assert "Esto" in by_name and "Esto (En Vivo)" in by_name
    assert by_name["Esto"]["id"] != by_name["Esto (En Vivo)"]["id"]
    live_pair = next(
        item
        for item in by_name["Esto"]["assessments"] + by_name["Esto (En Vivo)"]["assessments"]
        if {item["left_title"], item["right_title"]} == {"Esto", "Esto (En Vivo)"}
    )
    assert "edition_token_conflict" in {veto["code"] for veto in live_pair["vetoes"]}
    assert live_pair["outcome"] == "separate"

    drumless_cards = [card for card in cards if card["name"] == "Random Access Memories"]
    assert len(drumless_cards) == 2
    drumless_assessments = [item for card in drumless_cards for item in card["assessments"]]
    assert drumless_assessments
    codes = {veto["code"] for item in drumless_assessments for veto in item["vetoes"]}
    assert "edition_token_conflict" in codes
    assert "positioned_audio_digest_conflict" in codes
    assert all(item["outcome"] == "separate" for item in drumless_assessments)
    db.close()


def test_gallery_groups_layout_twins_with_matching_or_unverified_digests(tmp_path, client):
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    for track, isrc, digest in (
        (1, "USTWIN000001", "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"),
        (2, "USTWIN000002", None),
    ):
        _seed_track(
            db,
            f"/music/Artist - Album/{track}.flac",
            album="Album",
            track=track,
            isrc=isrc,
            provider_album_id="twin",
            quality="44100Hz/16bit",
            audio_digest=digest,
            audio_digest_kind="flac_md5" if digest else None,
        )
        _seed_track(
            db,
            f"/music/Artist/Album/CD 01/{track}.flac",
            album="Album",
            track=track,
            isrc=isrc,
            provider_album_id="twin",
            quality="44100Hz/16bit",
            audio_digest=digest,
            audio_digest_kind="flac_md5" if digest else None,
        )
    db.commit()

    cards = _cards(db)
    assert len(cards) == 1
    assert cards[0]["track_count"] == 2
    assert cards[0]["members"] == ["Album", "Album"]
    assert cards[0]["possible_duplicate"] is False
    assessments = cards[0]["assessments"]
    assert assessments
    assert all(item["outcome"] == "auto_group" for item in assessments)
    assert all(not item["vetoes"] for item in assessments)

    db.close()
    invalidate_library_db()

    payload = client.get("/api/library/albums", headers=client._host_header).json()
    assert payload["total"] == 1
    assert payload["albums"][0]["name"] == "Album"
    assert payload["albums"][0]["track_count"] == 2
