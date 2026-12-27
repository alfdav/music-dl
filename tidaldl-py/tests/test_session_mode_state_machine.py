"""Tests for the Tidal session-source state machine and poisoned-config fix."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from tidalapi.media import Quality

from tidal_dl.config import (
    IllegalSessionTransitionError,
    SessionMode,
    reset_singletons,
)
from tidal_dl.constants import ATMOS_CLIENT_ID, ATMOS_CLIENT_SECRET, ATMOS_REQUEST_QUALITY


def _make_tidal(tmp_path):
    """Instantiate a real Tidal object without filesystem or network side-effects."""
    from tidal_dl.config import Tidal
    from tidal_dl.model.cfg import Token

    tidal = Tidal.__new__(Tidal)
    tidal.data = Token()
    tidal.session = MagicMock()
    tidal.session.config = SimpleNamespace(client_id="orig-id", client_secret="orig-secret")
    tidal.session.audio_quality = Quality.high_lossless
    tidal.original_client_id = "orig-id"
    tidal.original_client_secret = "orig-secret"
    tidal.file_path = str(tmp_path / "token.json")
    tidal.path_base = str(tmp_path)
    tidal.cls_model = Token
    tidal.token_from_storage = False
    tidal.is_pkce = False
    tidal._session_mode = SessionMode.NORMAL
    tidal.stream_lock = MagicMock()
    tidal._active_key_index = 0
    tidal.api_cache = MagicMock()
    tidal.session_max_quality = None
    tidal.settings = SimpleNamespace(
        data=SimpleNamespace(quality_audio=Quality.high_lossless)
    )
    return tidal


@pytest.fixture(autouse=True)
def _reset_singletons():
    reset_singletons()
    yield
    reset_singletons()


@pytest.fixture
def tidal(tmp_path):
    return _make_tidal(tmp_path)


@pytest.fixture(autouse=True)
def _no_managed_keys():
    # Force _apply_api_key to fall back to original credentials.
    with patch("tidal_dl.config._api.getItem", return_value={"valid": "False"}):
        yield


class TestNormalToAtmos:
    def test_switch_success_enters_atmos_mode(self, tidal):
        tidal.login_token = MagicMock(return_value=True)

        assert tidal.switch_to_atmos_session() is True

        assert tidal.session_mode is SessionMode.ATMOS
        assert tidal.is_atmos_session is True
        assert tidal.session.config.client_id == ATMOS_CLIENT_ID
        assert tidal.session.config.client_secret == ATMOS_CLIENT_SECRET
        assert tidal.session.audio_quality == ATMOS_REQUEST_QUALITY

    def test_switch_while_already_atmos_is_noop(self, tidal):
        tidal._session_mode = SessionMode.ATMOS
        tidal.login_token = MagicMock(return_value=True)

        assert tidal.switch_to_atmos_session() is True
        tidal.login_token.assert_not_called()

    def test_restore_from_atmos_returns_normal(self, tidal):
        tidal._session_mode = SessionMode.ATMOS
        tidal.session.config.client_id = ATMOS_CLIENT_ID
        tidal.login_token = MagicMock(return_value=True)

        assert tidal.restore_normal_session() is True

        assert tidal.session_mode is SessionMode.NORMAL
        assert tidal.is_atmos_session is False
        assert tidal.session.config.client_id == "orig-id"
        assert tidal.session.config.client_secret == "orig-secret"
        assert tidal.session.audio_quality == Quality.high_lossless


class TestAtmosAuthFailure:
    def test_auth_fail_then_restore_success_returns_normal(self, tidal):
        tidal.login_token = MagicMock(side_effect=[False, True])

        assert tidal.switch_to_atmos_session() is False

        assert tidal.session_mode is SessionMode.NORMAL
        assert tidal.is_atmos_session is False
        assert tidal.session.config.client_id == "orig-id"
        assert tidal.session.config.client_secret == "orig-secret"

    def test_auth_fail_and_restore_fail_marks_poisoned(self, tidal):
        tidal.login_token = MagicMock(side_effect=[False, False])

        assert tidal.switch_to_atmos_session() is False

        assert tidal.session_mode is SessionMode.POISONED
        assert tidal.is_atmos_session is False


class TestPoisonedRecovery:
    """A failed restore may be a network blip, so it must not end the session."""

    def _poison(self, tidal):
        tidal.login_token = MagicMock(side_effect=[False, False])
        assert tidal.switch_to_atmos_session() is False
        assert tidal.session_mode is SessionMode.POISONED

    def test_next_normal_track_recovers(self, tidal):
        self._poison(tidal)
        tidal.login_token = MagicMock(return_value=True)

        assert tidal.restore_normal_session() is True

        tidal.login_token.assert_called_once()
        assert tidal.session_mode is SessionMode.NORMAL
        assert tidal.session.config.client_id == "orig-id"

    def test_next_atmos_track_recovers(self, tidal):
        self._poison(tidal)
        tidal.login_token = MagicMock(return_value=True)

        assert tidal.switch_to_atmos_session() is True

        assert tidal.session_mode is SessionMode.ATMOS
        assert tidal.session.config.client_id == ATMOS_CLIENT_ID

    def test_failed_retry_stays_poisoned(self, tidal):
        self._poison(tidal)
        tidal.login_token = MagicMock(return_value=False)

        assert tidal.restore_normal_session() is False
        assert tidal.switch_to_atmos_session() is False

        assert tidal.session_mode is SessionMode.POISONED

    def test_quality_check_neither_raises_nor_probes(self, tidal):
        self._poison(tidal)
        tidal._probe_subscription_quality = MagicMock()

        assert tidal.ensure_session_max_quality() is None

        tidal._probe_subscription_quality.assert_not_called()

    def test_login_token_can_reload_the_stored_session(self, tidal):
        tidal._session_mode = SessionMode.POISONED
        tidal.token_from_storage = True
        tidal.data.token_type = "Bearer"
        tidal.data.access_token = "access"
        tidal.session.load_oauth_session.return_value = True

        assert tidal.login_token() is True
        tidal.session.load_oauth_session.assert_called_once_with("Bearer", "access", "", None, is_pkce=False)
        assert tidal.session_mode is SessionMode.POISONED

    def test_logout_resets_poisoned_to_normal(self, tidal):
        self._poison(tidal)
        tidal.token_from_storage = True

        with patch("tidal_dl.config.Session") as session_cls:
            session_cls.return_value = MagicMock()
            assert tidal.logout() is True

        assert tidal.session_mode is SessionMode.NORMAL


class TestIllegalTransitions:
    def test_poisoned_to_atmos_is_rejected(self, tidal):
        tidal._session_mode = SessionMode.POISONED

        with pytest.raises(IllegalSessionTransitionError):
            tidal._transition_session_mode(SessionMode.ATMOS)

        assert tidal.session_mode is SessionMode.POISONED


class _RecordingLock:
    """Lock stub that records whether it is currently held."""

    def __init__(self):
        self.held = False
        self.entries = 0

    def __enter__(self):
        self.held = True
        self.entries += 1
        return self

    def __exit__(self, *_args):
        self.held = False
        return False


class TestLogoutStreamLock:
    """Issue #268 F10: logout serializes the session swap against stream_lock."""

    def test_logout_holds_stream_lock_during_session_swap(self, tidal):
        lock = _RecordingLock()
        tidal.stream_lock = lock
        held_during_new_session = []

        def new_session():
            held_during_new_session.append(lock.held)
            return MagicMock()

        with (
            patch.object(tidal, "_new_session", side_effect=new_session),
            patch("tidal_dl.config.Path.unlink"),
        ):
            assert tidal.logout() is True

        assert held_during_new_session == [True]
        assert lock.entries == 1
        assert lock.held is False

    def test_logout_resets_poisoned_mode_under_stream_lock(self, tidal):
        lock = _RecordingLock()
        tidal.stream_lock = lock
        tidal._session_mode = SessionMode.POISONED
        tidal.token_from_storage = True

        with patch.object(tidal, "_new_session", return_value=MagicMock()):
            assert tidal.logout() is True

        assert tidal.session_mode is SessionMode.NORMAL
        assert lock.entries == 1

    def test_logout_waits_for_a_download_holding_stream_lock(self, tidal):
        tidal.stream_lock = threading.Lock()
        tidal._session_mode = SessionMode.POISONED
        done = threading.Event()

        def run_logout():
            with patch.object(tidal, "_new_session", return_value=MagicMock()):
                tidal.logout()
            done.set()

        with tidal.stream_lock:
            worker = threading.Thread(target=run_logout)
            worker.start()
            assert done.wait(0.1) is False
        worker.join(timeout=2)
        assert done.is_set() is True
        assert tidal.session_mode is SessionMode.NORMAL

    def test_logout_and_download_lock_order_does_not_deadlock(self, tidal):
        from tidal_dl import config

        tidal.stream_lock = threading.Lock()
        stream_held = threading.Event()
        logout_done = threading.Event()
        download_done = threading.Event()

        def download():
            # Download path: stream_lock then _token_fresh_lock.
            with tidal.stream_lock:
                stream_held.set()
                time.sleep(0.05)
                with config._token_fresh_lock:
                    pass
            download_done.set()

        def run_logout():
            with patch.object(tidal, "_new_session", return_value=MagicMock()):
                tidal.logout()
            logout_done.set()

        download_thread = threading.Thread(target=download)
        download_thread.start()
        assert stream_held.wait(2) is True
        logout_thread = threading.Thread(target=run_logout)
        logout_thread.start()
        logout_thread.join(timeout=2)
        download_thread.join(timeout=2)

        assert logout_done.is_set() is True
        assert download_done.is_set() is True


