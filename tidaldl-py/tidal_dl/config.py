"""Configuration management for music-dl.

Provides:
  - Settings: User preferences singleton backed by settings.json.
  - Tidal: TIDAL session singleton with OAuth login and Dolby Atmos credential switching.
  - HandlingApp: Application-lifecycle events (abort / run).
"""

import json
import os
import time
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from json import JSONDecodeError
from pathlib import Path
from threading import Event, Lock, RLock
from typing import TYPE_CHECKING, Any, Protocol, Self, cast

import certifi
import requests
from tidalapi.exceptions import AuthenticationError, ObjectNotFound, StreamNotAvailable, TidalAPIError
from tidalapi.media import Quality, VideoQuality
from tidalapi.session import Config as TidalConfig
from tidalapi.session import Session

from tidal_dl import api as _api
from tidal_dl.constants import (
    ATMOS_CLIENT_ID,
    ATMOS_CLIENT_SECRET,
    ATMOS_REQUEST_QUALITY,
    QUALITY_PROBE_TRACK_ID,
    QUALITY_RANK,
    SOURCE_RESOLVE_TIMEOUT_SEC,
    DownloadSource,
    quality_name,
)
from tidal_dl.helper.atomic_io import atomic_write_text, exclusive_file_lock, token_lock_path
from tidal_dl.helper.cache import TTLCache
from tidal_dl.helper.local_log import log_token_refresh
from tidal_dl.helper.path import path_config_base, path_file_settings, path_file_token
from tidal_dl.helper.redact import redact_secrets
from tidal_dl.hifi_api import HiFiApiClient
from tidal_dl.model.cfg import DEFAULT_FORMAT_PLAYLIST, LEGACY_DEFAULT_FORMAT_PLAYLIST
from tidal_dl.model.cfg import Settings as ModelSettings
from tidal_dl.model.cfg import Token as ModelToken

if TYPE_CHECKING:
    from rich.console import Console as RichConsole


class _LazyConsole:
    """Build the rich Console on first attribute access.

    rich/typer are only used for interactive login messages; importing them
    eagerly costs ~35ms on every GUI server boot.
    """

    def __init__(self) -> None:
        self._console: "RichConsole | None" = None

    def __getattr__(self, name: str) -> Any:
        if self._console is None:
            from rich.console import Console as RichConsole

            self._console = RichConsole()
        return getattr(self._console, name)


_console: "RichConsole" = cast(Any, _LazyConsole())

# Login/session calls that may fail without leaving the app unusable.
_SESSION_ERRORS = (
    OSError,
    TypeError,
    ValueError,
    RuntimeError,
    KeyError,
    AttributeError,
    JSONDecodeError,
    requests.RequestException,
    TidalAPIError,
    AuthenticationError,
)

_WEB_CLIENT_ID = "4N3n6Q1x95LL5K7p"
_FALLBACK_ERRORS = _SESSION_ERRORS + (ObjectNotFound, StreamNotAvailable)

_singleton_lock = Lock()
_token_fresh_lock = RLock()
_refresh_inflight = 0
_refresh_inflight_lock = Lock()
_settings_instance: "Settings | None" = None
_tidal_instance: "Tidal | None" = None
_handling_app_instance: "HandlingApp | None" = None


