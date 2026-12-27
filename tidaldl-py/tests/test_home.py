"""Tests for Home view — DB schema, play tracking, aggregation, API."""
import datetime
import sqlite3
import time

import pytest

from tidal_dl.gui.services.db import invalidate_library_db
from tidal_dl.helper.library_db import LibraryDB


@pytest.fixture
def db(tmp_path):
    db = LibraryDB(tmp_path / "test.db")
    db.open()
    yield db
    db.close()


@pytest.fixture
def api_home_client(tmp_path, monkeypatch, clear_singletons):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app

    monkeypatch.setenv("MUSIC_DL_CONFIG_DIR", str(tmp_path))
    invalidate_library_db()

    client = TestClient(create_app(port=8765))
    yield client

    invalidate_library_db()


def test_schema_v3_columns_exist(db):
    """play_count, last_played, genre columns on scanned table."""
    cols = {r["name"] for r in db._conn.execute("PRAGMA table_info(scanned)")}
    assert "play_count" in cols
    assert "last_played" in cols
    assert "genre" in cols


def test_play_events_table_exists(db):
    """play_events table created with correct columns."""
    row = db._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='play_events'"
    ).fetchone()
    assert row is not None
    cols = {r["name"] for r in db._conn.execute("PRAGMA table_info(play_events)")}
    assert cols == {
        "id", "path", "artist", "genre", "duration", "played_at",
        "play_key", "title", "album", "tidal_id",
        "heard_seconds", "source", "shuffled",
    }
    indexes = {r["name"] for r in db._conn.execute("PRAGMA index_list(play_events)")}
    assert "idx_play_events_play_key" in indexes
    skip_cols = {r["name"] for r in db._conn.execute("PRAGMA table_info(skip_events)")}
    assert skip_cols == {
        "id", "path", "tidal_id", "artist", "title",
        "heard_seconds", "source", "skipped_at",
    }


