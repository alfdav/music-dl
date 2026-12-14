"""GUI-owned Discord bot setup and launch endpoints."""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, SecretStr

from tidal_dl.gui.bot_onboarding import TokenSource, bot_token_source, shared_token_path
from tidal_dl.gui.daemon import pid_exists
from tidal_dl.helper.path import path_config_base

router = APIRouter(prefix="/bot-control", tags=["bot-control"])
logger = logging.getLogger(__name__)

BOT_ENV_FILENAME = "discord-bot.env"
BOT_PID_FILENAME = "discord-bot.pid"
BOT_BUNDLE_DIRNAME = "discord-bot"
BOT_INSTALLED_DIRNAME = "discord-bot-runtime"
STOP_TIMEOUT_SECONDS = 5
# Pid file and discord_bot_process must publish together. Status that sees the
# pid file first treats a not-yet-visible pid as a dead bot and forgets the start.
_bot_lifecycle_lock = threading.Lock()
DISCORD_API = "https://discord.com/api/v10"
DISCORD_LOOKUP_TIMEOUT_SECONDS = 2
USER_FIELDS = [
    "DISCORD_TOKEN",
    "DISCORD_APPLICATION_ID",
    "ALLOWED_GUILD_ID",
    "ALLOWED_CHANNEL_ID",
    "ALLOWED_USER_ID",
]
ALL_FIELDS = [
    *USER_FIELDS,
    "MUSIC_DL_BASE_URL",
    "MUSIC_DL_BOT_TOKEN",
]
ID_FIELDS = [
    "DISCORD_APPLICATION_ID",
    "ALLOWED_GUILD_ID",
    "ALLOWED_CHANNEL_ID",
    "ALLOWED_USER_ID",
]


class BotConfigureRequest(BaseModel):
    discord_token: SecretStr
    discord_application_id: str
    allowed_guild_id: str
    allowed_channel_id: str
    allowed_user_id: str


def bot_env_path() -> Path:
    override = os.environ.get("MUSIC_DL_BOT_ENV_PATH", "").strip()
    if override:
        return Path(override)
    return Path(path_config_base()) / BOT_ENV_FILENAME


def bot_pid_path() -> Path:
    override = os.environ.get("MUSIC_DL_BOT_PID_PATH", "").strip()
    if override:
        return Path(override)
    return Path(path_config_base()) / BOT_PID_FILENAME


def bot_pid_meta_path() -> Path:
    pid_path = bot_pid_path()
    return pid_path.with_name(f"{pid_path.name}.meta.json")


def bot_root_path() -> Path:
    override = os.environ.get("MUSIC_DL_BOT_PATH", "").strip()
    if override:
        return Path(override)
    repo_root = _repo_bot_root_path()
    if _bot_root_has_sources(repo_root):
        return repo_root
    bundled_root = _bundled_bot_root_path()
    if _bot_root_has_sources(bundled_root):
        return _installed_bot_root_path()
    return repo_root


def _repo_bot_root_path() -> Path:
    here = Path(__file__).resolve()
    return here.parents[4] / "apps" / "discord-bot"


def _bundled_bot_root_path() -> Path:
    base = getattr(sys, "_MEIPASS", "")
    if not base:
        return Path()
    return Path(base) / BOT_BUNDLE_DIRNAME


def _installed_bot_root_path() -> Path:
    return Path(path_config_base()) / BOT_INSTALLED_DIRNAME


def _bot_root_has_sources(root: Path) -> bool:
    return root.is_dir() and (root / "package.json").is_file() and (root / "src" / "boot.ts").is_file()


def legacy_bot_env_paths() -> list[Path]:
    return [
        Path(path_config_base()) / ".env",
        bot_root_path() / ".env",
    ]


@router.get("/status")
def status(request: Request) -> dict:
    return _status(request)


@router.post("/configure")
def configure(payload: BotConfigureRequest, request: Request) -> dict:
    values = {
        "DISCORD_TOKEN": payload.discord_token.get_secret_value().strip(),
        "DISCORD_APPLICATION_ID": payload.discord_application_id.strip(),
        "ALLOWED_GUILD_ID": payload.allowed_guild_id.strip(),
        "ALLOWED_CHANNEL_ID": payload.allowed_channel_id.strip(),
        "ALLOWED_USER_ID": payload.allowed_user_id.strip(),
    }
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing required fields: {', '.join(missing)}")
    invalid = _invalid_id_fields(values)
    if invalid:
        raise HTTPException(status_code=400, detail=f"Invalid Discord IDs: {', '.join(invalid)}")

    token = _ensure_shared_token()
    values["MUSIC_DL_BASE_URL"] = request.app.state.daemon_meta.base_url
    values["MUSIC_DL_BOT_TOKEN"] = token
    _write_private_file_atomic(bot_env_path(), _serialize_env(values))
    return _status(request)


