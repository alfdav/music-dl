import os
import sys
from types import SimpleNamespace

import sidecar_entry


def _windows_ctypes(monkeypatch, handle, wait_result, last_error=0):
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
    fake_ctypes = SimpleNamespace(
        WinDLL=lambda *_args, **_kwargs: kernel32,
        get_last_error=lambda: last_error,
        c_void_p=object(),
        c_uint32=object(),
        c_int=object(),
    )
    monkeypatch.setattr(sidecar_entry.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)
    return closed, accesses


def test_pid_exists_for_current_process():
    assert sidecar_entry._pid_exists(os.getpid())


def test_pid_exists_for_missing_process():
    assert not sidecar_entry._pid_exists(2_147_483_647)


def test_windows_pid_exists_false_after_process_object_terminates(monkeypatch):
    # A terminated process keeps its PID while a handle is open; OpenProcess
    # still succeeds, so only the wait reveals that the parent is gone.
    closed, accesses = _windows_ctypes(monkeypatch, handle=42, wait_result=0)

    assert not sidecar_entry._pid_exists(50_812)
    assert closed == [42]
    assert accesses == [0x00101000]


def test_windows_pid_exists_true_while_process_runs(monkeypatch):
    closed, _ = _windows_ctypes(monkeypatch, handle=42, wait_result=258)

    assert sidecar_entry._pid_exists(50_812)
    assert closed == [42]


def test_windows_pid_exists_true_when_wait_fails(monkeypatch):
    # A failed wait must not be read as a dead parent.
    _windows_ctypes(monkeypatch, handle=42, wait_result=0xFFFFFFFF)

    assert sidecar_entry._pid_exists(50_812)


def test_windows_pid_exists_true_when_open_is_denied(monkeypatch):
    _windows_ctypes(monkeypatch, handle=0, wait_result=258, last_error=5)

    assert sidecar_entry._pid_exists(50_812)


def test_windows_pid_exists_false_when_open_fails(monkeypatch):
    _windows_ctypes(monkeypatch, handle=0, wait_result=0, last_error=87)

    assert not sidecar_entry._pid_exists(50_812)


def test_ignore_shutdown_signals_skips_missing_signals():
    calls = []
    fake_ignore = object()

    def fake_signal(sig, handler):
        calls.append((sig, handler))

    fake_signal_module = SimpleNamespace(SIGINT=2, SIG_IGN=fake_ignore, signal=fake_signal)

    sidecar_entry._ignore_shutdown_signals(fake_signal_module)

    assert calls == [(2, fake_ignore)]


def test_ignore_shutdown_signals_ignores_unsupported_signal():
    calls = []
    fake_ignore = object()

    def fake_signal(sig, handler):
        calls.append((sig, handler))
        if sig == 1:
            raise ValueError("unsupported signal")

    fake_signal_module = SimpleNamespace(SIGINT=2, SIGHUP=1, SIG_IGN=fake_ignore, signal=fake_signal)

    sidecar_entry._ignore_shutdown_signals(fake_signal_module)

    assert calls == [(2, fake_ignore), (1, fake_ignore)]
