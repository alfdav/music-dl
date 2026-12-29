"""Settings and auth status endpoints."""

from __future__ import annotations

import datetime
import os
import threading
import time
from enum import Enum
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from tidal_dl import __version__
from tidal_dl.config import Settings, Tidal, token_refresh_in_flight
from tidal_dl.constants import clamp_nas_heartbeat_interval

router = APIRouter()


def get_tidal_instance():
    return Tidal()


def _edition_scorer_status() -> str:
    try:
        from tidal_dl.gui.services.edition_scorer import scorer_status

        status = scorer_status()
        return status if status in {"ready", "missing", "n/a"} else "n/a"
    except Exception:  # noqa: BLE001
        return "n/a"


def _insights_since() -> str:
    """Read the listening start date from library_meta (empty when unset)."""
    from tidal_dl.gui.services.db import library_db

    return library_db().get_meta("insights_since") or ""


def get_settings() -> dict:
    s = Settings()
    d = s.data
    return {
        "download_base_path": d.download_base_path,
        "quality_audio": str(d.quality_audio),
        "format_track": d.format_track,
        "format_album": d.format_album,
        "format_playlist": d.format_playlist,
        "cover_album_file": d.cover_album_file,
        "metadata_cover_embed": d.metadata_cover_embed,
        "lyrics_embed": d.lyrics_embed,
        "lyrics_file": d.lyrics_file,
        "skip_existing": d.skip_existing,
        "skip_duplicate_isrc": d.skip_duplicate_isrc,
        "downloads_concurrent_max": d.downloads_concurrent_max,
        "download_source": str(d.download_source),
        "download_source_fallback": d.download_source_fallback,
        "scan_paths": d.scan_paths,
        "upgrade_target_quality": d.upgrade_target_quality,
        "extract_flac": d.extract_flac,
        "download_delay": d.download_delay,
        "nas_heartbeat_enabled": bool(getattr(d, "nas_heartbeat_enabled", True)),
        "nas_heartbeat_interval_sec": clamp_nas_heartbeat_interval(
            getattr(d, "nas_heartbeat_interval_sec", 60)
        ),
        "edition_advice_enabled": bool(getattr(d, "edition_advice_enabled", False)),
        "edition_scorer_status": _edition_scorer_status(),
        "insights_since": _insights_since(),
    }


def _safe_expand_path(path_str: str) -> str:
    try:
        return str(Path(path_str).expanduser())
    except (OSError, RuntimeError, ValueError):
        return path_str



def _configured_paths(s: Settings) -> list[str]:
    raw_scan_paths = [p.strip() for p in (s.data.scan_paths or "").split(",") if p.strip()]
    combined = [s.data.download_base_path, *raw_scan_paths]
    normalized: list[str] = []
    seen: set[str] = set()
    for item in combined:
        if not item:
            continue
        expanded = _safe_expand_path(item)
        if expanded not in seen:
            seen.add(expanded)
            normalized.append(expanded)
    return normalized



def _path_access_info(path_str: str) -> dict:
    info = {
        "path": path_str,
        "exists": False,
        "is_dir": False,
        "readable": False,
        "writable": False,
        "ok": False,
        "reason": "unavailable",
    }

    try:
        path = Path(path_str).expanduser()
        info["path"] = str(path)
        exists = path.exists()
        is_dir = path.is_dir() if exists else False
        readable = bool(os.access(path, os.R_OK)) if exists and is_dir else False
        writable = bool(os.access(path, os.W_OK)) if exists and is_dir else False
    except (OSError, PermissionError, ValueError):
        info["reason"] = "access_denied"
        return info

    info.update({
        "exists": exists,
        "is_dir": is_dir,
        "readable": readable,
        "writable": writable,
        "ok": bool(exists and is_dir and readable),
    })

    if info["ok"] and writable:
        info["reason"] = None
    elif exists and not is_dir:
        info["reason"] = "not_a_directory"
    elif exists and is_dir and not readable:
        info["reason"] = "access_denied"
    elif exists and is_dir and readable and not writable:
        info["reason"] = "read_only"

    return info