def test_v20_migration_adds_play_columns_and_backfills_titles(tmp_path):
    """v20 → v21 adds play columns and backfills title/album; v21 → v22 adds heard columns and skip_events."""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE scanned (
            path TEXT PRIMARY KEY, isrc TEXT, status TEXT NOT NULL,
            artist TEXT, title TEXT, album TEXT, scanned_at INTEGER NOT NULL)"""
    )
    conn.execute(
        "INSERT INTO scanned (path, status, artist, title, album, scanned_at) "
        "VALUES ('/music/a.flac', 'tagged', 'Harbor Lane', 'Numb', 'Meteora', 1000)"
    )
    conn.execute(
        """CREATE TABLE play_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT, artist TEXT, genre TEXT, duration INTEGER,
            played_at INTEGER NOT NULL)"""
    )
    conn.execute(
        "INSERT INTO play_events (path, artist, played_at) VALUES ('/music/a.flac', 'Harbor Lane', 100)"
    )
    conn.execute(
        "INSERT INTO play_events (path, artist, played_at) VALUES ('/music/gone.flac', 'Ghost', 200)"
    )
    conn.execute(
        "INSERT INTO play_events (path, artist, played_at) VALUES (NULL, 'Streamed', 300)"
    )
    conn.execute("PRAGMA user_version = 20")
    conn.commit()
    conn.close()

    db = LibraryDB(db_path)
    db.open()
    rows = db._conn.execute(
        "SELECT path, title, album, play_key, tidal_id, heard_seconds, source, shuffled "
        "FROM play_events ORDER BY played_at"
    ).fetchall()
    skip_table = db._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='skip_events'"
    ).fetchone()
    db.close()

    assert [(r["title"], r["album"]) for r in rows] == [
        ("Numb", "Meteora"),
        (None, None),
        (None, None),
    ]
    assert all(r["play_key"] is None and r["tidal_id"] is None for r in rows)
    assert all(r["heard_seconds"] is None and r["source"] is None and r["shuffled"] is None for r in rows)
    assert skip_table is not None


def test_set_play_heard_seconds_updates_existing_row(db):
    """Sending the same play_key again with heard_seconds updates that row."""
    assert db.log_play_event(path="a.flac", play_key="key-1", source="library", shuffled=0) is True
    assert db.set_play_heard_seconds("key-1", 147) is True
    assert db.set_play_heard_seconds("missing-key", 20) is False
    db.commit()
    row = db._conn.execute("SELECT heard_seconds, source, shuffled FROM play_events").fetchone()
    assert (row["heard_seconds"], row["source"], row["shuffled"]) == (147, "library", 0)


def test_log_skip_event_stays_out_of_play_events(db):
    """A skip is stored in skip_events and never counted as a play."""
    db.log_skip_event(
        path="a.flac",
        tidal_id=42,
        artist="Harbor Lane",
        title="Numb",
        heard_seconds=12,
        source="album",
        skipped_at=1700000000,
    )
    db.commit()
    skip = db._conn.execute("SELECT * FROM skip_events").fetchone()
    plays = db._conn.execute("SELECT COUNT(*) FROM play_events").fetchone()[0]
    assert plays == 0
    assert skip["path"] == "a.flac"
    assert skip["tidal_id"] == 42
    assert skip["artist"] == "Harbor Lane"
    assert skip["title"] == "Numb"
    assert skip["heard_seconds"] == 12
    assert skip["source"] == "album"
    assert skip["skipped_at"] == 1700000000


def test_path_rewrites_update_skip_events(db):
    """Volume prefix and identity path rewrites follow skip_events.path."""
    db.record("/old/a.flac", status="tagged", artist="Harbor Lane", title="Numb")
    db.log_skip_event(path="/old/a.flac", title="Numb", heard_seconds=5, source="library")
    db.commit()

    db.rewrite_volume_prefix("/old", "/new")
    row = db._conn.execute("SELECT path FROM skip_events").fetchone()
    assert row["path"] == "/new/a.flac"

    db.record("/new/a.flac", status="tagged", artist="Harbor Lane", title="Numb")
    assert db.migrate_path("/new/a.flac", "/moved/a.flac") is True
    db.commit()
    row = db._conn.execute("SELECT path FROM skip_events").fetchone()
    assert row["path"] == "/moved/a.flac"


def test_log_play_event_play_key_stored_once(db):
    """Same play_key inserts once; NULL play_keys never conflict."""
    assert db.log_play_event(path="test.flac", play_key="key-1") is True
    assert db.log_play_event(path="test.flac", play_key="key-1") is False
    assert db.log_play_event(path="test.flac") is True
    assert db.log_play_event(path="test.flac") is True
    db.commit()
    count = db._conn.execute("SELECT COUNT(*) FROM play_events").fetchone()[0]
    assert count == 3


def test_increment_play_count(db):
    """increment_play increments play_count and sets last_played."""
    db.record("test.flac", status="tagged", artist="Daft Punk", title="One More Time")
    db.commit()

    db.increment_play("test.flac")
    db.commit()

    row = db.get("test.flac")
    assert row["play_count"] == 1
    assert row["last_played"] is not None

    db.increment_play("test.flac")
    db.commit()
    row = db.get("test.flac")
    assert row["play_count"] == 2


def test_increment_play_unknown_path_is_noop(db):
    """increment_play on unknown path does nothing, no error."""
    db.increment_play("/nonexistent.flac")  # should not raise
    db.commit()
    assert db.get("/nonexistent.flac") is None


def test_log_play_event(db):
    """log_play_event inserts a row into play_events."""
    db.log_play_event(path="test.flac", artist="Daft Punk", genre="Electronic", duration=320)
    db.commit()

    rows = db._conn.execute("SELECT * FROM play_events").fetchall()
    assert len(rows) == 1
    assert rows[0]["artist"] == "Daft Punk"
    assert rows[0]["genre"] == "Electronic"
    assert rows[0]["duration"] == 320
    assert rows[0]["played_at"] > 0


def test_log_play_event_null_path(db):
    """Tidal streams have null path."""
    db.log_play_event(path=None, artist="Coldplay", genre="Alt Rock", duration=240)
    db.commit()
    rows = db._conn.execute("SELECT * FROM play_events").fetchall()
    assert len(rows) == 1
    assert rows[0]["path"] is None


def test_home_stats_empty(db):
    """home_stats returns valid structure even with no data."""
    stats = db.home_stats()
    assert stats["total_plays"] == 0
    assert stats["top_artist"] is None
    assert stats["most_replayed"] is None
    assert stats["track_count"] == 0
    assert stats["album_count"] == 0
    assert stats["listening_time_hours"] == 0
    assert isinstance(stats["genre_breakdown"], list)
    assert isinstance(stats["weekly_activity"], list)
    assert len(stats["weekly_activity"]) == 7


def test_home_stats_with_data(db):
    """home_stats aggregates play data correctly."""
    # Insert tracks
    db.record("a.flac", status="tagged", artist="Daft Punk", title="One More Time",
              album="Discovery", duration=320, genre="Electronic")
    db.record("b.flac", status="tagged", artist="Daft Punk", title="Around the World",
              album="Homework", duration=420, genre="Electronic")
    db.record("c.flac", status="tagged", artist="Coldplay", title="Yellow",
              album="Parachutes", duration=270, genre="Alt Rock")
    db.commit()

    # Simulate plays
    for _ in range(10):
        db.increment_play("a.flac")
        db.log_play_event(path="a.flac", artist="Daft Punk", genre="Electronic", duration=320)
    for _ in range(5):
        db.increment_play("b.flac")
        db.log_play_event(path="b.flac", artist="Daft Punk", genre="Electronic", duration=420)
    for _ in range(3):
        db.increment_play("c.flac")
        db.log_play_event(path="c.flac", artist="Coldplay", genre="Alt Rock", duration=270)
    db.commit()

    stats = db.home_stats()
    assert stats["total_plays"] == 18
    assert stats["top_artist"]["name"] == "Daft Punk"
    assert stats["most_replayed"]["name"] == "One More Time"
    assert stats["most_replayed"]["play_count"] == 10
    assert stats["track_count"] == 3
    assert stats["album_count"] == 3  # Discovery, Homework, Parachutes
    assert stats["listening_time_hours"] > 0
    # genre_breakdown sourced from play_events (18 plays), not scanned (3 tracks)
    assert len(stats["genre_breakdown"]) >= 1
    assert stats["genre_breakdown"][0]["genre"] == "Electronic"
    assert stats["genre_breakdown"][0]["count"] == 15  # 10 + 5 Electronic plays


def test_home_stats_excludes_missing_since_rows(db):
    """Vanished library rows stay off Home recents-adjacent collection tiles."""
    db.record("keep.flac", status="tagged", artist="Kept", title="Stay",
              album="Here", duration=180, genre="Rock")
    db.record("gone.flac", status="tagged", artist="Ghost", title="Missing",
              album="Away", duration=200, genre="Rock")
    for _ in range(3):
        db.log_play_event(path="keep.flac", artist="Kept", genre="Rock", duration=180)
    for _ in range(2):
        db.log_play_event(path="gone.flac", artist="Ghost", genre="Rock", duration=200)
    db.mark_missing("gone.flac", since=1_700_000_000)
    db.commit()

    stats = db.home_stats()
    assert stats["track_count"] == 1
    assert stats["album_count"] == 1
    assert stats["most_replayed"]["name"] == "Stay"
    assert stats["most_replayed"]["path"] == "keep.flac"
    assert stats["top_artist"]["name"] == "Kept"
    assert stats["top_artist"]["track_count"] == 1
    assert [row["path"] for row in db.recent_plays()] == ["keep.flac"]


def test_top_artist_counts_local_streamed_and_deleted_plays(db):
    """Local, streamed and deleted-file plays all count toward the artist."""
    now = int(time.time())
    db.record("/music/local.flac", status="tagged", artist="Harbor Lane",
              title="Local Song", album="Local Album", duration=200)
    db.commit()
    db.log_play_event("/music/local.flac", artist="Harbor Lane", title="Local Song",
                      album="Local Album", duration=200, played_at=now - 300)
    db.log_play_event(None, artist="Harbor Lane", title="Stream Song",
                      album="Stream Album", tidal_id=111, duration=200, played_at=now - 200)
    db.log_play_event("/music/deleted.flac", artist="Harbor Lane", title="Gone Song",
                      album="Gone Album", duration=200, played_at=now - 100)
    db.commit()

    stats = db.home_stats()
    assert stats["top_artist"]["name"] == "Harbor Lane"
    assert stats["top_artist"]["play_count"] == 3
    assert stats["this_week"]["top_artist"]["name"] == "Harbor Lane"
    assert stats["this_week"]["top_artist"]["play_count"] == 3


def test_most_replayed_and_top_album_use_stored_titles_for_missing_files(db):
    """A missing file's stored title and album still name most replayed and top album."""
    now = int(time.time())
    db.record("/music/ghost-cover.flac", status="tagged", artist="Ghost",
              title="Other Song", album="Gone Album", duration=180)
    db.commit()
    for i in range(4):
        db.log_play_event("/music/gone.flac", artist="Ghost", title="Gone Hit",
                          album="Gone Album", duration=180, played_at=now - 1000 - i)
    for i in range(2):
        db.log_play_event(None, artist="Streamer", title="Stream Song",
                          album="Stream Album", tidal_id=555, duration=180, played_at=now - 500 - i)
    db.commit()

    stats = db.home_stats()
    assert stats["most_replayed"]["name"] == "Gone Hit"
    assert stats["most_replayed"]["album"] == "Gone Album"
    assert stats["most_replayed"]["play_count"] == 4
    # Missing play path falls back to a scanned cover for the artist.
    assert stats["most_replayed"]["cover_path"] == "/music/ghost-cover.flac"
    assert stats["top_album"]["album"] == "Gone Album"
    assert stats["top_album"]["play_count"] == 4
    assert stats["top_album"]["cover_path"] == "/music/ghost-cover.flac"


