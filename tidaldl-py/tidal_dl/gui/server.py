"""Uvicorn launcher for the music-dl GUI (browser mode).

Supports a restart loop: the ``/api/server/restart`` endpoint calls
:func:`request_restart` then triggers a graceful uvicorn shutdown.
When ``serve()`` returns, this module re-enters the loop and boots a
fresh server on the same port.
"""

import asyncio
import os
import threading
import time
import urllib.request
import webbrowser

import uvicorn

from tidal_dl.gui.daemon import (
    DaemonMetadata,
    discover_ready_daemon,
    make_uvicorn_config,
    remove_metadata,
    select_port,
    write_metadata,
)

# ── Restart plumbing ──────────────────────────────────────────────────────────

_restart_requested: bool = False
_server_instance: uvicorn.Server | None = None


def request_restart() -> None:
    """Flag the current run loop iteration for restart."""
    global _restart_requested
    _restart_requested = True


# ── Public entry point ────────────────────────────────────────────────────────


def _wait_then_open_browser(
    health_url: str,
    target_url: str,
    browser_open,
    stop_event: threading.Event,
    timeout: float = 3.0,
) -> None:
    deadline = time.monotonic() + timeout
    while not stop_event.is_set() and time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=0.2) as resp:
                if getattr(resp, "status", 200) < 500:
                    browser_open(target_url)
                    return
        except Exception:  # noqa: BLE001
            stop_event.wait(timeout=0.05)
    if not stop_event.is_set():
        browser_open(target_url)


def run(
    port: int = 8765,
    open_browser: bool = True,
    *,
    discoverer=discover_ready_daemon,
    browser_open=webbrowser.open,
    server_factory=uvicorn.Server,
) -> None:
    global _restart_requested, _server_instance

    existing = discoverer()
    if existing is not None:
        if open_browser:
            browser_open(existing.base_url)
        print(f"music-dl GUI: {existing.base_url}")
        return

    # Bind 0.0.0.0 only when MUSIC_DL_BIND_ALL is set (Docker opt-in).
    # Do not mint MUSIC_DL_UI_SECRET here — make_uvicorn_config fail-closes
    # so bind-all requires an operator-held secret.
    bind_all = bool(os.environ.get("MUSIC_DL_BIND_ALL"))
    actual_port = select_port(port)
    meta = DaemonMetadata.for_current_process(port=actual_port, mode="browser")
    stop_browser_wait = threading.Event()
    if open_browser:
        if server_factory is uvicorn.Server:
            threading.Thread(
                target=_wait_then_open_browser,
                args=(meta.health_url, meta.base_url, browser_open, stop_browser_wait),
                name="browser-open-wait",
                daemon=True,
            ).start()
        else:
            browser_open(meta.base_url)
    print(f"music-dl GUI: {meta.base_url}")

    try:
        while True:
            _restart_requested = False
            write_metadata(meta.with_status("starting"))

            config = make_uvicorn_config(meta, bind_all=bind_all)
            server = server_factory(config)
            _server_instance = server

            asyncio.run(server.serve())

            _server_instance = None

            if not _restart_requested:
                break
    finally:
        stop_browser_wait.set()
        _server_instance = None
        remove_metadata(meta)
