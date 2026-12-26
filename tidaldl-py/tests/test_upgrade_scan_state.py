"""Upgrade bulk scan state machine: terminal transitions, status reads, cancel."""

from __future__ import annotations

import contextlib
import threading
from types import SimpleNamespace

import pytest

from tidal_dl.gui.api import upgrade as upgrade_api


@pytest.fixture(autouse=True)
def _restore_scan_state():
    with upgrade_api._scan_lock:
        saved_state = upgrade_api._scan_state.copy()
        saved_loop = upgrade_api._scan_event_loop
    yield
    with upgrade_api._scan_lock:
        upgrade_api._scan_state.clear()
        upgrade_api._scan_state.update(saved_state)
    upgrade_api._scan_event_loop = saved_loop


def _reset_scan_state(**fields):
    base = {
        "running": False,
        "cancel": None,
        "status": "idle",
        "checked": 0,
        "total": 0,
        "upgradeable": 0,
        "skipped_no_isrc": 0,
        "results": [],
        "error": None,
    }
    base.update(fields)
    with upgrade_api._scan_lock:
        upgrade_api._scan_state.clear()
        upgrade_api._scan_state.update(base)


def _capture_broadcasts(monkeypatch):
    """Record each broadcast together with a copy of _scan_state at that moment."""
    events: list[tuple[dict, dict]] = []

    def _record(event):
        events.append((event, upgrade_api._scan_state.copy()))

    monkeypatch.setattr(upgrade_api, "_scan_broadcast", _record)
    return events


class _FakeDB:
    def __init__(self, tracks, probes=None):
        self._tracks = tracks
        self._probes = probes or {}

    def upgradeable_tracks(self):
        return self._tracks

    def release_transaction(self):
        pass

    def get_probes_batch(self, isrcs):
        return dict(self._probes)

    def set_probe(self, *_args):
        pass

    def write_transaction(self, immediate=False):
        return contextlib.nullcontext()

    def remove(self, _path):
        pass


class _FakeTidal:
    def __init__(self):
        self.session = SimpleNamespace()


def _patch_scan_env(monkeypatch, db, *, probe_result=None):
    monkeypatch.setattr(upgrade_api, "library_db", lambda: db)
    monkeypatch.setattr("tidal_dl.config.Tidal", _FakeTidal)
    monkeypatch.setattr(
        "tidal_dl.config.Settings",
        lambda: SimpleNamespace(
            data=SimpleNamespace(upgrade_target_quality="HI_RES_LOSSLESS")
        ),
    )
    monkeypatch.setattr(
        "tidal_dl.gui.api.settings.ensure_tidal_logged_in", lambda _tidal: True
    )
    monkeypatch.setattr(upgrade_api, "_probe_tidal_isrc", probe_result or (lambda *a, **k: None))


def _candidate(path):
    return {
        "path": str(path),
        "isrc": "USAAA0000001",
        "title": "Song",
        "artist": "Artist",
        "album": "Album",
        "duration": 180,
        "quality": "HIGH",
        "format": "M4A",
        "codec": "aac",
    }


# --- F1 ---------------------------------------------------------------------


def test_cancel_during_pacing_wait_sets_cancelled(tmp_path, monkeypatch):
    track_file = tmp_path / "song.m4a"
    track_file.write_bytes(b"x")
    db = _FakeDB([_candidate(track_file)])
    cancel_event = threading.Event()
    events = _capture_broadcasts(monkeypatch)

    def _probe_and_cancel(_session, *_args, **_kwargs):
        cancel_event.set()  # cancel arrives while the probe is in flight

    _patch_scan_env(monkeypatch, db, probe_result=_probe_and_cancel)
    _reset_scan_state(running=True, cancel=cancel_event, status="running")

    upgrade_api._start_bulk_scan(cancel_event)

    assert upgrade_api._scan_state["status"] == "cancelled"
    assert upgrade_api._scan_state["running"] is False
    assert upgrade_api._scan_state["cancel"] is None
    types = [event["type"] for event, _snapshot in events]
    assert "scan_complete" not in types
    assert types[-1] == "scan_cancelled"


# --- F2 ---------------------------------------------------------------------


def test_terminal_state_and_running_cleared_before_broadcast(tmp_path, monkeypatch):
    track_file = tmp_path / "song.m4a"
    track_file.write_bytes(b"x")
    db = _FakeDB(
        [_candidate(track_file)],
        probes={
            "USAAA0000001": {
                "isrc": "USAAA0000001",
                "tidal_track_id": 1,
                "max_quality": "HI_RES_LOSSLESS",
            }
        },
    )
    cancel_event = threading.Event()
    events = _capture_broadcasts(monkeypatch)
    _patch_scan_env(monkeypatch, db)
    _reset_scan_state(running=True, cancel=cancel_event, status="running")

    upgrade_api._start_bulk_scan(cancel_event)

    assert upgrade_api._scan_state["status"] == "complete"
    complete = [(event, snap) for event, snap in events if event["type"] == "scan_complete"]
    assert len(complete) == 1
    _event, snapshot = complete[0]
    # At broadcast time the scan has already left running with cancel cleared,
    # so a GET /upgrade/scan attaching afterwards takes the cached-terminal path.
    assert snapshot["running"] is False
    assert snapshot["cancel"] is None
    assert snapshot["status"] == "complete"