def test_most_replayed_uses_stored_title_for_streamed_plays(db):
    """A streamed play with no file is named by its stored title and album."""
    now = int(time.time())
    for i in range(3):
        db.log_play_event(None, artist="Streamer", title="Stream Hit",
                          album="Stream Album", tidal_id=777, duration=180, played_at=now - 1000 - i)
    db.commit()

    stats = db.home_stats()
    assert stats["most_replayed"]["name"] == "Stream Hit"
    assert stats["most_replayed"]["album"] == "Stream Album"
    assert stats["most_replayed"]["play_count"] == 3
    assert stats["top_album"]["album"] == "Stream Album"
    assert stats["top_album"]["play_count"] == 3


def test_listening_hours_use_heard_seconds_else_min_of_length_and_gap(db):
    """heard_seconds wins; otherwise the smaller of track length and gap to the next play."""
    now = int(time.time())
    # 1800 heard seconds, though the track is 3000 long.
    db.log_play_event("a.flac", artist="A", duration=3000, heard_seconds=1800, played_at=now - 1000)
    # No heard_seconds; gap to next play is 1200, shorter than the 3000 track.
    db.log_play_event("b.flac", artist="A", duration=3000, played_at=now - 1000 + 1200)
    # Last play: no next play, so the 600-second track length counts.
    db.log_play_event("c.flac", artist="A", duration=600, played_at=now - 1000 + 1200 + 1200)
    db.commit()

    stats = db.home_stats()
    assert stats["listening_time_hours"] == 1.0


def test_weekly_activity_uses_same_hours_rule(db):
    """Weekly activity credits the same per-play seconds as listening time."""
    import datetime

    today = datetime.datetime.now(datetime.UTC).astimezone().date()
    monday = today - datetime.timedelta(days=today.weekday())
    start = int(datetime.datetime.combine(monday, datetime.time.min).timestamp())
    db.log_play_event("a.flac", artist="A", duration=3000, heard_seconds=1800, played_at=start + 60)
    db.log_play_event("b.flac", artist="A", duration=3000, played_at=start + 60 + 1200)
    db.log_play_event("c.flac", artist="A", duration=600, played_at=start + 60 + 1200 + 1200)
    db.commit()

    stats = db.home_stats()
    assert stats["weekly_activity"][0] == 1.0


def test_unknown_duration_credits_no_gap(db):
    """A play with no track length credits 0 seconds, not the gap to the next play."""
    now = int(time.time())
    db.log_play_event("a.flac", artist="A", played_at=now - 86400)
    db.log_play_event("b.flac", artist="A", played_at=now - 3600)
    db.commit()

    assert db.home_stats()["listening_time_hours"] == 0


def test_insights_since_applies_to_unplayed_and_completionist(db):
    """Unplayed tracks and completionist albums ignore plays before insights_since."""
    import datetime

    day = datetime.datetime.now(datetime.UTC).astimezone().date() - datetime.timedelta(days=60)
    before = int(datetime.datetime.combine(day - datetime.timedelta(days=1), datetime.time.min).timestamp())
    after = int(datetime.datetime.combine(day, datetime.time.min).timestamp()) + 60
    db.record("old.flac", status="tagged", artist="A", title="Old", album="Album X", duration=180)
    db.record("new.flac", status="tagged", artist="A", title="New", album="Album X", duration=180)
    db.commit()
    db.log_play_event("old.flac", artist="A", album="Album X", duration=180, played_at=before)
    db.log_play_event("new.flac", artist="A", album="Album X", duration=180, played_at=after)
    db.commit()

    db.set_meta("insights_since", day.isoformat())
    db.commit()
    stats = db.home_stats()
    assert stats["unplayed_count"] == 1
    assert stats["completionist_albums"]["complete"] == 0

    db.set_meta("insights_since", "")
    db.commit()
    stats = db.home_stats()
    assert stats["unplayed_count"] == 0
    assert stats["completionist_albums"]["complete"] == 1


def test_insights_since_ignores_earlier_plays_and_clearing_restores_them(db):
    """insights_since hides earlier plays from listening stats without deleting them."""
    import datetime

    day = datetime.datetime.now(datetime.UTC).astimezone().date() - datetime.timedelta(days=60)
    before = int(datetime.datetime.combine(day - datetime.timedelta(days=1), datetime.time.min).timestamp())
    after = int(datetime.datetime.combine(day, datetime.time.min).timestamp()) + 60
    db.log_play_event("old.flac", artist="Old Artist", duration=1800, heard_seconds=1800, played_at=before)
    db.log_play_event("new.flac", artist="New Artist", duration=1800, heard_seconds=900, played_at=after)
    db.log_play_event("new.flac", artist="New Artist", duration=1800, heard_seconds=900, played_at=after + 5000)
    db.commit()

    db.set_meta("insights_since", day.isoformat())
    db.commit()
    stats = db.home_stats()
    assert stats["total_plays"] == 2
    assert stats["top_artist"]["name"] == "New Artist"
    assert stats["top_artist"]["play_count"] == 2
    assert stats["listening_time_hours"] == 0.5
    assert stats["this_week"]["total_plays"] == 0
    assert db._conn.execute("SELECT COUNT(*) FROM play_events").fetchone()[0] == 3

    db.set_meta("insights_since", "")
    db.commit()
    stats = db.home_stats()
    assert stats["total_plays"] == 3
    assert stats["top_artist"]["name"] == "New Artist"
    assert stats["top_artist"]["play_count"] == 2
    assert stats["listening_time_hours"] == 1.0


def test_genre_normalization():
    """Genre variants are normalized to canonical forms."""
    from tidal_dl.helper.library_scanner import normalize_genre as _normalize_genre

    assert _normalize_genre("Electronica/Dance") == "Electronic"
    assert _normalize_genre("Electronica") == "Electronic"
    assert _normalize_genre("Hip-Hop/Rap") == "Hip-Hop"
    assert _normalize_genre("Hip Hop") == "Hip-Hop"
    assert _normalize_genre("R&B/Soul") == "R&B"
    assert _normalize_genre("Alternative Rock") == "Alt Rock"
    assert _normalize_genre("Alt-Rock") == "Alt Rock"
    assert _normalize_genre("Rock") == "Rock"  # passthrough
    assert _normalize_genre(None) is None
    assert _normalize_genre("") is None


