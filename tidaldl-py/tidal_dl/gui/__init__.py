"""music-dl GUI — FastAPI application factory."""
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

_logger = logging.getLogger("music-dl.gui")

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from tidal_dl.gui.api import api_router
from tidal_dl.gui.daemon import DaemonMetadata, write_metadata
from tidal_dl.gui.security import (
    HostValidationMiddleware,
    UISecretMiddleware,
    generate_csrf_token,
)
from tidal_dl.helper.local_log import install_local_logging
from tidal_dl.helper.redact import install_redacting_logging

try:
    from tidal_dl import __version__ as _APP_VERSION
except Exception:  # noqa: BLE001
    _APP_VERSION = "0.0.0"

import sys as _sys

# PyInstaller onefile extracts datas to sys._MEIPASS; modules live in PYZ.
# Path(__file__).parent points into PYZ, not the extraction dir.
if getattr(_sys, "frozen", False) and hasattr(_sys, "_MEIPASS"):
    _STATIC_DIR = Path(_sys._MEIPASS) / "tidal_dl" / "gui" / "static"
else:
    _STATIC_DIR = Path(__file__).parent / "static"

_BUSTED_ASSETS = ("style.css", "routes.js", "api.js", "views.js", "player.js")


def _asset_version() -> str:
    """Cache-bust token: app version plus the newest asset mtime.

    A per-request `time.time()` token invalidated ~493 KB of JS/CSS on every
    page load and defeated StaticFiles ETags. Editing an asset in dev still
    changes the token without a version bump or a restart.
    """
    newest = 0
    for name in _BUSTED_ASSETS:
        try:
            newest = max(newest, int((_STATIC_DIR / name).stat().st_mtime))
        except OSError:
            continue
    return f"{_APP_VERSION}-{newest}" if newest else _APP_VERSION


def _refresh_tidal_token_if_needed() -> None:
    """Run token refresh off the event loop (download workers share this lock)."""
    from tidal_dl.config import Tidal as _Tidal

    _Tidal()._ensure_token_fresh()


