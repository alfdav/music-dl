"""Sidecar entry point for Tauri — boots FastAPI without opening a browser.

PyInstaller onefile on macOS uses 'spawn' for multiprocessing. The child
re-executes this script, so freeze_support() must run before anything else
and the real work must be inside __name__ == '__main__'.
"""
import multiprocessing
import os
import signal
import sys
import threading
import time

multiprocessing.freeze_support()


def _frozen_env_setup() -> None:
    """Configure environment for PyInstaller frozen mode on macOS."""
    if not getattr(sys, "frozen", False):
        return
    import os

    # SSL: certifi hook was removed from pyinstaller-hooks-contrib.
    # Finder-launched apps don't inherit shell env vars.
    if "SSL_CERT_FILE" not in os.environ:
        try:
            import certifi
            os.environ["SSL_CERT_FILE"] = certifi.where()
        except ImportError:
            pass

    # Locale: Finder-launched frozen apps get US-ASCII instead of UTF-8.
    if not os.environ.get("LANG"):
        os.environ["LANG"] = "en_US.UTF-8"
    if not os.environ.get("LC_CTYPE"):
        os.environ["LC_CTYPE"] = "en_US.UTF-8"


def _ignore_shutdown_signals(signal_module=signal) -> None:
    for name in ("SIGINT", "SIGHUP"):
        sig = getattr(signal_module, name, None)
        if sig is None:
            continue
        try:
            signal_module.signal(sig, signal_module.SIG_IGN)
        except (OSError, RuntimeError, ValueError):
            continue


def _pid_exists(pid: int) -> bool:
    """Return whether ``pid`` is still running."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

        synchronize = 0x00100000
        process_query_limited_information = 0x1000
        handle = kernel32.OpenProcess(
            synchronize | process_query_limited_information, False, pid
        )
        if not handle:
            # ERROR_ACCESS_DENIED means the process exists but is not queryable.
            return ctypes.get_last_error() == 5
        try:
            # A terminated process keeps its PID and object alive while any
            # handle is open, so OpenProcess alone reports a dead parent as
            # running. Only a signaled wait means it has exited; a failed wait
            # must not be read as dead, or a live parent's sidecar would exit.
            return kernel32.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _start_parent_watchdog() -> None:
    """Exit when the desktop shell that spawned this sidecar is gone.

    The updater and a hard app exit do not always run the shell's
    ``shutdown_owned_sidecar`` path, so an orphaned PyInstaller child can
    otherwise outlive the app and accumulate across launches.
    """
    raw = os.environ.get("MUSIC_DL_PARENT_PID", "").strip()
    if not raw.isdigit():
        return
    parent_pid = int(raw)
    if parent_pid <= 0 or parent_pid == os.getpid():
        return

    def watch() -> None:
        while True:
            time.sleep(2.0)
            if not _pid_exists(parent_pid):
                os._exit(0)

    threading.Thread(target=watch, name="music-dl-parent-watch", daemon=True).start()


def main() -> None:
    _start_parent_watchdog()
    _ignore_shutdown_signals()
    _frozen_env_setup()

    import asyncio

    from tidal_dl.gui.daemon import DaemonMetadata, make_uvicorn_config, remove_metadata, select_port, write_metadata

    requested_port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    port = select_port(requested_port)
    meta = DaemonMetadata.for_current_process(port=port, mode="tauri-sidecar")
    write_metadata(meta.with_status("starting"))
    try:
        config = make_uvicorn_config(meta)
        asyncio.run(_serve(config))
    finally:
        remove_metadata(meta)


async def _serve(config):
    import uvicorn

    server = uvicorn.Server(config)
    await server.serve()
    return server


if __name__ == "__main__":
    main()