def test_api_home_returns_200(api_home_client):
    """GET /api/home returns 200 with expected structure."""
    host = {"host": "localhost:8765"}
    resp = api_home_client.get("/api/home", headers=host)
    assert resp.status_code == 200
    data = resp.json()
    assert "total_plays" in data
    assert "weekly_activity" in data
    assert len(data["weekly_activity"]) == 7


def test_api_home_does_not_recompute_album_grouping(api_home_client, tmp_path, monkeypatch):

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("Home must not rebuild every grouped album card")

    monkeypatch.setattr(
        "tidal_dl.helper.release_gallery.ReleaseGallery.regroup",
        fail_if_called,
    )
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    for path in ("/playlist/a.m4a", "/backup/a.m4a"):
        db.record(
            path,
            status="tagged",
            artist="Frank Sinatra",
            title="Let It Snow!",
            album="Christmas Songs by Sinatra",
            duration=0,
        )
    db.commit()
    db.close()

    response = api_home_client.get("/api/home", headers={"host": "localhost:8765"})

    assert response.status_code == 200
    assert response.json()["track_count"] == 2


def test_api_home_play_returns_204(api_home_client):
    """POST /api/home/play returns 204."""
    host = {"host": "localhost:8765"}
    token = api_home_client.app.state.ui_secret

    resp = api_home_client.post(
        "/api/home/play",
        json={"artist": "Daft Punk", "genre": "Electronic", "duration": 320},
        headers={**host, "X-CSRF-Token": token, "X-Music-DL-UI": token},
    )
    assert resp.status_code == 204


def test_api_home_play_dedup_within_60s(api_home_client, tmp_path):
    """POST /api/home/play silently deduplicates the same path within 60 seconds."""
    host = {"host": "localhost:8765"}
    token = api_home_client.app.state.ui_secret
    headers = {**host, "X-CSRF-Token": token, "X-Music-DL-UI": token}

    payload = {"path": "/tmp/test_dedup.flac", "artist": "Test", "genre": "Rock", "duration": 180}

    # First play — accepted
    resp1 = api_home_client.post("/api/home/play", json=payload, headers=headers)
    assert resp1.status_code == 204

    # Immediate duplicate — still 204 but should NOT create a second event
    resp2 = api_home_client.post("/api/home/play", json=payload, headers=headers)
    assert resp2.status_code == 204

    # Verify only one play_event was inserted
    from tidal_dl.helper.library_db import LibraryDB
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    count = db._conn.execute(
        "SELECT COUNT(*) FROM play_events WHERE path = ?", ("/tmp/test_dedup.flac",)
    ).fetchone()[0]
    db.close()
    assert count == 1, f"Expected 1 play_event but got {count} — dedup failed"


def test_api_home_play_stores_play_key_once(api_home_client, tmp_path):
    """POST /api/home/play stores a play_key once with title, album, Tidal id, played_at."""
    host = {"host": "localhost:8765"}
    token = api_home_client.app.state.ui_secret
    headers = {**host, "X-CSRF-Token": token, "X-Music-DL-UI": token}
    payload = {
        "play_key": "play-key-one",
        "path": "/tmp/keyed.flac",
        "artist": "Test",
        "title": "Song One",
        "album": "Album One",
        "tidal_id": 1234,
        "duration": 180,
        "played_at": 1700000000,
    }

    assert api_home_client.post("/api/home/play", json=payload, headers=headers).status_code == 204
    assert api_home_client.post("/api/home/play", json=payload, headers=headers).status_code == 204

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    rows = db._conn.execute("SELECT * FROM play_events").fetchall()
    db.close()

    assert len(rows) == 1
    row = rows[0]
    assert row["play_key"] == "play-key-one"
    assert row["title"] == "Song One"
    assert row["album"] == "Album One"
    assert row["tidal_id"] == 1234
    assert row["played_at"] == 1700000000


def test_api_home_play_keyed_plays_skip_60s_rule(api_home_client, tmp_path):
    """Plays with different play_keys store even when the path repeats within 60s."""
    host = {"host": "localhost:8765"}
    token = api_home_client.app.state.ui_secret
    headers = {**host, "X-CSRF-Token": token, "X-Music-DL-UI": token}
    base = {"path": "/tmp/repeat.flac", "artist": "Test", "duration": 180}

    for key in ("repeat-one", "repeat-two"):
        resp = api_home_client.post(
            "/api/home/play", json={**base, "play_key": key}, headers=headers
        )
        assert resp.status_code == 204

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    count = db._conn.execute(
        "SELECT COUNT(*) FROM play_events WHERE path = ?", ("/tmp/repeat.flac",)
    ).fetchone()[0]
    db.close()
    assert count == 2


def test_api_home_play_streamed_tidal_track(api_home_client, tmp_path):
    """A streamed play has no path and keeps its title, album and Tidal id."""
    host = {"host": "localhost:8765"}
    token = api_home_client.app.state.ui_secret
    headers = {**host, "X-CSRF-Token": token, "X-Music-DL-UI": token}
    payload = {
        "play_key": "stream-key",
        "artist": "Artist One",
        "title": "Stream Song",
        "album": "Stream Album",
        "tidal_id": 987654,
        "duration": 240,
    }

    resp = api_home_client.post("/api/home/play", json=payload, headers=headers)
    assert resp.status_code == 204

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    row = db._conn.execute("SELECT * FROM play_events").fetchone()
    db.close()
    assert row["path"] is None
    assert row["title"] == "Stream Song"
    assert row["album"] == "Stream Album"
    assert row["tidal_id"] == 987654


def test_api_home_play_heard_seconds_updates_same_play(api_home_client, tmp_path):
    """A second POST with the same play_key and heard_seconds updates the stored row."""
    host = {"host": "localhost:8765"}
    token = api_home_client.app.state.ui_secret
    headers = {**host, "X-CSRF-Token": token, "X-Music-DL-UI": token}
    base = {
        "play_key": "heard-key",
        "path": "/tmp/heard.flac",
        "artist": "Test",
        "title": "Song One",
        "duration": 200,
        "played_at": 1700000000,
        "source": "album",
        "shuffled": 1,
    }

    assert api_home_client.post("/api/home/play", json=base, headers=headers).status_code == 204
    updated = {**base, "heard_seconds": 184}
    assert api_home_client.post("/api/home/play", json=updated, headers=headers).status_code == 204

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    rows = db._conn.execute("SELECT * FROM play_events").fetchall()
    db.close()

    assert len(rows) == 1
    assert rows[0]["heard_seconds"] == 184
    assert rows[0]["source"] == "album"
    assert rows[0]["shuffled"] == 1