def create_app(
    port: int = 8765,
    job_db_path: Path | None = None,
    daemon_meta: DaemonMetadata | None = None,
    write_daemon_metadata: bool = False,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Open the job DB, recover the queue, then mark ready.

        Tidal restore and Discord bot start run after ready so a dead
        network or first-run bun install cannot pin the Tauri spinner.
        """
        import asyncio

        loop = asyncio.get_running_loop()
        from tidal_dl.gui.api.bot_control import start_configured_bot, stop_running_bot
        from tidal_dl.gui.api.upgrade import set_scan_event_loop
        from tidal_dl.gui.services.download_job_service import DownloadJobService
        from tidal_dl.helper.library_index import default_index as library_index

        service = DownloadJobService(db_path=job_db_path)
        service.events.set_event_loop(loop)
        app.state.download_jobs = service
        set_scan_event_loop(loop)
        app.state.library_index = library_index

        app.state.source_restore_attempted = False
        app.state.source_restore_done = False
        app.state.source_restored = False
        app.state.source_restore_error = None
        app.state.daemon_meta = app.state.daemon_meta.with_status("ready")
        if app.state.write_daemon_metadata:
            write_metadata(app.state.daemon_meta)

        def _restore_tidal_source() -> None:
            try:
                from tidal_dl.config import Settings, Tidal
                from tidal_dl.gui.api.settings import TOKEN_KEEPALIVE_WINDOW_SEC, keep_tidal_session_alive

                tidal = Tidal(Settings())
                app.state.source_restore_attempted = True
                app.state.source_restored = tidal.resolve_source(
                    lambda _message: None,
                    allow_interactive_login=False,
                )
                if app.state.source_restored:
                    data = getattr(tidal, "data", None)
                    session = getattr(tidal, "session", None)
                    if (
                        getattr(data, "refresh_token", None)
                        or getattr(data, "access_token", None)
                        or getattr(session, "refresh_token", None)
                        or getattr(session, "access_token", None)
                    ):
                        tidal.token_persist()
                keep_tidal_session_alive(tidal, refresh_window_sec=TOKEN_KEEPALIVE_WINDOW_SEC)
            except Exception as exc:  # noqa: BLE001
                app.state.source_restore_attempted = True
                app.state.source_restore_error = str(exc)
            finally:
                # Set only after resolve_source/token_persist finished, so
                # waiters cannot race a still-running restore thread.
                app.state.source_restore_done = True

        after_ready: list[threading.Thread] = []
        shutting_down = threading.Event()

        def _start_bot_after_ready() -> None:
            if shutting_down.is_set():
                return
            start_configured_bot(app)

        def _token_keepalive() -> None:
            from tidal_dl.gui.api.settings import run_token_keepalive

            run_token_keepalive(shutting_down)

        after_ready.append(
            threading.Thread(
                target=_restore_tidal_source,
                name="tidal-source-restore",
                daemon=True,
            )
        )
        after_ready.append(
            threading.Thread(
                target=_token_keepalive,
                name="tidal-token-keepalive",
                daemon=True,
            )
        )
        after_ready.append(
            threading.Thread(
                target=_start_bot_after_ready,
                name="discord-bot-start",
                daemon=True,
            )
        )

        def _startup_library_maintenance() -> None:
            if shutting_down.is_set():
                return
            try:
                from tidal_dl.gui.services.db import run_library_maintenance
                from tidal_dl.helper.path import path_config_base

                if not (Path(path_config_base()) / "library.db").is_file():
                    return
                run_library_maintenance()
            except Exception:  # noqa: BLE001, S110
                pass

        def _startup_path_reconcile() -> None:
            if shutting_down.is_set():
                return
            try:
                from tidal_dl.helper.path import path_config_base

                if not (Path(path_config_base()) / "library.db").is_file():
                    return
                library_index.request_heal()
            except Exception:  # noqa: BLE001, S110
                pass

        after_ready.append(
            threading.Thread(
                target=_startup_library_maintenance,
                name="library-maintenance",
                daemon=True,
            )
        )
        def _nas_heartbeat() -> None:
            from tidal_dl.helper.library_index import run_nas_heartbeat

            run_nas_heartbeat(shutting_down)

        after_ready.append(
            threading.Thread(
                target=_startup_path_reconcile,
                name="library-path-reconcile",
                daemon=True,
            )
        )
        after_ready.append(
            threading.Thread(
                target=_nas_heartbeat,
                name="nas-heartbeat",
                daemon=True,
            )
        )
        for thread in after_ready:
            thread.start()
        try:
            yield
        finally:
            shutting_down.set()
            try:
                from tidal_dl.gui.api.upgrade import cancel_active_scan

                cancel_active_scan()
            except Exception as exc:  # noqa: BLE001
                _logger.debug("Ignoring scan cancellation error during shutdown: %s", exc)
            for thread in after_ready:
                thread.join(timeout=2)
            stop_running_bot(app)
            workers_stopped = service.stop_worker(join_timeout=5.0)
            if workers_stopped:
                try:
                    from tidal_dl.gui.services.db import shutdown_library_db

                    shutdown_library_db()
                except Exception as exc:  # noqa: BLE001
                    _logger.debug("Ignoring DB cache teardown error during shutdown: %s", exc)
            else:
                _logger.warning(
                    "Skipping shared DB cache teardown because download worker threads remain active"
                )

    app = FastAPI(title="music-dl", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
    app.state.daemon_meta = daemon_meta or DaemonMetadata.for_current_process(
        port=port,
        mode="browser",
        status="starting",
    )
    app.state.write_daemon_metadata = write_daemon_metadata
    install_redacting_logging()
    install_local_logging()
    ui_secret = (os.environ.get("MUSIC_DL_UI_SECRET") or "").strip() or generate_csrf_token()
    csrf_token = ui_secret
    app.state.ui_secret = ui_secret
    app.state.csrf_token = csrf_token

    allowed_hosts = [f"localhost:{port}", f"127.0.0.1:{port}"]

    class TokenRefreshMiddleware:
        # Local playback must never wait on Tidal token I/O. Download workers
        # hold `_token_fresh_lock` during refresh/persist; a sync check on the
        # sidecar event loop freezes `/api/playback/*` (0:00 / wrong duration).
        _SKIP_PREFIXES = (
            "/api/settings",
            "/api/setup",
            "/api/library",
            "/api/home",
            "/api/favorites",
            "/api/duplicates",
            "/api/lyrics/local",
            "/api/downloads/active",
            "/api/downloads/history",
            "/api/downloads/queue-state",
            "/api/downloads/pause",
            "/api/downloads/resume",
            "/api/downloads/cancel",
            "/api/downloads/reveal",
            "/api/queue",
            "/api/playback",
            "/api/server",
            "/api/bot",
        )

        def __init__(self, app) -> None:
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope.get("type") == "http":
                path = scope.get("path", "")
                if path.startswith("/api/") and not any(
                    path.startswith(p) for p in self._SKIP_PREFIXES
                ):
                    try:
                        import asyncio

                        await asyncio.to_thread(_refresh_tidal_token_if_needed)
                    except Exception as exc:  # noqa: BLE001
                        _logger.debug("Ignoring token refresh error in middleware: %s", exc)
            await self.app(scope, receive, send)

    # Starlette executes add_middleware() in LIFO order:
    # HostValidationMiddleware runs outermost, then UISecretMiddleware (covers
    # both mutating CSRF and /api/auth), CORSMiddleware, then TokenRefreshMiddleware.
    app.add_middleware(TokenRefreshMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[f"http://localhost:{port}", f"http://127.0.0.1:{port}"],
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["X-CSRF-Token", "X-Music-DL-UI", "Content-Type"],
        allow_origin_regex=None,
    )
    app.add_middleware(UISecretMiddleware, ui_secret=ui_secret)
    app.add_middleware(HostValidationMiddleware, allowed_hosts=allowed_hosts)
    app.include_router(api_router, prefix="/api")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        html = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
        # Cache-bust on version + asset mtime so a reload can revalidate instead
        # of refetching every bundle.
        v = _asset_version()
        html = html.replace('/style.css', f'/style.css?v={v}')
        for asset in ('routes.js', 'api.js', 'views.js', 'player.js'):
            html = html.replace(f'/{asset}', f'/{asset}?v={v}')
        html = html.replace("__APP_VERSION__", _APP_VERSION)
        response = HTMLResponse(html.replace("__CSRF_TOKEN__", ""))
        # Loopback desktop/dev: the webview reads this cookie. Bind-all
        # (Docker) must not mint a secret to any TCP client that spoofs Host.
        if not os.environ.get("MUSIC_DL_BIND_ALL"):
            response.set_cookie(
                "music_dl_ui",
                ui_secret,
                httponly=False,
                samesite="strict",
                path="/",
            )
        return response

    app.mount("/", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    return app
