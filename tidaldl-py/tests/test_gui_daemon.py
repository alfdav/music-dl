from tidal_dl.gui import daemon
from tidal_dl.gui.daemon import DaemonMetadata, metadata_path, read_metadata, remove_metadata, write_metadata


def test_metadata_round_trip(tmp_path):
    meta = DaemonMetadata.for_current_process(port=8765, mode="browser", status="starting")

    write_metadata(meta, config_dir=tmp_path)

    assert metadata_path(config_dir=tmp_path) == tmp_path / "daemon.json"
    assert read_metadata(config_dir=tmp_path) == meta

    remove_metadata(meta, config_dir=tmp_path)
    assert not metadata_path(config_dir=tmp_path).exists()


def test_cleanup_removes_dead_pid_metadata(tmp_path):
    meta = DaemonMetadata.for_current_process(port=8765, mode="browser")
    stale = DaemonMetadata(**{**meta.__dict__, "pid": 99999999})
    write_metadata(stale, config_dir=tmp_path)

    assert daemon.clean_stale_metadata(
        config_dir=tmp_path,
        pid_checker=lambda pid: False,
        ready_checker=lambda meta: False,
    ) is True
    assert read_metadata(config_dir=tmp_path) is None


def test_cleanup_preserves_live_starting_metadata(tmp_path):
    meta = DaemonMetadata.for_current_process(port=8765, mode="browser")
    starting = DaemonMetadata(**{**meta.__dict__, "pid": 12345, "status": "starting"})
    write_metadata(starting, config_dir=tmp_path)

    assert daemon.clean_stale_metadata(
        config_dir=tmp_path,
        pid_checker=lambda pid: True,
        ready_checker=lambda meta: False,
    ) is True
    assert read_metadata(config_dir=tmp_path) == starting


def test_select_port_prefers_default():
    def free(host, port):
        return True

    assert daemon.select_port(8765, port_checker=free) == 8765


def test_select_port_falls_back_when_requested_busy():
    ports = iter([False, True])

    def fake_free(host, port):
        return next(ports)

    assert daemon.select_port(
        8765,
        port_checker=fake_free,
        candidates=lambda start: iter([8765, 8766]),
    ) == 8766


def test_discover_ready_daemon_requires_live_pid_and_ready_health(tmp_path):
    meta = DaemonMetadata.for_current_process(port=8765, mode="browser", status="ready")
    write_metadata(meta, config_dir=tmp_path)

    assert daemon.discover_ready_daemon(
        config_dir=tmp_path,
        pid_checker=lambda pid: True,
        ready_checker=lambda meta: True,
    ) == meta


def test_discover_ready_daemon_cleans_dead_pid_even_if_health_responds(tmp_path):
    meta = DaemonMetadata.for_current_process(port=8765, mode="browser", status="ready")
    write_metadata(DaemonMetadata(**{**meta.__dict__, "pid": 99999999}), config_dir=tmp_path)

    assert daemon.discover_ready_daemon(
        config_dir=tmp_path,
        pid_checker=lambda pid: False,
        ready_checker=lambda meta: True,
    ) is None
    assert read_metadata(config_dir=tmp_path) is None


def _fake_win32_kernel32(*, handle, wait_result):
    from types import SimpleNamespace

    closed = []
    accesses = []

    def OpenProcess(access, _inherit, _pid):
        accesses.append(access)
        return handle

    def WaitForSingleObject(_fake_handle, _timeout):
        return wait_result

    def CloseHandle(fake_handle):
        closed.append(fake_handle)
        return 1

    kernel32 = SimpleNamespace(
        OpenProcess=OpenProcess,
        WaitForSingleObject=WaitForSingleObject,
        CloseHandle=CloseHandle,
    )
    return kernel32, closed, accesses


def test_windows_pid_exists_and_stale_recovery(tmp_path):
    import os
    import subprocess
    import sys

    kernel32, closed, accesses = _fake_win32_kernel32(handle=99, wait_result=0)
    assert daemon._win32_pid_exists(50_812, kernel32=kernel32, get_last_error=lambda: 0) is False
    assert closed == [99]
    assert accesses == [0x00101000]

    kernel32_alive, _, _ = _fake_win32_kernel32(handle=99, wait_result=258)
    assert daemon._win32_pid_exists(50_812, kernel32=kernel32_alive, get_last_error=lambda: 0) is True

    kernel32_zero, _, _ = _fake_win32_kernel32(handle=0, wait_result=0)
    assert daemon._win32_pid_exists(50_812, kernel32=kernel32_zero, get_last_error=lambda: 5) is True
    assert daemon._win32_pid_exists(50_812, kernel32=kernel32_zero, get_last_error=lambda: 87) is False

    meta = DaemonMetadata.for_current_process(port=18765, mode="browser")
    stale = DaemonMetadata(**{**meta.__dict__, "pid": 50_812})
    write_metadata(stale, config_dir=tmp_path)
    assert (
        daemon.discover_ready_daemon(
            config_dir=tmp_path,
            pid_checker=lambda pid: daemon._win32_pid_exists(
                pid, kernel32=kernel32_zero, get_last_error=lambda: 87
            ),
            ready_checker=lambda _m: False,
        )
        is None
    )
    assert read_metadata(config_dir=tmp_path) is None

    # Real host OS PID checks without patching.
    assert daemon.pid_exists(os.getpid()) is True
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5)
    assert daemon.pid_exists(proc.pid) is False