def _nonempty_secret(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def token_refresh_in_flight() -> bool:
    """True while a token refresh holds the cross-process lock."""
    return _refresh_inflight > 0


def reset_singletons() -> None:
    """Clear module singletons (tests and cfg reset)."""
    global _settings_instance, _tidal_instance, _handling_app_instance
    with _singleton_lock:
        _settings_instance = None
        _tidal_instance = None
        _handling_app_instance = None


class JsonConfigModel(Protocol):
    @classmethod
    def from_json(cls, s: str) -> Self: ...

    def to_json(self) -> str: ...


class MessagePrinter(Protocol):
    def __call__(self, message: str) -> object: ...


class BaseConfig[ConfigModelT: JsonConfigModel]:
    """Base class for JSON-backed configuration objects."""

    data: ConfigModelT
    file_path: str
    cls_model: type[ConfigModelT]
    path_base: str = ""

    def __init__(self, cls_model: type[ConfigModelT], file_path: str) -> None:
        self.cls_model = cls_model
        self.file_path = file_path
        self.data = cls_model()
        if not self.path_base:
            self.path_base = path_config_base()

    def save(self, config_to_compare: str | None = None) -> None:
        """Persist current config to disk.

        Args:
            config_to_compare (str | None): If provided, skip write when unchanged.
        """
        data_json = self.data.to_json()

        if config_to_compare:
            try:
                if json.loads(config_to_compare) == json.loads(data_json):
                    return
            except (JSONDecodeError, TypeError, ValueError):
                if config_to_compare == data_json:
                    return

        os.makedirs(self.path_base, exist_ok=True)
        pretty = json.dumps(json.loads(data_json), indent=4)
        atomic_write_text(self.file_path, pretty + "\n", mode=0o600)

    def set_option(self, key: str, value: Any) -> None:
        """Set a configuration option, coercing type as needed.

        Args:
            key (str): Attribute name on the data model.
            value: New value (will be coerced to match the existing type).
        """
        value_old: Any = getattr(self.data, key)

        if type(value_old) is bool:
            value = value.lower() in ("true", "1", "yes", "y") if isinstance(value, str) else bool(value)
        elif type(value_old) is int and not isinstance(value, int):
            value = int(value)

        setattr(self.data, key, value)

    def read(self, path: str) -> bool:
        """Load configuration from a JSON file.

        Args:
            path (str): Path to the JSON config file.

        Returns:
            bool: True if the file was loaded successfully.
        """
        result: bool = False
        settings_json: str = ""

        try:
            with open(path, encoding="utf-8") as f:
                settings_json = f.read()
            if not settings_json.strip():
                raise JSONDecodeError("Expecting value", settings_json, 0)
            loaded = self.cls_model.from_json(settings_json)
            if self._requires_nonempty_payload() and not self._model_has_payload(loaded):
                recovered = self._recover_from_corrupt(path, settings_json)
                if recovered is None:
                    self.data = self.cls_model()
                    return False
                self.data = recovered
                return True
            self.data = loaded
            result = True
        except FileNotFoundError:
            self.data = self.cls_model()
            if self._persist_empty_on_missing():
                self.save(settings_json)
            return False
        except (JSONDecodeError, TypeError, ValueError):
            recovered = self._recover_from_corrupt(path, settings_json)
            if recovered is None:
                self.data = self.cls_model()
                return False
            self.data = recovered
            result = True
            settings_json = Path(path).read_text(encoding="utf-8") if Path(path).is_file() else ""

        if result:
            self.save(settings_json or None)

        return result

    def _persist_empty_on_missing(self) -> bool:
        return True

    def _requires_nonempty_payload(self) -> bool:
        return False

    def _load_json(self, raw_json: str) -> ConfigModelT:
        """Deserialize JSON into the config model."""
        try:
            return self.cls_model.from_json(raw_json)
        except (ValueError, KeyError, JSONDecodeError, TypeError):
            return self.cls_model()

    def _json_has_payload(self, raw_json: str) -> bool:
        try:
            if not raw_json.strip():
                return False
            data = self.cls_model.from_json(raw_json)
        except (ValueError, KeyError, JSONDecodeError, TypeError):
            return False
        if self._requires_nonempty_payload():
            return self._model_has_payload(data)
        return True

    def _model_has_payload(self, data: ConfigModelT) -> bool:
        return True

    def _recover_from_corrupt(self, path: str, _broken_json: str) -> ConfigModelT | None:
        """Restore from .bak when the primary file is unreadable.

        Never deletes a backup that still parses. Never writes empty defaults
        over a broken primary — that is ``needs_attention``, not a wipe.
        """
        path_bak = path + ".bak"
        bak_raw = ""
        try:
            with open(path_bak, encoding="utf-8") as f:
                bak_raw = f.read()
        except FileNotFoundError:
            _console.print(
                f"[yellow]Warning:[/yellow] Config was corrupt and no backup exists: '{path}'."
            )
            return None
        except OSError:
            return None

        if not bak_raw.strip() or not self._json_has_payload(bak_raw):
            _console.print(
                f"[yellow]Warning:[/yellow] Config and backup are both unreadable: '{path}'."
            )
            return None

        data = self._load_json(bak_raw)

        try:
            atomic_write_text(path, bak_raw if bak_raw.endswith("\n") else bak_raw + "\n", mode=0o600)
        except OSError:
            _console.print(
                f"[yellow]Warning:[/yellow] Could not restore '{path}' from backup."
            )
            return data

        _console.print(
            f"[yellow]Warning:[/yellow] Config was corrupt. Restored from backup '{path_bak}'."
        )
        return data


class Settings(BaseConfig[ModelSettings]):
    """Singleton holding user preferences loaded from settings.json."""

    data: ModelSettings

    def __new__(cls) -> Self:
        global _settings_instance
        with _singleton_lock:
            if _settings_instance is None:
                _settings_instance = super().__new__(cls)
        return _settings_instance

    def __init__(self) -> None:
        if getattr(self, "_singleton_ready", False):
            return
        self._singleton_ready = True
        super().__init__(ModelSettings, path_file_settings())
        self.read(self.file_path)
        self._migrate_legacy_playlist_template()

    def _migrate_legacy_playlist_template(self) -> None:
        """Upgrade the untouched legacy playlist template to the current default."""
        if self.data.format_playlist != LEGACY_DEFAULT_FORMAT_PLAYLIST:
            return

        self.data.format_playlist = DEFAULT_FORMAT_PLAYLIST
        self.save()


class SessionMode(Enum):
    """Explicit lifecycle state for the Tidal session credential context."""

    NORMAL = auto()
    ATMOS = auto()
    POISONED = auto()


class IllegalSessionTransitionError(RuntimeError):
    """A session-mode transition was attempted that the state machine forbids."""


# Legal session-mode transitions. POISONED means the last restore could not log
# in. That can be a network blip, so the next track retries the restore.
_SESSION_TRANSITIONS: dict[SessionMode, frozenset[SessionMode]] = {
    SessionMode.NORMAL: frozenset({SessionMode.ATMOS, SessionMode.POISONED}),
    SessionMode.ATMOS: frozenset({SessionMode.NORMAL, SessionMode.POISONED}),
    SessionMode.POISONED: frozenset({SessionMode.NORMAL}),
}


class Tidal(BaseConfig[ModelToken]):
    """Singleton wrapping a tidalapi Session with OAuth and Dolby Atmos support."""

    data: ModelToken
    session: Session
    token_from_storage: bool = False
    settings: Settings
    is_pkce: bool
    api_cache: TTLCache
    _active_key_index: int

    @staticmethod
    def _new_session() -> Session:
        session = Session(TidalConfig(item_limit=10000))
        session.request_session.verify = certifi.where()
        return session

    def __new__(cls, settings: Settings | None = None) -> Self:
        global _tidal_instance
        with _singleton_lock:
            if _tidal_instance is None:
                _tidal_instance = super().__new__(cls)
        return _tidal_instance

    def __init__(self, settings: Settings | None = None) -> None:
        if getattr(self, "_singleton_ready", False):
            if settings is not None:
                self.settings = settings
                self.settings_apply(settings)
            return
        self._singleton_ready = True
        super().__init__(ModelToken, path_file_token())
        self.session = self._new_session()
        self.original_client_id = self.session.config.client_id
        self.original_client_secret = self.session.config.client_secret
        # Serialize all stream-fetch operations to prevent race conditions
        # when switching between Atmos and normal session credentials.
        self.stream_lock = Lock()
        self._session_mode = SessionMode.NORMAL
        self.is_pkce = False  # default; updated by login_token()
        self.active_source = DownloadSource.OAUTH
        self.hifi_client: HiFiApiClient | None = None
        # In-memory only. OAuth playback cap for this login client, not account tier.
        # Do not persist, wipe token.json, or start a new login from this field.
        self.session_max_quality: str | None = None
        self._hires_fallback_notice_emitted = False
        self._active_key_index = 0
        self.token_from_storage = self.read(self.file_path)

        # Apply the client that owns this token, or the preferred client for a
        # fresh login, from the managed key list.
        self._apply_preferred_api_key()

        # Initialise the response cache (TTL applied after settings load).
        ttl = settings.data.api_cache_ttl_sec if settings else 300
        self.api_cache = TTLCache(ttl_sec=ttl)

        if settings:
            self.settings = settings
            self.settings_apply()

    def _persist_empty_on_missing(self) -> bool:
        return False

    def _requires_nonempty_payload(self) -> bool:
        return True

    def _model_has_payload(self, data: ModelToken) -> bool:
        return bool(getattr(data, "refresh_token", None) or getattr(data, "access_token", None))

    def _refresh_token_on_disk(self) -> str:
        path = Path(self.file_path)
        if not path.is_file():
            return ""
        try:
            raw = path.read_text(encoding="utf-8")
            loaded = self.cls_model.from_json(raw)
        except (OSError, JSONDecodeError, TypeError, ValueError):
            return ""
        return _nonempty_secret(getattr(loaded, "refresh_token", None))

    def _keep_stored_refresh_token(self, stored: str) -> None:
        """Never replace a live refresh token with an empty one."""
        self.data.refresh_token = stored
        session = getattr(self, "session", None)
        if session is not None and not _nonempty_secret(getattr(session, "refresh_token", None)):
            session.refresh_token = stored
        self._warn_kept_refresh_token()

    def _warn_kept_refresh_token(self) -> None:
        _console.print(
            "[yellow]Warning:[/yellow] "
            + redact_secrets(
                "Refused to replace a stored refresh_token with an empty value; kept the previous refresh_token."
            )
        )

    def save(self, config_to_compare: str | None = None) -> None:
        """Persist tokens without truncating a working file or dropping a refresh token."""
        if not self._model_has_payload(self.data) and Path(self.file_path).is_file():
            return
        with exclusive_file_lock(token_lock_path(self.file_path)):
            stored = self._refresh_token_on_disk()
            if stored and not _nonempty_secret(getattr(self.data, "refresh_token", None)):
                self._keep_stored_refresh_token(stored)
            if config_to_compare is None and Path(self.file_path).is_file():
                try:
                    config_to_compare = Path(self.file_path).read_text(encoding="utf-8")
                except OSError:
                    config_to_compare = None
            super().save(config_to_compare)

    def _reread_token_from_disk(self) -> None:
        path = Path(self.file_path)
        if not path.is_file():
            return
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return
        if not self._json_has_payload(raw):
            return
        try:
            self.data = self.cls_model.from_json(raw)
            self.token_from_storage = True
        except (JSONDecodeError, TypeError, ValueError):
            return

    @property
    def session_mode(self) -> SessionMode:
        """Current session-credential mode (defaults to NORMAL before init)."""
        return getattr(self, "_session_mode", SessionMode.NORMAL)

    @property
    def is_atmos_session(self) -> bool:
        return self.session_mode is SessionMode.ATMOS

    @is_atmos_session.setter
    def is_atmos_session(self, value: bool) -> None:
        target = SessionMode.ATMOS if value else SessionMode.NORMAL
        if target is not self.session_mode:
            self._transition_session_mode(target)

    def _apply_atmos_credentials(self) -> None:
        self.session.config.client_id = ATMOS_CLIENT_ID
        self.session.config.client_secret = ATMOS_CLIENT_SECRET
        self.session.audio_quality = ATMOS_REQUEST_QUALITY

    def _apply_normal_credentials(self) -> None:
        # Restore the active managed key (not the raw tidalapi default),
        # so the session stays consistent with the key that succeeded at login.
        if not self._apply_api_key(self._active_key_index):
            self.session.config.client_id = self.original_client_id
            self.session.config.client_secret = self.original_client_secret
        self.session.audio_quality = Quality(self.settings.data.quality_audio)

    def _transition_session_mode(self, target: SessionMode) -> None:
        """Validate a mode transition and keep session.config in sync with it.

        Known limitation (issue #268 F12): this is check-then-act and does not
        acquire ``stream_lock`` itself. It relies on every caller holding
        ``stream_lock`` across the whole transition (mode check, credential
        swap, mode write).

        Raises:
            IllegalSessionTransitionError: If the transition is not in the table.
        """
        current = self.session_mode
        if current is target:
            return
        if target not in _SESSION_TRANSITIONS[current]:
            raise IllegalSessionTransitionError(
                f"Illegal session-mode transition {current.name} -> {target.name}"
            )
        if target is SessionMode.ATMOS:
            self._apply_atmos_credentials()
        elif target is SessionMode.NORMAL:
            self._apply_normal_credentials()
        # POISONED leaves the credentials untouched until a restore succeeds.
        self._session_mode = target

    def settings_apply(self, settings: Settings | None = None) -> bool:
        """Apply quality settings from the Settings singleton to the session.

        Args:
            settings (Settings | None): If provided, replace stored settings.

        Returns:
            bool: Always True.
        """
        if settings:
            self.settings = settings

        # Serialize the ATMOS check and the quality write against a concurrent
        # ATMOS transition (issue #268 F11), which also runs under stream_lock.
        with self.stream_lock:
            if not self.is_atmos_session:
                self.session.audio_quality = Quality(self.settings.data.quality_audio)

            self.session.video_quality = VideoQuality.high

        return True

    def _configured_hifi_instances(self) -> list[str]:
        raw = getattr(self.settings.data, "hifi_api_instances", "") if hasattr(self, "settings") else ""
        if not raw:
            return []
        return [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]

    def resolve_source(self, fn_print: MessagePrinter, allow_interactive_login: bool = True) -> bool:
        """Resolve the active download source.

        Hi-Fi API handles audio streaming; OAuth is always needed for metadata
        (playlist/album browsing, track info, cover art, lyrics).  When Hi-Fi
        API is the preferred source we still attempt a silent token restore so
        that collection downloads work.  If the token restore fails the user
        can still download individual tracks by URL but playlist/album browsing
        will be unavailable.
        """
        preferred = DownloadSource(self.settings.data.download_source)
        allow_fallback = bool(self.settings.data.download_source_fallback)

        if preferred == DownloadSource.HIFI_API:
            self.hifi_client = HiFiApiClient(
                instances=self._configured_hifi_instances() or None,
                timeout=SOURCE_RESOLVE_TIMEOUT_SEC,
            )
            health = self.hifi_client.health_check()

            if health:
                self.active_source = DownloadSource.HIFI_API
                fn_print(f"Using Hi-Fi API source via {health}")

                # Hi-Fi API provides audio streams; OAuth is still needed for
                # metadata (playlist contents, track objects, cover art, lyrics).
                # Attempt a silent token restore — non-blocking, best-effort.
                is_token = self._try_login_with_key_rotation(quiet=True)
                if is_token:
                    fn_print("OAuth session restored (available as fallback).")
                    self.ensure_session_max_quality()
                else:
                    fn_print("Not logged in. Run 'music-dl login' for OAuth fallback and favourites.")
                return True

            if not allow_fallback:
                fn_print("Hi-Fi API source is unavailable and source fallback is disabled.")
                return False

            fn_print("Hi-Fi API source unavailable. Falling back to OAuth source.")

        # OAuth preferred or fallback path
        is_login = (
            self.login(fn_print=fn_print)
            if allow_interactive_login
            else self._try_login_with_key_rotation(quiet=True)
        )
        if is_login:
            self.active_source = DownloadSource.OAUTH
            self.ensure_session_max_quality()
        return is_login


    def refresh_api_keys(self, timeout: float | None = None) -> bool:
        """Refresh managed API keys and apply the first valid key."""
        refreshed = _api.refresh_api_keys(
            timeout=SOURCE_RESOLVE_TIMEOUT_SEC if timeout is None else timeout
        )
        index = _api.first_valid_index()
        if index < 0:
            return False
        applied = self._apply_preferred_api_key()
        return refreshed and applied

    def _preferred_client_id(self) -> str:
        """Client that should own this session: stored, legacy Web, or default."""
        stored = getattr(self.data, "client_id", None)
        if isinstance(stored, str) and stored:
            return stored
        if self.token_from_storage:
            return _WEB_CLIENT_ID
        return "fX2JxdmntZWK0ixT"

    def _apply_preferred_api_key(self) -> bool:
        """Apply the preferred managed key, falling back to the first valid one."""
        preferred = self._preferred_client_id()
        keys = _api.getItems()
        for index, key in enumerate(keys):
            if key.get("clientId") == preferred and key.get("valid") == "True":
                return self._apply_api_key(index)
        for index, key in enumerate(keys):
            if key.get("valid") == "True" and key.get("clientId"):
                return self._apply_api_key(index)
        return False

    def _apply_api_key(self, index: int) -> bool:
        """Apply the API key at *index* from the managed key list to the session config.

        Args:
            index (int): Zero-based index into the key list returned by :mod:`tidal_dl.api`.

        Returns:
            bool: True if a valid key was applied, False if index is out of range or invalid.
        """
        key = _api.getItem(index)
        if key.get("valid") != "True" or not key.get("clientId"):
            return False

        self.session.config.client_id = key["clientId"]
        self.session.config.client_secret = key["clientSecret"]
        self._active_key_index = index
        return True

    def _try_login_with_key_rotation(self, quiet: bool = False) -> bool:
        """Attempt token login, rotating through all available API keys on failure.

        Tries the token's preferred client first, then the rest of
        :func:`tidal_dl.api.getItems`.  The first key that allows a successful
        ``login_token()`` call wins and is recorded as the active key.  Falls
        back to the original ``tidalapi`` credentials if the managed list is
        exhausted, then restores the preferred managed key on failure.

        Args:
            quiet (bool): Suppress per-key failure messages (used when Hi-Fi is
                primary and OAuth is only a best-effort fallback).

        Returns:
            bool: True if login succeeded with any key.
        """
        self.refresh_api_keys()
        preferred = self._preferred_client_id()
        indexed_keys = sorted(
            enumerate(_api.getItems()), key=lambda item: item[1].get("clientId") != preferred
        )

        for index, key in indexed_keys:
            if key.get("valid") != "True" or not key.get("clientId"):
                continue

            self._apply_api_key(index)

            if self.login_token(do_pkce=self.is_pkce, quiet=quiet):
                if not quiet:
                    _console.print(f"[dim]API key [{index}] ({key.get('platform', 'unknown')}) accepted.[/dim]")
                return True

            if not quiet:
                _console.print(
                    f"[yellow]API key [{index}] ({key.get('platform', 'unknown')}) failed, trying next...[/yellow]"
                )

        # All managed keys exhausted — restore original tidalapi credentials
        # and attempt one final login with them. Only this last-resort attempt
        # is allowed to delete the token file on failure. A token bound to a
        # different client must not be restored with the original credentials:
        # the mismatch guard would reject it before any recovery could run.
        stored_client = getattr(self.data, "client_id", None)
        if isinstance(stored_client, str) and stored_client and stored_client != self.original_client_id:
            self._apply_preferred_api_key()
            return False
        self.session.config.client_id = self.original_client_id
        self.session.config.client_secret = self.original_client_secret
        restored = self.login_token(do_pkce=self.is_pkce, delete_on_failure=not quiet, quiet=quiet)
        if not restored:
            self._apply_preferred_api_key()
        return restored

    def login_token(self, do_pkce: bool = False, delete_on_failure: bool = False, quiet: bool = False) -> bool:
        """Attempt to restore a session from a stored token.

        Args:
            do_pkce (bool): Use PKCE flow. Defaults to False.
            delete_on_failure (bool): If True, delete the token file when restoration
                fails.  Should only be set after ALL API keys have been exhausted.
            quiet (bool): Suppress error messages on failure.

        Returns:
            bool: True if the session was restored.
        """
        self.is_pkce = do_pkce
        result = False

        stored_client = getattr(self.data, "client_id", None)
        active_client = getattr(getattr(self.session, "config", None), "client_id", None)
        if (
            isinstance(stored_client, str)
            and isinstance(active_client, str)
            and stored_client
            and active_client
            and stored_client != active_client
            and self.session_mode is SessionMode.NORMAL
        ):
            return False

        if self.token_from_storage:
            try:
                token_type: str | None = self.data.token_type
                access_token: str | None = self.data.access_token
                refresh_token: str = self.data.refresh_token or ""
                _raw_exp = self.data.expiry_time
                if isinstance(_raw_exp, datetime):
                    expiry_time = _raw_exp if _raw_exp.tzinfo is not None else _raw_exp.replace(tzinfo=UTC)
                elif _raw_exp and _raw_exp > 0:
                    expiry_time = datetime.fromtimestamp(_raw_exp, tz=UTC)
                else:
                    expiry_time = None

                if token_type is None or access_token is None:
                    if refresh_token and self._ensure_token_fresh(refresh_window_sec=30 * 24 * 3600):
                        return self._reload_oauth_session()
                    return False

                result = self.session.load_oauth_session(
                    token_type,
                    access_token,
                    refresh_token,
                    expiry_time,
                    is_pkce=do_pkce,
                )
            except _SESSION_ERRORS:
                result = False

                if not quiet:
                    print(
                        "Either there is something wrong with your credentials / account or some server problems on TIDAL's "
                        "side. Try logging in again by re-running this app."
                    )

            if (
                not result
                and (self.data.refresh_token or refresh_token)
                and self._ensure_token_fresh(refresh_window_sec=30 * 24 * 3600)
            ):
                result = self._reload_oauth_session()

            if not result and delete_on_failure and not self.data.refresh_token:
                # Never unlink token.json. An empty or rejected restore is
                # needs_attention, not a wipe of a file that may still recover.
                pass

        return result

    def _reload_oauth_session(self) -> bool:
        """Load stored tokens into the session after a refresh. Never starts OAuth."""
        token_type: str | None = getattr(self.data, "token_type", None)
        access_token: str | None = getattr(self.data, "access_token", None)
        refresh_token: str = getattr(self.data, "refresh_token", None) or ""
        if token_type is None or access_token is None:
            return False
        _raw_exp = getattr(self.data, "expiry_time", None)
        if isinstance(_raw_exp, datetime):
            expiry_time = _raw_exp if _raw_exp.tzinfo is not None else _raw_exp.replace(tzinfo=UTC)
        elif _raw_exp and _raw_exp > 0:
            expiry_time = datetime.fromtimestamp(_raw_exp, tz=UTC)
        else:
            expiry_time = None
        try:
            loaded = self.session.load_oauth_session(
                token_type,
                access_token,
                refresh_token,
                expiry_time,
                is_pkce=self.is_pkce,
            )
        except _SESSION_ERRORS:
            return False
        if not loaded:
            return False
        check = getattr(self.session, "check_login", None)
        if callable(check):
            try:
                loaded = bool(check())
            except (
                OSError,
                TypeError,
                ValueError,
                RuntimeError,
                AttributeError,
                requests.RequestException,
                TidalAPIError,
                AuthenticationError,
            ):
                return False
        if loaded:
            self.ensure_session_max_quality()
        return loaded

    def login_finalize(self) -> bool:
        """Check and persist a newly-established login session.

        Returns:
            bool: True if login was successful.
        """
        result = self.session.check_login()

        if result:
            client_id = getattr(getattr(self.session, "config", None), "client_id", None)
            if isinstance(client_id, str):
                self.set_option("client_id", client_id)
            self.token_persist()
            self.refresh_account_quality()

        return result

    def token_persist(self) -> None:
        """Save the current session token to disk.

        ``tidalapi`` ``Session.token_refresh`` updates the access token and
        leaves ``session.refresh_token`` untouched. A session that never had
        the refresh token loaded would otherwise persist ``null`` and wipe
        the only seat.
        """
        with exclusive_file_lock(token_lock_path(self.file_path)), _token_fresh_lock:
            stored = self._refresh_token_on_disk() or _nonempty_secret(self.data.refresh_token)
            incoming = _nonempty_secret(getattr(self.session, "refresh_token", None))
            if not incoming and stored:
                self._keep_stored_refresh_token(stored)
                incoming = stored
            self.set_option("token_type", self.session.token_type)
            self.set_option("access_token", self.session.access_token)
            self.set_option("refresh_token", incoming or None)
            _exp = self.session.expiry_time
            if isinstance(_exp, datetime) and _exp.tzinfo is None:
                _exp = _exp.replace(tzinfo=UTC)
            self.set_option("expiry_time", _exp.timestamp() if hasattr(_exp, "timestamp") else _exp)
            self.save()

    def _save_account_quality(self, quality: str) -> None:
        """Cache quality only for the credentials that produced it.

        The subscription read can outlive a login, refresh, or reset in
        another process. Re-read the token under the file lock and discard
        the result when the credentials changed or the token is gone.
        """
        path = Path(self.file_path)
        with exclusive_file_lock(token_lock_path(path)):
            try:
                stored = self.cls_model.from_json(path.read_text(encoding="utf-8"))
            except (OSError, JSONDecodeError, TypeError, ValueError):
                return
            if not self._model_has_payload(stored):
                return
            if (
                _nonempty_secret(stored.access_token) != _nonempty_secret(self.data.access_token)
                or _nonempty_secret(stored.refresh_token) != _nonempty_secret(self.data.refresh_token)
            ):
                return
            stored.account_quality = quality
            self.data = stored
            self.save()

    def refresh_account_quality(self) -> str | None:
        """Read the account's highest Tidal quality and cache it on the token."""
        cached = getattr(self.data, "account_quality", None) or None
        try:
            user = getattr(self.session, "user", None)
            uid = getattr(user, "id", None)
            request = getattr(getattr(self.session, "request", None), "request", None)
            if not uid or not callable(request):
                return cached
            resp = request("GET", f"users/{uid}/subscription")
            data = resp.json() if hasattr(resp, "json") else resp
            if not isinstance(data, dict):
                return cached
            quality = str(data.get("highestSoundQuality") or "").upper() or None
            if quality:
                self._save_account_quality(quality)
            return quality or cached
        except _SESSION_ERRORS:
            return cached

    def _ensure_token_fresh(self, refresh_window_sec: int = 300) -> bool:
        global _refresh_inflight
        lock_path = token_lock_path(self.file_path)
        with exclusive_file_lock(lock_path), _token_fresh_lock:
            with _refresh_inflight_lock:
                _refresh_inflight += 1
            try:
                self._reread_token_from_disk()
                self._last_refresh_error = None
                self._last_refresh_outcome = None
                try:
                    _raw_exp = getattr(self.data, "expiry_time", 0) or 0
                    expiry_time = _raw_exp.timestamp() if hasattr(_raw_exp, "timestamp") else float(_raw_exp)
                except (TypeError, ValueError):
                    expiry_time = 0
                minutes_until_expiry = (
                    round((expiry_time - time.time()) / 60.0) if expiry_time > 0 else None
                )
                refresh_token = self.data.refresh_token
                if not refresh_token:
                    self._last_refresh_outcome = "skipped"
                    log_token_refresh(
                        result="skipped",
                        error_type="no_refresh_token",
                        minutes_until_expiry=minutes_until_expiry,
                    )
                    return False

                if expiry_time > 0 and expiry_time - time.time() > refresh_window_sec:
                    self._last_refresh_outcome = "skipped"
                    log_token_refresh(
                        result="skipped",
                        error_type="not_due",
                        minutes_until_expiry=minutes_until_expiry,
                    )
                    return False

                try:
                    refreshed = self.session.token_refresh(refresh_token)
                    if refreshed is False:
                        self._last_refresh_outcome = "rejected"
                        log_token_refresh(
                            result="rejected",
                            error_type="rejected",
                            minutes_until_expiry=minutes_until_expiry,
                        )
                        return False
                    # tidalapi does not copy refresh_token out of the
                    # response. Omitted (or ignored) means keep the one
                    # we sent. A rotated value already on the session stays.
                    if not _nonempty_secret(getattr(self.session, "refresh_token", None)):
                        self.session.refresh_token = refresh_token
                        self._warn_kept_refresh_token()
                    self.token_persist()
                    self._last_refresh_outcome = "ok"
                    log_token_refresh(
                        result="ok",
                        error_type=None,
                        minutes_until_expiry=minutes_until_expiry,
                    )
                    return True
                except _SESSION_ERRORS as exc:
                    # tidalapi raises AuthenticationError for every non-200
                    # reply. A refused sign-in (e.g. invalid_grant) is dead;
                    # a Tidal server error stays transient.
                    text = str(exc).lower()
                    refused = isinstance(exc, AuthenticationError) and not any(
                        code in text for code in ("server_error", "unavailable")
                    )
                    if refused:
                        self._last_refresh_error = None
                        self._last_refresh_outcome = "rejected"
                    else:
                        self._last_refresh_error = exc
                        self._last_refresh_outcome = "failed"
                    log_token_refresh(
                        result=self._last_refresh_outcome,
                        error_type=type(exc).__name__,
                        minutes_until_expiry=minutes_until_expiry,
                    )
                    _console.print(
                        "[yellow]Warning:[/yellow] Token refresh failed; proceeding with current token."
                    )
                    return False
            finally:
                with _refresh_inflight_lock:
                    _refresh_inflight = max(0, _refresh_inflight - 1)

    def switch_to_atmos_session(self) -> bool:
        """Re-authenticate the session with Dolby Atmos credentials.

        Returns:
            bool: True if successful or already in Atmos mode.
        """
        if self.is_atmos_session:
            return True
        if self.session_mode is SessionMode.POISONED and not self.restore_normal_session():
            return False

        _console.print("[cyan]Switching session context to Dolby Atmos...[/cyan]")
        self._transition_session_mode(SessionMode.ATMOS)

        if not self.login_token(do_pkce=self.is_pkce):
            _console.print("[yellow]Warning:[/yellow] Atmos session authentication failed.")
            self.restore_normal_session(force=True)
            return False

        _console.print("[cyan]Session is now in Atmos mode.[/cyan]")
        return True

    def restore_normal_session(self, force: bool = False) -> bool:
        """Restore the session to original user credentials.

        Args:
            force (bool): Force restoration even if already in normal mode.

        Returns:
            bool: True if successful or already in normal mode.
        """
        if self.session_mode is SessionMode.NORMAL and not force:
            return True

        _console.print("[cyan]Restoring session context to Normal...[/cyan]")
        if self.session_mode is SessionMode.NORMAL:
            # force=True while already Normal: reapply credentials without a transition.
            self._apply_normal_credentials()
        else:
            self._transition_session_mode(SessionMode.NORMAL)

        if not self.login_token(do_pkce=self.is_pkce):
            _console.print(
                "[yellow]Warning:[/yellow] Restoring original session failed. The next track will retry."
            )
            self._transition_session_mode(SessionMode.POISONED)
            return False

        _console.print("[cyan]Session is now in Normal mode.[/cyan]")
        return True

    def login(self, fn_print: MessagePrinter) -> bool:
        """Perform an interactive login.

        Tries the stored token first (rotating through managed API keys on
        failure); if all keys fail, launches a device-link OAuth flow.
        The browser is opened automatically; a clickable fallback link is also
        printed for headless / SSH environments.

        Args:
            fn_print (Callable): Output function for user messages.

        Returns:
            bool: True if logged in successfully.
        """
        is_token = self._try_login_with_key_rotation()

        if is_token:
            fn_print("Yep, looks good! You are logged in.")
            self.ensure_session_max_quality()
            return True

        if self.data.refresh_token or getattr(self.session, "refresh_token", None):
            fn_print("Saved Tidal session could not be restored. Not starting a new login.")
            return False

        fn_print("You either do not have a token or your token is invalid.")
        fn_print("No worries, we will handle this...")

        # Use the lower-level login_oauth() so we can open the browser ourselves
        # before blocking on future.result().
        link_login, future = self.session.login_oauth()
        url: str = f"https://{link_login.verification_uri_complete}"

        # Try to auto-open the browser; fall back gracefully on headless systems.
        try:
            import typer

            typer.launch(url)
            _console.print("[green]Browser opened.[/green] If it did not open, visit:")
        except (OSError, RuntimeError, NotImplementedError):
            _console.print("[yellow]Could not open browser automatically.[/yellow] Visit:")

        _console.print(
            f"  [link={url}][bold cyan]{url}[/bold cyan][/link]\n"
            f"  [dim]Link expires in {link_login.expires_in} seconds.[/dim]"
        )

        future.result()  # blocks until the user completes the browser login
        is_login = self.login_finalize()

        if is_login:
            fn_print("The login was successful. I have stored your credentials (token).")
            self.ensure_session_max_quality()
            return True

        fn_print("Something went wrong. Did you complete the browser login? You may try again.")
        return False

    def ensure_session_max_quality(self) -> str | None:
        """Probe this login's stream cap if it has not been measured yet.

        Silent restore, token refresh, sidecar start, and CLI start all land
        here so ``session_max_quality`` is set before the Hi-Res gate. Unprobed
        stays fail-closed; that is what bit a Lossless-only Tidal Web login.
        """
        # A poisoned session is not logged in, so a probe could only fail.
        # Duck-typed callers may not carry the state machine.
        poisoned = getattr(self, "session_mode", SessionMode.NORMAL) is SessionMode.POISONED
        if getattr(self, "session_max_quality", None) is None and not poisoned:
            self._probe_subscription_quality()
        return getattr(self, "session_max_quality", None)

    def _probe_subscription_quality(self) -> None:
        """Report account vs this-login quality. Never change the setting.

        Account ``highestSoundQuality`` can be HI_RES while this OAuth client
        (Tidal Web) silently returns LOSSLESS 16/44.1. Measure the
        login with OAuth ``get_stream`` and store ``session_max_quality``
        in-memory only.

        Fresh logins prefer the Hi-Res-capable default client; legacy Web tokens
        keep Web until reset and re-login. Never wipe token.json and never start
        a new login from this probe.

        Known limitation (issue #268 F13): the worker thread acquires
        ``stream_lock``. If the probe times out, the caller moves on while the
        worker stays blocked on the lock until the holder releases it. There is
        no current production self-deadlock.
        """
        from tidal_dl.download.quality import delivered_quality_label

        settings = getattr(self, "settings", None)
        data = getattr(settings, "data", None)
        if data is None or not hasattr(data, "quality_audio"):
            return

        configured = Quality(data.quality_audio)
        configured_rank = QUALITY_RANK.get(quality_name(configured), 0)
        configured_str = quality_name(configured)

        account = ""
        refresh = getattr(self, "refresh_account_quality", None)
        if callable(refresh):
            try:
                account = str(refresh() or "").upper()
            except (TypeError, ValueError, OSError, RuntimeError):
                account = ""

        if account:
            _console.print(
                f"[green]Account subscription reports {account}[/green] "
                f"(requested {configured_str})."
            )

        try:
            import concurrent.futures

            def _run_probe():
                def _get():
                    track = self.session.track(QUALITY_PROBE_TRACK_ID)
                    return track.get_stream()

                lock = getattr(self, "stream_lock", None)
                if lock is not None:
                    with lock:
                        return _get()
                return _get()

            pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                stream = pool.submit(_run_probe).result(timeout=SOURCE_RESOLVE_TIMEOUT_SEC)
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            delivered = stream.audio_quality
            bit_depth = getattr(stream, "bit_depth", None)
            if bit_depth is None:
                bit_depth = getattr(stream, "bitDepth", None)
            sample_rate = getattr(stream, "sample_rate", None)
            if sample_rate is None:
                sample_rate = getattr(stream, "sampleRate", None)
        except (
            OSError,
            TimeoutError,
            RuntimeError,
            TypeError,
            ValueError,
            AttributeError,
            KeyError,
            requests.RequestException,
            TidalAPIError,
            AuthenticationError,
            ObjectNotFound,
            StreamNotAvailable,
        ):
            # Non-fatal: unknown session cap stays fail-closed at download time.
            _console.print(
                "[dim]Could not probe this login's stream quality (network or track unavailable). "
                "Keeping configured quality.[/dim]"
            )
            return

        delivered_str = delivered_quality_label(delivered, bit_depth, sample_rate)
        self.session_max_quality = delivered_str
        delivered_rank = QUALITY_RANK.get(delivered_str, 0)

        if delivered_str not in QUALITY_RANK:
            _console.print(
                f"[yellow]Warning:[/yellow] Requested quality [bold]{configured_str}[/bold] "
                f"but this login reported unknown delivery quality [bold]{delivered_str}[/bold]. "
                "Keeping configured quality."
            )
            return

        if delivered_rank >= configured_rank:
            _console.print(
                f"[green]Audio quality check passed:[/green] "
                f"this login delivers {delivered_str} (requested {configured_str})."
            )
            return

        _console.print(
            f"[yellow]Warning:[/yellow] Requested quality [bold]{configured_str}[/bold] "
            f"but this login only delivers [bold]{delivered_str}[/bold]. "
            "Keeping configured quality."
        )

    def lossless_fallback_stream(self, media: object) -> object | None:
        """Fetch a stream through a Tidal Web client session.

        The default OAuth client returns Hi-Res for Hi-Res tracks but lossy
        HIGH AAC for CD-only tracks. Tidal binds playback capability to the
        client that issued the access token, so mint a Web-client token with
        the same refresh token and fetch FLAC 16/44.1 for every track.
        Callers hold ``stream_lock`` and retry a lossy delivery here.
        Findings: tidaldl-py/docs/tidal-oauth-quality.md.
        """
        if getattr(getattr(self.session, "config", None), "client_id", None) == _WEB_CLIENT_ID:
            return None
        if quality_name(getattr(self.session, "audio_quality", None)).upper() not in {
            "LOSSLESS",
            "HI_RES",
            "HI_RES_LOSSLESS",
        }:
            return None
        key_index = next(
            (
                index
                for index, key in enumerate(_api.getItems())
                if key.get("clientId") == _WEB_CLIENT_ID and key.get("valid") == "True"
            ),
            -1,
        )
        refresh_token = _nonempty_secret(getattr(self.session, "refresh_token", None))
        if key_index < 0 or not refresh_token:
            return None
        with _token_fresh_lock:
            return self._lossless_fallback_locked(media, key_index, refresh_token)

    def _lossless_fallback_locked(self, media: object, key_index: int, refresh_token: str) -> object | None:
        for attempt in (0, 1):
            session = getattr(self, "_web_lossless_session", None)
            expiry = getattr(session, "expiry_time", None) if session is not None else None
            if isinstance(expiry, datetime) and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            # shortcut: reuse the minted Web token until near expiry; mint again
            # on refresh-token change, expiry, or a failed fetch.
            reusable = (
                session is not None
                and getattr(self, "_web_lossless_refresh", None) == refresh_token
                and isinstance(expiry, datetime)
                and expiry > datetime.now(UTC) + timedelta(seconds=60)
            )
            if not reusable:
                try:
                    key = _api.getItem(key_index)
                    session = self._new_session()
                    session.config.client_id = key["clientId"]
                    session.config.client_secret = key["clientSecret"]
                    session.token_type = self.session.token_type
                    session.access_token = self.session.access_token
                    session.refresh_token = refresh_token
                    if not session.token_refresh(refresh_token):
                        return None
                    if not session.load_oauth_session(
                        session.token_type,
                        session.access_token,
                        session.refresh_token,
                        session.expiry_time,
                    ):
                        return None
                except _FALLBACK_ERRORS:
                    return None
                if _nonempty_secret(getattr(self.session, "refresh_token", None)) != refresh_token:
                    return None
                self._web_lossless_session = session
                self._web_lossless_refresh = refresh_token
            try:
                session.audio_quality = self.session.audio_quality
                return session.track(str(getattr(media, "id"))).get_stream()
            except (ObjectNotFound, StreamNotAvailable):
                return None
            except _FALLBACK_ERRORS:
                self._web_lossless_session = None
                if not reusable or attempt == 1:
                    return None
        return None

    def logout(self) -> bool:
        """Remove the stored token and replace the current session.

        Returns:
            bool: Always True.
        """
        # Lock order (issue #268 F10): stream_lock -> _token_fresh_lock.
        # The download path holds stream_lock and then takes _token_fresh_lock
        # (_ensure_token_fresh, login_token), so taking stream_lock first here
        # matches that order and cannot deadlock. Callers such as auth_reset
        # may hold _login_lock outside this: _login_lock -> stream_lock ->
        # _token_fresh_lock; no path takes stream_lock then _login_lock.
        # POISONED escape hatch: logout resets the mode directly (no
        # _transition_session_mode), since the fresh session has no credentials
        # to restore and a poisoned session must always be resettable.
        with self.stream_lock, _token_fresh_lock:
            session = self._new_session()
            original_client_id = session.config.client_id
            original_client_secret = session.config.client_secret
            key = _api.getItem(0)
            if key.get("valid") == "True" and key.get("clientId"):
                session.config.client_id = key["clientId"]
                session.config.client_secret = key["clientSecret"]

            if hasattr(self, "settings"):
                session.audio_quality = Quality(self.settings.data.quality_audio)
            session.video_quality = VideoQuality.high

            Path(self.file_path).unlink(missing_ok=True)
            self.session = session
            self.original_client_id = original_client_id
            self.original_client_secret = original_client_secret
            self.data = ModelToken()
            self.token_from_storage = False
            # Fresh session object, so any earlier mode no longer applies.
            self._session_mode = SessionMode.NORMAL
            self._active_key_index = 0
            self.api_cache.clear()
            self.session_max_quality = None
            self._hires_fallback_notice_emitted = False
            self._web_lossless_session = None
            self._web_lossless_refresh = None
            return True


class HandlingApp:
    """Singleton that owns the application abort / run events."""

    event_abort: Event = Event()
    event_run: Event = Event()

    def __new__(cls) -> Self:
        global _handling_app_instance
        with _singleton_lock:
            if _handling_app_instance is None:
                _handling_app_instance = super().__new__(cls)
        return _handling_app_instance

    def __init__(self) -> None:
        if getattr(self, "_singleton_ready", False):
            return
        self._singleton_ready = True
        self.event_run.set()