class TestSettingsApplyStreamLock:
    """Issue #268 F11: settings_apply serializes ATMOS check + quality write."""

    def test_settings_apply_holds_stream_lock_during_quality_write(self, tidal):
        lock = _RecordingLock()
        tidal.stream_lock = lock
        held_during_write = []

        class RecordingSession:
            config = SimpleNamespace(client_id="orig-id", client_secret="orig-secret")

            def __init__(self):
                self._audio_quality = None
                self.video_quality = None

            @property
            def audio_quality(self):
                return self._audio_quality

            @audio_quality.setter
            def audio_quality(self, value):
                held_during_write.append(lock.held)
                self._audio_quality = value

        tidal.session = RecordingSession()

        assert tidal.settings_apply() is True

        assert held_during_write == [True]
        assert lock.entries == 1
        assert lock.held is False

    def test_settings_apply_waits_for_stream_lock_and_skips_atmos_quality(self, tidal):
        tidal.stream_lock = threading.Lock()
        tidal.session.audio_quality = Quality.low_96k
        done = threading.Event()

        def run_apply():
            tidal.settings_apply()
            done.set()

        with tidal.stream_lock:
            worker = threading.Thread(target=run_apply)
            worker.start()
            assert done.wait(0.1) is False
            # Simulate an ATMOS transition completing while the lock is held.
            tidal._session_mode = SessionMode.ATMOS
        worker.join(timeout=2)

        assert done.is_set() is True
        assert tidal.is_atmos_session is True
        # ATMOS keeps its own request quality; settings_apply must not overwrite it.
        assert tidal.session.audio_quality == Quality.low_96k