def test_api_home_play_heard_seconds_without_earlier_play_inserts_row(api_home_client, tmp_path):
    """A heard_seconds update that arrives before the play row still stores the play once."""
    host = {"host": "localhost:8765"}
    token = api_home_client.app.state.ui_secret
    headers = {**host, "X-CSRF-Token": token, "X-Music-DL-UI": token}
    payload = {
        "play_key": "early-heard",
        "path": "/tmp/early.flac",
        "artist": "Test",
        "title": "Song Two",
        "heard_seconds": 195,
        "source": "library",
    }

    assert api_home_client.post("/api/home/play", json=payload, headers=headers).status_code == 204
    initial = {**payload, "heard_seconds": None, "source": "library", "shuffled": 0}
    assert api_home_client.post("/api/home/play", json=initial, headers=headers).status_code == 204

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    rows = db._conn.execute("SELECT * FROM play_events").fetchall()
    db.close()

    assert len(rows) == 1
    assert rows[0]["heard_seconds"] == 195


def test_api_home_skip_stays_out_of_play_events(api_home_client, tmp_path):
    """POST /api/home/skip records a skip and leaves play_events untouched."""
    host = {"host": "localhost:8765"}
    token = api_home_client.app.state.ui_secret
    headers = {**host, "X-CSRF-Token": token, "X-Music-DL-UI": token}
    payload = {
        "path": "/tmp/skipped.flac",
        "tidal_id": 1234,
        "artist": "Test",
        "title": "Song Three",
        "heard_seconds": 9,
        "source": "playlist",
    }

    resp = api_home_client.post("/api/home/skip", json=payload, headers=headers)
    assert resp.status_code == 204

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    skips = db._conn.execute("SELECT * FROM skip_events").fetchall()
    plays = db._conn.execute("SELECT COUNT(*) FROM play_events").fetchone()[0]
    db.close()

    assert plays == 0
    assert len(skips) == 1
    assert skips[0]["path"] == "/tmp/skipped.flac"
    assert skips[0]["tidal_id"] == 1234
    assert skips[0]["title"] == "Song Three"
    assert skips[0]["heard_seconds"] == 9
    assert skips[0]["source"] == "playlist"
    assert skips[0]["skipped_at"] > 0


def test_home_stats_this_week_with_recent_plays(db):
    """this_week reflects only plays in the last 7 days."""
    now = int(time.time())
    old = now - 30 * 86400  # 30 days ago

    db.record("a.flac", status="tagged", artist="Harbor Lane", title="Numb",
              album="Meteora", duration=200, genre="Rock")
    db.record("b.flac", status="tagged", artist="Deftones", title="Change",
              album="White Pony", duration=300, genre="Alt Rock")
    db.commit()

    for _ in range(50):
        db._conn.execute(
            "INSERT INTO play_events (path, artist, genre, duration, played_at) VALUES (?,?,?,?,?)",
            ("a.flac", "Harbor Lane", "Rock", 200, old),
        )
    for _ in range(8):
        db._conn.execute(
            "INSERT INTO play_events (path, artist, genre, duration, played_at) VALUES (?,?,?,?,?)",
            ("b.flac", "Deftones", "Alt Rock", 300, now - 3600),
        )
    db.commit()

    stats = db.home_stats()

    assert stats["top_artist"]["name"] == "Harbor Lane"
    assert stats["top_artist"]["play_count"] == 50

    assert stats["this_week"]["total_plays"] == 8
    assert stats["this_week"]["top_artist"]["name"] == "Deftones"
    assert stats["this_week"]["top_artist"]["play_count"] == 8
    assert stats["this_week"]["most_replayed"]["name"] == "Change"
    assert stats["this_week"]["most_replayed"]["play_count"] == 8
    assert stats["this_week"]["genre_breakdown"][0]["genre"] == "Alt Rock"


def test_home_stats_this_week_empty_when_no_recent(db):
    """this_week.total_plays is 0 when no plays in last 7 days."""
    now = int(time.time())
    old = now - 30 * 86400

    db.record("a.flac", status="tagged", artist="Harbor Lane", title="Numb",
              album="Meteora", duration=200, genre="Rock")
    db.commit()

    for _ in range(10):
        db._conn.execute(
            "INSERT INTO play_events (path, artist, genre, duration, played_at) VALUES (?,?,?,?,?)",
            ("a.flac", "Harbor Lane", "Rock", 200, old),
        )
    db.commit()

    stats = db.home_stats()
    assert stats["this_week"]["total_plays"] == 0
    assert stats["this_week"]["top_artist"] is None
    assert stats["this_week"]["most_replayed"] is None


def test_home_stats_this_week_top_artists_list(db):
    """this_week.top_artists returns up to 5 artists sorted by play count."""
    now = int(time.time())
    db.record("a.flac", status="tagged", artist="A", title="T1", album="Al", duration=100)
    db.record("b.flac", status="tagged", artist="B", title="T2", album="Al", duration=100)
    db.record("c.flac", status="tagged", artist="C", title="T3", album="Al", duration=100)
    db.commit()

    for i, (path, artist, count) in enumerate([("a.flac", "A", 10), ("b.flac", "B", 5), ("c.flac", "C", 2)]):
        for _ in range(count):
            db._conn.execute(
                "INSERT INTO play_events (path, artist, genre, duration, played_at) VALUES (?,?,?,?,?)",
                (path, artist, "Rock", 100, now - 3600),
            )
    db.commit()

    stats = db.home_stats()
    tw = stats["this_week"]
    assert len(tw["top_artists"]) == 3
    assert tw["top_artists"][0]["name"] == "A"
    assert tw["top_artists"][1]["name"] == "B"
    assert tw["top_artists"][2]["name"] == "C"


def test_api_home_includes_this_week(api_home_client):
    """GET /api/home response includes this_week key."""
    host = {"host": "localhost:8765"}
    resp = api_home_client.get("/api/home", headers=host)
    assert resp.status_code == 200
    data = resp.json()
    assert "this_week" in data
    assert "total_plays" in data["this_week"]
    # cover_path should not leak into API response
    if data["this_week"].get("top_artist"):
        assert "cover_path" not in data["this_week"]["top_artist"]
    if data["this_week"].get("most_replayed"):
        assert "cover_path" not in data["this_week"]["most_replayed"]


def test_home_stats_empty_includes_this_week(db):
    """home_stats returns this_week even with no data."""
    stats = db.home_stats()
    assert "this_week" in stats
    assert stats["this_week"]["total_plays"] == 0
    assert stats["this_week"]["top_artist"] is None
    assert stats["this_week"]["most_replayed"] is None
    assert isinstance(stats["this_week"]["genre_breakdown"], list)
    assert isinstance(stats["this_week"]["top_artists"], list)


