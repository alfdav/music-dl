"""Small local log file for the desktop server.

Writes ``<config>/logs/music-dl.log`` with size rotation (three files of 1 MB).
The log never stops the app: every write and setup error is swallowed. Text
passes through ``helper/redact.py`` so tokens, sign-in codes, stream links and
file paths stay out of the file.
"""

from __future__ import annotations

import logging
import logging.handlers
import threading
from pathlib import Path

from tidal_dl.helper.path import path_config_base
from tidal_dl.helper.redact import LogRedactingFilter

LOG_DIR_NAME = "logs"
SERVER_LOG_FILE = "music-dl.log"
DESKTOP_LOG_FILE = "music-dl-desktop.log"
MAX_LOG_BYTES = 1024 * 1024
MAX_LOG_FILES = 3

_LOGGER_NAME = "music-dl.local"
logger = logging.getLogger(_LOGGER_NAME)

_handler: logging.Handler | None = None
_install_lock = threading.Lock()
_folder_lock = threading.Lock()
_folder_state: dict[tuple[str, str], bool] = {}


class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating file handler that never raises from emit or handleError."""

    def __init__(self, filename: str | Path) -> None:
        super().__init__(
            str(filename),
            maxBytes=MAX_LOG_BYTES,
            backupCount=MAX_LOG_FILES - 1,
            encoding="utf-8",
            delay=True,
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            Path(self.baseFilename).parent.mkdir(parents=True, exist_ok=True)
            super().emit(record)
        except Exception:  # noqa: BLE001, S110
            pass

    def handleError(self, record: logging.LogRecord) -> None:
        return


def path_log_dir() -> Path:
    """Return the config folder's log directory."""
    return Path(path_config_base()) / LOG_DIR_NAME


def path_server_log() -> Path:
    """Return the server log file path."""
    return path_log_dir() / SERVER_LOG_FILE


def install_local_logging(log_dir: str | Path | None = None) -> Path | None:
    """Attach the rotating redacted file handler to the local event logger.

    Returns the log file path when the handler is attached, or ``None`` when
    setup failed. Never raises.
    """
    global _handler
    try:
        target_dir = Path(log_dir) if log_dir is not None else path_log_dir()
        target = target_dir / SERVER_LOG_FILE
        with _install_lock:
            existing = _handler
            if existing is not None and getattr(existing, "baseFilename", None) == str(target):
                return target
            if existing is not None:
                logger.removeHandler(existing)
                try:
                    existing.close()
                except Exception:  # noqa: BLE001, S110
                    pass
                _handler = None
            handler = SafeRotatingFileHandler(target)
            handler.setLevel(logging.INFO)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            handler.addFilter(LogRedactingFilter())
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
            logger.propagate = False
            _handler = handler
            return target
    except Exception:  # noqa: BLE001
        return None


def reset_local_logging_for_tests() -> None:
    """Close the file handler and forget folder state (tests only)."""
    global _handler
    with _install_lock:
        if _handler is not None:
            logger.removeHandler(_handler)
            try:
                _handler.close()
            except Exception:  # noqa: BLE001, S110
                pass
            _handler = None
    with _folder_lock:
        _folder_state.clear()


def _write(level: int, message: str) -> None:
    if _handler is None:
        return
    try:
        logger.log(level, "%s", message)
    except Exception:  # noqa: BLE001, S110
        pass


def log_token_refresh(
    *,
    result: str,
    error_type: str | None,
    minutes_until_expiry: int | None,
) -> None:
    """Record one sign-in refresh attempt without token material."""
    expiry = "unknown" if minutes_until_expiry is None else str(minutes_until_expiry)
    _write(
        logging.INFO,
        f"sign-in refresh result={result} error_type={error_type or 'none'} "
        f"minutes_until_expiry={expiry}",
    )


def record_folder_availability(folders: list[tuple[str, str, bool]]) -> None:
    """Record online/offline transitions for configured music folders.

    ``folders`` holds ``(label, internal_key, online)``. The key identifies a
    folder in memory only; the file gets the label and never the path.
    """
    try:
        with _folder_lock:
            for label, path_key, online in folders:
                key = (label, path_key)
                previous = _folder_state.get(key)
                if previous is online:
                    continue
                _folder_state[key] = online
                state = "online" if online else "offline"
                _write(logging.INFO if online else logging.WARNING, f"music folder {state}: {label}")
    except Exception:  # noqa: BLE001, S110
        pass


def record_stream_failure(source: str, status: int | None, error_type: str) -> None:
    """Record one failed stream with its status and error kind."""
    status_text = "none" if status is None else str(status)
    _write(
        logging.WARNING,
        f"stream failed source={source} status={status_text} error_type={error_type or 'unknown'}",
    )