def test_error_path_clears_running_before_broadcast(monkeypatch):
    db = _FakeDB([])

    def _explode():
        raise RuntimeError("db unavailable")

    db.upgradeable_tracks = _explode
    cancel_event = threading.Event()
    events = _capture_broadcasts(monkeypatch)
    _patch_scan_env(monkeypatch, db)
    _reset_scan_state(running=True, cancel=cancel_event, status="running")

    upgrade_api._start_bulk_scan(cancel_event)

    assert upgrade_api._scan_state["status"] == "error"
    error_events = [(event, snap) for event, snap in events if event["type"] == "scan_error"]
    assert len(error_events) == 1
    _event, snapshot = error_events[0]
    assert snapshot["running"] is False
    assert snapshot["cancel"] is None
    assert snapshot["status"] == "error"


# --- F3 ---------------------------------------------------------------------


def test_scan_status_does_not_overwrite_scan_started_during_rebuild(monkeypatch):
    _reset_scan_state(status="idle")
    cancel_event = threading.Event()

    def _rebuild_while_scan_starts():
        with upgrade_api._scan_lock:
            upgrade_api._scan_state.update(
                running=True, cancel=cancel_event, status="running", checked=0, total=0
            )
        return [{"path": "/music/song.flac", "title": "Song", "isrc": "USAAA0000001",
                 "tidal_track_id": 1}]

    monkeypatch.setattr(upgrade_api, "_rebuild_results_from_db", _rebuild_while_scan_starts)

    resp = upgrade_api.scan_status(include_results=True)

    assert resp["status"] == "running"
    assert resp["results"] == []
    assert upgrade_api._scan_state["status"] == "running"
    assert upgrade_api._scan_state["running"] is True
    assert upgrade_api._scan_state["results"] == []


def test_scan_status_idle_rebuild_still_populates_state(monkeypatch):
    _reset_scan_state(status="idle")
    rows = [
        {"path": "/music/song.flac", "title": "Song", "isrc": "USAAA0000001",
         "tidal_track_id": 1}
    ]
    monkeypatch.setattr(upgrade_api, "_rebuild_results_from_db", lambda: rows)

    resp = upgrade_api.scan_status(include_results=True)

    assert resp["status"] == "complete"
    assert resp["checked"] == 1
    assert resp["upgradeable"] == 1
    assert resp["results"] == rows
    assert upgrade_api._scan_state["status"] == "complete"


# --- F4 ---------------------------------------------------------------------


def test_scan_status_reads_state_under_scan_lock(monkeypatch):
    class _LockProbeDict(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.copy_calls = 0
            self.unlocked_copies = 0

        def copy(self):
            self.copy_calls += 1
            if not upgrade_api._scan_lock.locked():
                self.unlocked_copies += 1
            return super().copy()

    probe_state = _LockProbeDict(
        running=False,
        cancel=None,
        status="complete",
        checked=1,
        total=1,
        upgradeable=1,
        skipped_no_isrc=0,
        error=None,
        results=[{"path": "/music/song.flac", "title": "Song", "isrc": "USAAA0000001",
                  "tidal_track_id": 1}],
    )
    monkeypatch.setattr(upgrade_api, "_scan_state", probe_state)

    resp = upgrade_api.scan_status(include_results=True)

    assert probe_state.copy_calls >= 1
    assert probe_state.unlocked_copies == 0
    assert resp["status"] == "complete"
    assert resp["checked"] == 1
    assert len(resp["results"]) == 1


# --- F5 ---------------------------------------------------------------------


def test_cancel_scan_accepts_only_while_running():
    cancel_event = threading.Event()
    _reset_scan_state(running=True, cancel=cancel_event, status="running")

    assert upgrade_api.cancel_scan() == {"status": "cancelling"}
    assert cancel_event.is_set()


def test_cancel_scan_rejects_cancel_after_scan_left_running():
    stale_event = threading.Event()
    _reset_scan_state(running=False, cancel=stale_event, status="complete")

    assert upgrade_api.cancel_scan() == {"status": "not_running"}
    assert not stale_event.is_set()


def test_cancel_scan_rejects_when_no_cancel_event():
    _reset_scan_state(running=True, cancel=None, status="running")

    assert upgrade_api.cancel_scan() == {"status": "not_running"}