@router.post("/start")
def start(request: Request) -> dict:
    return _start_bot_for_app(request.app)


@router.post("/stop")
def stop(request: Request) -> dict:
    _stop_bot_for_app(request.app)
    return _status(request)


@router.post("/restart")
def restart(request: Request) -> dict:
    _stop_bot_for_app(request.app)
    return _start_bot_for_app(request.app)


def start_configured_bot(app) -> None:
    """Best-effort app startup hook. Startup must not fail because bot cannot start."""
    env_values = _active_env()[1]
    if not _config_values_usable(env_values) or not _token_ready():
        return
    try:
        _start_bot_for_app(app)
    except HTTPException:
        return


def stop_running_bot(app) -> None:
    _stop_bot_for_app(app)


def _start_bot_for_app(app) -> dict:
    running = _running_process_for_app(app)
    if running is not None:
        return _status_for_app(app)

    env_path, env_values = _active_env()
    missing = _missing_user_fields(env_values)
    invalid = _invalid_id_fields(env_values)
    if missing or invalid or not _token_ready():
        raise HTTPException(status_code=400, detail="Discord bot is not configured")

    root = _prepared_bot_root_path()
    if not _bot_root_has_sources(root):
        raise HTTPException(status_code=400, detail="Discord bot sources not found")

    bun = shutil.which("bun")
    if bun is None:
        raise HTTPException(status_code=400, detail="Bun is required to start the Discord bot")

    _ensure_bot_dependencies(root, bun)

    try:
        proc = subprocess.Popen(
            [bun, "src/boot.ts"],
            cwd=str(root),
            env={**os.environ, "MUSIC_DL_BOT_ENV_PATH": str(env_path)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not start Discord bot: {exc}") from exc

    create_time = _win32_process_create_time(proc.pid)
    meta_payload = json.dumps(
        {
            "pid": proc.pid,
            "create_time": create_time,
            "exe": Path(bun).name.lower(),
        }
    )
    with _bot_lifecycle_lock:
        _write_private_file_atomic(bot_pid_path(), f"{proc.pid}\n")
        _write_private_file_atomic(bot_pid_meta_path(), meta_payload + "\n")
        app.state.discord_bot_process = proc
        app.state.discord_bot_pid = proc.pid
    return _status_for_app(app)


def _prepared_bot_root_path() -> Path:
    root = bot_root_path()
    if _bot_root_has_sources(root):
        return root

    bundled_root = _bundled_bot_root_path()
    if not _bot_root_has_sources(bundled_root):
        return root

    installed_root = _installed_bot_root_path()
    _copy_bundled_bot_sources(bundled_root, installed_root)
    return installed_root


def _copy_bundled_bot_sources(source: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name in ("package.json", "bun.lock", "tsconfig.json"):
        src = source / name
        if src.is_file():
            shutil.copy2(src, target / name)
    src_dir = source / "src"
    if src_dir.is_dir():
        shutil.copytree(src_dir, target / "src", dirs_exist_ok=True)


def _ensure_bot_dependencies(root: Path, bun: str) -> None:
    if (root / "node_modules").is_dir():
        return
    try:
        subprocess.run(
            [bun, "install"],
            cwd=str(root),
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=500, detail=f"Could not install Discord bot dependencies: {exc}") from exc


def _status(request: Request) -> dict:
    return _status_for_app(request.app)


def _status_for_app(app) -> dict:
    env_path, env_values = _active_env()
    missing = _missing_user_fields(env_values)
    invalid = _invalid_id_fields(env_values)
    token_ready = _token_ready()
    return {
        "configured": not missing and not invalid and token_ready,
        "running": _running_process_for_app(app) is not None,
        "backend_url": env_values.get("MUSIC_DL_BASE_URL", "").strip() or app.state.daemon_meta.base_url,
        "missing_fields": missing,
        "invalid_fields": invalid,
        "configured_fields": [key for key in USER_FIELDS if key not in missing and key not in invalid],
        "saved_ids": _saved_ids(env_values),
        "saved_labels": _saved_labels(env_values),
        "config_file_present": bool(env_values),
        "shared_token_present": token_ready,
        "env_path": str(env_path),
        "env_source": _env_source(env_path),
        "token_source": bot_token_source().value,
        "bot_root": str(bot_root_path()),
    }


def _running_process(request: Request):
    return _running_process_for_app(request.app)


def _running_process_for_app(app, *, pid_alive=None):
    check_alive = pid_alive or _pid_alive
    with _bot_lifecycle_lock:
        proc = getattr(app.state, "discord_bot_process", None)
        if proc is None:
            pid = getattr(app.state, "discord_bot_pid", None) or _read_recorded_pid()
            if pid is None:
                return None
            if check_alive(pid):
                app.state.discord_bot_pid = pid
                return pid
            _forget_recorded_pid(app)
            return None
        if proc.poll() is None:
            return proc
        _forget_recorded_pid(app)
        return None


def _stop_bot(request: Request) -> None:
    _stop_bot_for_app(request.app)


def _win32_kernel32():
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.TerminateProcess.restype = ctypes.c_int
    kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    return kernel32, ctypes.get_last_error


def _win32_read_create_time_from_handle(handle) -> int | None:
    import ctypes

    class _FileTime(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", ctypes.c_uint32),
            ("dwHighDateTime", ctypes.c_uint32),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    ]
    created, exited, kernel_t, user_t = _FileTime(), _FileTime(), _FileTime(), _FileTime()
    if not kernel32.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel_t),
        ctypes.byref(user_t),
    ):
        return None
    return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)


