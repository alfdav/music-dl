"""NAS heartbeat keeps roots warm and triggers reconcile after reconnect."""

from __future__ import annotations

from tidal_dl.helper import library_index


def test_nas_heartbeat_heals_once_when_root_returns(monkeypatch, tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    states = iter([False, True, True])
    calls: list[bool] = []
    monkeypatch.setattr(library_index, "configured_music_roots", lambda *_args: [root])
    monkeypatch.setattr(
        library_index,
        "music_root_online",
        lambda *_args, **_kwargs: next(states),
    )
    def fake_heal(**_kwargs):
        calls.append(True)
        return {"status": "started"}

    monkeypatch.setattr(library_index.default_index, "request_heal", fake_heal)
    monkeypatch.setattr(library_index, "_nas_heartbeat_last", {})

    assert library_index.nas_heartbeat_once() == {str(root): False}
    assert calls == []
    assert library_index.nas_heartbeat_once() == {str(root): True}
    assert calls == [True]
    assert library_index.nas_heartbeat_once() == {str(root): True}
    assert calls == [True]


def test_nas_heartbeat_retries_when_reconnect_heal_is_already_running(monkeypatch, tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    states = iter([False, True, True])
    heal_statuses = iter([{"status": "already_running"}, {"status": "started"}])
    calls: list[bool] = []
    monkeypatch.setattr(library_index, "configured_music_roots", lambda *_args: [root])
    monkeypatch.setattr(
        library_index,
        "music_root_online",
        lambda *_args, **_kwargs: next(states),
    )

    def fake_heal(**_kwargs):
        calls.append(True)
        return next(heal_statuses)

    monkeypatch.setattr(library_index.default_index, "request_heal", fake_heal)
    monkeypatch.setattr(library_index, "_nas_heartbeat_last", {})

    assert library_index.nas_heartbeat_once() == {str(root): False}
    assert library_index.nas_heartbeat_once() == {str(root): False}
    assert library_index.nas_heartbeat_once() == {str(root): True}
    assert calls == [True, True]


def test_run_nas_heartbeat_stops_cleanly(monkeypatch):
    import threading

    stop = threading.Event()
    calls: list[int] = []

    def fake_once():
        calls.append(1)
        stop.set()
        return {"/music": True}

    monkeypatch.setattr(library_index, "nas_heartbeat_once", fake_once)
    monkeypatch.setattr(library_index, "_nas_heartbeat_enabled", lambda: True)
    library_index.run_nas_heartbeat(stop)
    assert calls == [1]