def settings_status() -> dict:
    from tidal_dl.helper.local_log import record_folder_availability

    s = Settings()
    paths = [_path_access_info(path) for path in _configured_paths(s)]
    record_folder_availability([
        (
            "download folder" if index == 0 else f"scan folder {index}",
            info["path"],
            bool(info["ok"]),
        )
        for index, info in enumerate(paths)
    ])
    primary_path = _safe_expand_path(s.data.download_base_path) if s.data.download_base_path else ""
    blocked = next(
        (
            path
            for path in paths
            if path["path"] == primary_path and (not path["ok"] or not path["writable"])
        ),
        None,
    )
    read_only = blocked is not None
    banner_message = None
    if blocked:
        banner_message = (
            f"Music folder unavailable: {blocked['path']}. "
            "Settings are read-only until access is restored or you choose a new folder."
        )

    return {
        "version": __version__,
        "read_only": read_only,
        "banner_message": banner_message,
        "paths": paths,
    }


TOKEN_KEEPALIVE_WINDOW_SEC = 1800
TOKEN_KEEPALIVE_INTERVAL_SEC = 1800
_LOGIN_REFRESH_WINDOW_SEC = 30 * 24 * 3600


def keep_tidal_session_alive(
    tidal: Tidal | None = None,
    refresh_window_sec: int = TOKEN_KEEPALIVE_WINDOW_SEC,
) -> bool:
    """Refresh and persist when a stored refresh_token can still revive the session."""
    try:
        instance = tidal if tidal is not None else get_tidal_instance()
        ensure = getattr(instance, "_ensure_token_fresh", None)
        if not callable(ensure):
            return False
        return bool(ensure(refresh_window_sec=refresh_window_sec))
    except Exception:  # noqa: BLE001
        return False


def run_token_keepalive(
    stop_event: threading.Event,
    interval_sec: int = TOKEN_KEEPALIVE_INTERVAL_SEC,
) -> None:
    """Server-side keep-alive so a closed UI still refreshes overnight."""
    while not stop_event.wait(interval_sec):
        keep_tidal_session_alive()


def _persisted_refresh_token(tidal: Tidal):
    data_token = getattr(getattr(tidal, "data", None), "refresh_token", None)
    session_token = getattr(getattr(tidal, "session", None), "refresh_token", None)
    return data_token or session_token


REFRESH_OK = "ok"
REFRESH_REJECTED = "rejected"
REFRESH_FAILED = "failed"
REFRESH_SKIPPED = "skipped"
REFRESH_BACKOFF_SEC = 30
_refresh_backoff_until = 0.0
_refresh_backoff_outcome = REFRESH_FAILED


def _clear_refresh_backoff() -> None:
    global _refresh_backoff_until, _refresh_backoff_outcome
    _refresh_backoff_until = 0.0
    _refresh_backoff_outcome = REFRESH_FAILED


def _arm_refresh_backoff(outcome: str) -> None:
    global _refresh_backoff_until, _refresh_backoff_outcome
    _refresh_backoff_until = time.time() + REFRESH_BACKOFF_SEC
    _refresh_backoff_outcome = outcome


def refresh_session(
    tidal: Tidal,
    refresh_window_sec: int = TOKEN_KEEPALIVE_WINDOW_SEC,
    *,
    honor_backoff: bool = True,
) -> str:
    """Attempt persist+refresh. Distinguishes rejected tokens from transient failures."""
    refresh_token = _persisted_refresh_token(tidal)
    if not refresh_token:
        return REFRESH_SKIPPED
    now = time.time()
    if honor_backoff and now < _refresh_backoff_until:
        return _refresh_backoff_outcome
    ensure = getattr(tidal, "_ensure_token_fresh", None)
    if callable(ensure):
        try:
            if ensure(refresh_window_sec=refresh_window_sec):
                _clear_refresh_backoff()
                return REFRESH_OK
            if getattr(tidal, "_last_refresh_error", None):
                _arm_refresh_backoff(REFRESH_FAILED)
                return REFRESH_FAILED
            outcome = getattr(tidal, "_last_refresh_outcome", None)
            if outcome == "skipped":
                return REFRESH_SKIPPED
            if outcome == "failed":
                _arm_refresh_backoff(REFRESH_FAILED)
                return REFRESH_FAILED
            _arm_refresh_backoff(REFRESH_REJECTED)
            return REFRESH_REJECTED
        except Exception:  # noqa: BLE001
            _arm_refresh_backoff(REFRESH_FAILED)
            return REFRESH_FAILED
    token_refresh = getattr(getattr(tidal, "session", None), "token_refresh", None)
    persist = getattr(tidal, "token_persist", None)
    if not callable(token_refresh):
        _arm_refresh_backoff(REFRESH_FAILED)
        return REFRESH_FAILED
    try:
        if token_refresh(refresh_token) is False:
            _arm_refresh_backoff(REFRESH_REJECTED)
            return REFRESH_REJECTED
        if callable(persist):
            persist()
        _clear_refresh_backoff()
        return REFRESH_OK
    except Exception:  # noqa: BLE001
        _arm_refresh_backoff(REFRESH_FAILED)
        return REFRESH_FAILED