def test_best_streak(db):
    """best_streak returns longest consecutive-day play run."""
    now = int(time.time())
    day = 86400
    # Seed: 5 consecutive days, gap, then 3 consecutive days
    for i in range(5):
        db.log_play_event("track.flac", artist="A", genre="Rock", played_at=now - (i * day))
    for i in range(3):
        db.log_play_event("track.flac", artist="A", genre="Rock", played_at=now - ((i + 7) * day))
    db.commit()

    stats = db.home_stats()
    assert stats["best_streak"] == 5


def test_best_streak_empty(db):
    """best_streak is 0 when no play events exist."""
    stats = db.home_stats()
    assert stats["best_streak"] == 0


def test_completionist_albums(db):
    """completionist_albums counts albums with every track played."""
    now = int(time.time())
    # Album A: 3 tracks, all played
    for i in range(3):
        path = f"/music/albumA/track{i}.flac"
        db.record(path, status="tagged", artist="X", album="Album A", title=f"T{i}")
        db.log_play_event(path, artist="X", genre="Pop", played_at=now - i)
    # Album B: 3 tracks, only 1 played
    for i in range(3):
        path = f"/music/albumB/track{i}.flac"
        db.record(path, status="tagged", artist="X", album="Album B", title=f"T{i}")
    db.log_play_event("/music/albumB/track0.flac", artist="X", genre="Pop", played_at=now)
    # Album C: 2 tracks, both played
    for i in range(2):
        path = f"/music/albumC/track{i}.flac"
        db.record(path, status="tagged", artist="Y", album="Album C", title=f"T{i}")
        db.log_play_event(path, artist="Y", genre="Jazz", played_at=now - i)
    db.commit()

    stats = db.home_stats()
    assert stats["completionist_albums"]["complete"] == 2  # Album A and C
    assert stats["completionist_albums"]["total"] >= 3


def test_recent_albums(db):
    """recent_albums returns 3 most recently scanned albums."""
    for i in range(5):
        db.record(f"/music/album{i}/t.flac", status="tagged", artist=f"A{i}", album=f"Album {i}", title="T")
    db.commit()

    stats = db.home_stats()
    assert len(stats["recent_albums"]) == 3
    # Most recent should be last inserted
    assert stats["recent_albums"][0]["album"] == "Album 4"


def test_home_stats_includes_card_inspect_fields(db):
    """home_stats includes best_streak, completionist_albums, recent_albums."""
    stats = db.home_stats()
    assert "best_streak" in stats
    assert isinstance(stats["best_streak"], int)
    assert "completionist_albums" in stats
    assert "complete" in stats["completionist_albums"]
    assert "total" in stats["completionist_albums"]
    assert "recent_albums" in stats
    assert isinstance(stats["recent_albums"], list)


def test_top_album_from_play_events(db):
    """top_album should be derived from play_events, not scanned.play_count."""
    now = int(time.time())
    db.record("a.flac", status="tagged", artist="Daft Punk", title="One More Time",
              album="Discovery", duration=320, genre="Electronic")
    db.record("b.flac", status="tagged", artist="Daft Punk", title="Around the World",
              album="Homework", duration=420, genre="Electronic")
    db.commit()

    for _ in range(10):
        db._conn.execute(
            "INSERT INTO play_events (path, artist, genre, duration, played_at) VALUES (?,?,?,?,?)",
            ("a.flac", "Daft Punk", "Electronic", 320, now - 3600),
        )
    for _ in range(3):
        db._conn.execute(
            "INSERT INTO play_events (path, artist, genre, duration, played_at) VALUES (?,?,?,?,?)",
            ("b.flac", "Daft Punk", "Electronic", 420, now - 3600),
        )
    db.commit()

    stats = db.home_stats()
    assert stats["top_album"]["album"] == "Discovery"
    assert stats["top_album"]["play_count"] == 10


def test_volume_available_cache_returns_cached_result_without_probing(monkeypatch):
    """Second call within TTL must not re-invoke _scan_directories.

    Regression guard for /home latency: a cold NAS probe takes seconds,
    and the Home render was blanking because a second navigate() fired
    while the first /home was still awaiting. Caching the probe means
    the second navigate never pays the cost.
    """
    import tidal_dl.gui.api.home as home_api

    monkeypatch.setattr(home_api, "_volume_cache", {"ts": 0.0, "ok": False})

    probes = {"n": 0}

    def fake_scan_directories():
        probes["n"] += 1
        from pathlib import Path
        return [Path("/virtual/music")]

    monkeypatch.setattr("tidal_dl.helper.library_index._scan_directories", fake_scan_directories)

    first = home_api._volume_available_cached()
    second = home_api._volume_available_cached()
    third = home_api._volume_available_cached()

    assert first is True
    assert second is True
    assert third is True
    assert probes["n"] == 1, "cache miss — probe ran more than once inside TTL"


def _seed_home_12k_library(db: LibraryDB, *, tracks: int = 11_974, albums: int = 1_565) -> None:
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


def test_api_home_first_payload_is_fast_on_12k_without_nas(api_home_client, tmp_path, monkeypatch):
    """First /api/home tiles must be sub-second on a 12k fixture without a NAS probe."""
    import tidal_dl.gui.api.home as home_api

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    _seed_home_12k_library(db)
    db.close()
    invalidate_library_db()

    def fail_nas_probe():
        raise AssertionError("first /api/home must not probe NAS Path.is_dir()/stat")

    monkeypatch.setattr("tidal_dl.helper.library_index._scan_directories", fail_nas_probe)
    monkeypatch.setattr(home_api, "_volume_available_cached", fail_nas_probe)

    host = {"host": "localhost:8765"}
    started = time.perf_counter()
    resp = api_home_client.get("/api/home", headers=host)
    elapsed_ms = (time.perf_counter() - started) * 1000

    assert resp.status_code == 200
    data = resp.json()
    assert data["track_count"] >= 11_974
    assert data["album_count"] >= 1_565
    assert "total_plays" in data
    assert "this_week" in data
    assert "weekly_activity" in data
    assert len(data["weekly_activity"]) == 7
    assert data.get("volume_available") is not False
    assert "completionist_albums" not in data
    assert "peak_hours" not in data
    assert "format_breakdown" not in data
    assert "best_streak" not in data
    assert "week_vs_last" not in data
    assert elapsed_ms < 1000


