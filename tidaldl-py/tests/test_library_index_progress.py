"""Library index progress and busy-state invariants (issue #267)."""

from __future__ import annotations

import itertools
import threading
from types import SimpleNamespace

from tests.library_scan_support import write_wav


class _TrackingLock:
    """Lock stand-in that records whether it is held."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.held = False

    def __enter__(self):
        self._lock.acquire()
        self.held = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self.held = False
        self._lock.release()
        return False


def _install_tracking_clock(monkeypatch, lock):
    from tidal_dl.helper import library_index

    calls: list[tuple[float, bool]] = []
    counter = itertools.count(1000)

    def fake_time() -> float:
        value = float(next(counter))
        calls.append((value, lock.held))
        return value

    monkeypatch.setattr(library_index, "time", SimpleNamespace(time=fake_time))
    return calls


def test_scan_publishes_done_only_after_running_flag_cleared(
    library_scan_env, monkeypatch,
) -> None:
    lib, root, _tmp_path = library_scan_env
    write_wav(root / "Artist" / "Album" / "01 Track.wav", 8)
    during: list[dict] = []
    original = lib._record_completion

    def tracking(db, key):
        during.append(lib.scan_status())
        return original(db, key)

    monkeypatch.setattr(lib, "_record_completion", tracking)
    lib.run_scan_blocking()

    assert during
    for status in during:
        assert status["scanning"] is True
        assert status["done"] is False
    final = lib.scan_status()
    assert final["scanning"] is False
    assert final["done"] is True
    assert final["phase"] == "done"


def test_scan_error_publishes_error_only_after_running_flag_cleared(
    library_scan_env, monkeypatch,
) -> None:
    lib, root, _tmp_path = library_scan_env
    write_wav(root / "Artist" / "Album" / "01 Track.wav", 8)
    during: list[dict] = []
    original = lib._record_completion

    def tracking(db, key):
        during.append(lib.scan_status())
        return original(db, key)

    def explode(db, *, settings_cls=None):
        raise RuntimeError("maintenance failed")

    monkeypatch.setattr(lib, "_record_completion", tracking)
    monkeypatch.setattr(lib, "run_library_maintenance", explode)
    lib.run_scan_blocking()

    assert during
    for status in during:
        assert status["scanning"] is True
        assert status["done"] is False
    final = lib.scan_status()
    assert final["scanning"] is False
    assert final["done"] is True
    assert final["phase"] == "error"
    assert "maintenance failed" in final["error"]


def test_scan_early_return_clears_running_before_done(
    library_scan_env, monkeypatch,
) -> None:
    lib, _root, _tmp_path = library_scan_env
    monkeypatch.setattr(lib, "_scan_directories", list)
    lib.run_scan_blocking()

    final = lib.scan_status()
    assert final["scanning"] is False
    assert final["done"] is True
    assert final["phase"] == "done"


def test_reconcile_publishes_done_only_after_running_flag_cleared(
    library_scan_env, monkeypatch,
) -> None:
    lib, root, _tmp_path = library_scan_env
    write_wav(root / "Artist" / "Album" / "01 Track.wav", 8)
    during: list[dict] = []
    original = lib.remember_playback_migrations

    def tracking(migrations):
        during.append(lib.reconcile_status())
        return original(migrations)

    monkeypatch.setattr(lib, "remember_playback_migrations", tracking)
    lib.run_heal_blocking(force=True)

    assert during
    for status in during:
        assert status["reconciling"] is True
        assert status["done"] is False
    final = lib.reconcile_status()
    assert final["reconciling"] is False
    assert final["done"] is True
    assert final["phase"] == "done"


def test_reconcile_unreadable_root_clears_running_before_done(
    library_scan_env, monkeypatch,
) -> None:
    lib, _root, _tmp_path = library_scan_env
    monkeypatch.setattr(lib, "_scan_root_unlistable", lambda root: True)
    lib.run_heal_blocking(force=True)

    final = lib.reconcile_status()
    assert final["reconciling"] is False
    assert final["done"] is True
    assert final["phase"] == "error"
    assert final["error"]


def test_run_scan_blocking_skips_when_scan_or_reconcile_running(
    library_scan_env, monkeypatch,
) -> None:
    lib, _root, _tmp_path = library_scan_env
    calls: list[tuple] = []
    monkeypatch.setattr(lib, "_background_scan", lambda *args, **kwargs: calls.append(args))

    lib._scan_running = True
    lib._scan_progress = {
        **lib._scan_progress, "phase": "discovering", "scanned": 7, "done": False,
    }
    lib.run_scan_blocking()
    assert calls == []
    assert lib._scan_progress["phase"] == "discovering"
    assert lib._scan_progress["scanned"] == 7

    lib._scan_running = False
    lib._reconcile_running = True
    lib.run_scan_blocking()
    assert calls == []
    assert lib._scan_progress["phase"] == "discovering"

    lib._reconcile_running = False
    lib.run_scan_blocking()
    assert len(calls) == 1


def test_scan_phase_change_resets_progress_counters(
    library_scan_env, monkeypatch,
) -> None:
    lib, root, _tmp_path = library_scan_env
    for index in range(3):
        write_wav(root / "Artist" / "Album" / f"{index:02d} Track.wav", 8)

    updates: list[dict] = []
    original_update = lib._update_scan_progress

    def tracking_update(**overrides):
        updates.append(dict(overrides))
        return original_update(**overrides)

    sweeping_status: list[dict] = []
    original_drop = lib.drop_skipped_scan_paths

    def tracking_drop(db):
        sweeping_status.append(lib.scan_status())
        return original_drop(db)

    reconciler_status: list[dict] = []
    original_reconciler = lib._path_reconciler

    def tracking_reconciler(db, scan_dirs):
        reconciler_status.append(lib.scan_status())
        return original_reconciler(db, scan_dirs)

    monkeypatch.setattr(lib, "_update_scan_progress", tracking_update)
    monkeypatch.setattr(lib, "drop_skipped_scan_paths", tracking_drop)
    monkeypatch.setattr(lib, "_path_reconciler", tracking_reconciler)
    lib.run_scan_blocking()

    indexing = [row for row in updates if row.get("phase") == "indexing" and row.get("total")]
    assert any(row["scanned"] > 0 for row in indexing)

    sweeping = next(row for row in updates if row.get("phase") == "sweeping")
    assert (sweeping["scanned"], sweeping["total"]) == (0, 0)
    finalizing = next(row for row in updates if row.get("phase") == "finalizing")
    assert (finalizing["scanned"], finalizing["total"]) == (0, 0)

    assert sweeping_status
    assert sweeping_status[0]["phase"] == "sweeping"
    assert (sweeping_status[0]["scanned"], sweeping_status[0]["total"]) == (0, 0)

    finalizing_status = [row for row in reconciler_status if row["phase"] == "finalizing"]
    assert finalizing_status
    assert (finalizing_status[0]["scanned"], finalizing_status[0]["total"]) == (0, 0)


def test_reconcile_last_at_written_under_scan_lock(
    library_scan_env, monkeypatch,
) -> None:
    lib, _root, _tmp_path = library_scan_env
    lock = _TrackingLock()
    monkeypatch.setattr(lib, "_scan_lock", lock)
    calls = _install_tracking_clock(monkeypatch, lock)

    lib.run_heal_blocking(force=True)

    assert lock.held is False
    assert (lib._reconcile_last_at, True) in calls


def test_reconcile_unreadable_root_last_at_written_under_scan_lock(
    library_scan_env, monkeypatch,
) -> None:
    lib, _root, _tmp_path = library_scan_env
    monkeypatch.setattr(lib, "_scan_root_unlistable", lambda root: True)
    lock = _TrackingLock()
    monkeypatch.setattr(lib, "_scan_lock", lock)
    calls = _install_tracking_clock(monkeypatch, lock)

    lib.run_heal_blocking(force=True)

    assert lock.held is False
    assert (lib._reconcile_last_at, True) in calls
