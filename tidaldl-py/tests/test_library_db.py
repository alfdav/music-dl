"""Tests for LibraryDB — CRUD, pagination, dedup, migration, pragmas."""
import sqlite3
import threading

import pytest

from tidal_dl.helper.library_db import LibraryDB


@pytest.fixture
def db(tmp_path):
    d = LibraryDB(tmp_path / "test.db")
    d.open()
    yield d
    d.close()


class TestPragmas:
    def test_wal_mode_enabled(self, db):
        mode = db._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode == "wal"

    def test_busy_timeout_set(self, db):
        timeout = db._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert timeout == 5000

    def test_open_quarantines_corrupt_db_and_recreates_schema(self, tmp_path):
        db_path = tmp_path / "test.db"
        db_path.write_text("not sqlite", encoding="utf-8")

        recovered = LibraryDB(db_path)
        recovered.open()
        try:
            tables = {
                row[0]
                for row in recovered._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            recovered.close()

        assert "scanned" in tables
        assert "download_jobs" in tables
        assert list(tmp_path.glob("test.db.corrupt-*"))

    def test_open_migrates_legacy_scanned_schema_missing_isrc(self, tmp_path):
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE scanned (path TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO scanned (path, status) VALUES (?, ?)",
            ("/music/old.flac", "tagged"),
        )
        conn.commit()
        conn.close()

        migrated = LibraryDB(db_path)
        migrated.open()
        try:
            cols = {
                row["name"]
                for row in migrated._conn.execute("PRAGMA table_info(scanned)")
            }
            row = migrated.get("/music/old.flac")
        finally:
            migrated.close()

        assert {
            "isrc", "artist", "title", "scanned_at", "art_available",
            "album_artist", "release_date", "track_number", "track_total",
            "disc_number", "disc_total", "musicbrainz_release_id",
            "musicbrainz_release_group_id", "provider_namespace",
            "provider_album_id", "barcode", "release_id",
            "file_size", "file_mtime", "file_inode", "file_device", "missing_since",
        } <= cols
        assert row is not None
        assert row["status"] == "tagged"

    def test_current_schema_reopens_while_writer_holds_lock(self, tmp_path):
        db_path = tmp_path / "test.db"
        db = LibraryDB(db_path)
        db.open()
        try:
            assert db._conn is not None
            db._conn.execute(f"PRAGMA user_version = {LibraryDB._SCHEMA_VERSION}")
            db.commit()
        finally:
            db.close()

        writer_ready = threading.Event()
        release_writer = threading.Event()

        def hold_writer() -> None:
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                writer_ready.set()
                assert release_writer.wait(timeout=10)
            finally:
                conn.rollback()
                conn.close()

        writer = threading.Thread(target=hold_writer)
        writer.start()
        assert writer_ready.wait(timeout=5)
        try:
            reopened = LibraryDB(db_path)
            reopened.open()
            reopened.close()
        finally:
            release_writer.set()
            writer.join(timeout=5)


class TestCRUD:
    def test_record_and_get(self, db):
        db.record("/music/track.flac", status="tagged", artist="Daft Punk",
                  title="One More Time", album="Discovery", duration=320,
                  quality="44100Hz/16bit", fmt="FLAC", codec="flac",
                  metadata_complete=True, genre="Electronic")
        db.commit()
        row = db.get("/music/track.flac")
        assert row is not None
        assert row["artist"] == "Daft Punk"
        assert row["format"] == "FLAC"
        assert row["quality"] == "44100Hz/16bit"
        assert row["codec"] == "flac"
        assert row["metadata_complete"] == 1

    def test_record_persists_release_metadata(self, db):
        db.record(
            "/music/track.flac",
            status="tagged",
            artist="Marcos Witt",
            title="Song",
            album="25 Concierto Conmemorativo",
            album_artist="Marcos Witt",
            release_date="2011-03-15",
            track_number=4,
            track_total=30,
            disc_number=1,
            disc_total=2,
            musicbrainz_release_id="mb-release",
            musicbrainz_release_group_id="mb-group",
            provider_namespace="tidal",
            provider_album_id="12345",
            barcode="0081000000000",
        )
        db.commit()

        row = db.get("/music/track.flac")

        assert row is not None
        assert {key: row[key] for key in (
            "album_artist", "release_date", "track_number", "track_total",
            "disc_number", "disc_total", "musicbrainz_release_id",
            "musicbrainz_release_group_id", "provider_namespace",
            "provider_album_id", "barcode",
        )} == {
            "album_artist": "Marcos Witt",
            "release_date": "2011-03-15",
            "track_number": 4,
            "track_total": 30,
            "disc_number": 1,
            "disc_total": 2,
            "musicbrainz_release_id": "mb-release",
            "musicbrainz_release_group_id": "mb-group",
            "provider_namespace": "tidal",
            "provider_album_id": "12345",
            "barcode": "0081000000000",
        }

    def test_album_without_release_metadata_remains_browsable(self, db):
        db.record(
            "/music/legacy.flac",
            status="tagged",
            artist="Legacy Artist",
            title="Legacy Song",
            album="Legacy Album",
        )
        db.commit()

        assert db.all_albums()[0]["album"] == "Legacy Album"

    def test_get_nonexistent_returns_none(self, db):
        assert db.get("/nonexistent.flac") is None

    def test_record_upsert(self, db):
        db.record("/a.flac", status="tagged", artist="A")
        db.commit()
        db.record("/a.flac", status="tagged", artist="B")
        db.commit()
        assert db.get("/a.flac")["artist"] == "B"

    def test_record_persists_art_availability_without_erasing_known_value(self, db):
        db.record("/a.flac", status="tagged", art_available=True)
        db.commit()
        db.record("/a.flac", status="tagged")
        db.commit()

        assert db.get("/a.flac")["art_available"] == 1

    def test_remove(self, db):
        db.record("/a.flac", status="tagged")
        db.commit()
        db.remove("/a.flac")
        db.commit()
        assert db.get("/a.flac") is None

    def test_is_known(self, db):
        assert not db.is_known("/a.flac")
        db.record("/a.flac", status="tagged")
        db.commit()
        assert db.is_known("/a.flac")

    def test_known_paths(self, db):
        db.record("/a.flac", status="tagged")
        db.record("/b.flac", status="unreadable")
        db.commit()
        assert db.known_paths() == {"/a.flac", "/b.flac"}


class TestPreserveMetadataConflicts:
    def test_unknown_placeholders_never_replace_known_metadata(self, db):
        db.record(
            "/music/known.flac",
            status="tagged",
            artist="Real Artist",
            title="Real Title",
            album="Real Album",
            isrc="USABC1234567",
        )
        db.commit()

        db.record(
            "/music/known.flac",
            status="no_tags",
            artist="Unknown Artist",
            title="Unknown Title",
            album="Unknown Album",
            isrc="",
            preserve_metadata=True,
        )
        db.commit()

        row = db.get("/music/known.flac")
        assert row is not None
        assert {
            "artist": row["artist"],
            "title": row["title"],
            "album": row["album"],
            "isrc": row["isrc"],
        } == {
            "artist": "Real Artist",
            "title": "Real Title",
            "album": "Real Album",
            "isrc": "USABC1234567",
        }

    def test_null_incoming_metadata_never_replaces_known_values(self, db):
        db.record(
            "/music/known.flac",
            status="tagged",
            artist="Real Artist",
            title="Real Title",
            album="Real Album",
            isrc="USABC1234567",
        )
        db.commit()

        db.record("/music/known.flac", status="error", preserve_metadata=True)
        db.commit()

        row = db.get("/music/known.flac")
        assert row is not None
        assert (row["artist"], row["title"], row["album"], row["isrc"]) == (
            "Real Artist",
            "Real Title",
            "Real Album",
            "USABC1234567",
        )

    def test_genuinely_new_metadata_replaces_known_values(self, db):
        db.record(
            "/music/known.flac",
            status="tagged",
            artist="Real Artist",
            title="Real Title",
            album="Real Album",
            isrc="USABC1234567",
        )
        db.commit()

        db.record(
            "/music/known.flac",
            status="tagged",
            artist="Better Artist",
            title="Better Title",
            album="Better Album",
            isrc="USABC7654321",
            preserve_metadata=True,
        )
        db.commit()

        row = db.get("/music/known.flac")
        assert row is not None
        assert (row["artist"], row["title"], row["album"], row["isrc"]) == (
            "Better Artist",
            "Better Title",
            "Better Album",
            "USABC7654321",
        )

    def test_fills_blank_metadata_with_new_values(self, db):
        db.record("/music/known.flac", status="no_tags")
        db.commit()

        db.record(
            "/music/known.flac",
            status="tagged",
            artist="Real Artist",
            title="Real Title",
            album="Real Album",
            preserve_metadata=True,
        )
        db.commit()

        row = db.get("/music/known.flac")
        assert row is not None
        assert (row["artist"], row["title"], row["album"]) == (
            "Real Artist",
            "Real Title",
            "Real Album",
        )


class TestDigestInvalidation:
    def _record_digest(self, db, path, **overrides):
        fields = {
            "status": "tagged",
            "artist": "Artist",
            "title": "Title",
            "album": "Album",
            "audio_digest": "digest-v1",
            "audio_digest_kind": "stream_blake2b",
            "file_size": 100,
            "file_mtime": 1000,
        }
        fields.update(overrides)
        db.record(path, **fields)
        db.commit()
        return db.get(path)

    def test_unchanged_stat_keeps_digests(self, db):
        row = self._record_digest(db, "/music/a.flac")

        db.record("/music/a.flac", status="tagged", file_size=100, file_mtime=1000)
        db.commit()

        row = db.get("/music/a.flac")
        assert row is not None
        assert (row["audio_digest"], row["audio_digest_kind"]) == (
            "digest-v1",
            "stream_blake2b",
        )

    def test_changed_file_size_clears_digests(self, db):
        self._record_digest(db, "/music/a.flac")

        db.record("/music/a.flac", status="tagged", file_size=200, file_mtime=1000)
        db.commit()

        row = db.get("/music/a.flac")
        assert row is not None
        assert row["file_size"] == 200
        assert row["audio_digest"] is None
        assert row["audio_digest_kind"] is None
        assert row["stream_audio_digest"] is None

    def test_changed_file_mtime_clears_digests(self, db):
        self._record_digest(db, "/music/a.flac")

        db.record("/music/a.flac", status="tagged", file_size=100, file_mtime=2000)
        db.commit()

        row = db.get("/music/a.flac")
        assert row is not None
        assert row["file_mtime"] == 2000
        assert row["audio_digest"] is None
        assert row["audio_digest_kind"] is None
        assert row["stream_audio_digest"] is None

    def test_stream_only_digest_is_cleared_on_stat_change(self, db):
        self._record_digest(
            db,
            "/music/a.flac",
            audio_digest="flac-md5",
            audio_digest_kind="flac_md5",
        )
        assert db.set_stream_blake2b(
            "/music/a.flac", "stream-blake2b", file_size=100, file_mtime=1000
        )
        db.commit()
        assert db.get("/music/a.flac")["stream_audio_digest"] == "stream-blake2b"

        db.record("/music/a.flac", status="tagged", file_size=300, file_mtime=1000)
        db.commit()

        row = db.get("/music/a.flac")
        assert row is not None
        assert row["audio_digest"] is None
        assert row["audio_digest_kind"] is None
        assert row["stream_audio_digest"] is None

    def test_stream_digest_survives_unchanged_stat(self, db):
        self._record_digest(
            db,
            "/music/a.flac",
            audio_digest="flac-md5",
            audio_digest_kind="flac_md5",
        )
        assert db.set_stream_blake2b(
            "/music/a.flac", "stream-blake2b", file_size=100, file_mtime=1000
        )
        db.commit()

        db.record("/music/a.flac", status="tagged", file_size=100, file_mtime=1000)
        db.commit()

        row = db.get("/music/a.flac")
        assert row is not None
        assert (row["audio_digest"], row["audio_digest_kind"]) == (
            "flac-md5",
            "flac_md5",
        )
        assert row["stream_audio_digest"] == "stream-blake2b"


class TestUnknownLastSorting:
    def _seed(self, db):
        db.record("/music/1.flac", status="tagged", artist="Zebra",
                  title="One", album="Zebra Album")
        db.record("/music/2.flac", status="tagged", artist="apple",
                  title="Two", album="apple Album")
        db.record("/music/3.flac", status="tagged", artist="Unknown Artist",
                  title="Three", album="Unknown Album")
        db.record("/music/4.flac", status="tagged", artist="Mango",
                  title="Four", album="Mango Album")
        db.commit()

    def test_artists_page_puts_unknown_artist_last(self, db):
        self._seed(db)

        rows, total = db.artists_page(limit=50, offset=0)

        assert total == 4
        assert [row["artist"] for row in rows] == [
            "apple",
            "Mango",
            "Zebra",
            "Unknown Artist",
        ]

    def test_all_albums_puts_unknown_album_last(self, db):
        self._seed(db)

        albums = [row["album"] for row in db.all_albums()]

        assert albums == ["apple Album", "Mango Album", "Zebra Album", "Unknown Album"]

    def test_albums_by_artist_puts_unknown_album_last(self, db):
        db.record("/music/a/1.flac", status="tagged", artist="Artist",
                  title="One", album="Zebra Album")
        db.record("/music/a/2.flac", status="tagged", artist="Artist",
                  title="Two", album="Unknown Album")
        db.record("/music/a/3.flac", status="tagged", artist="Artist",
                  title="Three", album="apple Album")
        db.commit()

        albums = [row["album"] for row in db.albums_by_artist("Artist")]

        assert albums == ["apple Album", "Zebra Album", "Unknown Album"]

    def test_unknown_last_order_is_deterministic_across_case_ties(self, db):
        for index, album in enumerate(("beta", "Beta", "alpha", "Alpha")):
            db.record(f"/music/c/{index}.flac", status="tagged", artist="Artist",
                      title=f"Track {index}", album=album)
        db.commit()

        first = [row["album"] for row in db.all_albums()]
        second = [row["album"] for row in db.all_albums()]

        assert first == second
        # NOCASE groups case variants; the exact-name tie-break is stable.
        assert first[:2] == ["Alpha", "alpha"]
        assert first[2:] == ["Beta", "beta"]


class TestRecentPlays:
    def test_recent_plays_returns_latest_unique_scanned_tracks(self, db):
        db.record("/music/a.flac", status="tagged", artist="A", title="Alpha", album="One", duration=180, quality="LOSSLESS", fmt="FLAC")
        db.record("/music/b.flac", status="tagged", artist="B", title="Beta", album="Two", duration=240, quality="HI_RES", fmt="FLAC")
        db.log_play_event("/music/a.flac", artist="A", duration=180, played_at=100)
        db.log_play_event("/music/b.flac", artist="B", duration=240, played_at=200)
        db.log_play_event("/music/a.flac", artist="A", duration=180, played_at=300)
        db.commit()

        recent = db.recent_plays(limit=10)

        assert [track["path"] for track in recent] == ["/music/a.flac", "/music/b.flac"]
        assert recent[0]["played_at"] == 300
        assert recent[0]["name"] == "Alpha"
        assert recent[0]["is_local"] is True

    def test_recent_plays_skips_events_without_scanned_track(self, db):
        db.record("/music/a.flac", status="tagged", artist="A", title="Alpha")
        db.log_play_event("/music/missing.flac", artist="Ghost", played_at=500)
        db.log_play_event("/music/a.flac", artist="A", played_at=400)
        db.commit()

        recent = db.recent_plays(limit=10)

        assert [track["path"] for track in recent] == ["/music/a.flac"]

    def test_recent_plays_hides_missing_since_rows(self, db):
        db.record("/music/a.flac", status="tagged", artist="A", title="Alpha")
        db.record("/music/gone.flac", status="tagged", artist="B", title="Gone")
        db.log_play_event("/music/a.flac", artist="A", played_at=400)
        db.log_play_event("/music/gone.flac", artist="B", played_at=500)
        db.mark_missing("/music/gone.flac", since=600)
        db.commit()

        recent = db.recent_plays(limit=10)

        assert [track["path"] for track in recent] == ["/music/a.flac"]


class TestPagination:
    def _seed(self, db, n=10):
        for i in range(n):
            db.record(f"/track_{i:02d}.flac", status="tagged",
                      artist=f"Artist {i % 3}", title=f"Track {i}",
                      album=f"Album {i % 2}", duration=200 + i)
        db.commit()

    def test_tracks_page_limit_offset(self, db):
        self._seed(db)
        rows, total = db.tracks_page(limit=3, offset=0)
        assert len(rows) == 3
        assert total == 10

    def test_tracks_page_search(self, db):
        self._seed(db)
        rows, total = db.tracks_page(query="Track 5", limit=50, offset=0)
        assert total == 1
        assert rows[0]["title"] == "Track 5"

    def test_tracks_page_search_folds_accents(self, db):
        remastered = (
            "/music/Mateo Rios/"
            "Clásicos de la Comarca 30 Años (Remastered & Expanded)/"
            "La brisa fría (Remastered 30 años).flac"
        )
        db.record(
            remastered,
            status="tagged",
            artist="Mateo Rios",
            title="La brisa fría (Remastered 30 años)",
            album="Clásicos de la Comarca 30 Años (Remastered & Expanded)",
            quality="44100Hz/24bit",
            fmt="FLAC",
            codec="flac",
        )
        db.record(
            "/music/Mateo Rios/Clasicos de la Comarca/Mateo Rios - La Brisa Fria.flac",
            status="tagged",
            artist="Mateo Rios",
            title="La Brisa Fria",
            album="Clasicos de la Comarca",
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
        )
        db.commit()

        for query in ("Fria", "brisa fria"):
            rows, total = db.tracks_page(query=query, limit=50, offset=0)
            titles = [row["title"] for row in rows]
            assert total == 2, query
            assert "La brisa fría (Remastered 30 años)" in titles, query

    def test_artists_page(self, db):
        self._seed(db)
        _rows, total = db.artists_page(limit=50, offset=0)
        assert total == 3  # Artist 0, 1, 2

    def test_all_albums(self, db):
        self._seed(db)
        albums = db.all_albums()
        assert len(albums) == 2  # Album 0, Album 1


class TestAlbumDedup:
    def test_album_tracks_dedup_by_title(self, db):
        """Two copies of same title — keep shortest path."""
        db.record("/short/a.flac", status="tagged", artist="X", title="Song", album="Alb")
        db.record("/very/long/path/a.flac", status="tagged", artist="X", title="Song", album="Alb")
        db.commit()
        tracks = db.album_tracks("X", "Alb")
        assert len(tracks) == 1
        assert tracks[0]["path"] == "/short/a.flac"

    def test_album_tracks_dedup_ignores_title_casing_and_prefers_higher_quality(self, db):
        db.record(
            "/short/old.flac",
            status="tagged",
            artist="X",
            title="Purpose For Pain",
            album="Alb",
            quality="44100Hz/16bit",
            fmt="FLAC",
            codec="flac",
        )
        db.record(
            "/very/long/path/new.flac",
            status="tagged",
            artist="X",
            title="Purpose for Pain",
            album="Alb",
            quality="96000Hz/24bit",
            fmt="FLAC",
            codec="flac",
        )
        db.commit()

        tracks = db.album_tracks("X", "Alb")

        assert len(tracks) == 1
        assert tracks[0]["path"] == "/very/long/path/new.flac"

    def test_album_tracks_use_codec_to_distinguish_m4a_quality(self, db):
        for path, codec in (("/music/aac.m4a", "aac"), ("/music/alac.m4a", "alac")):
            db.record(
                path,
                status="tagged",
                artist="X",
                title="Same Song",
                album="Alb",
                quality="44100Hz/16bit",
                fmt="M4A",
                codec=codec,
            )
        db.commit()

        tracks = db.album_tracks("X", "Alb")

        assert [track["path"] for track in tracks] == ["/music/alac.m4a"]


class TestDownloadHistory:
    def test_record_and_retrieve(self, db):
        db.record_download(track_id=123, name="Track", status="done",
                           artist="A", album="B", started_at=1.0, finished_at=2.0)
        db.commit()
        history = db.download_history(limit=10)
        assert len(history) == 1
        assert history[0]["track_id"] == 123
        assert history[0]["status"] == "done"

    def test_clear_history(self, db):
        db.record_download(track_id=1, name="T1", status="done")
        db.record_download(track_id=2, name="T2", status="error")
        db.commit()
        cleared = db.clear_download_history(status="error")
        assert cleared == 1
        assert len(db.download_history()) == 1


class TestDownloadJobs:
    def test_download_jobs_table_created(self, db):
        assert db._conn is not None
        tables = {
            row["name"]
            for row in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "download_jobs" in tables

        indexes = {
            row["name"]
            for row in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert "idx_download_jobs_status_created" in indexes
        assert "idx_download_jobs_track_id" in indexes

    def test_download_job_crud_and_claim_oldest(self, db):
        first = db.create_download_job_if_not_active(
            kind="download", track_id=10, name="First"
        )
        second = db.create_download_job_if_not_active(
            kind="upgrade",
            track_id=11,
            name="Second",
            old_path="/tmp/old.flac",
        )

        claimed = db.claim_next_download_job()

        assert claimed is not None
        assert claimed["id"] == first
        assert claimed["status"] == "running"
        assert claimed["track_id"] == 10

        remaining = db.get_download_job(second)
        assert remaining["status"] == "queued"

    def test_claim_download_job_can_filter_by_kind(self, db):
        upgrade = db.create_download_job_if_not_active(
            kind="upgrade",
            track_id=11,
            name="Upgrade",
            old_path="/tmp/old.flac",
        )
        download = db.create_download_job_if_not_active(
            kind="download", track_id=12, name="Download"
        )

        claimed = db.claim_next_download_job(kind="download")

        assert claimed is not None
        assert claimed["id"] == download
        assert db.get_download_job(upgrade)["status"] == "queued"

    def test_download_job_recovery_marks_active_jobs_interrupted(self, db):
        queued = db.create_download_job_if_not_active(kind="download", track_id=1)
        running = db.create_download_job_if_not_active(kind="download", track_id=2)
        retrying = db.create_download_job_if_not_active(kind="download", track_id=3)
        indexing = db.create_download_job_if_not_active(kind="download", track_id=6)
        done = db.create_download_job_if_not_active(kind="download", track_id=5)

        db.update_download_job(running, status="running")
        db.update_download_job(retrying, status="retrying")
        db.update_download_job(indexing, status="indexing")
        db.update_download_job(done, status="done")
        db.recover_download_jobs()

        assert db.get_download_job(queued)["status"] == "queued"
        assert db.get_download_job(running)["status"] == "interrupted"
        assert db.get_download_job(retrying)["status"] == "interrupted"
        assert db.get_download_job(indexing)["status"] == "interrupted"
        assert db.get_download_job(done)["status"] == "done"


class TestFavorites:
    def test_add_and_check(self, db):
        db.add_favorite(path="/a.flac", artist="X", title="Y")
        db.commit()
        assert db.is_favorite(path="/a.flac")
        assert "/a.flac" in db.favorite_paths()

    def test_remove_favorite(self, db):
        db.add_favorite(path="/a.flac", artist="X", title="Y")
        db.commit()
        db.remove_favorite(path="/a.flac")
        db.commit()
        assert not db.is_favorite(path="/a.flac")

    def test_duplicate_add_is_noop(self, db):
        db.add_favorite(path="/a.flac", artist="X", title="Y")
        db.commit()
        db.add_favorite(path="/a.flac", artist="X", title="Y")
        db.commit()
        assert len(db.all_favorites()) == 1


class TestRecentAlbums:
    def _record_recent_album(
        self,
        db,
        *,
        track_id,
        artist,
        album,
        finished_at,
        title="Track 01",
    ):
        slug = f"{artist}-{album}".replace(" ", "_")
        db.record(
            f"/music/{slug}/01.flac",
            status="tagged",
            artist=artist,
            album=album,
            title=title,
        )
        db.record_download(
            track_id=track_id,
            name=title,
            artist=artist,
            album=album,
            status="done",
            finished_at=finished_at,
        )

    def test_same_recent_timestamp_uses_case_insensitive_artist_album_tiebreakers(self, db):
        self._record_recent_album(
            db,
            track_id=1,
            artist="Same Artist",
            album="apple",
            finished_at=2000.0,
        )
        self._record_recent_album(
            db,
            track_id=2,
            artist="Same Artist",
            album="Banana",
            finished_at=2000.0,
        )
        db.commit()

        rows, total = db.recent_albums_page(limit=12, offset=0)

        assert total == 2
        assert [(row["artist"], row["album"]) for row in rows] == [
            ("Same Artist", "apple"),
            ("Same Artist", "Banana"),
        ]

    def test_limit_offset_pages_follow_stable_recent_album_order(self, db):
        self._record_recent_album(
            db,
            track_id=1,
            artist="charlie artist",
            album="Gamma",
            finished_at=2000.0,
        )
        self._record_recent_album(
            db,
            track_id=2,
            artist="Bravo Artist",
            album="Beta",
            finished_at=2000.0,
        )
        self._record_recent_album(
            db,
            track_id=3,
            artist="alpha artist",
            album="Alpha",
            finished_at=2000.0,
        )
        self._record_recent_album(
            db,
            track_id=4,
            artist="Delta Artist",
            album="Delta",
            finished_at=2000.0,
        )
        db.commit()

        page_one, total = db.recent_albums_page(limit=2, offset=0)
        page_two, total_page_two = db.recent_albums_page(limit=2, offset=2)

        assert total == 4
        assert total_page_two == 4
        assert [(row["artist"], row["album"]) for row in page_one] == [
            ("alpha artist", "Alpha"),
            ("Bravo Artist", "Beta"),
        ]
        assert [(row["artist"], row["album"]) for row in page_two] == [
            ("charlie artist", "Gamma"),
            ("Delta Artist", "Delta"),
        ]

    def test_download_timestamp_wins_over_scan_timestamp(self, db):
        db.record(
            "/music/discovery/01.flac",
            status="tagged",
            artist="Daft Punk",
            album="Discovery",
            title="One More Time",
        )
        db.record_download(
            track_id=1,
            name="One More Time",
            artist="Daft Punk",
            album="Discovery",
            status="done",
            finished_at=2000.0,
        )
        db.commit()

        rows, total = db.recent_albums_page(limit=12, offset=0)

        assert total == 1
        assert rows[0]["album"] == "Discovery"
        assert rows[0]["recent_source"] == "download"
        assert rows[0]["recent_at"] == 2000

    def test_scan_fallback_used_when_no_download_history_exists(self, db):
        db.record(
            "/music/parachutes/01.flac",
            status="tagged",
            artist="Coldplay",
            album="Parachutes",
            title="Yellow",
        )
        db.commit()

        rows, total = db.recent_albums_page(limit=12, offset=0)

        assert total == 1
        assert rows[0]["album"] == "Parachutes"
        assert rows[0]["recent_source"] == "scan"

    def test_same_album_from_download_and_scan_is_deduped(self, db):
        db.record(
            "/music/discovery/01.flac",
            status="tagged",
            artist="Daft Punk",
            album="Discovery",
            title="One More Time",
        )
        db.record(
            "/music/discovery/02.flac",
            status="tagged",
            artist="Daft Punk",
            album="Discovery",
            title="Aerodynamic",
        )
        db.record_download(
            track_id=1,
            name="One More Time",
            artist="Daft Punk",
            album="Discovery",
            status="done",
            finished_at=2000.0,
        )
        db.commit()

        rows, total = db.recent_albums_page(limit=12, offset=0)

        assert total == 1
        assert rows[0]["track_count"] == 2

    def test_download_only_album_not_in_scanned_is_excluded(self, db):
        db.record_download(
            track_id=1,
            name="Ghost Track",
            artist="Ghost Artist",
            album="Ghost Album",
            status="done",
            finished_at=2000.0,
        )
        db.commit()

        rows, total = db.recent_albums_page(limit=12, offset=0)

        assert rows == []
        assert total == 0


class TestQualityProbeCache:
    def test_get_probe_ignores_stale_probe_when_track_was_rescanned(self, db):
        db.record("/music/track.flac", status="tagged", isrc="US123", artist="A", title="Song")
        db.commit()
        db.set_probe("US123", 123, "HI_RES_LOSSLESS")
        db.commit()

        db._conn.execute("UPDATE scanned SET scanned_at = scanned_at + 60 WHERE isrc = ?", ("US123",))
        db.commit()

        assert db.get_probe("US123") is None
        assert db.get_probes_batch(["US123"]) == {}

    def test_get_probes_batch_keeps_fresh_probe_rows(self, db):
        db.record("/music/track.flac", status="tagged", isrc="US123", artist="A", title="Song")
        db.commit()
        db.set_probe("US123", 123, "HI_RES_LOSSLESS")
        db.commit()

        probe = db.get_probe("US123")
        batch = db.get_probes_batch(["US123"])

        assert probe is not None
        assert probe["tidal_track_id"] == 123
        assert batch["US123"]["max_quality"] == "HI_RES_LOSSLESS"


class TestMigration:
    def test_fresh_db_has_all_tables(self, db):
        tables = {r["name"] for r in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        expected = {"scanned", "play_events", "artist_images", "playlist_covers",
                    "quality_probes", "library_meta", "download_history", "favorites"}
        assert expected.issubset(tables)

    def test_v1_to_v9_migration(self, tmp_path):
        """Create a v1-style DB, then open with LibraryDB to trigger migration."""
        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("""CREATE TABLE scanned (
            path TEXT PRIMARY KEY, isrc TEXT, status TEXT NOT NULL,
            artist TEXT, title TEXT, scanned_at INTEGER NOT NULL)""")
        conn.execute("INSERT INTO scanned VALUES ('/a.flac', 'US123', 'tagged', 'X', 'Y', 1000)")
        conn.commit()
        conn.close()

        db = LibraryDB(db_path)
        db.open()
        cols = {r["name"] for r in db._conn.execute("PRAGMA table_info(scanned)")}
        assert "album" in cols
        assert "duration" in cols
        assert "quality" in cols
        assert "format" in cols
        assert "play_count" in cols
        assert "genre" in cols
        assert "waveform" in cols
        assert "waveform_hires" in cols
        assert "art_available" in cols
        assert "codec" in cols
        assert "metadata_complete" in cols
        assert "album_artist" in cols
        assert "track_total" in cols
        assert "musicbrainz_release_id" in cols
        assert "provider_album_id" in cols
        assert "barcode" in cols
        assert "release_id" in cols
        assert "file_size" in cols
        assert "missing_since" in cols
        assert "metadata_source" in cols
        assert "audio_digest" in cols
        assert "audio_digest_kind" in cols
        assert "stream_audio_digest" in cols
        assert LibraryDB._SCHEMA_VERSION == 20
        assert (
            db._conn.execute("PRAGMA user_version").fetchone()[0]
            == LibraryDB._SCHEMA_VERSION
        )
        row = db.get("/a.flac")
        assert row["artist"] == "X"
        assert row["art_available"] is None
        assert row["codec"] == "flac"
        assert row["metadata_complete"] == 0
        assert row["metadata_source"] is None
        assert row["audio_digest"] is None
        assert row["audio_digest_kind"] is None
        assert row["stream_audio_digest"] is None
        db.close()

    def test_v13_to_v14_migration_is_additive_without_backfill(self, tmp_path):
        """Upgrading v13 -> v14 adds nullable digest columns without resetting metadata_complete."""
        db_path = tmp_path / "v13.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("""CREATE TABLE scanned (
            path TEXT PRIMARY KEY, isrc TEXT, status TEXT NOT NULL,
            artist TEXT, title TEXT, album TEXT, album_artist TEXT,
            release_date TEXT, track_number INTEGER, track_total INTEGER,
            disc_number INTEGER, disc_total INTEGER,
            musicbrainz_release_id TEXT, musicbrainz_release_group_id TEXT,
            provider_namespace TEXT, provider_album_id TEXT, barcode TEXT,
            duration INTEGER, quality TEXT, format TEXT, codec TEXT,
            metadata_complete INTEGER, play_count INTEGER DEFAULT 0,
            last_played INTEGER, genre TEXT, waveform TEXT,
            waveform_hires TEXT, art_available INTEGER, release_id TEXT,
            file_size INTEGER, file_mtime INTEGER, file_inode INTEGER,
            file_device INTEGER, missing_since INTEGER, path_key TEXT,
            scanned_at INTEGER NOT NULL)""")
        conn.execute(
            """INSERT INTO scanned (
                   path, isrc, status, artist, title, album, codec,
                   metadata_complete, file_size, file_mtime, scanned_at
               ) VALUES ('/nas/Album/01 Track.flac', 'US1234567890', 'tagged',
                         'Artist', 'Track', 'Album', 'flac', 1, 98765, 1700000000, 1000)"""
        )
        conn.execute("PRAGMA user_version = 13")
        conn.commit()
        conn.close()

        db = LibraryDB(db_path)
        db.open()
        try:
            cols = {r["name"] for r in db._conn.execute("PRAGMA table_info(scanned)")}
            assert "metadata_source" in cols
            assert "audio_digest" in cols
            assert "audio_digest_kind" in cols
            assert "stream_audio_digest" in cols
            assert db._conn.execute("PRAGMA user_version").fetchone()[0] == LibraryDB._SCHEMA_VERSION
            row = db.get("/nas/Album/01 Track.flac")
            assert row["metadata_source"] == "embedded"
            assert row["audio_digest"] is None
            assert row["audio_digest_kind"] is None
            assert row["stream_audio_digest"] is None
            assert row["metadata_complete"] == 1
        finally:
            db.close()

        # Idempotent on reopen
        db2 = LibraryDB(db_path)
        db2.open()
        try:
            assert db2._conn.execute("PRAGMA user_version").fetchone()[0] == LibraryDB._SCHEMA_VERSION
            row2 = db2.get("/nas/Album/01 Track.flac")
            assert row2["audio_digest"] is None
            assert row2["stream_audio_digest"] is None
            assert row2["metadata_complete"] == 1
        finally:
            db2.close()

    def test_v14_ticket249_lineage_runs_metadata_self_heal(self, tmp_path):
        """v14 DBs that shipped digests without the heal still self-heal on open."""
        db_path = tmp_path / "v14-ticket249.db"
        db = LibraryDB(db_path)
        db.open()
        try:
            db.record(
                "/a.flac",
                status="tagged",
                artist="Real Artist",
                title="Real Title",
                album="Real Album",
                metadata_complete=1,
            )
            db.record(
                "/b.flac",
                status="tagged",
                artist="Someone",
                title="Song",
                album="Unknown Album",
                metadata_complete=1,
            )
            db.record(
                "/c.flac",
                status="tagged",
                artist="Someone",
                title="Track 3",
                album="Some Album",
                metadata_complete=1,
            )
            # Simulate ticket-249 lineage: schema 14 with digests, no stream col, no heal.
            db._conn.execute(
                "UPDATE scanned SET metadata_source = NULL WHERE path = '/a.flac'"
            )
            db._conn.execute(
                "ALTER TABLE scanned DROP COLUMN stream_audio_digest"
            )
            db._conn.execute("PRAGMA user_version = 14")
            db._conn.commit()
        finally:
            db.close()

        db2 = LibraryDB(db_path)
        db2.open()
        try:
            cols = {r["name"] for r in db2._conn.execute("PRAGMA table_info(scanned)")}
            assert "metadata_source" in cols
            assert "audio_digest" in cols
            assert "audio_digest_kind" in cols
            assert "stream_audio_digest" in cols
            assert db2._conn.execute("PRAGMA user_version").fetchone()[0] == LibraryDB._SCHEMA_VERSION
            a = db2.get("/a.flac")
            assert a["metadata_source"] == "embedded"
            assert a["metadata_complete"] == 1
            b = db2.get("/b.flac")
            assert b["metadata_complete"] == 0
            c = db2.get("/c.flac")
            assert c["metadata_complete"] == 0
        finally:
            db2.close()

    def test_v14_to_v15_migration_adds_stream_audio_digest(self, tmp_path):
        """Upgrading v14 -> v15 adds stream_audio_digest without clearing digests."""
        db_path = tmp_path / "v14.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("""CREATE TABLE scanned (
            path TEXT PRIMARY KEY, isrc TEXT, status TEXT NOT NULL,
            artist TEXT, title TEXT, album TEXT, album_artist TEXT,
            release_date TEXT, track_number INTEGER, track_total INTEGER,
            disc_number INTEGER, disc_total INTEGER,
            musicbrainz_release_id TEXT, musicbrainz_release_group_id TEXT,
            provider_namespace TEXT, provider_album_id TEXT, barcode TEXT,
            duration INTEGER, quality TEXT, format TEXT, codec TEXT,
            metadata_complete INTEGER, play_count INTEGER DEFAULT 0,
            last_played INTEGER, genre TEXT, waveform TEXT,
            waveform_hires TEXT, art_available INTEGER, release_id TEXT,
            file_size INTEGER, file_mtime INTEGER, file_inode INTEGER,
            file_device INTEGER, missing_since INTEGER, path_key TEXT,
            audio_digest TEXT, audio_digest_kind TEXT,
            scanned_at INTEGER NOT NULL)""")
        conn.execute(
            """INSERT INTO scanned (
                   path, isrc, status, artist, title, album, codec,
                   metadata_complete, file_size, file_mtime,
                   audio_digest, audio_digest_kind, scanned_at
               ) VALUES (?, 'US1234567890', 'tagged',
                         'Artist', 'Track', 'Album', 'flac', 1, 98765, 1700000000,
                         ?, 'flac_md5', 1000)""",
            ("/nas/Album/01 Track.flac", "ab" * 16),
        )
        conn.execute("PRAGMA user_version = 14")
        conn.commit()
        conn.close()

        db = LibraryDB(db_path)
        db.open()
        try:
            cols = {r["name"] for r in db._conn.execute("PRAGMA table_info(scanned)")}
            assert "metadata_source" in cols
            assert "stream_audio_digest" in cols
            assert db._conn.execute("PRAGMA user_version").fetchone()[0] == LibraryDB._SCHEMA_VERSION
            row = db.get("/nas/Album/01 Track.flac")
            assert row["audio_digest"] == "ab" * 16
            assert row["audio_digest_kind"] == "flac_md5"
            assert row["stream_audio_digest"] is None
            assert row["metadata_complete"] == 1
        finally:
            db.close()

        db2 = LibraryDB(db_path)
        db2.open()
        try:
            assert db2._conn.execute("PRAGMA user_version").fetchone()[0] == LibraryDB._SCHEMA_VERSION
            row2 = db2.get("/nas/Album/01 Track.flac")
            assert row2["audio_digest"] == "ab" * 16
            assert row2["stream_audio_digest"] is None
        finally:
            db2.close()

    def test_v18_to_v19_clears_release_cards_for_one_regroup(self, tmp_path):
        """The same-album rule changes cards, so warm stamps must not survive."""
        db = LibraryDB(tmp_path / "v18.db")
        db.open()
        db.record("/music/a.flac", status="tagged", artist="Artist", title="Song", album="Album")
        db._conn.execute("UPDATE scanned SET release_id = 'release:old'")
        db._conn.execute(
            "INSERT INTO release_stamps (release_id, name, member_titles_json) VALUES ('release:old', 'Album', '[]')"
        )
        db._conn.execute("PRAGMA user_version = 18")
        db.commit()
        db.close()

        db.open()
        try:
            assert db.get("/music/a.flac")["release_id"] is None
            assert db._conn.execute("SELECT count(*) FROM release_stamps").fetchone()[0] == 0
        finally:
            db.close()

    def test_v20_visible_indexes_exist_on_fresh_db(self, tmp_path):
        """Fresh schema carries both partial indexes the browse queries INDEXED BY."""
        db = LibraryDB(tmp_path / "v20.db")
        db.open()
        try:
            indexes = {
                row["name"]
                for row in db._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            assert "idx_scanned_visible_artist_path" in indexes
            assert "idx_scanned_visible_artist_order" in indexes
        finally:
            db.close()

    def test_v19_to_v20_recreates_visible_indexes_and_pages_work(self, tmp_path):
        """A v19 DB without the partial indexes upgrades to v20 and pages cleanly."""
        db_path = tmp_path / "v19.db"
        db = LibraryDB(db_path)
        db.open()
        db.record(
            "/music/a.flac",
            status="tagged",
            artist="Artist",
            title="Song",
            album="Album",
        )
        db._conn.execute("DROP INDEX idx_scanned_visible_artist_path")
        db._conn.execute("DROP INDEX idx_scanned_visible_artist_order")
        db._conn.execute("PRAGMA user_version = 19")
        db.commit()
        db.close()

        db.open()
        try:
            assert db._conn.execute("PRAGMA user_version").fetchone()[0] == LibraryDB._SCHEMA_VERSION
            indexes = {
                row["name"]
                for row in db._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            assert "idx_scanned_visible_artist_path" in indexes
            assert "idx_scanned_visible_artist_order" in indexes
            rows, total = db.tracks_page(sort="artist", limit=50, offset=0)
            assert total == 1
            assert [row["path"] for row in rows] == ["/music/a.flac"]
            artists, artist_total = db.artists_page(limit=50, offset=0)
            assert artist_total == 1
            assert [row["artist"] for row in artists] == ["Artist"]
        finally:
            db.close()

    def test_stale_visible_index_predicate_is_rebuilt_on_open(self, tmp_path):
        """INDEXED BY queries would raise 'no query solution' if a stale predicate survived."""
        db_path = tmp_path / "stale.db"
        db = LibraryDB(db_path)
        db.open()
        db.record(
            "/music/a.flac",
            status="tagged",
            artist="Artist",
            title="Song",
            album="Album",
        )
        db._conn.execute("DROP INDEX idx_scanned_visible_artist_path")
        db._conn.execute(
            "CREATE INDEX idx_scanned_visible_artist_path "
            "ON scanned(artist, path) WHERE status = 'tagged'"
        )
        db.commit()
        db.close()

        db.open()
        try:
            sql = db._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                ("idx_scanned_visible_artist_path",),
            ).fetchone()["sql"]
            assert "missing_since IS NULL" in sql
            rows, total = db.tracks_page(sort="artist", limit=50, offset=0)
            assert total == 1
            assert [row["path"] for row in rows] == ["/music/a.flac"]
        finally:
            db.close()

    def test_v15_to_v16_clears_release_stamps_and_release_ids(self, tmp_path):
        """Signature v3 invalidates warm release cards; migration forces full regroup."""
        db_path = tmp_path / "v15-stamps.db"
        db = LibraryDB(db_path)
        db.open()
        try:
            db.record(
                "/music/a.flac",
                status="tagged",
                artist="Artist",
                title="Song",
                album="Album",
            )
            db.record(
                "/music/b.m4a",
                status="tagged",
                artist="Artist",
                title="Other",
                album="Album",
            )
            db._conn.execute(
                """UPDATE scanned
                   SET release_id = ?,
                       audio_digest = ?,
                       audio_digest_kind = ?,
                       stream_audio_digest = ?
                   WHERE path = ?""",
                (
                    "release:old-v2-id",
                    "aa" * 16,
                    "flac_md5",
                    "bb" * 32,
                    "/music/a.flac",
                ),
            )
            db._conn.execute(
                """UPDATE scanned
                   SET release_id = ?,
                       audio_digest = ?,
                       audio_digest_kind = ?,
                       stream_audio_digest = ?
                   WHERE path = ?""",
                (
                    "release:old-v2-id",
                    "cc" * 32,
                    "stream_blake2b",
                    "dd" * 32,
                    "/music/b.m4a",
                ),
            )
            db._conn.execute(
                """INSERT INTO release_stamps (release_id, name, member_titles_json)
                   VALUES (?, ?, ?)""",
                ("release:old-v2-id", "Album", "{}"),
            )
            db._conn.execute("PRAGMA user_version = 15")
            db._conn.commit()
            assert db.get("/music/a.flac")["release_id"] == "release:old-v2-id"
            assert db._conn.execute("SELECT COUNT(*) FROM release_stamps").fetchone()[0] == 1
        finally:
            db.close()

        db2 = LibraryDB(db_path)
        db2.open()
        try:
            assert db2._conn.execute("PRAGMA user_version").fetchone()[0] == LibraryDB._SCHEMA_VERSION
            assert db2._conn.execute("SELECT COUNT(*) FROM release_stamps").fetchone()[0] == 0
            a = db2.get("/music/a.flac")
            assert a["release_id"] is None
            assert a["stream_audio_digest"] is None
            assert a["audio_digest"] == "aa" * 16
            assert a["audio_digest_kind"] == "flac_md5"
            b = db2.get("/music/b.m4a")
            assert b["release_id"] is None
            assert b["stream_audio_digest"] is None
            assert b["audio_digest"] is None
            assert b["audio_digest_kind"] is None
        finally:
            db2.close()

        # Idempotent: a second open must not re-wipe newly written stamps.
        db3 = LibraryDB(db_path)
        db3.open()
        try:
            db3._conn.execute(
                "UPDATE scanned SET release_id = ? WHERE path = ?",
                ("release:new-v3-id", "/music/a.flac"),
            )
            db3._conn.execute(
                """INSERT INTO release_stamps (release_id, name, member_titles_json)
                   VALUES (?, ?, ?)""",
                ("release:new-v3-id", "Album", "{}"),
            )
            db3._conn.commit()
        finally:
            db3.close()

        db4 = LibraryDB(db_path)
        db4.open()
        try:
            assert db4._conn.execute("PRAGMA user_version").fetchone()[0] == LibraryDB._SCHEMA_VERSION
            assert db4.get("/music/a.flac")["release_id"] == "release:new-v3-id"
            assert db4._conn.execute("SELECT COUNT(*) FROM release_stamps").fetchone()[0] == 1
        finally:
            db4.close()

    def test_backup_includes_committed_wal_rows(self, tmp_path):
        from tidal_dl.helper.library_index import _backup_library_db

        db_path = tmp_path / "library.db"
        db = LibraryDB(db_path)
        db.open()
        try:
            db.record("/music/a.flac", status="tagged", artist="A", title="Song")
            db.commit()

            backup_path = _backup_library_db(db_path)

            backup = sqlite3.connect(str(backup_path))
            try:
                row = backup.execute("SELECT artist FROM scanned WHERE path = ?", ("/music/a.flac",)).fetchone()
            finally:
                backup.close()
        finally:
            db.close()

        assert row == ("A",)


class TestAlbumGroupingAssessments:
    def test_table_and_pair_index_exist(self, db):
        tables = {row["name"] for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        indexes = {row["name"] for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )}

        assert "album_grouping_assessments" in tables
        assert "idx_album_grouping_signatures" in indexes

    def test_assessment_round_trip_and_current_signature_lookup(self, db):
        db.save_grouping_assessment(
            left_signature="left",
            right_signature="right",
            score=72,
            outcome="review",
            evidence=[{"code": "title", "points": 5}],
            vetoes=[],
            contradictions=["unconfirmed_total"],
            catalog={"tidal": {"status": "failed", "attempted_at": 100}},
        )
        db.commit()

        stored = db.get_grouping_assessment("right", "left")

        assert stored["score"] == 72
        assert stored["evidence"] == [{"code": "title", "points": 5}]
        assert stored["contradictions"] == ["unconfirmed_total"]
        assert stored["catalog"]["tidal"]["attempted_at"] == 100
        assert db.get_grouping_assessment("left", "changed") is None

    def test_reassessment_preserves_current_user_decision(self, db):
        db.save_grouping_assessment(
            left_signature="left", right_signature="right",
            score=70, outcome="review", evidence=[], vetoes=[], contradictions=[],
        )
        db.set_grouping_decision(
            "left", "right", decision="group_together", canonical_title="Album",
        )
        db.save_grouping_assessment(
            left_signature="left", right_signature="right",
            score=82, outcome="review", evidence=[], vetoes=[], contradictions=[],
        )
        db.commit()

        stored = db.get_grouping_assessment("left", "right")

        assert stored["score"] == 82
        assert stored["user_decision"] == "group_together"
        assert stored["canonical_title"] == "Album"


class TestAtomicDownloadCompletion:
    def test_complete_download_job_commits_job_and_history_atomically(self, db):
        job_id = db.create_download_job_if_not_active(
            kind="download", track_id=901, name="Atomic Track", artist="Artist", album="Album"
        )
        assert job_id is not None
        claimed = db.claim_next_download_job()
        assert claimed is not None

        committed = db.complete_download_job(
            job_id=job_id,
            job_status="done",
            history_status="done",
            track_id=901,
            name="Atomic Track",
            artist="Artist",
            album="Album",
            progress=100.0,
            quality="LOSSLESS",
            new_path="/music/atomic.flac",
            finished_at=1000.0,
        )
        assert committed is True

        # Calling a second time must be a no-op with no duplicate history row.
        second = db.complete_download_job(
            job_id=job_id,
            job_status="done",
            history_status="done",
            track_id=901,
            name="Atomic Track",
            artist="Artist",
            album="Album",
            progress=100.0,
            quality="LOSSLESS",
            new_path="/music/atomic.flac",
            finished_at=1001.0,
        )
        assert second is False
        assert db.get_download_job(job_id)["status"] == "done"
        assert len(db.download_history(limit=10)) == 1

    def test_complete_download_job_respects_committed_cancellation(self, tmp_path):
        db_path = tmp_path / "cancel_atomic.db"
        db = LibraryDB(db_path)
        db.open()
        ext = LibraryDB(db_path)
        ext.open()
        try:
            job_id = db.create_download_job_if_not_active(
                kind="download", track_id=902, name="Cancel Race Track"
            )
            assert db.claim_next_download_job() is not None
            assert ext.cancel_all_queued_download_jobs() == 1

            committed = db.complete_download_job(
                job_id=job_id,
                job_status="done",
                history_status="done",
                track_id=902,
                name="Cancel Race Track",
                progress=100.0,
                finished_at=1000.0,
            )
            assert committed is False
            assert db.get_download_job(job_id)["status"] == "cancelled"
            assert db.download_history(limit=10) == []
        finally:
            ext.close()
            db.close()

    def test_complete_download_job_rolls_back_on_history_failure(self, db):
        job_id = db.create_download_job_if_not_active(
            kind="download", track_id=903, name="Trigger Fail Track"
        )
        assert db.claim_next_download_job() is not None
        with db.write_transaction():
            db._conn.execute(
                """CREATE TRIGGER fail_history_insert
                   BEFORE INSERT ON download_history
                   BEGIN
                       SELECT RAISE(ABORT, 'simulated history write failure');
                   END"""
            )

        with pytest.raises(sqlite3.IntegrityError, match="simulated history write failure"):
            db.complete_download_job(
                job_id=job_id,
                job_status="done",
                history_status="done",
                track_id=903,
                name="Trigger Fail Track",
                progress=100.0,
                finished_at=1000.0,
            )

        # Job update rolled back together with failed history insert.
        assert db.get_download_job(job_id)["status"] == "running"
        assert db.download_history(limit=10) == []

    def test_cancel_after_committed_done_leaves_done_intact(self, db):
        job_id = db.create_download_job_if_not_active(
            kind="download", track_id=904, name="Completed Track"
        )
        assert db.claim_next_download_job() is not None
        assert db.complete_download_job(
            job_id=job_id,
            job_status="done",
            history_status="done",
            track_id=904,
            name="Completed Track",
            progress=100.0,
            finished_at=1000.0,
        )

        assert db.cancel_queued_download_jobs([904]) == 0
        assert db.cancel_all_queued_download_jobs() == 0
        assert db.get_download_job(job_id)["status"] == "done"