def _revive_from_refresh_token(tidal: Tidal, refresh_window_sec: int = TOKEN_KEEPALIVE_WINDOW_SEC) -> bool:
    return refresh_session(tidal, refresh_window_sec=refresh_window_sec) == REFRESH_OK


def ensure_tidal_logged_in(tidal: Tidal) -> bool:
    """Refresh once if needed, then re-check login. Never wipes tokens."""
    session = getattr(tidal, "session", None)
    if _session_logged_in(session):
        return True
    keep_tidal_session_alive(tidal)
    return _session_logged_in(session)


def _session_logged_in(session) -> bool:
    check = getattr(session, "check_login", None)
    if not callable(check):
        return False
    try:
        return bool(check())
    except Exception:  # noqa: BLE001
        return False


def _is_tidal_unauthorized(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    if status == 401:
        return True
    text = str(exc).lower()
    return "401" in text and ("unauthorized" in text or "unauthorised" in text)


def _login_required_error(exc: BaseException | None = None) -> HTTPException:
    return _needs_attention_error(exc)


def _needs_attention_error(exc: BaseException | None = None) -> HTTPException:
    error = HTTPException(
        status_code=401,
        detail={
            "message": "Session needs attention. Use Connect to sign in.",
            "auth_state": "needs_attention",
        },
    )
    if exc is not None:
        error.__cause__ = exc
    return error


def _refresh_unavailable_error(exc: BaseException | None = None) -> HTTPException:
    error = HTTPException(status_code=503, detail="Tidal session refresh failed")
    if exc is not None:
        error.__cause__ = exc
    return error


def _raise_for_refresh_outcome(tidal: Tidal, outcome: str, exc: BaseException | None = None) -> None:
    if outcome == REFRESH_OK:
        return
    if outcome == REFRESH_SKIPPED:
        if _session_logged_in(getattr(tidal, "session", None)):
            return
        if _persisted_refresh_token(tidal):
            return
        raise _needs_attention_error(exc)
    if outcome == REFRESH_REJECTED or not _persisted_refresh_token(tidal):
        raise _needs_attention_error(exc)
    raise _refresh_unavailable_error(exc)


def _restore_session_after_refresh(tidal: Tidal) -> bool:
    """Reload OAuth session/user after a token refresh. Never starts login_oauth."""
    reload = getattr(tidal, "_reload_oauth_session", None)
    if callable(reload):
        try:
            return bool(reload())
        except Exception:  # noqa: BLE001
            return False
    session = getattr(tidal, "session", None)
    load = getattr(session, "load_oauth_session", None)
    data = getattr(tidal, "data", None)
    if not callable(load) or data is None:
        return _session_logged_in(session)
    try:
        loaded = load(
            getattr(data, "token_type", None) or "Bearer",
            getattr(data, "access_token", None),
            getattr(data, "refresh_token", None) or "",
            getattr(data, "expiry_time", None),
        )
    except Exception:  # noqa: BLE001
        return False
    if loaded is False:
        return False
    return _session_logged_in(session) or loaded is True


def call_tidal(tidal: Tidal, fn):
    """Run a Tidal call. One refresh+retry on 401. Never oauth, never wipe tokens."""
    session = getattr(tidal, "session", None)
    if not _session_logged_in(session):
        outcome = refresh_session(
            tidal, refresh_window_sec=_LOGIN_REFRESH_WINDOW_SEC, honor_backoff=False
        )
        _raise_for_refresh_outcome(tidal, outcome)
        if outcome in (REFRESH_OK, REFRESH_SKIPPED):
            _restore_session_after_refresh(tidal)
    try:
        return fn()
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        unauthorized = exc
    except Exception as exc:
        if not _is_tidal_unauthorized(exc):
            raise
        unauthorized = exc
    outcome = refresh_session(
        tidal, refresh_window_sec=_LOGIN_REFRESH_WINDOW_SEC, honor_backoff=False
    )
    if outcome in (REFRESH_OK, REFRESH_SKIPPED):
        _restore_session_after_refresh(tidal)
        return fn()
    _raise_for_refresh_outcome(tidal, outcome, unauthorized)


def require_tidal(tidal: Tidal | None = None) -> Tidal:
    instance = tidal if tidal is not None else get_tidal_instance()
    if _session_logged_in(getattr(instance, "session", None)):
        return instance
    outcome = refresh_session(
        instance, refresh_window_sec=_LOGIN_REFRESH_WINDOW_SEC, honor_backoff=False
    )
    _raise_for_refresh_outcome(instance, outcome)
    if outcome in (REFRESH_OK, REFRESH_SKIPPED):
        _restore_session_after_refresh(instance)
    return instance


def require_tidal_session():
    return require_tidal().session


@router.get("/auth/status")
def auth_status(tidal: Tidal = Depends(get_tidal_instance)) -> dict:  # noqa: B008
    """Return OAuth state from local tokens, refreshing when a refresh_token can revive."""
    return _local_auth_status(tidal)


def _cached_account_quality(tidal: Tidal) -> str | None:
    quality = getattr(tidal.data, "account_quality", None)
    if not isinstance(quality, str):
        return None
    quality = quality.strip().upper()
    return quality or None


def _auth_status_payload(
    logged_in: bool,
    username: str,
    auth_state: str,
    account_quality: str | None = None,
) -> dict:
    return {
        "logged_in": logged_in,
        "username": username,
        "auth_state": auth_state,
        "account_quality": account_quality if logged_in else None,
        "refresh_in_flight": token_refresh_in_flight(),
    }


def _token_expiry(tidal: Tidal):
    try:
        raw_expiry = getattr(tidal.data, "expiry_time", 0) or 0
        return raw_expiry.timestamp() if hasattr(raw_expiry, "timestamp") else float(raw_expiry)
    except (TypeError, ValueError):
        return None


def _local_auth_status(tidal: Tidal) -> dict:
    username = ""
    access_token = getattr(tidal.data, "access_token", None)
    refresh_token = _persisted_refresh_token(tidal)
    if not access_token and not refresh_token:
        from tidal_dl.helper.path import path_file_token

        token_path = Path(getattr(tidal, "file_path", "") or path_file_token())
        if token_path.is_file():
            return _auth_status_payload(False, username, "needs_attention")
        return _auth_status_payload(False, username, "not_configured")

    expiry_time = _token_expiry(tidal)
    if expiry_time is None and not refresh_token:
        return _auth_status_payload(False, username, "unavailable")

    expired = expiry_time is not None and expiry_time > 0 and expiry_time <= time.time()
    needs_revive = bool(refresh_token) and (not access_token or expired or expiry_time == 0)
    revive_outcome = None
    if needs_revive:
        revive_outcome = refresh_session(tidal, refresh_window_sec=_LOGIN_REFRESH_WINDOW_SEC)
        if revive_outcome == REFRESH_REJECTED:
            return _auth_status_payload(False, username, "needs_attention")
        access_token = getattr(tidal.data, "access_token", None)
        expiry_time = _token_expiry(tidal)
        expired = expiry_time is not None and expiry_time > 0 and expiry_time <= time.time()

    if expiry_time is None:
        return _auth_status_payload(False, username, "unavailable")
    if not access_token:
        return _auth_status_payload(False, username, "expired" if refresh_token else "not_configured")
    if expired:
        return _auth_status_payload(False, username, "expired")

    user = getattr(tidal.session, "user", None)
    username = getattr(user, "name", "") or ""
    return _auth_status_payload(True, username, "credentials_ready", _cached_account_quality(tidal))


class LoginState(str, Enum):
    IDLE = "idle"
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    TIMEOUT = "timeout"


# Allowed transitions. Terminal states return to idle via reset, or start a
# fresh pending flow when the user retries.
_LOGIN_TRANSITIONS: dict[LoginState, frozenset[LoginState]] = {
    LoginState.IDLE: frozenset({LoginState.IDLE, LoginState.PENDING, LoginState.SUCCESS, LoginState.FAILED}),
    LoginState.PENDING: frozenset({
        LoginState.PENDING,
        LoginState.SUCCESS,
        LoginState.FAILED,
        LoginState.TIMEOUT,
        LoginState.IDLE,
    }),
    LoginState.SUCCESS: frozenset({
        LoginState.IDLE,
        LoginState.PENDING,
        LoginState.SUCCESS,
        LoginState.FAILED,
    }),
    LoginState.FAILED: frozenset({LoginState.IDLE, LoginState.PENDING, LoginState.FAILED, LoginState.SUCCESS}),
    LoginState.TIMEOUT: frozenset({
        LoginState.IDLE,
        LoginState.PENDING,
        LoginState.TIMEOUT,
        LoginState.SUCCESS,
        LoginState.FAILED,
    }),
}

# Reentrant so the single state writer can be called from code already
# holding _login_lock (auth_login, auth_reset, _wait_for_login).
_login_lock = threading.RLock()
_login_state = {"status": LoginState.IDLE.value}
_login_generation = 0


def _login_transition_allowed(current: str, target: LoginState) -> bool:
    try:
        current_state = LoginState(current)
    except ValueError:
        return False
    return target in _LOGIN_TRANSITIONS[current_state]


def _set_login_state(status: str, *, generation: int | None = None, **fields) -> bool:
    """Single writer for _login_state.

    With ``generation`` the write is a worker completion: it applies only while
    that generation is still current, and does not bump the generation.
    Without it the write starts a new lifecycle and bumps _login_generation so
    any in-flight worker completion becomes stale.
    """
    global _login_generation
    target = LoginState(status)
    with _login_lock:
        if generation is not None and generation != _login_generation:
            return False
        if not _login_transition_allowed(_login_state.get("status", LoginState.IDLE.value), target):
            return False
        if generation is None:
            _login_generation += 1
        _login_state.clear()
        _login_state.update({"status": target.value, **fields})
        return True


def _begin_login_generation() -> int:
    """Start a new login lifecycle and return its generation."""
    global _login_generation
    with _login_lock:
        _login_generation += 1
        return _login_generation


def _wait_for_login(tidal: Tidal, future, generation: int) -> None:
    try:
        future.result(timeout=300)  # 5 min timeout
    except TimeoutError:
        _set_login_state(LoginState.TIMEOUT.value, generation=generation)
        return
    except Exception:  # noqa: BLE001
        _set_login_state(LoginState.FAILED.value, generation=generation)
        return

    with _login_lock:
        if generation != _login_generation:
            return
        try:
            status = LoginState.SUCCESS.value if tidal.login_finalize() else LoginState.FAILED.value
        except Exception:  # noqa: BLE001
            status = LoginState.FAILED.value
        _set_login_state(status, generation=generation)


def _mark_already_logged_in(tidal: Tidal) -> dict:
    refresh_quality = getattr(tidal, "refresh_account_quality", None)
    if callable(refresh_quality):
        refresh_quality()
    _set_login_state(LoginState.SUCCESS.value)
    return {"status": "already_logged_in"}


class AuthLoginRequest(BaseModel):
    confirm: bool = False


@router.post("/auth/login")
def auth_login(
    tidal: Tidal = Depends(get_tidal_instance),  # noqa: B008
    payload: AuthLoginRequest | None = None,
    confirm: bool = False,
) -> dict:
    """Reuse a persisted refresh_token. Device-code starts only with confirm=true."""
    body_confirm = payload.confirm if isinstance(payload, AuthLoginRequest) else False
    confirmed = bool(confirm or body_confirm)
    with _login_lock:
        outcome = refresh_session(tidal, refresh_window_sec=_LOGIN_REFRESH_WINDOW_SEC)
        if outcome == REFRESH_OK:
            return _mark_already_logged_in(tidal)

        access_token = getattr(getattr(tidal, "data", None), "access_token", None)
        expiry_time = _token_expiry(tidal) if getattr(tidal, "data", None) is not None else None
        if access_token and expiry_time is not None and expiry_time > time.time():
            return _mark_already_logged_in(tidal)

        if _persisted_refresh_token(tidal) and outcome != REFRESH_REJECTED:
            if _login_state.get("status") == LoginState.PENDING.value:
                return _login_state.copy()
            _set_login_state(LoginState.IDLE.value)
            return {"status": "expired", "auth_state": "expired"}

        if not _persisted_refresh_token(tidal):
            try:
                if tidal.session.check_login():
                    return _mark_already_logged_in(tidal)
            except Exception:  # noqa: BLE001, S110
                pass

        if _login_state.get("status") == LoginState.PENDING.value:
            return _login_state.copy()

        if not confirmed:
            return {
                "status": "needs_attention",
                "auth_state": "needs_attention",
            }

        try:
            tidal.refresh_api_keys()
            link_login, future = tidal.session.login_oauth()
            uri = link_login.verification_uri_complete or ""
            if uri and not uri.startswith("http"):
                uri = "https://" + uri

            generation = _begin_login_generation()
            _set_login_state(
                LoginState.PENDING.value,
                generation=generation,
                verification_uri=uri,
                user_code=link_login.user_code,
                expires_in=link_login.expires_in,
            )
        except Exception as exc:
            _set_login_state(LoginState.FAILED.value)
            raise HTTPException(status_code=500, detail=f"Login failed: {exc}") from exc

    threading.Thread(target=_wait_for_login, args=(tidal, future, generation), daemon=True).start()
    with _login_lock:
        return _login_state.copy()


@router.post("/auth/keepalive")
def auth_keepalive() -> dict:
    """Refresh the token only when local expiry data says it is near expiry.

    Sidecar startup and a server interval call the same helper so a closed UI
    still keeps the session. Older clients may POST this endpoint directly.
    """
    return {"refreshed": keep_tidal_session_alive()}


@router.get("/auth/login/status")
def auth_login_status() -> dict:
    """Poll login progress."""
    with _login_lock:
        return _login_state.copy()


@router.get("/auth/account")
def auth_account(tidal: Tidal = Depends(get_tidal_instance)) -> dict:  # noqa: B008
    """Refresh the cached Tidal account quality. Status stays local-only."""
    status = _local_auth_status(tidal)
    if not status["logged_in"]:
        return status
    refresh_quality = getattr(tidal, "refresh_account_quality", None)
    if callable(refresh_quality):
        status["account_quality"] = refresh_quality()
    return status


@router.post("/auth/reset")
def auth_reset(tidal: Tidal = Depends(get_tidal_instance)) -> dict:  # noqa: B008
    """Remove local OAuth credentials without starting a provider request."""
    with _login_lock:
        # Checked under the lock so a refresh started by a login or status
        # call cannot slip in between the check and the logout. Holding
        # _login_lock over tidal.logout() (network I/O) is a documented
        # limitation and is not addressed here.
        if token_refresh_in_flight():
            raise HTTPException(
                status_code=409,
                detail="Reset is disabled while a token refresh is in progress",
            )
        try:
            if not tidal.logout():
                raise RuntimeError("Tidal logout returned false")
        except Exception as exc:
            raise HTTPException(status_code=500, detail="Could not reset Tidal connection") from exc
        _clear_refresh_backoff()
        _set_login_state(LoginState.IDLE.value)
    return {"status": "reset", "auth_state": "not_configured"}


@router.get("/hifi/status")
def hifi_status() -> dict:
    """Check HiFi API server availability."""
    from tidal_dl.hifi_api import HiFiApiClient

    try:
        client = HiFiApiClient(timeout=5)
        live = client.live_instances()
        return {"alive": len(live), "instances": live, "configured": client.instances}
    except Exception:  # noqa: BLE001
        return {"alive": 0, "instances": [], "configured": []}


@router.get("/settings")
def read_settings() -> dict:
    """Return current settings."""
    return get_settings()


@router.get("/settings/status")
def read_settings_status() -> dict:
    """Return access status for configured music paths plus app version."""
    return settings_status()


@router.get("/settings/update-check")
def check_for_update() -> dict:
    """Check GitHub releases for a newer version."""
    from tidal_dl import update_available

    available, info = update_available()
    return {
        "current_version": __version__,
        "update_available": available,
        "latest_version": info.version.lstrip("v"),
        "release_url": info.url,
        "release_notes": info.release_info,
    }


class SettingsUpdate(BaseModel):
    download_base_path: str | None = None
    quality_audio: str | None = None
    cover_album_file: bool | None = None
    metadata_cover_embed: bool | None = None
    lyrics_embed: bool | None = None
    lyrics_file: bool | None = None
    skip_existing: bool | None = None
    skip_duplicate_isrc: bool | None = None
    downloads_concurrent_max: int | None = None
    download_source: str | None = None
    download_source_fallback: bool | None = None
    scan_paths: str | None = None
    format_track: str | None = None
    format_album: str | None = None
    format_playlist: str | None = None
    extract_flac: bool | None = None
    download_delay: bool | None = None
    nas_heartbeat_enabled: bool | None = None
    nas_heartbeat_interval_sec: int | None = None
    upgrade_target_quality: str | None = None
    edition_advice_enabled: bool | None = None
    insights_since: str | None = None


@router.post("/browse-directory")
def browse_directory() -> dict:
    """Open a native OS directory picker and return the selected path."""
    import platform
    import subprocess

    system = platform.system()
    try:
        if system == "Darwin":
            result = subprocess.run(
                ["osascript", "-e", 'POSIX path of (choose folder with prompt "Select download directory")'],
                capture_output=True, text=True, timeout=120, check=False,
            )
            if result.returncode == 0 and result.stdout.strip():
                path = result.stdout.strip().rstrip("/")
                return {"path": path}
            raise HTTPException(status_code=400, detail="No directory selected")
        else:
            # Linux/Windows fallback via tkinter
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            path = filedialog.askdirectory(title="Select download directory")
            root.destroy()
            if path:
                return {"path": path}
            raise HTTPException(status_code=400, detail="No directory selected")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Directory picker failed: {exc}") from exc


@router.patch("/settings")
def update_settings(update: SettingsUpdate) -> dict:
    """Update settings. Only provided fields are changed."""
    from tidal_dl.gui.security import validate_download_path

    updates = update.model_dump(exclude_none=True)

    _VALID_QUALITIES = {"NORMAL", "HIGH", "LOSSLESS", "HI_RES", "HI_RES_LOSSLESS"}
    if "quality_audio" in updates and updates["quality_audio"] not in _VALID_QUALITIES:
        raise HTTPException(status_code=400, detail="Invalid quality_audio value")
    if "nas_heartbeat_interval_sec" in updates:
        updates["nas_heartbeat_interval_sec"] = clamp_nas_heartbeat_interval(
            updates["nas_heartbeat_interval_sec"]
        )

    if "download_base_path" in updates:
        path = updates["download_base_path"]
        if not validate_download_path(path):
            raise HTTPException(status_code=400, detail="Invalid download path")
        if path and not os.access(path, os.W_OK):
            raise HTTPException(status_code=400, detail="Download path is not writable")

    if settings_status().get("read_only"):
        recovery_fields = {"download_base_path", "scan_paths"}
        if any(field not in recovery_fields for field in updates):
            raise HTTPException(
                status_code=423,
                detail="Settings are read-only until access is restored or you choose a new folder",
            )

    insights_since = updates.pop("insights_since", None)
    if insights_since is not None:
        insights_since = insights_since.strip()
        if insights_since:
            try:
                datetime.date.fromisoformat(insights_since)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid insights_since date") from exc

    s = Settings()
    for field, value in updates.items():
        if hasattr(s.data, field):
            setattr(s.data, field, value)
    s.save()
    if insights_since is not None:
        from tidal_dl.gui.services.db import library_db

        db = library_db()
        db.set_meta("insights_since", insights_since)
        db.commit()
    return get_settings()
