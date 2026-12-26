"""Playlist sync core. Fakes only: no network, no real names, no tokens."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import threading
import time
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tidal_dl.download.api_pacing import TidalApiPacer
from tidal_dl.model.cfg import Settings as ModelSettings
from tidal_dl.playlist_sync.config import PlaylistSyncConfig, load_config, name_allowed
from tidal_dl.playlist_sync.cycle import library_candidates, run_cycle
from tidal_dl.playlist_sync.downloads import JobServiceDownloader
from tidal_dl.playlist_sync.ledger import Ledger, default_ledger_path
from tidal_dl.playlist_sync.matcher import normalize_playlist_name, normalize_title
from tidal_dl.playlist_sync.models import AppendResult, Candidate, DownloadResult, PlaylistRef, Track
from tidal_dl.playlist_sync.mount import download_path_available
from tidal_dl.playlist_sync.recording import same_recording
from tidal_dl.playlist_sync.status import LedgerStatus
from tidal_dl.playlist_sync.unicode_norm import apply_prefix_map, nfc_path
from tidal_dl.playlist_sync.verify import markers_in, verify

ARTIST = "Example Artist"
OTHER = "Other Artist"


def _wall(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    """Local wall clock. The daily cap uses this calendar date."""
    local_tz = datetime.now(UTC).astimezone().tzinfo
    return datetime(year, month, day, hour, minute, second, tzinfo=local_tz)


def _cfg(**kwargs) -> PlaylistSyncConfig:
    values = {
        "enabled": True,
        "dry_run": False,
        "poll_minutes": 15,
        "max_per_cycle": 5,
        "max_per_day": 30,
        "gap_sec_min": 30,
        "gap_sec_max": 60,
        "allowlist": (),
    }
    values.update(kwargs)
    return PlaylistSyncConfig(**values)


def _track(
    source: str,
    track_id: str,
    title: str,
    *,
    artist: str = ARTIST,
    duration: float | None = 180,
    isrc: str | None = None,
    available: bool = True,
    album: str = "",
    version: str = "",
    playlist_name: str = "Playlist A",
) -> Track:
    return Track(
        source=source,
        source_track_id=str(track_id),
        title=title,
        artist=artist,
        album=album,
        duration=duration,
        isrc=isrc,
        available=available,
        version=version,
        playlist_name=playlist_name,
    )


def _playlist(source: str, playlist_id: str, name: str, updated: str | None, count: int = 0) -> PlaylistRef:
    return PlaylistRef(
        source=source,
        source_playlist_id=playlist_id,
        name=name,
        last_updated=updated,
        num_tracks=count,
    )


def _candidate(title: str, *, artist: str = ARTIST, duration: float | None = 180, isrc: str | None = None,
               album: str = "", version: str = "", ident: str = "c1", path: str = "") -> Candidate:
    return Candidate(
        id=ident,
        title=title,
        artist=artist,
        duration=duration,
        isrc=isrc,
        album=album,
        version=version,
        path=path,
    )


class _Source:
    def __init__(self, name: str, playlists: list[tuple[PlaylistRef, list[Track]]]):
        self.name = name
        self._rows = {item[0].source_playlist_id: (item[0], list(item[1])) for item in playlists}
        self.track_calls: list[str] = []

    def list_playlists(self) -> list[PlaylistRef]:
        return [row[0] for row in self._rows.values()]

    def list_tracks(self, playlist: PlaylistRef) -> list[Track]:
        self.track_calls.append(playlist.source_playlist_id)
        return list(self._rows[playlist.source_playlist_id][1])

    def set_tracks(self, playlist_id: str, tracks: list[Track], updated: str) -> None:
        current = self._rows[playlist_id][0]
        self._rows[playlist_id] = (
            PlaylistRef(
                current.source,
                current.source_playlist_id,
                current.name,
                updated,
                len(tracks),
            ),
            list(tracks),
        )


class _Sink:
    def __init__(self, tracks: list[Track] | None = None, found: list[Track] | None = None):
        self.rows = list(tracks or [])
        self.found = list(found or [])
        self.appends: list[tuple[str, list[str]]] = []
        self.find_calls: list[str] = []

    def list_tracks(self, name: str) -> list[Track]:
        return list(self.rows)

    def append(
        self, name: str, tracks: list[Track], paths: list[str | None] | None = None
    ) -> AppendResult:
        self.appends.append((name, [track.source_track_id for track in tracks]))
        self.rows.extend(tracks)
        return AppendResult(status="added")

    def find(self, track: Track) -> list[Track]:
        self.find_calls.append(track.source_track_id)
        return list(self.found)


class _Downloads:
    def __init__(self, outcomes: dict[int, DownloadResult] | None = None):
        self.calls: list[list[int]] = []
        self.depth = 0
        self.max_depth = 0
        self.events: list[str] = []
        self.outcomes = outcomes or {}

    def enqueue_download(self, track_ids: list[int]) -> dict:
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)
        self.events.append("enqueue")
        self.calls.append(list(track_ids))
        return {"status": "queued", "count": len(track_ids)}

    def wait_for(self, track_id: int) -> DownloadResult:
        self.events.append("wait")
        self.depth -= 1
        return self.outcomes.get(
            track_id,
            DownloadResult(status="completed", path=f"/music/{track_id}.flac"),
        )


class _ClockRng:
    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self.bounds: list[tuple[float, float]] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def uniform(self, low: float, high: float) -> float:
        self.bounds.append((low, high))
        return 45

    def clock(self) -> float:
        return 0.0


def _tags_for(tracks: list[Track]):
    by_id = {track.source_track_id: track for track in tracks}

    def reader(path: str) -> dict:
        item = by_id[Path(path).stem]
        return {
            "title": item.title,
            "artist": item.artist,
            "album": item.album,
            "duration": item.duration,
            "isrc": item.isrc,
            "version": item.version,
        }

    return reader


def _run(tmp_path: Path, source: _Source, *, sink=None, downloads=None, library=None, search=None,
         tag_reader=None, settings=None, now=None, rng=None, auth=None, ledger=None,
         download_path_ready=None, path_prefixes=None, file_exists=None):
    pacing = _ClockRng() if rng is None else rng
    store = ledger or Ledger(tmp_path / "playlist_sync.db")
    report = run_cycle(
        now or _wall(2026, 10, 6, 12),
        settings=settings or _cfg(),
        sources=[source] if not isinstance(source, list) else source,
        sink=sink or _Sink(),
        ledger=store,
        downloads=downloads or _Downloads(),
        library=library or (lambda _track: []),
        search=search,
        tag_reader=tag_reader,
        clock=pacing.clock,
        rng=pacing,
        sleep=pacing.sleep,
        pacer=TidalApiPacer(delay_min=0, delay_max=0, sleeper=pacing.sleep, clock=pacing.clock),
        auth_state=auth or (lambda: "credentials_ready"),
        download_path_ready=download_path_ready or (lambda _path: True),
        path_prefixes=path_prefixes,
        file_exists=file_exists,
    )
    return report, store, pacing


def test_settings_defaults_are_safe():
    data = ModelSettings()
    assert data.playlist_sync_enabled is False
    assert data.playlist_sync_dry_run is True
    assert data.playlist_sync_poll_minutes == 15
    assert data.playlist_sync_max_per_cycle == 5
    assert data.playlist_sync_max_per_day == 30
    assert data.playlist_sync_gap_sec_min == 30.0
    assert data.playlist_sync_gap_sec_max == 60.0
    assert data.playlist_sync_allowlist == []
    loaded = load_config(data)
    assert loaded.enabled is False
    assert loaded.dry_run is True
    assert loaded.allowlist == ()


def test_disabled_cycle_does_no_work(tmp_path: Path):
    report = run_cycle(settings=PlaylistSyncConfig(), ledger=Ledger(tmp_path / "playlist_sync.db"))
    assert report.halted_reason == "disabled"
    assert report.playlists == []
    assert report.to_dict()["halted_reason"] == "disabled"


def test_settings_allowlist_loads_from_json():
    raw = {"playlist_sync_allowlist": ["Playlist A", "Playlist B", 3, None]}
    loaded = ModelSettings.from_dict(raw)
    assert loaded.playlist_sync_allowlist == ["Playlist A", "Playlist B"]
    parsed = ModelSettings.from_json(json.dumps({"playlist_sync_allowlist": ["Playlist A", "Playlist B"]}))
    assert parsed.playlist_sync_allowlist == ["Playlist A", "Playlist B"]
    fallback = ModelSettings.from_dict({"playlist_sync_allowlist": "Playlist A", "playlist_sync_max_per_cycle": "7"})
    assert fallback.playlist_sync_allowlist == []
    assert fallback.playlist_sync_max_per_cycle == 7
    config = load_config(loaded)
    assert config.allowlist == ("Playlist A", "Playlist B")
    assert name_allowed(" playlist a ", config.allowlist)
    assert name_allowed("Playlist B", config.allowlist)
    assert not name_allowed("Playlist C", config.allowlist)


def test_allowlist_comes_from_settings(tmp_path: Path):
    tidal_a = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    tidal_b = _track("tidal", "1002", "Other Song", isrc="XX0000000002", playlist_name="Playlist B")
    source = _Source(
        "tidal",
        [
            (_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [tidal_a]),
            (_playlist("tidal", "pl-b", "Playlist B", "2026-01-01"), [tidal_b]),
        ],
    )
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        source,
        downloads=downloads,
        tag_reader=_tags_for([tidal_a, tidal_b]),
        settings=_cfg(allowlist=(" Playlist A ",)),
    )
    assert source.track_calls == ["pl-a"]
    assert [call[0] for call in downloads.calls] == [1001]
    assert [item.name for item in report.playlists] == ["Playlist A"]

    source.track_calls.clear()
    downloads.calls.clear()
    empty = _Source(
        "tidal",
        [
            (_playlist("tidal", "pl-a", "Playlist A", "2026-01-02"), [tidal_a]),
            (_playlist("tidal", "pl-b", "Playlist B", "2026-01-02"), [tidal_b]),
        ],
    )
    report, _, _ = _run(
        tmp_path / "all",
        empty,
        downloads=_Downloads(),
        tag_reader=_tags_for([tidal_a, tidal_b]),
        settings=_cfg(allowlist=()),
    )
    assert {item.name for item in report.playlists} == {"Playlist A", "Playlist B"}


def test_dry_run_counts_tracks_deferred_by_the_cap(tmp_path: Path):
    rows = [
        _track("tidal", str(1001 + index), f"Example Song {index}", isrc=f"XX{index:010d}", duration=180)
        for index in range(7)
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        source,
        downloads=downloads,
        settings=_cfg(dry_run=True, max_per_cycle=5, max_per_day=30),
    )
    playlist = report.playlists[0]
    deferred = [item for item in playlist.tracks if item.get("status") == "deferred_cap"]
    planned = [item for item in playlist.tracks if item.get("status") != "deferred_cap"]
    assert playlist.to_download == 7
    assert len(planned) == 5
    assert len(deferred) == 2
    assert all(item["action"] == "download" for item in planned)
    assert downloads.calls == []
    assert [item["status"] for item in report.skipped] == ["deferred_cap", "deferred_cap"]


def test_caps_hold_across_playlists_and_reset_at_local_midnight(tmp_path: Path):
    tracks = [
        _track("tidal", str(1000 + index), f"Example Song {index}", isrc=f"XX{index:010d}", duration=180)
        for index in range(40)
    ]
    first = tracks[:20]
    second = tracks[20:]
    source = _Source(
        "tidal",
        [
            (_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), first),
            (_playlist("tidal", "pl-b", "Playlist B", "2026-01-01"), second),
        ],
    )
    downloads = _Downloads()
    sink = _Sink()
    ledger = Ledger(tmp_path / "playlist_sync.db")
    day = _wall(2026, 10, 6, 22)
    seen: list[int] = []
    for _ in range(7):
        before = len(downloads.calls)
        _run(
            tmp_path,
            source,
            sink=sink,
            downloads=downloads,
            tag_reader=_tags_for(tracks),
            now=day,
            ledger=ledger,
            settings=_cfg(max_per_cycle=5, max_per_day=30),
        )
        seen.append(len(downloads.calls) - before)
    assert seen == [5, 5, 5, 5, 5, 5, 0]
    assert len(downloads.calls) == 30
    assert downloads.max_depth == 1
    flat = [call[0] for call in downloads.calls]
    assert len(flat) == len(set(flat))
    assert flat[:5] == [1000, 1001, 1002, 1003, 1004]
    assert 1020 in flat

    _run(
        tmp_path,
        source,
        sink=sink,
        downloads=downloads,
        tag_reader=_tags_for(tracks),
        now=_wall(2026, 10, 7, 0, 5),
        ledger=ledger,
        settings=_cfg(max_per_cycle=5, max_per_day=30),
    )
    assert len(downloads.calls) == 35


def test_one_download_and_gap(tmp_path: Path):
    rows = [
        _track("tidal", "1001", "Example Song", isrc="XX0000000001"),
        _track("tidal", "1002", "Second Song", isrc="XX0000000002"),
        _track("tidal", "1003", "Third Song", isrc="XX0000000003"),
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    downloads = _Downloads()
    pacing = _ClockRng()
    _run(
        tmp_path,
        source,
        downloads=downloads,
        tag_reader=_tags_for(rows),
        rng=pacing,
        settings=_cfg(max_per_cycle=5),
    )
    assert downloads.max_depth == 1
    assert downloads.events == ["enqueue", "wait", "enqueue", "wait", "enqueue", "wait"]
    assert pacing.sleeps == [45, 45]
    assert pacing.bounds == [(30, 60), (30, 60)]


def test_halts_on_429_401_and_auth_without_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("auth or bulk sync was called")

    import tidal_dl.gui.api.playlists as playlists_api
    import tidal_dl.gui.api.settings as settings_api
    import tidal_dl.gui.services.download_job_service as jobs
    from tidal_dl import cli_sync

    monkeypatch.setattr(playlists_api, "sync_playlist", forbidden, raising=False)
    monkeypatch.setattr(settings_api, "ensure_tidal_logged_in", forbidden, raising=False)
    monkeypatch.setattr(cli_sync, "sync", forbidden, raising=False)
    monkeypatch.setattr(jobs.DownloadJobService, "enqueue_upgrade", forbidden, raising=False)

    rows = [
        _track("tidal", "1001", "Example Song", isrc="XX0000000001"),
        _track("tidal", "1002", "Second Song", isrc="XX0000000002"),
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    limited = _Downloads(
        {1001: DownloadResult(status="failed", http_status=429, error="429")}
    )
    report, _, _ = _run(tmp_path, source, downloads=limited, tag_reader=_tags_for(rows))
    assert report.halted_reason == "429"
    assert limited.calls == [[1001]]

    unauthorized = _Downloads(
        {1001: DownloadResult(status="failed", http_status=401, error="401")}
    )
    source_401 = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    report, _, _ = _run(
        tmp_path / "auth401",
        source_401,
        downloads=unauthorized,
        tag_reader=_tags_for(rows),
    )
    assert report.halted_reason == "401"
    assert unauthorized.calls == [[1001]]

    report, _, _ = _run(
        tmp_path / "state",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)]),
        downloads=_Downloads(),
        auth=lambda: "expired",
    )
    assert report.halted_reason == "auth_state=expired"
    assert report.downloaded == []


def test_unobtainable_and_failed_retry_once_per_day(tmp_path: Path):
    gone = _track("tidal", "1004", "Gone Song", isrc="XX0000000004", available=False)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [gone])])
    downloads = _Downloads()
    ledger = Ledger(tmp_path / "playlist_sync.db")
    day = _wall(2026, 10, 6, 12)
    for _ in range(2):
        report, _, _ = _run(tmp_path, source, downloads=downloads, ledger=ledger, now=day)
        assert report.playlists[0].unobtainable == 1
    assert downloads.calls == []

    ready = _track("tidal", "1004", "Gone Song", isrc="XX0000000004", available=True)
    source.set_tracks("pl-a", [ready], "2026-01-02")
    _run(
        tmp_path,
        source,
        downloads=downloads,
        ledger=ledger,
        now=_wall(2026, 10, 7, 12),
        tag_reader=_tags_for([ready]),
    )
    assert downloads.calls == [[1004]]

    failed = _track("tidal", "1005", "Retry Song", isrc="XX0000000005")
    fail_source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-02-01"), [failed])])
    fail_dl = _Downloads({1005: DownloadResult(status="failed", error="nope")})
    fail_ledger = Ledger(tmp_path / "fail" / "playlist_sync.db")
    _run(tmp_path / "fail", fail_source, downloads=fail_dl, ledger=fail_ledger, now=day, tag_reader=_tags_for([failed]))
    _run(tmp_path / "fail", fail_source, downloads=fail_dl, ledger=fail_ledger, now=day, tag_reader=_tags_for([failed]))
    assert fail_dl.calls == [[1005]]
    _run(
        tmp_path / "fail",
        fail_source,
        downloads=fail_dl,
        ledger=fail_ledger,
        now=_wall(2026, 10, 7, 8),
        tag_reader=_tags_for([failed]),
    )
    _run(
        tmp_path / "fail",
        fail_source,
        downloads=fail_dl,
        ledger=fail_ledger,
        now=_wall(2026, 10, 7, 9),
        tag_reader=_tags_for([failed]),
    )
    assert fail_dl.calls == [[1005], [1005]]


def test_cache_drops_tracks_removed_from_the_playlist(tmp_path: Path):
    first = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    second = _track("tidal", "1002", "Second Song", isrc="XX0000000002")
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [first, second])])
    downloads = _Downloads()
    sink = _Sink()
    ledger = Ledger(tmp_path / "playlist_sync.db")
    _run(
        tmp_path,
        source,
        sink=sink,
        downloads=downloads,
        ledger=ledger,
        tag_reader=_tags_for([first, second]),
    )
    assert [call[0] for call in downloads.calls] == [1001, 1002]

    source.set_tracks("pl-a", [first], "2026-01-02")
    refreshed = _Downloads()
    report, _, _ = _run(
        tmp_path,
        source,
        sink=_Sink(),
        downloads=refreshed,
        ledger=ledger,
        tag_reader=_tags_for([first, second]),
    )
    assert source.track_calls == ["pl-a", "pl-a"]
    assert [call[0] for call in refreshed.calls] == [1001]
    assert report.playlists[0].tidal_count == 1

    cached = _Downloads()
    report, _, _ = _run(
        tmp_path,
        source,
        sink=_Sink(),
        downloads=cached,
        ledger=ledger,
        tag_reader=_tags_for([first, second]),
    )
    assert source.track_calls == ["pl-a", "pl-a"]
    assert [call[0] for call in cached.calls] == [1001]
    assert report.playlists[0].tidal_count == 1
    assert [item["source_track"]["title"] for item in report.playlists[0].tracks] == ["Example Song"]


def test_only_changed_playlists_are_fetched(tmp_path: Path):
    one = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    two = _track("tidal", "1002", "Second Song", isrc="XX0000000002", playlist_name="Playlist B")
    source = _Source(
        "tidal",
        [
            (_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [one]),
            (_playlist("tidal", "pl-b", "Playlist B", "2026-01-01"), [two]),
        ],
    )
    ledger = Ledger(tmp_path / "playlist_sync.db")
    settings = _cfg(dry_run=True)
    _run(tmp_path, source, ledger=ledger, settings=settings)
    _run(tmp_path, source, ledger=ledger, settings=settings)
    assert source.track_calls == ["pl-a", "pl-b"]
    source.set_tracks("pl-a", [one], "2026-02-01")
    _run(tmp_path, source, ledger=ledger, settings=settings)
    assert source.track_calls == ["pl-a", "pl-b", "pl-a"]


def test_dedupe_keys_and_playlist_names():
    left = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    same = _track("apple", "a1", "example song", isrc="xx0000000001", duration=200, artist="EXAMPLE ARTIST")
    other = _track("tidal", "1002", "Example Song", isrc="XX0000000002", duration=180)
    assert same_recording(left, same)
    assert not same_recording(left, other)
    meta = _track("apple", "a2", "Example Song", duration=181, artist="Example Artist feat. Other Artist")
    studio = _track("tidal", "1003", "Example Song", duration=180, isrc=None)
    assert same_recording(meta, studio)
    assert not same_recording(studio, _track("apple", "a3", "Example Song", duration=184, isrc=None))
    # Two titles that both normalise to empty are still the same for dedupe.
    blank = _track("tidal", "1004", "!!!", duration=180, isrc=None)
    punct = _track("apple", "a4", "???", duration=181, isrc=None)
    assert same_recording(blank, punct)
    assert normalize_playlist_name(" Playlist A ") == normalize_playlist_name("playlist a")


def test_dry_run_reports_without_queue_or_append(tmp_path: Path):
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])

    class ExplodingDownloads(_Downloads):
        def enqueue_download(self, track_ids: list[int]) -> dict:
            raise AssertionError("dry run queued a download")

    class ExplodingSink(_Sink):
        def append(
            self, name: str, tracks: list[Track], paths: list[str | None] | None = None
        ) -> AppendResult:
            raise AssertionError("dry run appended")

    report, _, _ = _run(
        tmp_path,
        source,
        sink=ExplodingSink(),
        downloads=ExplodingDownloads(),
        settings=_cfg(dry_run=True),
    )
    playlist = report.playlists[0]
    assert playlist.to_download == 1
    assert playlist.tracks[0]["action"] == "download"
    assert playlist.tracks[0]["source_track"]["title"] == "Example Song"
    assert playlist.tracks[0]["source_track"]["isrc"] == "XX0000000001"
    json.dumps(report.to_dict())


def test_union_across_tidal_apple_and_plex(tmp_path: Path):
    plex_only = _track("plex", "p1", "Plex Only", isrc="XX0000000001", duration=200)
    shared = _track("plex", "p2", "Shared Song", isrc="XX0000000002", duration=180)
    tidal_shared = _track("tidal", "1002", "Shared Song", isrc="XX0000000002", duration=180)
    local = _track("tidal", "1008", "Local Song", isrc="XX0000000008", duration=190)
    tidal_new = _track("tidal", "1003", "Tidal Song", isrc="XX0000000003", duration=210)
    gone = _track("tidal", "1004", "Gone Song", isrc="XX0000000004", duration=170, available=False)
    apple_shared = _track("apple", "a2", "Shared Song", duration=181, playlist_name="playlist a")
    apple_new = _track("apple", "a6", "Apple Song", duration=220, playlist_name="playlist a")
    ambiguous = _track("apple", "a7", "Ambiguous Song", duration=230, playlist_name="playlist a")
    tidal = _Source(
        "tidal",
        [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [tidal_shared, local, tidal_new, gone])],
    )
    apple = _Source(
        "apple",
        [(_playlist("apple", "ap-a", " playlist a ", "2026-01-01"), [apple_shared, apple_new, ambiguous])],
    )
    sink = _Sink([plex_only, shared])
    downloads = _Downloads()
    local_file = tmp_path / "local.flac"
    local_file.write_bytes(b"local")

    def library(track: Track) -> list[Candidate]:
        if track.isrc == "XX0000000008":
            return [
                _candidate(
                    "Local Song",
                    duration=190,
                    isrc="XX0000000008",
                    ident="row-8",
                    path=str(local_file),
                )
            ]
        return []

    def search(track: Track) -> list[Candidate]:
        if track.title == "Apple Song":
            return [_candidate("Apple Song", duration=220, isrc="XX0000000006", ident="1006")]
        if track.title == "Ambiguous Song":
            return [
                _candidate("Ambiguous Song", duration=230, isrc="XX0000000011", ident="2001"),
                _candidate("Ambiguous Song", duration=230, isrc="XX0000000012", ident="2002"),
            ]
        return []

    catalog = [tidal_shared, local, tidal_new, gone, apple_shared, apple_new, ambiguous]
    report, _, _ = _run(
        tmp_path,
        [tidal, apple],
        sink=sink,
        downloads=downloads,
        library=library,
        search=search,
        tag_reader=_tags_for(catalog + [_track("tidal", "1006", "Apple Song", isrc="XX0000000006", duration=220)]),
    )
    assert len(report.playlists) == 1
    playlist = report.playlists[0]
    assert playlist.name == "Playlist A"
    assert playlist.tidal_count == 4
    assert playlist.apple_count == 3
    assert playlist.plex_count == 2
    assert playlist.union_count == 7
    assert playlist.to_download == 2
    assert playlist.already_local == 1
    assert playlist.unobtainable == 1
    assert playlist.unmatched == 0
    assert len(playlist.needs_review) == 1
    assert playlist.needs_review[0]["source_track"]["title"] == "Ambiguous Song"
    assert [call[0] for call in downloads.calls] == [1003, 1006]
    assert sink.rows[0].source_track_id == "p1"
    assert sink.rows[1].source_track_id == "p2"
    assert [track.source_track_id for track in sink.rows] == ["p1", "p2", "1008", "1003", "a6"]
    assert all(name == "Playlist A" for name, _ids in sink.appends)


def test_verify_rules():
    source = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)

    def check(candidate: Candidate, confidence: str):
        assert verify(source, candidate).confidence == confidence

    check(_candidate("Example Song", artist=OTHER, isrc="XX0000000099", ident="cover"), "reject")
    apple = _track("apple", "a1", "Example Song", duration=180)
    other_artist = verify(apple, _candidate("Example Song", artist=OTHER, isrc=None, ident="other"))
    assert other_artist.confidence == "reject"
    assert other_artist.reasons == ("artist_mismatch",)
    cover = verify(apple, _candidate("Example Song (Cover)", artist=OTHER, isrc=None, ident="cover-title"))
    assert cover.confidence == "reject"
    check(_candidate("Example Song (Originally Performed by Example Artist)"), "reject")
    check(_candidate("Example Song (Sped Up)"), "reject")
    check(_candidate("Example Song (Slowed)"), "reject")
    check(_candidate("Example Song (8-Bit)"), "reject")
    check(_candidate("Example Song (Versi\u00f3n Ac\u00fastica)"), "reject")
    check(_candidate("Example Song (Karaoke)"), "reject")
    check(_candidate("Example Song (Tribute)"), "reject")
    check(_candidate("Example Song (In the Style of Example Artist)"), "reject")
    check(_candidate("Example Song (Live)"), "reject")
    check(_candidate("Example Song (Remix)"), "reject")
    check(_candidate("Example Song (Instrumental)"), "reject")
    check(_candidate("Example Song (En Vivo)"), "reject")
    check(_candidate("Example Song (Tributo)"), "reject")
    check(_candidate("Example Song (Remastered)"), "confirmed")
    check(_candidate("Example Song (Remastered 2011)"), "confirmed")
    check(_candidate("Example Song (2011 Remaster)"), "confirmed")
    check(_candidate("Example Song - Remaster"), "confirmed")
    check(_candidate("Example Song (Album Version)"), "confirmed")
    check(_candidate("Example Song (Mono Version)"), "confirmed")
    check(_candidate("Example Song [Stereo Version]"), "confirmed")
    check(_candidate("Example Song", version="Album Version"), "confirmed")
    check(_candidate("Example Song", version="Remastered 2011"), "confirmed")
    check(_candidate("Example Song", version="Live"), "reject")
    check(_candidate("Example Song", version="Acoustic Version"), "reject")
    check(_candidate("Example Song", version="Karaoke Version"), "reject")
    check(_candidate("Example Song", version="Versi\u00f3n Ac\u00fastica"), "reject")
    check(
        _candidate("Example Song (feat. Other Artist)", artist="Example Artist feat. Other Artist"),
        "confirmed",
    )
    check(_candidate("EXÁMPLE SONG", artist="Exámple Artist"), "confirmed")
    check(_candidate("Example Song", duration=183), "confirmed")
    check(_candidate("Example Song", duration=184), "review")
    check(_candidate("Example Song", duration=185), "review")
    check(_candidate("Example Song", duration=186), "reject")
    mismatch = verify(source, _candidate("Example Song", artist=OTHER, isrc="XX0000000001", ident="same-isrc"))
    assert mismatch.confidence == "review"
    assert mismatch.isrc_ok is True
    assert mismatch.artist_ok is False
    live_source = _track("tidal", "1009", "Example Song (Live)", duration=180, isrc="XX0000000009")
    assert verify(live_source, _candidate("Example Song - Live", isrc="XX0000000009", ident="live")).confidence == (
        "confirmed"
    )
    remix = verify(live_source, _candidate("Example Song (Remix)", isrc="XX0000000009", ident="remix"))
    assert remix.confidence == "reject"
    assert remix.version_ok is False
    alive = _track("tidal", "1010", "Alive", duration=180, isrc="XX0000000010")
    assert "live" not in markers_in("Alive")
    assert verify(alive, _candidate("Alive", isrc="XX0000000010", ident="alive")).confidence == "confirmed"


def test_apple_two_candidates_and_isrc_artist_mismatch_do_not_download(tmp_path: Path):
    apple = _track("apple", "a7", "Ambiguous Song", duration=230)
    source = _Source("apple", [(_playlist("apple", "ap-a", "Playlist A", "2026-01-01"), [apple])])
    downloads = _Downloads()

    def search(_track: Track) -> list[Candidate]:
        return [
            _candidate("Ambiguous Song", duration=230, ident="2001", isrc="XX0000000011"),
            _candidate("Ambiguous Song", duration=230, ident="2002", isrc="XX0000000012"),
        ]

    report, _, _ = _run(tmp_path, source, downloads=downloads, search=search)
    assert downloads.calls == []
    assert report.playlists[0].needs_review[0]["action"] == "review"
    assert report.playlists[0].to_download == 0

    tidal = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    tidal_source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [tidal])])
    blocked = _Downloads()
    other_file = tmp_path / "other.flac"
    other_file.write_bytes(b"other")

    def library(track: Track) -> list[Candidate]:
        if track.isrc == "XX0000000001":
            return [
                _candidate(
                    "Example Song",
                    artist=OTHER,
                    isrc="XX0000000001",
                    ident="row-1",
                    path=str(other_file),
                )
            ]
        return []

    report, _, _ = _run(tmp_path / "isrc", tidal_source, downloads=blocked, library=library)
    assert blocked.calls == []
    assert report.needs_review
    assert report.added == []


def test_post_download_mismatch_is_not_appended_or_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    target = tmp_path / "1001.flac"
    target.write_bytes(b"keep")
    sink = _Sink()
    downloads = _Downloads({1001: DownloadResult(status="completed", path=str(target))})

    def reader(_path: str) -> dict:
        return {
            "title": "Example Song",
            "artist": OTHER,
            "album": "",
            "duration": 180,
            "isrc": "XX0000000001",
            "version": "",
        }

    def removed(*_args, **_kwargs):
        raise AssertionError("file deleted")

    monkeypatch.setattr(os, "remove", removed)
    monkeypatch.setattr(os, "unlink", removed)
    report, _, _ = _run(tmp_path, source, sink=sink, downloads=downloads, tag_reader=reader)
    assert sink.appends == []
    assert report.download_mismatch
    assert report.download_mismatch[0]["status"] == "download_mismatch"
    assert report.added == []
    assert target.read_bytes() == b"keep"


def test_download_mismatch_is_not_queued_again(tmp_path: Path):
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    target = tmp_path / "1001.flac"
    target.write_bytes(b"keep")
    ledger = Ledger(tmp_path / "playlist_sync.db")

    def reader(_path: str) -> dict:
        return {
            "title": "Example Song",
            "artist": OTHER,
            "album": "",
            "duration": 180,
            "isrc": "XX0000000001",
            "version": "",
        }

    first = _Downloads({1001: DownloadResult(status="completed", path=str(target))})
    report, _, _ = _run(tmp_path, source, downloads=first, ledger=ledger, tag_reader=reader)
    assert first.calls == [[1001]]
    assert report.download_mismatch[0]["status"] == "download_mismatch"
    assert report.needs_review[0]["action"] == "review"
    stored = ledger.get_track("tidal", "1001", normalize_playlist_name("Playlist A"))
    assert stored is not None
    assert stored["status"] == "download_mismatch"
    assert stored["last_failure_day"] == "2026-10-06"

    same_day = _Downloads({1001: DownloadResult(status="completed", path=str(target))})
    report, _, _ = _run(tmp_path, source, downloads=same_day, ledger=ledger, tag_reader=reader)
    assert same_day.calls == []
    assert report.needs_review[0]["action"] == "review"
    assert report.needs_review[0]["status"] == "download_mismatch"
    assert report.playlists[0].to_download == 0

    next_day = _Downloads({1001: DownloadResult(status="completed", path=str(target))})
    report, _, _ = _run(
        tmp_path,
        source,
        downloads=next_day,
        ledger=ledger,
        tag_reader=reader,
        now=_wall(2026, 10, 7, 12),
    )
    assert next_day.calls == []
    assert report.needs_review[0]["status"] == "download_mismatch"
    assert report.playlists[0].to_download == 0


def test_package_never_references_bulk_sync_or_tokens():
    root = Path(__file__).resolve().parents[1] / "tidal_dl" / "playlist_sync"
    text = "\n".join(path.read_text(encoding="utf-8") for path in root.rglob("*.py"))
    for banned in ("sync_playlist", "cli_sync", "enqueue_upgrade", "Upgrade All", "token.json", "login_oauth"):
        assert banned not in text
    for path in root.rglob("*.py"):
        ast.parse(path.read_text(encoding="utf-8"))


def test_tidal_listing_keeps_one_copy_of_an_id_that_repeats_across_pages():
    from tidal_dl.gui.api import playlists as playlist_api
    from tidal_dl.playlist_sync.tidal_source import TidalSource

    class Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    artist = Obj(name=ARTIST, id=1)
    album = Obj(name="Example Album", id=2, image=lambda _size: "")
    page = 2
    windows = {
        0: [1, 2],
        2: [2, 3],
        4: [3, 4],
    }

    def raw(track_id: int):
        return Obj(
            id=track_id,
            name=f"Song {track_id}",
            full_name=None,
            artists=[artist],
            album=album,
            duration=180,
            isrc=f"XX000000000{track_id}",
            allow_streaming=True,
            stream_ready=True,
            audio_quality="HIGH",
            media_metadata_tags=[],
            version="",
        )

    def tracks(limit, offset):
        assert limit == page
        return [raw(track_id) for track_id in windows.get(offset, [])]

    calls: list[int] = []

    def map_request(url, params=None, parse=None):
        offset = int((params or {}).get("offset") or 0)
        calls.append(offset)
        chunk = windows.get(offset, [])
        return [Obj(id=f"pl-{item}", name=f"Playlist {item}", num_tracks=1, last_updated="2026-01-01") for item in chunk]

    session = Obj(
        user=Obj(
            id="user-1",
            request=Obj(map_request=map_request),
            playlist=Obj(parse_factory=lambda item: item),
            playlists=lambda: (_ for _ in ()).throw(AssertionError("unpaged playlist list")),
        ),
        playlist=lambda _playlist_id: Obj(tracks=tracks),
    )
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(playlist_api, "_USER_PLAYLIST_PAGE", page)
    monkeypatch.setattr(playlist_api, "_PLAYLIST_PAGE_SIZE", page)
    try:
        tidal = TidalSource(session)
        listed = tidal.list_playlists()
        assert [item.source_playlist_id for item in listed] == ["pl-1", "pl-2", "pl-3", "pl-4"]
        assert calls == [0, 2, 4, 6]
        loaded = tidal.list_tracks(listed[0])
        assert [item.source_track_id for item in loaded] == ["1", "2", "3", "4"]
    finally:
        monkeypatch.undo()


def test_review_match_still_retries_a_saved_download(tmp_path: Path):
    saved = tmp_path / "saved.flac"
    saved.write_bytes(b"saved")
    other = tmp_path / "other.flac"
    other.write_bytes(b"other")
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    name = normalize_playlist_name("Playlist A")
    ledger = Ledger(tmp_path / "playlist_sync.db")
    ledger.set_status(
        row,
        name,
        LedgerStatus.DOWNLOADED,
        seen_at="2026-10-06T00:00:00+00:00",
        local_path=str(saved),
    )
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])

    class Sink(_Sink):
        def __init__(self) -> None:
            super().__init__()
            self.paths: list[list[str | None]] = []

        def append(self, name: str, tracks: list[Track], paths: list[str | None] | None = None):
            self.paths.append(list(paths or []))
            return super().append(name, tracks, paths)

    def library(track: Track) -> list[Candidate]:
        if track.source_track_id != "1001":
            return []
        return [
            _candidate(
                "Example Song",
                isrc="XX0000000001",
                duration=184,
                ident="border",
                path=str(other),
            )
        ]

    sink = Sink()
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        source,
        sink=sink,
        downloads=downloads,
        ledger=ledger,
        library=library,
        file_exists=lambda path: path in {str(saved), str(other)},
    )
    assert downloads.calls == []
    assert sink.appends == [("Playlist A", ["1001"])]
    assert sink.paths == [[str(saved)]]
    assert report.needs_review == []

    plex_ledger = Ledger(tmp_path / "plex-review" / "playlist_sync.db")
    plex_ledger.set_status(
        row,
        name,
        LedgerStatus.DOWNLOADED,
        seen_at="2026-10-06T00:00:00+00:00",
        local_path=str(saved),
    )
    plex_hit = _track("plex", "5001", "Example Song", isrc="XX0000000001", duration=184)
    library_sink = Sink()
    library_sink.found = [plex_hit]
    again, _, _ = _run(
        tmp_path / "plex-review",
        source,
        sink=library_sink,
        downloads=_Downloads(),
        ledger=plex_ledger,
        library=lambda _track: [],
        file_exists=lambda path: path == str(saved),
    )
    assert library_sink.appends == [("Playlist A", ["1001"])]
    assert library_sink.paths == [[str(saved)]]
    assert again.needs_review == []


def test_playlist_sync_command_refuses_a_write_flag():
    import typer

    from tidal_dl.cli import playlist_sync

    with pytest.raises(typer.Exit) as caught:
        playlist_sync(dry_run=False)
    assert caught.value.exit_code == 2


def test_dry_run_entry_prints_the_plan_and_writes_nothing(tmp_path: Path):
    from tidal_dl.playlist_sync.dry_run import planned_lines, run_dry_cycle

    local_file = tmp_path / "local.flac"
    local_file.write_bytes(b"local")
    download_row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    add_row = _track("tidal", "1002", "Local Song", isrc="XX0000000002", duration=180)
    removed_row = _track("tidal", "1003", "Removed Song", isrc="XX0000000003", duration=180)
    name = normalize_playlist_name("Playlist A")
    ledger = Ledger(tmp_path / "playlist_sync.db")
    ledger.set_status(
        removed_row,
        name,
        LedgerStatus.ADDED,
        seen_at="2026-10-06T00:00:00+00:00",
        plex_rating_key="9001",
    )
    ledger.remember_plex_added(name, "9001", at="2026-10-06T00:00:00+00:00")
    source = _Source(
        "tidal",
        [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [removed_row, add_row, download_row])],
    )

    class ExplodingDownloads(_Downloads):
        def enqueue_download(self, track_ids: list[int]) -> dict:
            raise AssertionError("dry run queued a download")

    class ExplodingSink(_Sink):
        def append(self, name: str, tracks: list[Track], paths: list[str | None] | None = None):
            raise AssertionError("dry run appended")

    def library(track: Track) -> list[Candidate]:
        if track.source_track_id != "1002":
            return []
        return [_candidate("Local Song", isrc="XX0000000002", ident="local", path=str(local_file))]

    report = run_dry_cycle(
        _wall(2026, 10, 6, 12),
        settings=_cfg(dry_run=False),
        sources=[source],
        sink=ExplodingSink(),
        ledger=ledger,
        downloads=ExplodingDownloads(),
        library=library,
        clock=_ClockRng().clock,
        rng=_ClockRng(),
        sleep=lambda _seconds: None,
        pacer=TidalApiPacer(delay_min=0, delay_max=0, sleeper=lambda _seconds: None, clock=lambda: 0.0),
        auth_state=lambda: "credentials_ready",
        download_path_ready=lambda _path: True,
        file_exists=lambda path: path == str(local_file),
    )
    lines = planned_lines(report)
    assert "would download: Example Artist — Example Song" in lines
    assert "would add: Example Artist — Local Song" in lines
    assert "would remove: Example Artist — Removed Song" in lines
    assert report.halted_reason is None


def test_tidal_source_reuses_catalog_helpers():
    from tidal_dl.playlist_sync.tidal_source import TidalSource

    class Obj:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    artist = Obj(name=ARTIST, id=1)
    album = Obj(name="Example Album", id=2, image=lambda _size: "")

    def raw(track_id: int, allow: bool, ready: bool, title: str):
        return Obj(
            id=track_id,
            name=title,
            full_name=None,
            artists=[artist],
            album=album,
            duration=180,
            isrc="XX0000000001",
            allow_streaming=allow,
            stream_ready=ready,
            audio_quality="HIGH",
            media_metadata_tags=[],
            version="",
        )

    playlist = Obj(
        tracks=lambda limit, offset: []
        if offset
        else [raw(1001, False, True, "Example Song"), raw(1002, True, True, "Second Song")]
    )
    session = Obj(
        user=Obj(playlists=lambda: [Obj(id="pl-a", name="Playlist A", num_tracks=2, last_updated="2026-01-01")]),
        playlist=lambda _playlist_id: playlist,
    )
    tidal = TidalSource(session)
    listed = tidal.list_playlists()
    assert listed[0].name == "Playlist A"
    tracks = tidal.list_tracks(listed[0])
    assert [(item.source_track_id, item.available) for item in tracks] == [("1001", False), ("1002", True)]


def test_job_service_downloader_queues_one_track():
    seen: list[list[int]] = []

    class Service:
        def enqueue_download(self, track_ids: list[int]) -> dict:
            seen.append(list(track_ids))
            return {"status": "queued", "count": 1}

        def poll_download(self, track_id: int) -> DownloadResult:
            return DownloadResult(status="completed", path=f"/music/{track_id}.flac")

    client = JobServiceDownloader(Service())
    assert client.enqueue_download([1001])["count"] == 1
    assert client.wait_for(1001).status == "completed"
    assert seen == [[1001]]
    with pytest.raises(ValueError):
        client.enqueue_download([1001, 1002])

    class StatusService:
        def __init__(self, status: str, error: str | None = None) -> None:
            self.status = status
            self.error = error

        def enqueue_download(self, track_ids: list[int]) -> dict:
            return {"status": "queued", "count": len(track_ids)}

        def job_status_for_track(self, track_id: int) -> dict:
            return {"status": self.status, "error": self.error, "job_id": str(track_id)}

    done = JobServiceDownloader(StatusService("done"), sleep=lambda _seconds: None, timeout_sec=900)
    assert done.wait_for(1001).status == "completed"
    assert done.wait_for(1001).path is None
    failed = JobServiceDownloader(StatusService("error", "429"), sleep=lambda _seconds: None, timeout_sec=900)
    assert failed.wait_for(1002).status == "failed"
    assert failed.wait_for(1002).http_status == 429
    waiting = JobServiceDownloader(StatusService("running"), sleep=lambda _seconds: None, timeout_sec=0)
    timed_out = waiting.wait_for(1003)
    assert timed_out.status == "failed"
    assert timed_out.error == "timeout"


def test_real_job_status_resolves_the_file_from_the_library(tmp_path: Path):
    audio = tmp_path / "example.flac"
    audio.write_bytes(b"audio")
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])

    class Service:
        def __init__(self) -> None:
            self.calls: list[list[int]] = []

        def enqueue_download(self, track_ids: list[int]) -> dict:
            self.calls.append(list(track_ids))
            return {"status": "queued", "count": len(track_ids)}

        def job_status_for_track(self, track_id: int) -> dict:
            return {
                "job_id": str(track_id),
                "status": "done",
                "progress": 100.0,
                "title": "Example Song",
                "artist": ARTIST,
                "started_at": 1.0,
                "finished_at": 2.0,
                "error": None,
            }

    service = Service()
    client = JobServiceDownloader(service, sleep=lambda _seconds: None)
    bare = client.wait_for(1001)
    assert bare.status == "completed"
    assert bare.path is None

    missing, _, _ = _run(
        tmp_path / "missing",
        source,
        downloads=JobServiceDownloader(Service(), sleep=lambda _seconds: None),
        library=lambda _item: [],
    )
    assert missing.download_mismatch
    assert "downloaded_file_not_found" in missing.download_mismatch[0]["reasons"]

    lookups = {"n": 0}

    def library(_track: Track) -> list[Candidate]:
        lookups["n"] += 1
        if lookups["n"] == 1:
            return []
        return [_candidate("Example Song", isrc="XX0000000001", ident="row-1", path=str(audio))]

    def reader(path: str) -> dict:
        assert path == str(audio)
        return {"title": "Example Song", "artist": ARTIST, "duration": 180, "isrc": "XX0000000001"}

    sink = _Sink()
    report, _, _ = _run(
        tmp_path / "found",
        source,
        sink=sink,
        downloads=client,
        library=library,
        tag_reader=reader,
    )
    assert service.calls == [[1001]]
    assert report.download_mismatch == []
    assert sink.appends == [("Playlist A", ["1001"])]


def _patch_library_db(monkeypatch: pytest.MonkeyPatch, events: list[object], database: object) -> None:
    def opener() -> object:
        events.append("open")
        return database

    monkeypatch.setattr("tidal_dl.playlist_sync.cycle.open_library_db", opener)


def _cycle_with_default_library(tmp_path: Path, source: _Source, **kwargs):
    pacing = _ClockRng()
    return run_cycle(
        _wall(2026, 10, 6, 12),
        settings=kwargs.get("settings", _cfg(dry_run=True)),
        sources=[source],
        sink=kwargs.get("sink") or _Sink(),
        ledger=Ledger(tmp_path / "playlist_sync.db"),
        downloads=kwargs.get("downloads") or _Downloads(),
        tag_reader=kwargs.get("tag_reader"),
        clock=pacing.clock,
        rng=pacing,
        sleep=pacing.sleep,
        pacer=TidalApiPacer(delay_min=0, delay_max=0, sleeper=pacing.sleep, clock=pacing.clock),
        auth_state=kwargs.get("auth_state", lambda: "credentials_ready"),
        download_path_ready=kwargs.get("download_path_ready", lambda _path: True),
    )


def test_omitted_library_opens_the_db_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    audio = tmp_path / "example.flac"
    audio.write_bytes(b"audio")
    events: list[object] = []
    titles = {
        "XX0000000001": "Example Song",
        "XX0000000002": "Second Song",
        "XX0000000003": "Third Song",
    }
    misses = {"XX0000000003": 0}

    class FakeDB:
        def tracks_by_isrc(self, isrc: str) -> list[dict]:
            events.append(("lookup", isrc))
            if isrc == "XX0000000003":
                misses[isrc] += 1
                if misses[isrc] == 1:
                    return []
            return [
                {
                    "path": str(audio),
                    "title": titles[isrc],
                    "artist": ARTIST,
                    "duration": 180,
                    "isrc": isrc,
                }
            ]

        def close(self) -> None:
            events.append("close")

    class Service:
        def __init__(self) -> None:
            self.calls: list[list[int]] = []

        def enqueue_download(self, track_ids: list[int]) -> dict:
            self.calls.append(list(track_ids))
            return {"status": "queued", "count": len(track_ids)}

        def job_status_for_track(self, track_id: int) -> dict:
            return {
                "job_id": str(track_id),
                "status": "done",
                "progress": 100.0,
                "title": "Third Song",
                "artist": ARTIST,
                "started_at": 1.0,
                "finished_at": 2.0,
                "error": None,
            }

    _patch_library_db(monkeypatch, events, FakeDB())
    rows = [
        _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180),
        _track("tidal", "1002", "Second Song", isrc="XX0000000002", duration=180),
        _track("tidal", "1003", "Third Song", isrc="XX0000000003", duration=180),
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    service = Service()

    def reader(path: str) -> dict:
        assert path == str(audio)
        return {"title": "Third Song", "artist": ARTIST, "duration": 180, "isrc": "XX0000000003"}

    report = _cycle_with_default_library(
        tmp_path,
        source,
        settings=_cfg(),
        downloads=JobServiceDownloader(service, sleep=lambda _seconds: None),
        tag_reader=reader,
    )
    assert events == [
        "open",
        ("lookup", "XX0000000001"),
        ("lookup", "XX0000000002"),
        ("lookup", "XX0000000003"),
        ("lookup", "XX0000000003"),
        "close",
    ]
    assert report.playlists[0].already_local == 2
    assert report.playlists[0].to_download == 1
    assert service.calls == [[1003]]
    assert report.download_mismatch == []


def test_early_halt_never_opens_the_library_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    events: list[object] = []

    class FakeDB:
        def tracks_by_isrc(self, isrc: str) -> list[dict]:
            events.append(("lookup", isrc))
            return []

        def close(self) -> None:
            events.append("close")

    _patch_library_db(monkeypatch, events, FakeDB())
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    expired = _cycle_with_default_library(
        tmp_path / "auth",
        source,
        auth_state=lambda: "expired",
    )
    assert expired.halted_reason == "auth_state=expired"
    assert events == []

    blocked = _cycle_with_default_library(
        tmp_path / "mount",
        source,
        download_path_ready=lambda _path: False,
    )
    assert blocked.halted_reason == "download_path_unavailable"
    assert events == []


def test_library_db_closes_when_the_cycle_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    audio = tmp_path / "example.flac"
    audio.write_bytes(b"audio")
    events: list[object] = []

    class RaisingDB:
        def tracks_by_isrc(self, isrc: str) -> list[dict]:
            events.append(("lookup", isrc))
            if isrc == "XX0000000002":
                raise RuntimeError("lookup failed")
            return [
                {
                    "path": str(audio),
                    "title": "Example Song",
                    "artist": ARTIST,
                    "duration": 180,
                    "isrc": isrc,
                }
            ]

        def close(self) -> None:
            events.append("close")

    _patch_library_db(monkeypatch, events, RaisingDB())
    rows = [
        _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180),
        _track("tidal", "1002", "Second Song", isrc="XX0000000002", duration=180),
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    # A lookup error is isolated per track. The library handle still closes.
    raised = _cycle_with_default_library(tmp_path / "raise", source)
    assert raised.halted_reason is None
    assert events == [
        "open",
        ("lookup", "XX0000000001"),
        ("lookup", "XX0000000002"),
        "close",
    ]
    assert raised.playlists[0].already_local == 1
    failed = raised.needs_review[0]
    assert "track_error" in failed["reasons"]
    assert failed["error"] == "RuntimeError"
    assert "lookup failed" not in json.dumps(raised.to_dict())

    events.clear()

    class HaltDB:
        def tracks_by_isrc(self, isrc: str) -> list[dict]:
            events.append(("lookup", isrc))
            if isrc == "XX0000000002":
                return []
            return [
                {
                    "path": str(audio),
                    "title": "Example Song",
                    "artist": ARTIST,
                    "duration": 180,
                    "isrc": isrc,
                }
            ]

        def close(self) -> None:
            events.append("close")

    _patch_library_db(monkeypatch, events, HaltDB())
    halted = _cycle_with_default_library(
        tmp_path / "halt",
        source,
        settings=_cfg(),
        downloads=_Downloads({1002: DownloadResult(status="failed", http_status=429, error="429")}),
    )
    assert halted.halted_reason == "429"
    assert events == [
        "open",
        ("lookup", "XX0000000001"),
        ("lookup", "XX0000000002"),
        "close",
    ]


def test_library_lookup_uses_isrc_rows():
    row = _track("tidal", "1008", "Local Song", isrc="XX0000000008", duration=190)

    class Db:
        def tracks_by_isrc(self, isrc: str) -> list[dict]:
            assert isrc == "XX0000000008"
            return [
                {
                    "path": "/music/local.flac",
                    "title": "Local Song",
                    "artist": ARTIST,
                    "duration": 190,
                    "isrc": isrc,
                }
            ]

    found = library_candidates(Db(), row)
    assert found[0].id == "/music/local.flac"
    assert verify(row, found[0]).confidence == "confirmed"


def test_ledger_file_is_not_the_library_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr("tidal_dl.helper.path.path_config_base", lambda: str(tmp_path))
    path = default_ledger_path()
    assert path.name == "playlist_sync.db"
    assert path.name != "library.db"


def test_case_insensitive_playlist_merge(tmp_path: Path):
    tidal = _Source(
        "tidal",
        [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [_track("tidal", "1001", "Example Song")])],
    )
    apple = _Source(
        "apple",
        [(_playlist("apple", "ap-a", "PLAYLIST A", "2026-01-01"), [_track("apple", "a1", "Second Song", duration=200)])],
    )
    report, _, _ = _run(tmp_path, [tidal, apple], settings=_cfg(dry_run=True, max_per_cycle=5))
    assert len(report.playlists) == 1
    assert report.playlists[0].tidal_count == 1
    assert report.playlists[0].apple_count == 1
    assert report.playlists[0].union_count == 2


SONG_NFC = "Canci\u00f3n"
SONG_NFD = unicodedata.normalize("NFD", SONG_NFC)


def _live(tmp_path: Path, base: Path):
    track = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [track])])
    downloads = _Downloads()
    pacing = _ClockRng()
    report = run_cycle(
        _wall(2026, 10, 6, 12),
        settings=_cfg(download_base_path=str(base)),
        sources=[source],
        sink=_Sink(),
        ledger=Ledger(tmp_path / "playlist_sync.db"),
        downloads=downloads,
        library=lambda _item: [],
        tag_reader=_tags_for([track]),
        clock=pacing.clock,
        rng=pacing,
        sleep=pacing.sleep,
        pacer=TidalApiPacer(delay_min=0, delay_max=0, sleeper=pacing.sleep, clock=pacing.clock),
        auth_state=lambda: "credentials_ready",
    )
    return report, downloads


def test_missing_download_path_halts_without_creating_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    missing = tmp_path / "download-missing"
    real_mkdir = Path.mkdir

    def guard(self, *args, **kwargs):
        if Path(self) == missing or missing in Path(self).parents:
            raise AssertionError("download folder was created")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", guard)
    report, downloads = _live(tmp_path, missing)
    assert report.halted_reason == "download_path_unavailable"
    assert downloads.calls == []
    assert not missing.exists()


def test_unmounted_download_path_halts_with_nothing_queued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "local-disk"
    base.mkdir()
    monkeypatch.setattr("tidal_dl.playlist_sync.mount.sys.platform", "linux")
    monkeypatch.setattr("tidal_dl.playlist_sync.mount.os.path.ismount", lambda _path: False)
    report, downloads = _live(tmp_path, base)
    assert report.halted_reason == "download_path_unavailable"
    assert downloads.calls == []
    assert base.is_dir()


def test_unwritable_download_path_halts_with_nothing_queued(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "locked"
    base.mkdir()
    monkeypatch.setattr("tidal_dl.playlist_sync.mount.os.path.ismount", lambda _path: True)
    monkeypatch.setattr("tidal_dl.playlist_sync.mount.os.access", lambda _path, _mode: False)
    report, downloads = _live(tmp_path, base)
    assert report.halted_reason == "download_path_unavailable"
    assert downloads.calls == []
    assert base.is_dir()


def test_writable_mount_still_downloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "volume"
    base.mkdir()
    monkeypatch.setattr("tidal_dl.playlist_sync.mount.os.path.ismount", lambda _path: True)
    report, downloads = _live(tmp_path, base)
    assert report.halted_reason is None
    assert downloads.calls == [[1001]]


def test_macos_network_volume_uses_device_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "share"
    base.mkdir()
    monkeypatch.setattr("tidal_dl.playlist_sync.mount.os.path.isdir", lambda _path: True)
    monkeypatch.setattr("tidal_dl.playlist_sync.mount.os.path.ismount", lambda _path: False)
    monkeypatch.setattr("tidal_dl.playlist_sync.mount.sys.platform", "darwin")

    def other_device(path: str):
        return SimpleNamespace(st_dev=1 if path == "/" else 2)

    monkeypatch.setattr("tidal_dl.playlist_sync.mount.os.stat", other_device)
    assert download_path_available(str(base)) is True

    monkeypatch.setattr("tidal_dl.playlist_sync.mount.os.stat", lambda _path: SimpleNamespace(st_dev=1))
    assert download_path_available(str(base)) is False


def test_nfd_and_nfc_playlist_title_and_path_match(tmp_path: Path):
    assert SONG_NFD != SONG_NFC
    assert normalize_playlist_name(SONG_NFD) == normalize_playlist_name(SONG_NFC)
    assert normalize_title(SONG_NFD) == normalize_title(SONG_NFC)
    nfd_track = _track("tidal", "1001", SONG_NFD, duration=180)
    nfc_track = _track("apple", "a1", SONG_NFC, duration=181)
    assert nfd_track.title == nfc_track.title == SONG_NFC
    assert same_recording(nfd_track, _track("apple", "a1", SONG_NFC, duration=180))
    assert name_allowed(SONG_NFD, (SONG_NFC,))

    nfd_path = unicodedata.normalize("NFD", f"/music/{SONG_NFC}/track.flac")
    nfc_file = f"/music/{SONG_NFC}/track.flac"
    assert nfd_path != nfc_file
    assert nfc_path(nfd_path) == nfc_path(nfc_file)
    prefix = unicodedata.normalize("NFD", f"/music/{SONG_NFC}")
    assert apply_prefix_map(nfd_path, {prefix: f"/library/{SONG_NFC}"}) == f"/library/{SONG_NFC}/track.flac"
    windows = unicodedata.normalize("NFD", rf"D:\Music\{SONG_NFC}\track.flac")
    assert apply_prefix_map(windows, {r"D:\Music": "/library"}) == f"/library/{SONG_NFC}/track.flac"
    assert apply_prefix_map(r"D:\Music\Artist\track.flac", {r"D:\Music": "/music"}) == "/music/Artist/track.flac"
    assert apply_prefix_map(r"D:\Music\Artist\track.flac", {r"D:\Music": r"E:\Library"}) == r"E:\Library\Artist\track.flac"
    assert apply_prefix_map("/music/Artist/track.flac", {"/music": "/library"}) == "/library/Artist/track.flac"
    assert apply_prefix_map(r"D:\Musical\track.flac", {r"D:\Music": "/music"}) == r"D:\Musical\track.flac"
    assert apply_prefix_map(
        r"D:\Music\Artist\track.flac",
        {r"D:\Music": "/music", r"D:\Music\Artist": "/music/Artist"},
    ) == "/music/Artist/track.flac"

    tidal = _Source("tidal", [(_playlist("tidal", "pl-a", SONG_NFD, "2026-01-01"), [nfd_track])])
    apple = _Source("apple", [(_playlist("apple", "ap-a", SONG_NFC, "2026-01-01"), [nfc_track])])
    seen: list[str] = []

    def reader(path: str) -> dict:
        seen.append(path)
        return {"title": SONG_NFC, "artist": ARTIST, "duration": 180, "isrc": "XX0000000001"}

    report, _, _ = _run(
        tmp_path,
        [tidal, apple],
        settings=_cfg(max_per_cycle=5),
        downloads=_Downloads({1001: DownloadResult(status="completed", path=nfd_path)}),
        tag_reader=reader,
        path_prefixes={prefix: f"/library/{SONG_NFC}"},
    )
    assert len(report.playlists) == 1
    assert report.playlists[0].name == SONG_NFC
    assert report.playlists[0].tidal_count == 1
    assert report.playlists[0].apple_count == 1
    assert seen == [f"/library/{SONG_NFC}/track.flac"]


def test_stale_library_row_is_not_present_unless_plex_confirms(tmp_path: Path):
    """A library row is probed at its stored spelling before the NFC form.

    The row below is already NFD. Neither spelling exists, so the file is
    stale and the track is still downloaded.
    """
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    missing = unicodedata.normalize("NFD", f"/music/{SONG_NFC}.flac")
    looked: list[str] = []

    def exists(path: str) -> bool:
        looked.append(path)
        return False

    def library(_track: Track) -> list[Candidate]:
        return [_candidate("Example Song", isrc="XX0000000001", ident="row-1", path=missing)]

    empty = _Sink()
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path / "missing",
        source,
        sink=empty,
        downloads=downloads,
        library=library,
        tag_reader=_tags_for([row]),
        file_exists=exists,
    )
    assert looked == [missing, nfc_path(missing), "/music/1001.flac"]
    assert downloads.calls == [[1001]]
    assert report.playlists[0].to_download == 1
    assert report.playlists[0].already_local == 0
    assert "stale_library_row" in report.playlists[0].tracks[0]["reasons"]

    plex_hit = _track("plex", "plex-1", "Example Song", isrc="XX0000000001", duration=180)
    sink = _Sink(found=[plex_hit])
    held = _Downloads()
    report, _, _ = _run(
        tmp_path / "plex",
        source,
        sink=sink,
        downloads=held,
        library=library,
        file_exists=exists,
    )
    assert held.calls == []
    assert report.playlists[0].to_download == 0
    assert report.playlists[0].already_local == 1
    assert report.playlists[0].tracks[0]["action"] == "append"
    assert "stale_library_row" in report.playlists[0].tracks[0]["reasons"]
    assert sink.appends == [("Playlist A", ["plex-1"])]


def test_plex_index_appends_when_library_db_has_no_row(tmp_path: Path):
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    plex_hit = _track("plex", "plex-1", "Example Song", isrc="XX0000000001", duration=180)
    sink = _Sink(found=[plex_hit])
    downloads = _Downloads()
    report, _, _ = _run(tmp_path, source, sink=sink, downloads=downloads, library=lambda _item: [])
    assert downloads.calls == []
    assert sink.find_calls == ["1001"]
    assert sink.appends == [("Playlist A", ["plex-1"])]
    assert report.playlists[0].already_local == 1
    assert report.playlists[0].to_download == 0


def test_plex_cover_and_other_artist_are_not_accepted(tmp_path: Path):
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    cover = _track("plex", "cover-1", "Example Song (Cover)", artist=OTHER, duration=180, isrc="XX0000000099")
    other = _track("plex", "other-1", "Example Song", artist=OTHER, duration=180, isrc="XX0000000098")
    sink = _Sink(found=[cover, other])
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        source,
        sink=sink,
        downloads=downloads,
        library=lambda _item: [],
        tag_reader=_tags_for([row]),
    )
    assert sink.find_calls == ["1001"]
    assert downloads.calls == [[1001]]
    assert report.playlists[0].already_local == 0
    assert report.playlists[0].to_download == 1
    assert all("cover-1" not in ids and "other-1" not in ids for _name, ids in sink.appends)
    assert report.needs_review == []


def test_library_candidate_without_a_path_is_stale(tmp_path: Path):
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])

    def library(_track: Track) -> list[Candidate]:
        return [_candidate("Example Song", isrc="XX0000000001", ident="row-1", path="")]

    report, _, _ = _run(tmp_path, source, library=library, settings=_cfg(dry_run=True))
    playlist = report.playlists[0]
    assert playlist.already_local == 0
    assert playlist.to_download == 1
    assert "stale_library_row" in playlist.tracks[0]["reasons"]


def test_completed_download_without_a_path_needs_an_existing_library_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    downloads = _Downloads({1001: DownloadResult(status="completed", path=None)})
    sink = _Sink()

    def removed(*_args, **_kwargs):
        raise AssertionError("file deleted")

    monkeypatch.setattr(os, "remove", removed)
    monkeypatch.setattr(os, "unlink", removed)
    report, _, _ = _run(tmp_path / "missing", source, sink=sink, downloads=downloads, library=lambda _item: [])
    assert sink.appends == []
    assert report.added == []
    assert report.download_mismatch
    assert report.download_mismatch[0]["status"] == "download_mismatch"
    assert "downloaded_file_not_found" in report.download_mismatch[0]["reasons"]

    audio = tmp_path / "example.flac"
    audio.write_bytes(b"audio")
    found = _Sink()
    again = _Downloads({1001: DownloadResult(status="completed", path=None)})
    lookups = {"n": 0}

    def library(_track: Track) -> list[Candidate]:
        lookups["n"] += 1
        if lookups["n"] == 1:
            return []
        return [_candidate("Example Song", isrc="XX0000000001", ident="row-1", path=str(audio))]

    def reader(path: str) -> dict:
        assert path == str(audio)
        return {"title": "Example Song", "artist": ARTIST, "duration": 180, "isrc": "XX0000000001"}

    report, _, _ = _run(
        tmp_path / "found",
        source,
        sink=found,
        downloads=again,
        library=library,
        tag_reader=reader,
    )
    assert report.download_mismatch == []
    assert found.appends == [("Playlist A", ["1001"])]


def test_append_error_after_a_partial_write_is_not_retried(tmp_path: Path):
    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    audio = tmp_path / "example.flac"
    audio.write_bytes(b"audio")

    class PartialSink:
        def __init__(self) -> None:
            self.calls = 0

        def list_tracks(self, name: str) -> list[Track]:
            return []

        def find(self, track: Track) -> list[Track]:
            return []

        def append(
            self, name: str, tracks: list[Track], paths: list[str | None] | None = None
        ) -> AppendResult:
            self.calls += 1
            raise TypeError("write failed after rows were added")

    sink = PartialSink()

    def library(_item: Track) -> list[Candidate]:
        return [_candidate("Example Song", isrc="XX0000000001", ident="row-1", path=str(audio))]

    # Append is not retried. The error stays on this track and drops the partial added row.
    report, store, _pacing = _run(tmp_path, source, sink=sink, library=library)
    assert sink.calls == 1
    assert report.halted_reason is None
    assert report.added == []
    assert report.playlists[0].already_local == 0
    failed = report.needs_review[0]
    assert "track_error" in failed["reasons"]
    assert failed["error"] == "TypeError"
    assert "write failed after rows were added" not in json.dumps(report.to_dict())
    stored = store.get_track("tidal", "1001", normalize_playlist_name("Playlist A"))
    assert stored is not None
    assert stored["status"] != "needs_review"


def _titles(entries: list[dict]) -> list[str]:
    return [item["source_track"]["title"] for item in entries]


def _local_library(fail_id: str | None = None, exc: Exception | None = None):
    def library(track: Track) -> list[Candidate]:
        if fail_id is not None and track.source_track_id == fail_id:
            raise exc or RuntimeError("lookup failed")
        return [
            _candidate(
                track.title,
                isrc=track.isrc,
                ident=track.source_track_id,
                path=f"/music/{track.source_track_id}.flac",
            )
        ]

    return library


def test_one_failed_track_does_not_stop_the_cycle(tmp_path: Path):
    class TrackLookupError(Exception):
        pass

    rows = [
        _track("tidal", "1001", "Track One", isrc="XX0000000001"),
        _track("tidal", "1002", "Track Two", isrc="XX0000000002"),
        _track("tidal", "1003", "Track Three", isrc="XX0000000003"),
        _track("tidal", "1004", "Track Four", isrc="XX0000000004"),
        _track("tidal", "1005", "Track Five", isrc="XX0000000005"),
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    report, _store, _pacing = _run(
        tmp_path,
        source,
        library=_local_library("1002", TrackLookupError("hidden detail")),
        file_exists=lambda _path: True,
    )
    assert report.halted_reason is None
    assert _titles(report.added) == ["Track One", "Track Three", "Track Four", "Track Five"]
    assert report.playlists[0].already_local == 4
    assert len(report.playlists[0].tracks) == 5
    failed = report.needs_review[0]
    assert failed["source_track"]["title"] == "Track Two"
    assert failed["status"] == "needs_review"
    assert "track_error" in failed["reasons"]
    assert failed["error"] == "TrackLookupError"
    dumped = json.dumps(report.to_dict())
    assert "hidden detail" not in dumped
    assert "TrackLookupError" in dumped


def test_tag_reader_error_rolls_queued_status_back_to_seen(tmp_path: Path):
    class TagReadError(Exception):
        pass

    rows = [
        _track("tidal", "1001", "Track One", isrc="XX0000000001"),
        _track("tidal", "1002", "Track Two", isrc="XX0000000002"),
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    downloads = _Downloads()

    def reader(path: str) -> dict:
        if path.endswith("/1001.flac"):
            raise TagReadError("corrupt bytes")
        return {"title": "Track Two", "artist": ARTIST, "duration": 180, "isrc": "XX0000000002"}

    report, store, _pacing = _run(
        tmp_path,
        source,
        downloads=downloads,
        library=lambda _track: [],
        tag_reader=reader,
    )
    assert report.halted_reason is None
    assert downloads.calls == [[1001], [1002]]
    assert _titles(report.added) == ["Track Two"]
    assert report.playlists[0].to_download == 1
    assert report.playlists[0].union_count == 1
    failed = report.needs_review[0]
    assert failed["source_track"]["title"] == "Track One"
    assert "track_error" in failed["reasons"]
    assert failed["error"] == "TagReadError"
    assert "corrupt bytes" not in json.dumps(report.to_dict())
    stored = store.get_track("tidal", "1001", normalize_playlist_name("Playlist A"))
    assert stored is not None
    assert stored["status"] == "seen"


def test_search_error_continues_with_the_next_apple_track(tmp_path: Path):
    class SearchError(Exception):
        pass

    rows = [
        _track("apple", "a1", "Apple One", isrc="XX0000000011"),
        _track("apple", "a2", "Apple Two", isrc="XX0000000012"),
    ]
    source = _Source("apple", [(_playlist("apple", "pl-a", "Playlist A", "2026-01-01"), rows)])

    def search(track: Track) -> list[Candidate]:
        if track.source_track_id == "a1":
            raise SearchError("search unavailable")
        return [_candidate(track.title, isrc=track.isrc, ident="2002", duration=180)]

    def reader(path: str) -> dict:
        assert path.endswith("/2002.flac")
        return {"title": "Apple Two", "artist": ARTIST, "duration": 180, "isrc": "XX0000000012"}

    report, _store, _pacing = _run(
        tmp_path,
        source,
        library=lambda _track: [],
        search=search,
        tag_reader=reader,
    )
    assert report.halted_reason is None
    assert _titles(report.added) == ["Apple Two"]
    failed = report.needs_review[0]
    assert failed["source_track"]["title"] == "Apple One"
    assert "track_error" in failed["reasons"]
    assert failed["error"] == "SearchError"
    assert "search unavailable" not in json.dumps(report.to_dict())


def test_sink_append_error_does_not_leave_a_stale_added_entry(tmp_path: Path):
    class AppendError(Exception):
        pass

    class FlakySink(_Sink):
        def append(
            self, name: str, tracks: list[Track], paths: list[str | None] | None = None
        ) -> AppendResult:
            if any(track.source_track_id == "1002" for track in tracks):
                raise AppendError("append failed")
            return super().append(name, tracks, paths)

    rows = [
        _track("tidal", "1001", "Track One", isrc="XX0000000001"),
        _track("tidal", "1002", "Track Two", isrc="XX0000000002"),
        _track("tidal", "1003", "Track Three", isrc="XX0000000003"),
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    report, _store, _pacing = _run(
        tmp_path,
        source,
        sink=FlakySink(),
        library=_local_library(),
        file_exists=lambda _path: True,
    )
    assert report.halted_reason is None
    assert _titles(report.added) == ["Track One", "Track Three"]
    assert all(item["source_track"]["title"] != "Track Two" for item in report.added)
    failed = report.needs_review[0]
    assert failed["source_track"]["title"] == "Track Two"
    assert failed["status"] == "needs_review"
    assert "track_error" in failed["reasons"]
    assert failed["error"] == "AppendError"
    assert "append failed" not in json.dumps(report.to_dict())


@pytest.mark.parametrize("code", [401, 429])
def test_track_status_code_still_halts_the_cycle(tmp_path: Path, code: int):
    class Coded(Exception):
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code
            super().__init__("rate or auth")

    rows = [
        _track("tidal", "1001", "Track One", isrc="XX0000000001"),
        _track("tidal", "1002", "Track Two", isrc="XX0000000002"),
    ]
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    downloads = _Downloads()
    report, _store, _pacing = _run(
        tmp_path,
        source,
        downloads=downloads,
        library=_local_library("1001", Coded(code)),
        file_exists=lambda _path: True,
    )
    assert report.halted_reason == str(code)
    assert downloads.calls == []
    assert _titles(report.added) == []


def test_playlist_list_error_records_source_error_and_continues(tmp_path: Path):
    class BrokenSource:
        name = "apple"

        def list_playlists(self) -> list[PlaylistRef]:
            raise ValueError("list failed")

        def list_tracks(self, playlist: PlaylistRef) -> list[Track]:
            raise AssertionError("list_tracks called")

    row = _track("tidal", "1001", "Track One", isrc="XX0000000001")
    tidal = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    report, _store, _pacing = _run(
        tmp_path,
        [BrokenSource(), tidal],
        library=_local_library(),
        file_exists=lambda _path: True,
    )
    assert report.halted_reason is None
    assert report.source_errors == [
        {"source": "apple", "playlist": None, "status": "source_error", "error": "ValueError"}
    ]
    assert report.to_dict()["source_errors"] == report.source_errors
    assert [item.name for item in report.playlists] == ["Playlist A"]
    assert _titles(report.added) == ["Track One"]
    assert "list failed" not in json.dumps(report.to_dict())


def test_track_list_error_records_source_error_and_continues(tmp_path: Path):
    class FlakySource(_Source):
        def list_tracks(self, playlist: PlaylistRef) -> list[Track]:
            self.track_calls.append(playlist.source_playlist_id)
            if playlist.source_playlist_id == "pl-a":
                raise OSError("unread")
            return list(self._rows[playlist.source_playlist_id][1])

    row_b = _track("tidal", "1002", "Track Two", isrc="XX0000000002", playlist_name="Playlist B")
    source = FlakySource(
        "tidal",
        [
            (_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [
                _track("tidal", "1001", "Track One", isrc="XX0000000001"),
            ]),
            (_playlist("tidal", "pl-b", "Playlist B", "2026-01-01"), [row_b]),
        ],
    )
    report, _store, _pacing = _run(
        tmp_path,
        source,
        library=_local_library(),
        file_exists=lambda _path: True,
    )
    assert report.halted_reason is None
    assert report.source_errors == [
        {"source": "tidal", "playlist": "Playlist A", "status": "source_error", "error": "OSError"}
    ]
    assert _titles(report.added) == ["Track Two"]
    assert "unread" not in json.dumps(report.to_dict())


def test_sink_list_error_skips_that_playlist(tmp_path: Path):
    class SelectiveSink(_Sink):
        def list_tracks(self, name: str) -> list[Track]:
            if name == "Playlist A":
                raise RuntimeError("list failed")
            return []

    row_b = _track("tidal", "1002", "Track Two", isrc="XX0000000002", playlist_name="Playlist B")
    source = _Source(
        "tidal",
        [
            (_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [
                _track("tidal", "1001", "Track One", isrc="XX0000000001"),
            ]),
            (_playlist("tidal", "pl-b", "Playlist B", "2026-01-01"), [row_b]),
        ],
    )
    report, _store, _pacing = _run(
        tmp_path,
        source,
        sink=SelectiveSink(),
        library=_local_library(),
        file_exists=lambda _path: True,
    )
    assert report.halted_reason is None
    assert report.source_errors == [
        {"source": "plex", "playlist": "Playlist A", "status": "source_error", "error": "RuntimeError"}
    ]
    assert [item.name for item in report.playlists] == ["Playlist B"]
    assert _titles(report.added) == ["Track Two"]
    assert "list failed" not in json.dumps(report.to_dict())


def test_internal_error_closes_owned_ledger_and_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog):
    from tidal_dl.playlist_sync import cycle as cycle_mod
    from tidal_dl.playlist_sync.ledger import Ledger as LedgerCls

    caplog.set_level("ERROR")
    closed = {"ledger": 0, "library": 0}
    real_ledger_close = LedgerCls.close
    real_handle_close = cycle_mod._LibraryHandle.close

    def ledger_close(self) -> None:
        closed["ledger"] += 1
        real_ledger_close(self)

    def handle_close(self) -> None:
        closed["library"] += 1
        real_handle_close(self)

    monkeypatch.setattr(LedgerCls, "close", ledger_close)
    monkeypatch.setattr(cycle_mod._LibraryHandle, "close", handle_close)

    def boom(*args, **kwargs):
        report = kwargs.get("report", args[-1] if args else None)
        if getattr(report, "source_errors", None) is not None and hasattr(report, "source_errors"):
            report.source_errors.append(
                {"source": "marker", "playlist": None, "status": "source_error", "error": "Marker"}
            )
        raise RuntimeError("collect failed")

    monkeypatch.setattr(cycle_mod, "_collect_groups", boom)
    row = _track("tidal", "1001", "Track One", isrc="XX0000000001")
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    pacing = _ClockRng()
    report = run_cycle(
        _wall(2026, 10, 6, 12),
        settings=_cfg(),
        sources=[source],
        sink=_Sink(),
        downloads=_Downloads(),
        clock=pacing.clock,
        rng=pacing,
        sleep=pacing.sleep,
        pacer=TidalApiPacer(delay_min=0, delay_max=0, sleeper=pacing.sleep, clock=pacing.clock),
        auth_state=lambda: "credentials_ready",
        download_path_ready=lambda _path: True,
    )
    assert report.halted_reason == "internal_error"
    assert report.source_errors == [
        {"source": "marker", "playlist": None, "status": "source_error", "error": "Marker"}
    ]
    assert "collect failed" not in json.dumps(report.to_dict())
    assert "playlist sync cycle failed" in caplog.text
    assert closed == {"ledger": 1, "library": 1}


def _all_needs_review(report) -> list[dict]:
    rows = list(report.needs_review)
    for playlist in report.playlists:
        rows.extend(playlist.needs_review)
    return rows


def _assert_needs_review_has_reason(entries: list[dict], code: str) -> None:
    assert entries, f"expected needs_review entries for {code}"
    for entry in entries:
        assert entry.get("reasons"), entry
    assert any(code in entry.get("reasons", []) for entry in entries), (code, entries)


def test_needs_review_entries_always_carry_specific_reasons(tmp_path: Path):
    apple = _track("apple", "a7", "Ambiguous Song", duration=230)
    apple_source = _Source("apple", [(_playlist("apple", "ap-a", "Playlist A", "2026-01-01"), [apple])])

    def search_ambiguous(_track: Track) -> list[Candidate]:
        return [
            _candidate("Ambiguous Song", duration=230, ident="2001", isrc="XX0000000011"),
            _candidate("Ambiguous Song", duration=230, ident="2002", isrc="XX0000000012"),
        ]

    report, _, _ = _run(tmp_path / "multi-search", apple_source, search=search_ambiguous)
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "multiple_search_matches")
    assert entries[0]["candidate_source"] == "tidal_search"

    tidal = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    plex_pair = [
        _track("plex", "p10", "Example Song", isrc="XX0000000001", duration=180),
        _track("plex", "p11", "Example Song", isrc="XX0000000001", duration=180),
    ]
    plex_source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [tidal])])
    report, _, _ = _run(
        tmp_path / "multi-plex",
        plex_source,
        sink=_Sink(found=plex_pair),
        library=lambda _item: [],
    )
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "multiple_plex_matches")
    assert entries[0]["candidate_source"] == "plex_library"

    tidal_isrc = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    plex_other_title = _track("plex", "p9", "Different Title", isrc="XX0000000001", duration=180)
    report, _, _ = _run(
        tmp_path / "same-isrc",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [tidal_isrc])]),
        sink=_Sink([plex_other_title]),
    )
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "same_isrc_in_plex_playlist")
    assert entries[0]["candidate_source"] == "plex_playlist"

    borderline = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    plex_border = _track("plex", "p8", "Example Song", isrc="XX0000000001", duration=184)
    report, _, _ = _run(
        tmp_path / "plex-border",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [borderline])]),
        sink=_Sink([plex_border]),
    )
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "duration_borderline")
    assert entries[0]["candidate_source"] == "plex_playlist"

    local_row = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    other_file = tmp_path / "other.flac"
    other_file.write_bytes(b"x")

    def library_mismatch(track: Track) -> list[Candidate]:
        if track.isrc == "XX0000000001":
            return [
                _candidate(
                    "Example Song",
                    artist=OTHER,
                    isrc="XX0000000001",
                    ident="row-1",
                    path=str(other_file),
                )
            ]
        return []

    report, _, _ = _run(
        tmp_path / "local-review",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [local_row])]),
        library=library_mismatch,
    )
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "isrc_artist_mismatch")
    assert entries[0]["candidate_source"] == "local_library"

    mismatch_row = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    ledger = Ledger(tmp_path / "ledger-mismatch.db")
    ledger.set_status(
        mismatch_row,
        normalize_playlist_name("Playlist A"),
        LedgerStatus.DOWNLOAD_MISMATCH,
        seen_at="2026-10-06T00:00:00+00:00",
    )
    report, _, _ = _run(
        tmp_path / "ledger-mismatch",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [mismatch_row])]),
        ledger=ledger,
    )
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "download_mismatch")

    missing_row = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    ledger_missing = Ledger(tmp_path / "ledger-missing.db")
    ledger_missing.set_status(
        missing_row,
        normalize_playlist_name("Playlist A"),
        LedgerStatus.DOWNLOADED,
        seen_at="2026-10-06T00:00:00+00:00",
        local_path=str(tmp_path / "gone.flac"),
    )
    report, _, _ = _run(
        tmp_path / "file-missing",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [missing_row])]),
        ledger=ledger_missing,
        file_exists=lambda _path: False,
    )
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "file_missing")

    class TrackLookupError(Exception):
        pass

    report, _, _ = _run(
        tmp_path / "track-error",
        _Source(
            "tidal",
            [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [_track("tidal", "1001", "Track One")])],
        ),
        library=_local_library("1001", TrackLookupError("hidden")),
        file_exists=lambda _path: True,
    )
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "track_error")

    tag_row = _track("tidal", "1001", "Example Song", isrc="XX0000000001")
    target = tmp_path / "1001.flac"
    target.write_bytes(b"keep")
    report, _, _ = _run(
        tmp_path / "post-download",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [tag_row])]),
        downloads=_Downloads({1001: DownloadResult(status="completed", path=str(target))}),
        tag_reader=lambda _path: {
            "title": "Example Song",
            "artist": OTHER,
            "duration": 180,
            "isrc": "XX0000000001",
        },
    )
    entries = _all_needs_review(report)
    _assert_needs_review_has_reason(entries, "isrc_artist_mismatch")
    assert report.download_mismatch[0]["candidate_source"] == "downloaded_file"


def test_duplicate_in_source_downloads_and_appends_once(tmp_path: Path):
    first = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    later = _track("tidal", "1002", "Example Song", isrc="XX0000000001", duration=181)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [first, later])])
    sink = _Sink()
    downloads = _Downloads({1001: DownloadResult(status="completed", path=str(tmp_path / "1001.flac"))})
    report, _, _ = _run(
        tmp_path,
        source,
        sink=sink,
        downloads=downloads,
        tag_reader=_tags_for([first]),
    )
    assert downloads.calls == [[1001]]
    assert len(sink.appends) == 1
    assert report.playlists[0].duplicates_in_source == 1
    dup_entries = [item for item in report.playlists[0].tracks if item.get("status") == "duplicate_in_source"]
    assert len(dup_entries) == 1
    assert dup_entries[0]["reasons"] == ["duplicate_in_source"]


def test_duplicate_in_source_after_local_match_appends_once(tmp_path: Path):
    audio = tmp_path / "local.flac"
    audio.write_bytes(b"local")
    first = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    later = _track("tidal", "1002", "Example Song", isrc="XX0000000001", duration=181)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [first, later])])
    sink = _Sink()

    def library(track: Track) -> list[Candidate]:
        if track.isrc == "XX0000000001":
            return [_candidate("Example Song", isrc="XX0000000001", ident="row-1", path=str(audio))]
        return []

    downloads = _Downloads()
    report, _, _ = _run(tmp_path, source, sink=sink, downloads=downloads, library=library)
    assert downloads.calls == []
    assert len(sink.appends) == 1
    assert report.playlists[0].duplicates_in_source == 1


def test_isrc_duplicate_in_source_appends_once_and_reviews_the_copy(tmp_path: Path):
    """Same ISRC twice: the confirm appends once. The second copy is review, as a non-ISRC duplicate already is."""
    from tidal_dl.playlist_sync.dry_run import planned_lines

    audio = tmp_path / "smooth.flac"
    audio.write_bytes(b"local")
    code = "USRC17607839"
    first = _track("tidal", "1001", "Smooth", isrc=code, duration=180)
    later = _track("tidal", "1002", "Smooth", isrc=code, duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [first, later])])
    sink = _Sink()

    def library(track: Track) -> list[Candidate]:
        if track.isrc == code:
            return [_candidate("Smooth", isrc=code, ident="row-1", path=str(audio), duration=180)]
        return []

    report, _, _ = _run(tmp_path, source, sink=sink, downloads=_Downloads(), library=library)
    assert sink.appends == [("Playlist A", ["1001"])]
    playlist = report.playlists[0]
    appends = [item for item in playlist.tracks if item.get("action") == "append"]
    assert len(appends) == 1
    copies = [item for item in playlist.tracks if item.get("status") == "duplicate_in_source"]
    assert len(copies) == 1
    assert copies[0]["action"] == "review"
    assert copies[0]["confidence"] == "review"
    assert [line for line in planned_lines(report) if line.startswith("would add:")] == [
        "would add: Example Artist — Smooth"
    ]


def test_duplicate_recording_second_cycle_skips_when_plex_has_track(tmp_path: Path):
    first = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    later = _track("tidal", "1002", "Example Song", isrc="XX0000000001", duration=181)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [first, later])])
    sink = _Sink()
    downloads = _Downloads({1001: DownloadResult(status="completed", path=str(tmp_path / "1001.flac"))})
    ledger = Ledger(tmp_path / "playlist_sync.db")
    _, _, _ = _run(
        tmp_path,
        source,
        sink=sink,
        downloads=downloads,
        ledger=ledger,
        tag_reader=_tags_for([first]),
    )
    assert downloads.calls == [[1001]]
    assert len(sink.appends) == 1

    downloads_again = _Downloads()
    report2, _, _ = _run(tmp_path, source, sink=sink, downloads=downloads_again, ledger=ledger)
    assert downloads_again.calls == []
    assert len(sink.appends) == 1
    assert report2.playlists[0].to_download == 0


def test_duplicate_recording_pending_plex_replay_does_not_redownload(tmp_path: Path):
    first = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    later = _track("tidal", "1002", "Example Song", isrc="XX0000000001", duration=181)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [first, later])])

    class PendingSink(_Sink):
        def append(self, name: str, tracks: list[Track], paths: list[str | None] | None = None):
            return AppendResult(status="pending_plex")

    sink = PendingSink()
    downloads = _Downloads({1001: DownloadResult(status="completed", path=str(tmp_path / "1001.flac"))})
    ledger = Ledger(tmp_path / "playlist_sync.db")
    report, _, _ = _run(
        tmp_path,
        source,
        sink=sink,
        downloads=downloads,
        ledger=ledger,
        tag_reader=_tags_for([first]),
    )
    assert downloads.calls == [[1001]]
    assert report.pending_plex

    downloads_again = _Downloads()
    report2, _, _ = _run(tmp_path, source, sink=sink, downloads=downloads_again, ledger=ledger)
    assert downloads_again.calls == []
    assert len([item for item in report2.pending_plex if item["source_track"]["title"] == "Example Song"]) <= 1


@pytest.mark.parametrize(
    "status",
    [
        "pending_plex",
        "refused_smart",
        "unmapped_path",
        "failed",
        "dry_run",
        "removed_in_plex",
        "plex_unavailable",
    ],
)
@pytest.mark.parametrize("held", ["downloaded", "local_library", "plex_library"])
def test_held_copy_stays_in_its_bucket_after_a_later_settle(tmp_path: Path, status: str, held: str):
    """A finished download or local match is still that copy when Plex settles later."""

    class SettleSink(_Sink):
        def append(self, name: str, tracks: list[Track], paths: list[str | None] | None = None):
            return AppendResult(status=status)

    row = _track("tidal", "1001", "Example Song", isrc="XX0000000001", duration=180)
    source = _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])])
    plex_hit = _track("plex", "plex-1", "Example Song", isrc="XX0000000001", duration=180)
    path = str(tmp_path / "1001.flac")
    sink = SettleSink(found=[plex_hit] if held == "plex_library" else [])
    downloads = _Downloads({1001: DownloadResult(status="completed", path=path)} if held == "downloaded" else {})

    def library(track: Track) -> list[Candidate]:
        if held != "local_library":
            return []
        return [_candidate(track.title, isrc=track.isrc, ident="row-1", path=path)]

    report, _, _ = _run(
        tmp_path,
        source,
        sink=sink,
        downloads=downloads,
        library=library,
        tag_reader=_tags_for([row]),
        file_exists=lambda candidate: candidate == path or held == "local_library",
    )
    playlist = report.playlists[0]
    assert report.added == []
    if held == "downloaded":
        assert _titles(report.downloaded) == ["Example Song"]
        assert playlist.already_local == 0
        assert downloads.calls == [[1001]]
    else:
        assert report.downloaded == []
        assert playlist.already_local == 1
        assert downloads.calls == []
    if status == "pending_plex":
        assert _titles(report.pending_plex) == ["Example Song"]
        assert report.plex_errors == []
    elif status == "dry_run":
        assert report.pending_plex == []
        assert report.plex_errors == []
        assert playlist.tracks[-1]["status"] == "dry_run"
    elif status == "removed_in_plex":
        assert _titles(report.removed_in_plex) == ["Example Song"]
        assert report.plex_errors == []
        assert playlist.removed_in_plex == 1
    elif status == "plex_unavailable":
        assert report.halted_reason == "plex_unavailable"
        assert report.plex_errors == []
        assert report.removed_in_plex == []
    else:
        assert _titles(report.plex_errors) == ["Example Song"]
        assert report.pending_plex == []


class _PlaylistScopedSink:
    def __init__(self) -> None:
        self.appends: list[tuple[str, list[str]]] = []
        self._plex: dict[str, list[Track]] = {}

    def list_tracks(self, name: str) -> list[Track]:
        return list(self._plex.get(normalize_playlist_name(name), []))

    def append(
        self, name: str, tracks: list[Track], paths: list[str | None] | None = None
    ) -> AppendResult:
        self.appends.append((name, [track.source_track_id for track in tracks]))
        key = normalize_playlist_name(name)
        self._plex.setdefault(key, []).extend(tracks)
        return AppendResult(status="added")

    def find(self, track: Track) -> list[Track]:
        return []


def test_same_recording_across_playlists_downloads_once_per_cycle(tmp_path: Path):
    shared_isrc = "XX0000000099"
    row_a = _track("tidal", "1001", "Shared Song", isrc=shared_isrc, playlist_name="Playlist A")
    row_b = _track("tidal", "1002", "Shared Song", isrc=shared_isrc, duration=181, playlist_name="Playlist B")
    source = _Source(
        "tidal",
        [
            (_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row_a]),
            (_playlist("tidal", "pl-b", "Playlist B", "2026-01-01"), [row_b]),
        ],
    )
    downloads = _Downloads({1001: DownloadResult(status="completed", path=str(tmp_path / "1001.flac"))})
    report, _, _ = _run(
        tmp_path,
        source,
        sink=_PlaylistScopedSink(),
        downloads=downloads,
        settings=_cfg(allowlist=("Playlist A", "Playlist B")),
        tag_reader=_tags_for([row_a]),
    )
    assert sum(len(call) for call in downloads.calls) == 1
    deferred = [item for item in report.skipped if item.get("status") == "deferred_duplicate"]
    assert len(deferred) == 1
    assert deferred[0]["reasons"] == ["downloaded_this_cycle"]


def test_failed_download_does_not_claim_recording_for_sibling_playlist(tmp_path: Path):
    shared_isrc = "XX0000000098"
    row_a = _track("tidal", "1001", "Shared Song", isrc=shared_isrc, playlist_name="Playlist A")
    row_b = _track("tidal", "1002", "Shared Song", isrc=shared_isrc, duration=181, playlist_name="Playlist B")
    source = _Source(
        "tidal",
        [
            (_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row_a]),
            (_playlist("tidal", "pl-b", "Playlist B", "2026-01-01"), [row_b]),
        ],
    )
    downloads = _Downloads(
        {
            1001: DownloadResult(status="failed", path=""),
            1002: DownloadResult(status="completed", path=str(tmp_path / "1002.flac")),
        }
    )
    report, _, _ = _run(
        tmp_path,
        source,
        sink=_PlaylistScopedSink(),
        downloads=downloads,
        settings=_cfg(allowlist=("Playlist A", "Playlist B")),
        tag_reader=_tags_for([row_b]),
    )
    assert downloads.calls == [[1001], [1002]]
    assert not [item for item in report.skipped if item.get("status") == "deferred_duplicate"]


def test_isrc_match_with_comma_artist_list_confirms_on_lead_artist():
    source = _track("tidal", "1101", "Example Song", artist=f"{ARTIST}, {OTHER}", isrc="XX0000000101")
    lead_only = verify(source, _candidate("Example Song", artist=ARTIST, isrc="XX0000000101"))
    assert lead_only.confidence == "confirmed"
    assert lead_only.artist_ok is True
    joined = verify(source, _candidate("Example Song", artist=f"{ARTIST} & {OTHER}", isrc="XX0000000101"))
    assert joined.confidence == "confirmed"
    accented = _track("tidal", "1102", "Example Song", artist=f"Ex\u00e1mple Artist, {OTHER}", isrc="XX0000000102")
    assert verify(accented, _candidate("Example Song", artist=ARTIST, isrc="XX0000000102")).confidence == "confirmed"


def test_comma_lead_artist_needs_an_isrc_match():
    source = _track("apple", "a101", "Example Song", artist=f"{ARTIST}, {OTHER}", isrc=None)
    result = verify(source, _candidate("Example Song", artist=ARTIST, isrc=None))
    assert result.confidence == "reject"
    assert result.reasons == ("artist_mismatch",)


def test_isrc_match_with_a_title_difference_stays_in_review():
    for title in ("Example Song (Live)", "Example Song (En Vivo)"):
        source = _track("tidal", "1103", title, artist=f"{ARTIST}, {OTHER}", isrc="XX0000000103")
        result = verify(source, _candidate("Example Song", artist=ARTIST, isrc="XX0000000103"))
        assert result.confidence == "review", title
        assert result.reasons == ("isrc_title_mismatch",)
        assert result.artist_ok is True
        assert result.title_ok is False


def test_isrc_match_needs_the_same_lead_artist():
    cases = [
        (f"{OTHER}, {ARTIST}", ARTIST),
        (ARTIST, f"{OTHER}, {ARTIST}"),
        (f"{ARTIST} 4.40", ARTIST),
        (f"The {ARTIST}", ARTIST),
        (ARTIST, "Someone Else"),
    ]
    for source_artist, candidate_artist in cases:
        source = _track("tidal", "1104", "Example Song", artist=source_artist, isrc="XX0000000104")
        result = verify(source, _candidate("Example Song", artist=candidate_artist, isrc="XX0000000104"))
        assert result.confidence == "review", (source_artist, candidate_artist)
        assert result.reasons == ("isrc_artist_mismatch",)


def _on_playlist_case(tmp_path: Path, source_track: Track, plex_row: Track, local: Candidate):
    sink = _Sink([plex_row])
    downloads = _Downloads()
    report, _store, _pacing = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [source_track])]),
        sink=sink,
        downloads=downloads,
        library=lambda _track: [local],
        file_exists=lambda _path: True,
    )
    assert downloads.calls == []
    entries = [entry for playlist in report.playlists for entry in playlist.tracks]
    return report, sink, entries


def _plex_row(
    title: str,
    artist: str,
    duration: float | None,
    ident: str = "p1",
    path: str = "",
    isrc: str | None = None,
) -> Track:
    return Track(
        source="plex",
        source_track_id=ident,
        title=title,
        artist=artist,
        album="",
        duration=duration,
        path=path,
        isrc=isrc,
    )


def test_row_without_the_live_tag_is_already_on_the_playlist(tmp_path: Path):
    source = _track("tidal", "1201", "Example Song (Live)", artist=f"{ARTIST}, {OTHER}", duration=300, isrc="XX0000000201")
    local = _candidate("Example Song (Live)", artist=f"{ARTIST}, {OTHER}", duration=300, isrc="XX0000000201", path="/m/a.flac")
    report, sink, entries = _on_playlist_case(tmp_path, source, _plex_row("Example Song", ARTIST, 300.5), local)
    assert sink.appends == []
    assert report.added == []
    assert entries[0]["action"] == "skip_present"
    assert "present_by_title_length" in entries[0]["reasons"]


def test_compilation_artist_row_goes_to_review_not_present(tmp_path: Path):
    title = "Example Song (Translated Title) (feat. Guest Artist)"
    source = _track("tidal", "1202", title, artist=f"{ARTIST}, {OTHER}", duration=260, isrc="XX0000000202")
    local = _candidate(title, artist=ARTIST, duration=260, isrc="XX0000000202", path="/m/b.flac")
    report, sink, entries = _on_playlist_case(tmp_path, source, _plex_row(title, "Various Artists", 261.0), local)
    assert sink.appends == []
    assert report.added == []
    assert entries[0]["status"] == "needs_review"
    assert "possible_playlist_duplicate" in entries[0]["reasons"]


def test_both_artists_unknown_with_the_same_length_goes_to_review(tmp_path: Path):
    source = _track("tidal", "1207", "Example Song", artist="Various Artists", duration=250, isrc="XX0000000207")
    local = _candidate("Example Song", artist="Various Artists", duration=250, isrc="XX0000000207", path="/m/g.flac")
    report, sink, entries = _on_playlist_case(tmp_path, source, _plex_row("Example Song", "", 251.0), local)
    assert sink.appends == []
    assert report.added == []
    assert entries[0]["action"] != "skip_present"
    assert entries[0]["status"] == "needs_review"
    assert "possible_playlist_duplicate" in entries[0]["reasons"]


def test_accent_and_case_differences_still_match_the_playlist_row(tmp_path: Path):
    source = _track("tidal", "1203", "Canci\u00f3n Grande", artist=f"{ARTIST}, {OTHER}", duration=240, isrc="XX0000000203")
    local = _candidate("Canci\u00f3n Grande", artist=ARTIST, duration=240, isrc="XX0000000203", path="/m/c.flac")
    _report, sink, entries = _on_playlist_case(tmp_path, source, _plex_row("Cancion grande", ARTIST, 241.5), local)
    assert sink.appends == []
    assert entries[0]["action"] == "skip_present"


def test_same_title_by_another_artist_is_not_a_duplicate(tmp_path: Path):
    # Many songs share a title. Same length, missing length, or a few seconds
    # off: a different known lead artist is another song.
    for n, row_length in enumerate((222.0, None, 226.0)):
        case = tmp_path / str(n)
        case.mkdir()
        source = _track("tidal", "1204", "Example Song", artist=ARTIST, duration=222, isrc="XX0000000204")
        local = _candidate("Example Song", artist=ARTIST, duration=222, isrc="XX0000000204", path="/m/d.flac")
        _report, sink, entries = _on_playlist_case(case, source, _plex_row("Example Song", OTHER, row_length), local)
        assert [ids for _name, ids in sink.appends] == [["1204"]], row_length
        assert "possible_playlist_duplicate" not in entries[0]["reasons"]
        assert entries[0]["action"] != "skip_present"


def test_playlist_row_without_a_length_goes_to_review(tmp_path: Path):
    source = _track("tidal", "1205", "Example Song (Live)", artist=f"{ARTIST}, {OTHER}", duration=200, isrc="XX0000000205")
    local = _candidate("Example Song (Live)", artist=ARTIST, duration=200, isrc="XX0000000205", path="/m/e.flac")
    _report, sink, entries = _on_playlist_case(tmp_path, source, _plex_row("Example Song", ARTIST, None), local)
    assert sink.appends == []
    assert "possible_playlist_duplicate" in entries[0]["reasons"]


def test_same_title_with_a_different_length_is_another_recording(tmp_path: Path):
    source = _track("tidal", "1206", "Example Song", artist=ARTIST, duration=300, isrc="XX0000000206")
    local = _candidate("Example Song", artist=ARTIST, duration=300, isrc="XX0000000206", path="/m/f.flac")
    _report, sink, _entries = _on_playlist_case(tmp_path, source, _plex_row("Example Song", ARTIST, 330.0), local)
    assert [ids for _name, ids in sink.appends] == [["1206"]]


def _tags_by_path(rows: dict[str, dict]):
    def reader(path: str) -> dict:
        return rows[path]

    return reader


def test_filesystem_spellings_probe_stored_then_nfd_then_nfc():
    from tidal_dl.playlist_sync.unicode_norm import filesystem_spellings

    stored = f"/music/{SONG_NFC}/track.flac"
    decomposed = unicodedata.normalize("NFD", stored)
    assert stored != decomposed
    assert filesystem_spellings(stored) == (stored, decomposed)
    assert filesystem_spellings(decomposed) == (decomposed, stored)
    assert filesystem_spellings("") == ()
    assert filesystem_spellings(None) == ()


def test_decorated_artist_same_isrc_within_3s_skips_three_rows(tmp_path: Path):
    # Playlist rows carry no ISRC. The code is in the file. A decoration
    # such as "● 440 ●" must not make the same recording look like another song.
    cases = (
        ("1301", "XX0000001301", "/srv/a.flac", "/lib/a.flac"),
        ("1302", "XX0000001302", "/srv/b.flac", "/lib/b.flac"),
        ("1303", "XX0000001303", "/srv/c.flac", "/lib/c.flac"),
    )
    sources = []
    plex_rows = []
    library_rows = []
    tags = {}
    for track_id, isrc, server_path, local_path in cases:
        sources.append(_track("tidal", track_id, "Example Song", artist="Artist A", duration=211.8, isrc=isrc))
        plex_rows.append(
            _plex_row("Example Song", "Artist A ● 440 ●", 210.0, ident=f"p{track_id}", path=server_path)
        )
        library_rows.append(
            _candidate("Example Song", artist="Artist A", duration=211.8, isrc=isrc, ident=track_id, path=f"/m/{track_id}.flac")
        )
        tags[local_path] = {"title": "Example Song", "artist": "Artist A ● 440 ●", "duration": 210.0, "isrc": isrc}
    by_isrc = {row.isrc: row for row in library_rows}
    sink = _Sink(plex_rows)
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), sources)]),
        sink=sink,
        downloads=downloads,
        library=lambda track: [by_isrc[track.isrc]],
        tag_reader=_tags_by_path(tags),
        file_exists=lambda path: True,
        settings=_cfg(plex_server_prefix="/srv", plex_local_prefix="/lib"),
    )
    assert downloads.calls == []
    assert sink.appends == []
    assert report.added == []
    entries = [entry for playlist in report.playlists for entry in playlist.tracks]
    assert len(entries) == 3
    for entry in entries:
        assert entry["action"] == "skip_present"
        assert "present_by_isrc" in entry["reasons"]
        assert entry["action"] != "append"


def test_same_isrc_lengths_4s_apart_goes_to_review(tmp_path: Path):
    source = _track("tidal", "1311", "Example Song", artist="Artist A", duration=211.8, isrc="XX0000001311")
    local = _candidate("Example Song", artist="Artist A", duration=211.8, isrc="XX0000001311", path="/m/studio.flac")
    plex = _plex_row("Example Song", "Artist A ● 440 ●", 207.6, ident="p1311", path="/srv/other.flac")
    sink = _Sink([plex])
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [source])]),
        sink=sink,
        downloads=downloads,
        library=lambda _track: [local],
        tag_reader=_tags_by_path({
            "/lib/other.flac": {
                "title": "Example Song",
                "artist": "Artist A ● 440 ●",
                "duration": 207.6,
                "isrc": "XX0000001311",
            },
        }),
        file_exists=lambda path: path in {"/lib/other.flac", "/m/studio.flac"},
        settings=_cfg(plex_server_prefix="/srv", plex_local_prefix="/lib"),
    )
    assert downloads.calls == []
    assert sink.appends == []
    assert report.added == []
    entry = report.playlists[0].tracks[0]
    assert entry["status"] == "needs_review"
    assert "isrc_length_mismatch" in entry["reasons"]


def test_same_title_different_artist_different_isrc_is_appended(tmp_path: Path):
    source = _track("tidal", "1321", "Example Song", artist="Artist A", duration=180, isrc="XX0000001321")
    local = _candidate("Example Song", artist="Artist A", duration=180, isrc="XX0000001321", path="/m/a.flac")
    plex = _plex_row("Example Song", "Artist B", 181.0, ident="p1321", path="/srv/b.flac")
    sink = _Sink([plex])
    report, _, _ = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [source])]),
        sink=sink,
        downloads=_Downloads(),
        library=lambda _track: [local],
        tag_reader=_tags_by_path({
            "/lib/b.flac": {"title": "Example Song", "artist": "Artist B", "duration": 181.0, "isrc": "XX0000001399"},
        }),
        file_exists=lambda path: path in {"/lib/b.flac", "/m/a.flac"},
        settings=_cfg(plex_server_prefix="/srv", plex_local_prefix="/lib"),
    )
    assert [ids for _name, ids in sink.appends] == [["1321"]]
    assert report.playlists[0].tracks[0]["action"] != "skip_present"
    assert "present_by_isrc" not in report.playlists[0].tracks[0]["reasons"]


def test_live_and_studio_with_different_isrcs_are_appended(tmp_path: Path):
    source = _track("tidal", "1331", "Example Song (Live)", artist="Artist A", duration=180, isrc="XX0000001331")
    local = _candidate(
        "Example Song (Live)",
        artist="Artist A",
        duration=180,
        isrc="XX0000001331",
        path="/m/live.flac",
    )
    plex = _plex_row("Example Song", "Artist A", 181.0, ident="p1331", path="/srv/studio.flac")
    sink = _Sink([plex])
    report, _, _ = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [source])]),
        sink=sink,
        downloads=_Downloads(),
        library=lambda _track: [local],
        tag_reader=_tags_by_path({
            "/lib/studio.flac": {"title": "Example Song", "artist": "Artist A", "duration": 181.0, "isrc": "XX0000001332"},
        }),
        file_exists=lambda path: path in {"/lib/studio.flac", "/m/live.flac"},
        settings=_cfg(plex_server_prefix="/srv", plex_local_prefix="/lib"),
    )
    assert [ids for _name, ids in sink.appends] == [["1331"]]
    entry = report.playlists[0].tracks[0]
    assert entry["action"] != "skip_present"
    assert "present_by_isrc" not in entry["reasons"]
    assert "possible_playlist_duplicate" not in entry["reasons"]


def test_feat_tag_with_a_different_isrc_goes_to_review(tmp_path: Path):
    source = _track("tidal", "1381", "Example Song (feat. Guest)", artist="Artist A", duration=180, isrc="XX0000001381")
    local = _candidate(
        "Example Song (feat. Guest)",
        artist="Artist A",
        duration=180,
        isrc="XX0000001381",
        path="/m/feat.flac",
    )
    plex = _plex_row(
        "Example Song",
        "Artist A",
        180.0,
        ident="p1381",
        path="/srv/plain.flac",
        isrc="XX0000001382",
    )
    sink = _Sink([plex])
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [source])]),
        sink=sink,
        downloads=downloads,
        library=lambda _track: [local],
        tag_reader=_tags_by_path({
            "/lib/plain.flac": {"title": "Example Song", "artist": "Artist A", "duration": 180.0, "isrc": "XX0000001382"},
        }),
        file_exists=lambda path: path in {"/lib/plain.flac", "/m/feat.flac"},
        settings=_cfg(plex_server_prefix="/srv", plex_local_prefix="/lib"),
    )
    assert downloads.calls == []
    assert sink.appends == []
    assert report.added == []
    entry = report.playlists[0].tracks[0]
    assert entry["status"] == "needs_review"
    assert "possible_playlist_duplicate" in entry["reasons"]
    assert entry["action"] != "skip_present"



def test_same_title_same_length_different_isrcs_go_to_review(tmp_path: Path):
    source = _track("tidal", "1361", "Example Song", artist="Artist A", duration=180, isrc="XX0000001361")
    local = _candidate("Example Song", artist="Artist A", duration=180, isrc="XX0000001361", path="/m/single.flac")
    plex = _plex_row(
        "Example Song",
        "Artist A",
        180.0,
        ident="p1361",
        path="/srv/album.flac",
        isrc="XX0000001362",
    )
    sink = _Sink([plex])
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [source])]),
        sink=sink,
        downloads=downloads,
        library=lambda _track: [local],
        tag_reader=_tags_by_path({
            "/lib/album.flac": {"title": "Example Song", "artist": "Artist A", "duration": 180.0, "isrc": "XX0000001362"},
        }),
        file_exists=lambda path: path in {"/lib/album.flac", "/m/single.flac"},
        settings=_cfg(plex_server_prefix="/srv", plex_local_prefix="/lib"),
    )
    assert downloads.calls == []
    assert sink.appends == []
    assert report.added == []
    entry = report.playlists[0].tracks[0]
    assert entry["status"] == "needs_review"
    assert "possible_playlist_duplicate" in entry["reasons"]
    assert "present_by_title_length" not in entry["reasons"]
    assert entry["action"] != "skip_present"


def test_same_isrc_with_a_missing_duration_goes_to_review(tmp_path: Path):
    source = _track("tidal", "1371", "Example Song", artist="Artist A", duration=180, isrc="XX0000001371")
    local = _candidate("Example Song", artist="Artist A", duration=180, isrc="XX0000001371", path="/m/known.flac")
    plex = _plex_row("Other Title", "Artist A ● 440 ●", None, ident="p1371", path="/srv/untimed.flac")
    sink = _Sink([plex])
    downloads = _Downloads()
    report, _, _ = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [source])]),
        sink=sink,
        downloads=downloads,
        library=lambda _track: [local],
        tag_reader=_tags_by_path({
            "/lib/untimed.flac": {"title": "Example Song", "artist": "Artist A", "isrc": "XX0000001371"},
        }),
        file_exists=lambda path: path in {"/lib/untimed.flac", "/m/known.flac"},
        settings=_cfg(plex_server_prefix="/srv", plex_local_prefix="/lib"),
    )
    assert downloads.calls == []
    assert sink.appends == []
    assert report.added == []
    entry = report.playlists[0].tracks[0]
    assert entry["status"] == "needs_review"
    assert "isrc_length_unknown" in entry["reasons"]
    assert entry["action"] != "skip_present"


def test_nfd_only_library_row_is_live_and_post_download_finds_it(tmp_path: Path):
    stored = f"/music/{SONG_NFC}/track.flac"
    on_disk = unicodedata.normalize("NFD", stored)
    assert stored != on_disk
    opened: list[str] = []

    def exists(path: str) -> bool:
        return path == on_disk

    def reader(path: str) -> dict:
        opened.append(path)
        return {"title": "Example Song", "artist": ARTIST, "duration": 180, "isrc": "XX0000001341"}

    row = _track("tidal", "1341", "Example Song", isrc="XX0000001341", duration=180)
    library_sink = _Sink()
    library_report, _, _ = _run(
        tmp_path / "library",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [row])]),
        sink=library_sink,
        downloads=_Downloads(),
        library=lambda _track: [_candidate("Example Song", isrc="XX0000001341", ident="row-1", path=stored)],
        tag_reader=reader,
        file_exists=exists,
    )
    library_entry = library_report.playlists[0].tracks[0]
    assert "stale_library_row" not in library_entry["reasons"]
    assert library_sink.appends == [("Playlist A", ["1341"])]
    assert library_report.playlists[0].already_local == 1

    opened.clear()
    download = _Downloads({1342: DownloadResult(status="completed", path=stored)})
    download_sink = _Sink()
    later = _track("tidal", "1342", "Example Song", isrc="XX0000001341", duration=180)
    download_report, _, _ = _run(
        tmp_path / "download",
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [later])]),
        sink=download_sink,
        downloads=download,
        library=lambda _track: [],
        tag_reader=reader,
        file_exists=exists,
    )
    assert download.calls == [[1342]]
    assert opened == [on_disk]
    assert download_report.download_mismatch == []
    assert "downloaded_file_not_found" not in json.dumps(download_report.to_dict())
    assert download_sink.appends == [("Playlist A", ["1342"])]


def test_ledger_key_still_on_playlist_blocks_another_copy(tmp_path: Path):
    source = _track("tidal", "1351", "Example Song", artist="Artist A", duration=208, isrc="XX0000001351")
    on_playlist = _plex_row("Example Song", "Artist A ● 440 ●", 207.0, ident="25535")
    other = _candidate("Example Song", artist="Artist A", duration=208, isrc="XX0000001351", path="/m/other.flac")
    ledger = Ledger(tmp_path / "playlist_sync.db")
    ledger.set_status(
        source,
        normalize_playlist_name("Playlist A"),
        LedgerStatus.ADDED,
        seen_at="2026-10-08T10:00:00",
        plex_rating_key="25535",
        local_path="/m/accented.flac",
    )

    class _RatingSink(_Sink):
        def append(self, name: str, tracks: list[Track], paths: list[str | None] | None = None):
            self.appends.append((name, [track.source_track_id for track in tracks]))
            self.rows.extend(tracks)
            return AppendResult(status="added", rating_keys=["9001"])

    sink = _RatingSink([on_playlist])
    report, store, _ = _run(
        tmp_path,
        _Source("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), [source])]),
        sink=sink,
        downloads=_Downloads(),
        library=lambda _track: [other],
        file_exists=lambda path: path == "/m/other.flac",
        ledger=ledger,
    )
    assert sink.appends == []
    assert report.added == []
    entry = report.playlists[0].tracks[0]
    assert entry["action"] == "skip_present"
    assert "present_by_ledger_key" in entry["reasons"]
    kept = store.get_track(source.source, source.source_track_id, normalize_playlist_name("Playlist A"))
    assert kept is not None
    assert kept["plex_rating_key"] == "25535"
    assert kept["status"] == "added"


def test_second_cycle_is_blocked_while_first_is_running(tmp_path: Path):
    started = threading.Event()
    release = threading.Event()

    class _BlockingSource(_Source):
        def list_playlists(self):
            started.set()
            release.wait(timeout=5)
            return super().list_playlists()

    rows = [_track("tidal", "1401", "Example Song", isrc="XX0000001401")]
    source = _BlockingSource("tidal", [(_playlist("tidal", "pl-a", "Playlist A", "2026-01-01"), rows)])
    first: dict[str, object] = {}

    def run_first():
        store = Ledger(tmp_path / "playlist_sync.db")
        try:
            first["report"], _, _ = _run(tmp_path, source, ledger=store)
        finally:
            store.close()

    worker = threading.Thread(target=run_first)
    worker.start()
    assert started.wait(timeout=5)
    second, _, _ = _run(tmp_path, source, ledger=Ledger(tmp_path / "playlist_sync.db"))
    release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert second.halted_reason == "already_running"
    assert second.playlists == []
    assert first["report"].halted_reason is None


def test_daily_cap_reservation_is_atomic_across_connections(tmp_path: Path):
    from tidal_dl.playlist_sync.governor import Governor

    path = tmp_path / "playlist_sync.db"
    day = "2026-10-06"
    Ledger(path).close()
    calls: list[int] = []
    results: list[DownloadResult | None] = []
    barrier = threading.Barrier(2, timeout=5)

    def worker():
        store = Ledger(path)
        try:
            governor = Governor(
                ledger=store,
                day=day,
                max_per_cycle=5,
                max_per_day=1,
                gap_sec_min=0,
                gap_sec_max=0,
                auth_state=lambda: "credentials_ready",
                sleep=lambda _seconds: None,
                pacer=TidalApiPacer(delay_min=0, delay_max=0, sleeper=lambda _s: None, clock=lambda: 0.0),
            )
            barrier.wait()

            def download() -> DownloadResult:
                calls.append(1)
                time.sleep(0.05)
                return DownloadResult(status="completed", path="/music/x.flac")

            results.append(governor.download(download))
        finally:
            store.close()

    workers = [threading.Thread(target=worker) for _ in range(2)]
    for item in workers:
        item.start()
    for item in workers:
        item.join(timeout=10)
    assert all(not item.is_alive() for item in workers)
    assert len(calls) == 1
    assert sum(result is None for result in results) == 1
    store = Ledger(path)
    try:
        assert store.downloads_on(day) == 1
        assert not store.claim_download(day, 1)
    finally:
        store.close()


def test_queued_claim_does_not_overwrite_a_changed_status(tmp_path: Path):
    store = Ledger(tmp_path / "playlist_sync.db")
    track = _track("tidal", "1411", "Example Song", isrc="XX0000001411")
    name = normalize_playlist_name("Playlist A")
    assert store.claim_queued(track, name, seen_at="2026-10-06T12:00:00", expected_status=None)
    assert store.get_track("tidal", "1411", name)["status"] == "queued"

    store.set_status(track, name, LedgerStatus.DOWNLOADED, seen_at="2026-10-06T12:00:01")
    assert not store.claim_queued(track, name, seen_at="2026-10-06T12:00:02", expected_status="seen")
    assert store.get_track("tidal", "1411", name)["status"] == "downloaded"

    assert store.claim_queued(track, name, seen_at="2026-10-06T12:00:03", expected_status="downloaded")
    assert store.get_track("tidal", "1411", name)["status"] == "queued"
    store.close()


def test_download_skips_when_another_writer_changed_status(tmp_path: Path):
    track = _track("apple", "apple-1", "Example Song", isrc="XX0000001421")
    source = _Source("apple", [(_playlist("apple", "pl-a", "Playlist A", "2026-01-01"), [track])])
    store = Ledger(tmp_path / "playlist_sync.db")
    name = normalize_playlist_name("Playlist A")

    def search(item: Track) -> list[Candidate]:
        # A concurrent writer finishes this row after the cycle read it as seen.
        store.set_status(item, name, LedgerStatus.DOWNLOADED, seen_at="2026-10-06T11:59:59")
        return [_candidate("Example Song", isrc="XX0000001421", ident="555")]

    downloads = _Downloads()
    report, _, _ = _run(tmp_path, source, downloads=downloads, search=search, ledger=store)
    assert downloads.calls == []
    assert store.get_track("apple", "apple-1", name)["status"] == "downloaded"
    assert [entry["status"] for entry in report.skipped] == ["skipped"]
    assert "already_claimed" in report.skipped[0]["reasons"]


def test_status_check_constraint_migrates_existing_database(tmp_path: Path):
    path = tmp_path / "playlist_sync.db"
    name = normalize_playlist_name("Playlist A")
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE tracks (
            source TEXT NOT NULL,
            source_track_id TEXT NOT NULL,
            name_norm TEXT NOT NULL,
            isrc TEXT,
            title TEXT,
            artist TEXT,
            album TEXT,
            duration REAL,
            first_seen_at TEXT,
            status TEXT NOT NULL,
            last_failure_day TEXT,
            plex_rating_key TEXT,
            available INTEGER NOT NULL DEFAULT 1,
            version TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (source, source_track_id, name_norm)
        )"""
    )
    conn.execute(
        """INSERT INTO tracks (
            source, source_track_id, name_norm, title, first_seen_at, status
        ) VALUES (?, ?, ?, ?, ?, ?)""",
        ("tidal", "1431", name, "Example Song", "2026-10-01T00:00:00", "seen"),
    )
    conn.execute(
        """INSERT INTO tracks (
            source, source_track_id, name_norm, title, first_seen_at, status
        ) VALUES (?, ?, ?, ?, ?, ?)""",
        ("tidal", "1432", name, "Other Song", "2026-10-01T00:00:00", "downloaded"),
    )
    conn.commit()
    conn.close()

    store = Ledger(path)
    try:
        seen = store.get_track("tidal", "1431", name)
        done = store.get_track("tidal", "1432", name)
        assert seen is not None and seen["title"] == "Example Song"
        assert seen["status"] == "seen"
        assert seen["on_playlist"] == 1
        assert seen["local_path"] is None
        assert done is not None and done["status"] == "downloaded"
        sql = store._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tracks'"
        ).fetchone()["sql"]
        assert "CHECK (status IN (" in sql
    finally:
        store.close()

    check = sqlite3.connect(path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            check.execute("UPDATE tracks SET status = 'bogus' WHERE source_track_id = '1431'")
    finally:
        check.rollback()
        check.close()

    reopened = Ledger(path)
    try:
        assert reopened.get_track("tidal", "1431", name)["status"] == "seen"
    finally:
        reopened.close()