def test_volume_available_cache_expires_after_ttl(monkeypatch):
    """After TTL elapses, the next call re-probes and refreshes the cache."""
    import tidal_dl.gui.api.home as home_api

    monkeypatch.setattr(home_api, "_volume_cache", {"ts": 0.0, "ok": False})
    monkeypatch.setattr(home_api, "_VOLUME_CACHE_TTL_S", 0.05)

    probes = {"n": 0}

    def fake_scan_directories():
        probes["n"] += 1
        from pathlib import Path
        return [Path("/virtual/music")] if probes["n"] == 1 else []

    monkeypatch.setattr("tidal_dl.helper.library_index._scan_directories", fake_scan_directories)

    first = home_api._volume_available_cached()
    time.sleep(0.08)
    second = home_api._volume_available_cached()

    assert first is True
    assert second is False
    assert probes["n"] == 2


def test_increment_play_counts_a_mixed_nfc_nfd_stored_path(db):
    """A stored walk spelling mixing NFC and NFD segments still gets counted."""
    import unicodedata

    nfc_dir = unicodedata.normalize("NFC", "Beyonc\u00e9")
    nfd_file = unicodedata.normalize("NFD", "Canci\u00f3n.flac")
    mixed = f"/music/{nfc_dir}/{nfd_file}"
    assert mixed != unicodedata.normalize("NFC", mixed)
    assert mixed != unicodedata.normalize("NFD", mixed)
    db.record(mixed, status="tagged", artist="Example", title="Cancion")
    db.commit()

    db.increment_play(mixed)
    db.commit()
    assert db.get(mixed)["play_count"] == 1


_INSIGHTS_NOW = int(datetime.datetime(2026, 12, 15, 12, 0, tzinfo=datetime.UTC).timestamp())


def _local_date(ts: int) -> datetime.date:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).astimezone().date()


def _local_ts(days_ago: int, hour: int = 12, minute: int = 0) -> int:
    day = _local_date(_INSIGHTS_NOW) - datetime.timedelta(days=days_ago)
    return int(datetime.datetime.combine(day, datetime.time(hour, minute)).timestamp())


def _seed_artist_tracks(db, artist: str, count: int, *, album: str = "Album") -> None:
    for i in range(count):
        db.record(
            f"/music/{artist}/{album}/{i:02d}.flac",
            status="tagged",
            artist=artist,
            title=f"Song {i}",
            album=album,
            duration=180,
        )


def test_eras_card_needs_two_months_with_twenty_plays(db):
    """Your eras: top artist of each of the last 6 months, 2 months with 20 plays."""
    from tidal_dl.helper.library_db.insights import eras_card

    _seed_artist_tracks(db, "Artist One", 2)
    _seed_artist_tracks(db, "Artist Two", 2)
    db.commit()
    nov = _local_ts(35, 12)
    oct_ = _local_ts(65, 12)
    dec = _local_ts(5, 12)
    for _ in range(20):
        db.log_play_event("x.flac", artist="Artist One", played_at=nov)
    for _ in range(19):
        db.log_play_event("x.flac", artist="Artist Three", played_at=oct_)
    db.commit()

    assert eras_card(db, _INSIGHTS_NOW) is None

    for _ in range(20):
        db.log_play_event("x.flac", artist="Artist Two", played_at=dec)
    db.commit()

    card = eras_card(db, _INSIGHTS_NOW)
    assert card["id"] == "your_eras"
    assert card["title"] == "Your eras"
    assert card["headline"] == "You moved from Artist One to Artist Two"
    assert "Nov '26 Artist One" in card["body"]
    assert "Dec '26 Artist Two" in card["body"]
    assert "Artist Three" not in card["body"]
    assert card["action"]["label"] == "Play Artist Two"
    assert all(t["artist"] == "Artist Two" for t in card["action"]["tracks"])
    assert card["chart"][-1] == {"label": "Dec '26", "value": 20}

    # A, B, A is not "Still A"; the full artist sequence decides the wording.
    db._conn.execute("DELETE FROM play_events")
    for _ in range(20):
        db.log_play_event("x.flac", artist="Artist One", played_at=oct_)
        db.log_play_event("x.flac", artist="Artist Two", played_at=nov)
        db.log_play_event("x.flac", artist="Artist One", played_at=dec)
    db.commit()
    assert eras_card(db, _INSIGHTS_NOW)["headline"] == "You came back to Artist One"

    db._conn.execute("DELETE FROM play_events")
    for _ in range(20):
        db.log_play_event("x.flac", artist="Artist One", played_at=oct_)
        db.log_play_event("x.flac", artist="Artist One", played_at=nov)
        db.log_play_event("x.flac", artist="Artist One", played_at=dec)
    db.commit()
    assert eras_card(db, _INSIGHTS_NOW)["headline"] == "Still Artist One, month after month"


def test_clock_card_finds_busiest_six_hours(db):
    """Your clock: busiest 6 hours in a row, wording by middle, around-the-clock under 40%."""
    from tidal_dl.helper.library_db.insights import clock_card

    db.record("/music/clock.flac", status="tagged", artist="A", title="Song", duration=180)
    db.commit()
    for _ in range(25):
        db.log_play_event("/music/clock.flac", artist="A", played_at=_local_ts(5, 10))
    for _ in range(25):
        db.log_play_event("/music/clock.flac", artist="A", played_at=_local_ts(6, 15))
    for _ in range(10):
        db.log_play_event("/music/clock.flac", artist="A", played_at=_local_ts(7, 20))
    db.commit()

    card = clock_card(db, _INSIGHTS_NOW)
    assert card["id"] == "your_clock"
    assert card["headline"] == "You are a midday listener"
    assert card["body"] == "83% of your plays start between 10 am and 4 pm. 10 am is your peak hour."
    assert card["action"]["label"] == "Play your midday mix"
    assert [t["path"] for t in card["action"]["tracks"]] == ["/music/clock.flac"]
    assert len(card["chart"]) == 24
    assert card["chart"][10] == {"label": "10 am", "value": 25}

    db._conn.execute("DELETE FROM play_events")
    for hour in range(24):
        for _ in range(3):
            db.log_play_event("/music/clock.flac", artist="A", played_at=_local_ts(5, hour))
    db.commit()

    spread = clock_card(db, _INSIGHTS_NOW)
    assert spread["headline"] == "You listen around the clock"