def _win32_read_image_name_from_handle(handle) -> str | None:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    buf = ctypes.create_unicode_buffer(1024)
    size = ctypes.c_uint32(len(buf))
    if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
        return None
    return buf.value


def _win32_process_create_time(pid: int) -> int | None:
    if sys.platform != "win32" or pid <= 0:
        return None
    kernel32, _ = _win32_kernel32()
    process_query_limited_information = 0x1000
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return None
    try:
        return _win32_read_create_time_from_handle(handle)
    finally:
        kernel32.CloseHandle(handle)


def _read_pid_metadata(pid: int) -> dict | None:
    try:
        raw = bot_pid_meta_path().read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("pid") != pid:
        return None
    return data


def _win32_terminate_pid(
    pid: int,
    *,
    expected_create_time: int | None = None,
    expected_exe_names: tuple[str, ...] = ("bun.exe", "bun"),
    timeout_ms: int = int(STOP_TIMEOUT_SECONDS * 1000),
    kernel32=None,
    get_last_error=None,
    query_image_name=None,
    query_create_time=None,
) -> str:
    if kernel32 is None:
        k32, real_gle = _win32_kernel32()
        kernel32 = k32
        if get_last_error is None:
            get_last_error = real_gle
    elif get_last_error is None:
        get_last_error = lambda: 0

    if query_image_name is None:
        query_image_name = _win32_read_image_name_from_handle
    if query_create_time is None:
        query_create_time = _win32_read_create_time_from_handle

    process_terminate = 0x0001
    process_query_limited_information = 0x1000
    synchronize = 0x00100000
    handle = kernel32.OpenProcess(
        process_terminate | process_query_limited_information | synchronize,
        False,
        pid,
    )
    if not handle:
        return "exited" if get_last_error() == 87 else "failed"
    try:
        if expected_create_time is None:
            logger.warning("Refusing to terminate PID %s: expected creation time unavailable", pid)
            return "failed"
        actual_create_time = query_create_time(handle)
        if actual_create_time is None:
            logger.warning("Refusing to terminate PID %s: creation time query failed", pid)
            return "failed"
        if actual_create_time != expected_create_time:
            logger.warning("Refusing to terminate PID %s: process creation time mismatch", pid)
            return "owner_mismatch"
        image_name = query_image_name(handle)
        if not image_name:
            logger.warning("Refusing to terminate PID %s: executable identity query failed", pid)
            return "failed"
        exe_base = Path(image_name.replace("\\", "/")).name.lower()
        allowed = {name.lower() for name in expected_exe_names}
        if exe_base not in allowed:
            logger.warning(
                "Refusing to terminate PID %s (%s): unexpected executable",
                pid,
                exe_base,
            )
            return "owner_mismatch"
        if not kernel32.TerminateProcess(handle, 1):
            return "failed"
        return "exited" if kernel32.WaitForSingleObject(handle, timeout_ms) == 0 else "failed"
    finally:
        kernel32.CloseHandle(handle)


