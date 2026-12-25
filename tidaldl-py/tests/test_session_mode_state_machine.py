"""Tests for the Tidal session-source state machine and poisoned-config fix."""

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