def test_never_played_card_rotates_owned_unplayed_artists(db):
    """Never played: owned artist with no recorded plays, matched inside combined names."""
    from tidal_dl.helper.library_db.insights import never_played_card

    _seed_artist_tracks(db, "Artist Two", 12)
    _seed_artist_tracks(db, "Artist Three", 11)
    _seed_artist_tracks(db, "Artist One", 10)
    _seed_artist_tracks(db, "Artist Four", 15)
    _seed_artist_tracks(db, "Played Artist", 20)
    _seed_artist_tracks(db, "Combo Artist, Partner Artist", 14)
    for small in ("Small One", "Small Two", "Small Three"):
        _seed_artist_tracks(db, small, 3)
    db.commit()
    # Combined play names mark every named artist played, on either side; the
    # start date must not hide them.
    db.log_play_event("x.flac", artist="Played Artist, Artist Four", played_at=_local_ts(200))
    db.log_play_event("x.flac", artist="Combo Artist", played_at=_local_ts(200))
    db.set_meta("insights_since", "2099-01-01")
    db.commit()

    counts = {"Artist Two": 12, "Artist Three": 11, "Artist One": 10}
    pool = list(counts)
    for offset in range(7):
        card = never_played_card(db, _INSIGHTS_NOW + offset * 86400)
        start = _local_date(_INSIGHTS_NOW + offset * 86400).toordinal() % len(pool)
        ordered = pool[start:] + pool[:start]
        assert card["id"] == "never_played"
        assert card["headline"] == f"{counts[ordered[0]]} tracks by {ordered[0]}, zero plays"
        assert f"{ordered[1]}, " in card["body"]
        assert card["action"]["label"] == f"Play {ordered[0]}"
        assert len(card["action"]["tracks"]) >= 10
        assert all(t["artist"] == ordered[0] for t in card["action"]["tracks"])
        for hidden in ("Played Artist", "Artist Four", "Combo Artist", "Partner Artist", "Small"):
            assert hidden not in card["headline"] + card["body"]

    db._conn.execute("DELETE FROM scanned WHERE artist IN ('Artist Two', 'Artist Three', 'Artist One')")
    db.commit()
    assert never_played_card(db, _INSIGHTS_NOW) is None


def test_on_repeat_card_finds_most_played_song_in_one_day(db):
    """On repeat: most plays of one song in one day, last 90 days first then all plays."""
    from tidal_dl.helper.library_db.insights import on_repeat_card

    db.record("/music/recent.flac", status="tagged", artist="A", title="Recent Song", duration=180)
    db.record("/music/old.flac", status="tagged", artist="B", title="Old Song", duration=180)
    db.commit()
    for _ in range(5):
        db.log_play_event("/music/recent.flac", artist="A", played_at=_local_ts(10, 12))
    for _ in range(10):
        db.log_play_event("/music/old.flac", artist="B", played_at=_local_ts(200, 12))
    db.commit()

    card = on_repeat_card(db, _INSIGHTS_NOW)
    assert card["id"] == "on_repeat"
    assert card["headline"] == "Recent Song — 5 plays in one day"
    assert card["action"]["label"] == "Play Recent Song"
    assert [t["path"] for t in card["action"]["tracks"]] == ["/music/recent.flac"]

    db._conn.execute("DELETE FROM play_events WHERE path = '/music/recent.flac'")
    for _ in range(4):
        db.log_play_event("/music/recent.flac", artist="A", played_at=_local_ts(10, 12))
    db.commit()

    fallback = on_repeat_card(db, _INSIGHTS_NOW)
    assert fallback["headline"] == "Old Song — 10 plays in one day"

    # An unreadable scanned row does not sink the card; it falls back to the stored title and Tidal id.
    db.record("/music/broken.flac", status="unreadable", artist="C", title="Broken Title", duration=180)
    db.commit()
    for _ in range(5):
        db.log_play_event(
            "/music/broken.flac", artist="C", title="Stream Fallback", tidal_id=4242,
            played_at=_local_ts(3, 12),
        )
    db.commit()

    tidal = on_repeat_card(db, _INSIGHTS_NOW)
    assert tidal["headline"] == "Stream Fallback — 5 plays in one day"
    assert tidal["action"]["label"] == "Play Stream Fallback"
    assert tidal["action"]["tracks"] == [{
        "id": 4242,
        "name": "Stream Fallback",
        "artist": "C",
        "album": None,
        "is_local": False,
        "playable": False,
    }]


def test_new_to_you_card_lists_artists_first_heard_in_last_90_days(db):
    """New to you: artists first heard in the last 90 days, after 30 days of history before that window."""
    from tidal_dl.helper.library_db.insights import new_to_you_card

    for artist in ("Fresh One", "Fresh Two", "Fresh Three"):
        _seed_artist_tracks(db, artist, 2)
    db.commit()
    db.log_play_event("x.flac", artist="Old Timer", played_at=_local_ts(200))
    db.log_play_event("x.flac", artist="Fresh One", played_at=_local_ts(60))
    db.log_play_event("x.flac", artist="Fresh Two", played_at=_local_ts(30))
    db.commit()

    assert new_to_you_card(db, _INSIGHTS_NOW) is None

    db.log_play_event("x.flac", artist="Fresh Three", played_at=_local_ts(5))
    db.commit()

    card = new_to_you_card(db, _INSIGHTS_NOW)
    assert card["id"] == "new_to_you"
    assert card["headline"] == "3 artists are new to you"
    assert "Fresh Three" in card["body"]
    assert card["action"]["label"] == "Play Fresh Three"
    assert all(t["artist"] == "Fresh Three" for t in card["action"]["tracks"])

    db._conn.execute("DELETE FROM play_events WHERE artist != 'Fresh Three'")
    for artist in ("Fresh One", "Fresh Two"):
        db.log_play_event("x.flac", artist=artist, played_at=_local_ts(5))
    db.commit()
    assert new_to_you_card(db, _INSIGHTS_NOW) is None

    # 40 days of history is not 30 days of history before the 90-day window.
    db._conn.execute("DELETE FROM play_events")
    for artist, days in (("Fresh One", 35), ("Fresh Two", 20), ("Fresh Three", 5)):
        db.log_play_event("x.flac", artist=artist, played_at=_local_ts(days))
    db.commit()
    assert new_to_you_card(db, _INSIGHTS_NOW) is None


def test_insight_cards_empty_history_returns_no_cards(db):
    """Empty history leaves every card out."""
    from tidal_dl.helper.library_db.insights import insight_cards

    assert insight_cards(db) == []


def test_api_home_insights_returns_cards(api_home_client, tmp_path):
    """GET /api/home/insights returns {"cards": [...]} with ready-to-show cards."""
    db = LibraryDB(tmp_path / "library.db")
    db.open()
    db.record("/music/clock.flac", status="tagged", artist="A", title="Song", duration=180)
    for i in range(50):
        db.log_play_event(
            "/music/clock.flac", artist="A",
            played_at=_local_ts(10 + (i % 3), 10),
        )
    db.commit()
    db.close()

    resp = api_home_client.get("/api/home/insights", headers={"host": "localhost:8765"})
    assert resp.status_code == 200
    cards = resp.json()["cards"]
    assert "your_clock" in [card["id"] for card in cards]
    assert len(cards) <= 5
    for card in cards:
        assert {"id", "title", "headline", "body", "action"} <= set(card)
        assert "label" in card["action"]
        assert isinstance(card["action"]["tracks"], list)
