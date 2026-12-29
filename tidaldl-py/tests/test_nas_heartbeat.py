"""NAS heartbeat keeps roots warm and triggers reconcile after reconnect."""

from __future__ import annotations

from types import SimpleNamespace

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
    monkeypatch.setattr(
        library_index.default_index,
        "request_heal",
        lambda **_kwargs: calls.append(True),
    )
    library_index._nas_heartbeat_last.clear()

    assert library_index.nas_heartbeat_once() == {str(root): False}
    assert calls == []
    assert library_index.nas_heartbeat_once() == {str(root): True}
    assert calls == [True]
    assert library_index.nas_heartbeat_once() == {str(root): True}
    assert calls == [True]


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