def _terminate_pid(pid: int, *, force: bool = False) -> None:
    if sys.platform == "win32":
        meta = _read_pid_metadata(pid)
        expected_create_time = meta.get("create_time") if meta else None
        expected_exe = meta.get("exe") if meta else None
        expected_exe_names = (expected_exe, "bun.exe", "bun") if expected_exe else ("bun.exe", "bun")
        _win32_terminate_pid(
            pid,
            expected_create_time=expected_create_time,
            expected_exe_names=expected_exe_names,
        )
        return

    sig = signal.SIGKILL if force and hasattr(signal, "SIGKILL") else signal.SIGTERM
    if hasattr(os, "killpg"):
        try:
            os.killpg(pid, sig)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def _stop_bot_for_app(app, *, win32_terminator=None, pid_alive=None) -> None:
    proc = _running_process_for_app(app, pid_alive=pid_alive)
    if proc is None:
        _forget_recorded_pid(app)
        return

    check_alive = pid_alive or _pid_alive
    pid = proc if isinstance(proc, int) else proc.pid
    if isinstance(proc, int) and (sys.platform == "win32" or win32_terminator is not None):
        meta = _read_pid_metadata(pid)
        expected_create_time = meta.get("create_time") if meta else None
        expected_exe = meta.get("exe") if meta else None
        expected_exe_names = (expected_exe, "bun.exe", "bun") if expected_exe else ("bun.exe", "bun")
        terminator = win32_terminator or _win32_terminate_pid
        outcome = terminator(
            pid,
            expected_create_time=expected_create_time,
            expected_exe_names=expected_exe_names,
        )
        if outcome in ("exited", "owner_mismatch"):
            _forget_recorded_pid(app)
        else:
            logger.error("Failed to confirm termination of Windows Discord bot PID %s", pid)
        return

    if isinstance(proc, int):
        _terminate_pid(pid, force=False)
        try:
            _wait_for_pid_exit(pid, STOP_TIMEOUT_SECONDS, pid_alive=check_alive)
        except subprocess.TimeoutExpired:
            _terminate_pid(pid, force=True)
            try:
                _wait_for_pid_exit(pid, STOP_TIMEOUT_SECONDS, pid_alive=check_alive)
            except subprocess.TimeoutExpired:
                pass
        if not check_alive(pid):
            _forget_recorded_pid(app)
        else:
            logger.error("Failed to confirm termination of Discord bot PID %s", pid)
        return

    if sys.platform != "win32" and hasattr(os, "killpg"):
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            proc.terminate()
    else:
        proc.terminate()

    try:
        proc.wait(timeout=STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        if sys.platform != "win32" and hasattr(os, "killpg"):
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                proc.kill()
        else:
            proc.kill()
        try:
            proc.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is not None:
        _forget_recorded_pid(app)
    else:
        logger.error("Failed to confirm termination of Discord bot process PID %s", pid)


def _missing_user_fields(values: dict[str, str]) -> list[str]:
    return [key for key in USER_FIELDS if not values.get(key, "").strip()]


def _read_recorded_pid() -> int | None:
    path = bot_pid_path()
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        pid = int(raw)
    except ValueError:
        _remove_pid_file()
        return None
    if pid <= 0:
        _remove_pid_file()
        return None
    return pid


def _pid_alive(pid: int) -> bool:
    return pid_exists(pid)


def _wait_for_pid_exit(pid: int, timeout: float, *, pid_alive=None) -> None:
    check_alive = pid_alive or _pid_alive
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not check_alive(pid):
            return
        time.sleep(0.1)
    raise subprocess.TimeoutExpired(str(pid), timeout)


def _forget_recorded_pid(app) -> None:
    app.state.discord_bot_process = None
    app.state.discord_bot_pid = None
    _remove_pid_file()


def _remove_pid_file() -> None:
    for path in (bot_pid_path(), bot_pid_meta_path()):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _active_env() -> tuple[Path, dict[str, str]]:
    canonical = bot_env_path()
    canonical_values = _load_env(canonical)
    if _config_values_usable(canonical_values):
        return canonical, canonical_values

    for path in legacy_bot_env_paths():
        values = _load_env(path)
        if _config_values_usable(values):
            return path, values
    return canonical, canonical_values


def _config_values_usable(values: dict[str, str]) -> bool:
    return bool(values) and not _missing_user_fields(values) and not _invalid_id_fields(values)


def _env_source(path: Path) -> str:
    try:
        if path == bot_env_path():
            return "canonical"
        if path in legacy_bot_env_paths():
            return "legacy"
    except OSError:
        pass
    return "custom"


def _invalid_id_fields(values: dict[str, str]) -> list[str]:
    return [
        key for key in ID_FIELDS
        if values.get(key, "").strip() and not _is_discord_snowflake(values[key].strip())
    ]


def _is_discord_snowflake(value: str) -> bool:
    return value.isdigit() and 17 <= len(value) <= 20


def _saved_ids(values: dict[str, str]) -> dict[str, str]:
    return {
        "discord_application_id": values.get("DISCORD_APPLICATION_ID", "").strip(),
        "allowed_guild_id": values.get("ALLOWED_GUILD_ID", "").strip(),
        "allowed_channel_id": values.get("ALLOWED_CHANNEL_ID", "").strip(),
        "allowed_user_id": values.get("ALLOWED_USER_ID", "").strip(),
    }


def _saved_labels(values: dict[str, str]) -> dict[str, str]:
    saved_ids = _saved_ids(values)
    labels = {
        "discord_application_id": _id_label("Application", saved_ids["discord_application_id"]),
        "allowed_guild_id": _id_label("Server", saved_ids["allowed_guild_id"]),
        "allowed_channel_id": _channel_label(saved_ids["allowed_channel_id"]),
        "allowed_user_id": _id_label("User", saved_ids["allowed_user_id"]),
    }

    token = values.get("DISCORD_TOKEN", "").strip()
    if not _looks_like_discord_token(token) or not all(value.isdigit() for value in saved_ids.values() if value):
        return labels

    headers = {"Authorization": f"Bot {token}", "User-Agent": "music-dl-gui/1.0"}
    app = _discord_get_json("/oauth2/applications/@me", headers)
    guild = _discord_get_json(f"/guilds/{saved_ids['allowed_guild_id']}", headers)
    channel = _discord_get_json(f"/channels/{saved_ids['allowed_channel_id']}", headers)
    member = _discord_get_json(
        f"/guilds/{saved_ids['allowed_guild_id']}/members/{saved_ids['allowed_user_id']}",
        headers,
    )

    if app.get("name"):
        labels["discord_application_id"] = f"{app['name']} app"
    if guild.get("name"):
        labels["allowed_guild_id"] = str(guild["name"])
    if channel.get("name"):
        labels["allowed_channel_id"] = f"#{channel['name']}"
    user = member.get("user") if isinstance(member.get("user"), dict) else {}
    user_label = member.get("nick") or user.get("global_name") or user.get("username")
    if user_label:
        labels["allowed_user_id"] = str(user_label)
    return labels


def _id_label(prefix: str, value: str) -> str:
    if not value:
        return ""
    return f"{prefix} {value}" if value.isdigit() else f"{prefix} saved"


def _channel_label(value: str) -> str:
    if not value:
        return ""
    return f"Channel {value}" if value.isdigit() else "Channel saved"


def _looks_like_discord_token(value: str) -> bool:
    return value.count(".") >= 2


def _discord_get_json(path: str, headers: dict[str, str]) -> dict:
    try:
        resp = requests.get(
            DISCORD_API + path,
            headers=headers,
            timeout=DISCORD_LOOKUP_TIMEOUT_SECONDS,
        )
        if not resp.ok:
            return {}
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except (requests.RequestException, ValueError):
        return {}


def _token_ready() -> bool:
    if bot_token_source() is TokenSource.ENV:
        return True
    try:
        return bool(shared_token_path().read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _ensure_shared_token() -> str:
    try:
        existing = shared_token_path().read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if existing:
        return existing
    token = secrets.token_urlsafe(32)
    _write_private_file_atomic(shared_token_path(), token + "\n")
    return token


def _serialize_env(values: dict[str, str]) -> str:
    lines = [
        "# music-dl Discord bot configuration.",
        "# Written by the GUI setup flow.",
    ]
    for key in ALL_FIELDS:
        lines.append(f"{key}={_quote_env(values[key])}")
    return "\n".join(lines) + "\n"


def _quote_env(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _load_env(path: Path) -> dict[str, str]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}

    out: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = _unquote_env(value.strip())
    return out


def _unquote_env(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    return value.replace('\\"', '"').replace("\\\\", "\\")


def _write_private_file_atomic(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(8)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
