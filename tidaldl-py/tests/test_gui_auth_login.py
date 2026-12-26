import threading
import time
from types import SimpleNamespace
from typing import ClassVar

import pytest
from fastapi import HTTPException


@pytest.fixture(autouse=True)
def _clear_refresh_backoff():
    from tidal_dl.gui.api import settings as settings_api

    settings_api._refresh_backoff_until = 0.0
    yield
    settings_api._refresh_backoff_until = 0.0


class _NeverCompletes:
    def result(self, timeout=None):
        threading.Event().wait(60)


def test_gui_auth_login_refreshes_api_keys_before_oauth():
    from tidal_dl.gui.api import settings as settings_api

    calls = []

    class Session:
        def check_login(self):
            return False

        def login_oauth(self):
            calls.append("login_oauth")
            return (
                SimpleNamespace(
                    verification_uri_complete="login.tidal.com/device",
                    user_code="ABCD",
                    expires_in=300,
                ),
                _NeverCompletes(),
            )

    class Tidal:
        session = Session()

        def refresh_api_keys(self):
            calls.append("refresh_api_keys")

        def login_finalize(self):
            return False

    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})
    result = settings_api.auth_login(Tidal(), confirm=True)

    assert result["status"] == "pending"
    assert calls == ["refresh_api_keys", "login_oauth"]


def test_gui_auth_login_repairs_valid_existing_session():
    from tidal_dl.gui.api import settings as settings_api

    calls = []

    class Session:
        refresh_token = "legacy-refresh"

        def check_login(self):
            calls.append("check_login")
            return True

        def token_refresh(self, refresh_token):
            calls.append(("token_refresh", refresh_token))
            return True

    class Tidal:
        session = Session()

        def token_persist(self):
            calls.append("token_persist")

    tidal = Tidal()
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})

    result = settings_api.auth_login(tidal)

    assert result == {"status": "already_logged_in"}
    assert settings_api._login_state == {"status": "success"}
    assert calls == [("token_refresh", "legacy-refresh"), "token_persist"]


def test_gui_auth_login_uses_oauth_when_refresh_cannot_repair():
    from tidal_dl.gui.api import settings as settings_api

    calls = []

    class Session:
        refresh_token = "expired-refresh"

        def check_login(self):
            calls.append("check_login")
            return True

        def token_refresh(self, refresh_token):
            calls.append(("token_refresh", refresh_token))
            return False

        def login_oauth(self):
            calls.append("login_oauth")
            return (
                SimpleNamespace(verification_uri_complete="", user_code="ABCD", expires_in=300),
                _NeverCompletes(),
            )

    class Tidal:
        session = Session()

        def refresh_api_keys(self):
            calls.append("refresh_api_keys")

    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})

    result = settings_api.auth_login(Tidal(), confirm=True)

    assert result["status"] == "pending"
    assert calls == [("token_refresh", "expired-refresh"), "refresh_api_keys", "login_oauth"]


class _ImmediateFuture:
    def result(self, timeout=None):
        return None


class _ResetTidal:
    def __init__(self, *, logout_error=None, finalize=True):
        self.logout_error = logout_error
        self.finalize = finalize
        self.calls = []

    def logout(self):
        self.calls.append("logout")
        if self.logout_error:
            raise self.logout_error
        return True

    def login_finalize(self):
        self.calls.append("login_finalize")
        return self.finalize


def test_auth_reset_is_local_and_replaces_login_state():
    from tidal_dl.gui.api import settings as settings_api

    tidal = _ResetTidal()
    tidal.session = SimpleNamespace(
        check_login=lambda: pytest.fail("reset called check_login"),
        token_refresh=lambda *_: pytest.fail("reset refreshed token"),
        login_oauth=lambda: pytest.fail("reset started OAuth"),
    )
    settings_api._login_generation = 4
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "pending", "user_code": "OLD"})

    result = settings_api.auth_reset(tidal)

    assert result == {"status": "reset", "auth_state": "not_configured"}
    assert settings_api._login_generation == 5
    assert settings_api._login_state == {"status": "idle"}
    assert tidal.calls == ["logout"]


def test_stale_oauth_worker_cannot_restore_reset_credentials():
    from tidal_dl.gui.api import settings as settings_api

    tidal = _ResetTidal()
    settings_api._login_generation = 8
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})

    settings_api._wait_for_login(tidal, _ImmediateFuture(), generation=7)

    assert tidal.calls == []
    assert settings_api._login_state == {"status": "idle"}


def test_failed_reset_preserves_pending_login_generation_and_worker():
    from tidal_dl.gui.api import settings as settings_api

    tidal = _ResetTidal(logout_error=PermissionError("read-only"))
    settings_api._login_generation = 11
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "pending", "user_code": "ABCD"})

    with pytest.raises(HTTPException) as exc_info:
        settings_api.auth_reset(tidal)

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Could not reset Tidal connection"
    assert settings_api._login_generation == 11
    assert settings_api._login_state == {"status": "pending", "user_code": "ABCD"}

    tidal.logout_error = None
    settings_api._wait_for_login(tidal, _ImmediateFuture(), generation=11)
    assert tidal.calls == ["logout", "login_finalize"]
    assert settings_api._login_state == {"status": "success"}


class _RaisingFuture:
    def __init__(self, error):
        self.error = error

    def result(self, timeout=None):
        raise self.error


class _SignalOnEnterLock:
    """Wraps a lock and signals when another thread reaches it."""

    def __init__(self, real):
        self._real = real
        self.entered = threading.Event()

    def __enter__(self):
        self.entered.set()
        return self._real.__enter__()

    def __exit__(self, *exc_info):
        return self._real.__exit__(*exc_info)


def test_auth_reset_checks_refresh_in_flight_inside_login_lock(monkeypatch):
    from tidal_dl.gui.api import settings as settings_api

    tidal = _ResetTidal()
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})

    refresh_in_flight = False
    monkeypatch.setattr(
        settings_api,
        "token_refresh_in_flight",
        lambda: refresh_in_flight,
    )

    real_lock = settings_api._login_lock
    signal_lock = _SignalOnEnterLock(real_lock)
    monkeypatch.setattr(settings_api, "_login_lock", signal_lock)

    outcome = {}

    def run_reset():
        try:
            outcome["result"] = settings_api.auth_reset(tidal)
        except HTTPException as exc:
            outcome["error"] = exc

    with real_lock:
        worker = threading.Thread(target=run_reset)
        worker.start()
        assert signal_lock.entered.wait(timeout=5), "auth_reset never reached _login_lock"
        # A refresh starts while the reset is waiting for the lock.
        refresh_in_flight = True
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert "error" in outcome, outcome
    assert outcome["error"].status_code == 409
    assert tidal.calls == []


def test_login_state_machine_transition_table():
    from tidal_dl.gui.api import settings as settings_api

    S = settings_api.LoginState
    assert S.TIMEOUT.value == "timeout"
    assert settings_api._login_transition_allowed("idle", S.PENDING)
    assert settings_api._login_transition_allowed("pending", S.SUCCESS)
    assert settings_api._login_transition_allowed("pending", S.FAILED)
    assert settings_api._login_transition_allowed("pending", S.TIMEOUT)
    assert settings_api._login_transition_allowed("pending", S.IDLE)
    assert settings_api._login_transition_allowed("timeout", S.IDLE)
    assert settings_api._login_transition_allowed("timeout", S.FAILED)
    assert settings_api._login_transition_allowed("success", S.FAILED)
    assert not settings_api._login_transition_allowed("idle", S.TIMEOUT)
    assert not settings_api._login_transition_allowed("success", S.TIMEOUT)
    assert not settings_api._login_transition_allowed("unknown", S.IDLE)


def test_set_login_state_rejects_illegal_transition_and_stale_generation():
    from tidal_dl.gui.api import settings as settings_api

    settings_api._login_generation = 3
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})

    assert settings_api._set_login_state("timeout") is False
    assert settings_api._login_state == {"status": "idle"}
    assert settings_api._login_generation == 3

    assert settings_api._set_login_state("pending", generation=2, user_code="ABCD") is False
    assert settings_api._login_state == {"status": "idle"}

    assert settings_api._set_login_state("pending", generation=3, user_code="ABCD") is True
    assert settings_api._login_state == {"status": "pending", "user_code": "ABCD"}
    assert settings_api._login_generation == 3


def test_already_logged_in_bumps_generation_and_rejects_stale_completion():
    from tidal_dl.gui.api import settings as settings_api

    tidal = _ResetTidal()
    settings_api._login_generation = 5
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "pending", "user_code": "OLD"})

    assert settings_api._mark_already_logged_in(tidal) == {"status": "already_logged_in"}
    assert settings_api._login_state == {"status": "success"}
    assert settings_api._login_generation == 6

    # The worker for the superseded pending flow must not overwrite success.
    settings_api._wait_for_login(tidal, _ImmediateFuture(), generation=5)
    assert tidal.calls == []
    assert settings_api._login_state == {"status": "success"}
    assert settings_api._login_generation == 6


def test_wait_for_login_records_timeout_state():
    from tidal_dl.gui.api import settings as settings_api

    tidal = _ResetTidal()
    settings_api._login_generation = 2
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "pending", "user_code": "ABCD"})

    settings_api._wait_for_login(tidal, _RaisingFuture(TimeoutError()), generation=2)

    assert settings_api._login_state == {"status": "timeout"}
    assert tidal.calls == []


def test_wait_for_login_records_failed_state_on_error():
    from tidal_dl.gui.api import settings as settings_api

    tidal = _ResetTidal()
    settings_api._login_generation = 2
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "pending", "user_code": "ABCD"})

    settings_api._wait_for_login(tidal, _RaisingFuture(RuntimeError("boom")), generation=2)

    assert settings_api._login_state == {"status": "failed"}


def test_auth_login_failure_after_timeout_transitions_to_failed():
    from tidal_dl.gui.api import settings as settings_api

    class Session:
        def check_login(self):
            return False

    class Tidal:
        session = Session()

        def refresh_api_keys(self):
            raise RuntimeError("key fetch failed")

    settings_api._login_generation = 6
    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "timeout"})

    with pytest.raises(HTTPException) as exc_info:
        settings_api.auth_login(Tidal(), confirm=True)

    assert exc_info.value.status_code == 500
    assert settings_api._login_state == {"status": "failed"}
    assert settings_api._login_generation == 7


def test_auth_keepalive_uses_local_expiry_guard_without_check_login(monkeypatch):
    from tidal_dl.gui.api import settings as settings_api

    calls = []
    tidal = SimpleNamespace(
        session=SimpleNamespace(check_login=lambda: pytest.fail("keepalive called check_login")),
        _ensure_token_fresh=lambda refresh_window_sec: calls.append(refresh_window_sec) or False,
    )
    monkeypatch.setattr(settings_api, "get_tidal_instance", lambda: tidal)

    result = settings_api.auth_keepalive()

    assert result == {"refreshed": False}
    assert calls == [1800]


def test_auth_status_revives_expired_access_from_refresh_token_without_oauth():
    from tidal_dl.gui.api import settings as settings_api

    class ReviveTidal:
        def __init__(self):
            self.data = SimpleNamespace(
                access_token="expired-access",
                refresh_token="valid-refresh",
                expiry_time=time.time() - 60,
                account_quality="HI_RES",
            )
            self.session = SimpleNamespace(
                user=SimpleNamespace(name="Ada"),
                refresh_token="valid-refresh",
                login_oauth=lambda: pytest.fail("status started login_oauth"),
            )
            self.ensure_calls = []

        def _ensure_token_fresh(self, refresh_window_sec=300):
            self.ensure_calls.append(refresh_window_sec)
            self.data.access_token = "fresh-access"
            self.data.expiry_time = time.time() + 3600
            return True

    tidal = ReviveTidal()
    status = settings_api._local_auth_status(tidal)

    assert status == {
        "logged_in": True,
        "username": "Ada",
        "auth_state": "credentials_ready",
        "account_quality": "HI_RES",
        "refresh_in_flight": False,
    }
    assert tidal.ensure_calls


def test_auth_status_missing_tokens_is_not_configured():
    from tidal_dl.gui.api import settings as settings_api

    tidal = SimpleNamespace(
        data=SimpleNamespace(access_token=None, refresh_token=None, expiry_time=0, account_quality=None),
        session=SimpleNamespace(user=None, refresh_token=None),
        _ensure_token_fresh=lambda refresh_window_sec=300: pytest.fail("no tokens to refresh"),
    )

    status = settings_api._local_auth_status(tidal)

    assert status == {
        "logged_in": False,
        "username": "",
        "auth_state": "not_configured",
        "account_quality": None,
        "refresh_in_flight": False,
    }


def test_auth_status_refresh_failure_requires_login_not_not_configured():
    from tidal_dl.gui.api import settings as settings_api

    class DeadRefreshTidal:
        def __init__(self):
            self.data = SimpleNamespace(
                access_token="expired-access",
                refresh_token="dead-refresh",
                expiry_time=time.time() - 60,
                account_quality=None,
            )
            self.session = SimpleNamespace(user=None, refresh_token="dead-refresh")

        def _ensure_token_fresh(self, refresh_window_sec=300):
            return False

    status = settings_api._local_auth_status(DeadRefreshTidal())

    assert status["logged_in"] is False
    assert status["auth_state"] == "needs_attention"
    assert status["auth_state"] != "not_configured"


def test_gui_auth_login_refreshes_persisted_token_before_oauth_when_session_looks_dead():
    from tidal_dl.gui.api import settings as settings_api

    calls = []

    class Session:
        refresh_token = "disk-refresh"

        def check_login(self):
            return False

        def login_oauth(self):
            calls.append("login_oauth")
            return (
                SimpleNamespace(
                    verification_uri_complete="login.tidal.com/device",
                    user_code="ABCD",
                    expires_in=300,
                ),
                _NeverCompletes(),
            )

        def token_refresh(self, refresh_token):
            calls.append(("token_refresh", refresh_token))
            return True

    class Tidal:
        session = Session()
        data = SimpleNamespace(
            access_token="expired-access",
            refresh_token="disk-refresh",
            expiry_time=time.time() - 60,
        )

        def _ensure_token_fresh(self, refresh_window_sec=300):
            calls.append(("ensure", refresh_window_sec))
            return True

        def token_persist(self):
            calls.append("token_persist")

        def refresh_api_keys(self):
            calls.append("refresh_api_keys")

        def refresh_account_quality(self):
            calls.append("refresh_account_quality")

    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})
    result = settings_api.auth_login(Tidal())

    assert result == {"status": "already_logged_in"}
    assert settings_api._login_state == {"status": "success"}
    assert "login_oauth" not in calls
    assert calls[0][0] == "ensure"


def test_gui_auth_login_does_not_oauth_when_refresh_raises_and_refresh_token_exists():
    from tidal_dl.gui.api import settings as settings_api

    calls = []

    class Session:
        refresh_token = "disk-refresh"

        def login_oauth(self):
            calls.append("login_oauth")
            return (
                SimpleNamespace(verification_uri_complete="", user_code="ABCD", expires_in=300),
                _NeverCompletes(),
            )

    class Tidal:
        session = Session()
        data = SimpleNamespace(
            access_token="expired-access",
            refresh_token="disk-refresh",
            expiry_time=time.time() - 60,
        )

        def _ensure_token_fresh(self, refresh_window_sec=300):
            calls.append("ensure")
            raise RuntimeError("network blip")

        def refresh_api_keys(self):
            calls.append("refresh_api_keys")

    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})
    result = settings_api.auth_login(Tidal())

    assert result["status"] == "expired"
    assert result["auth_state"] == "expired"
    assert "login_oauth" not in calls
    assert calls == ["ensure"]


def test_gui_auth_login_starts_oauth_only_after_refresh_failure():
    from tidal_dl.gui.api import settings as settings_api

    calls = []

    class Session:
        refresh_token = "dead-refresh"

        def check_login(self):
            return False

        def login_oauth(self):
            calls.append("login_oauth")
            return (
                SimpleNamespace(verification_uri_complete="", user_code="ABCD", expires_in=300),
                _NeverCompletes(),
            )

        def token_refresh(self, refresh_token):
            calls.append(("token_refresh", refresh_token))
            return False

    class Tidal:
        session = Session()
        data = SimpleNamespace(access_token="expired-access", refresh_token="dead-refresh", expiry_time=time.time() - 60)

        def _ensure_token_fresh(self, refresh_window_sec=300):
            calls.append(("ensure", refresh_window_sec))
            return False

        def refresh_api_keys(self):
            calls.append("refresh_api_keys")

    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})
    result = settings_api.auth_login(Tidal(), confirm=True)

    assert result["status"] == "pending"
    assert "login_oauth" in calls
    assert calls[0][0] == "ensure"
    assert calls.index("login_oauth") > calls.index(("ensure", calls[0][1]))


def test_gui_auth_login_reuses_unexpired_access_without_oauth_when_refresh_fails():
    from tidal_dl.gui.api import settings as settings_api

    calls = []

    class Session:
        refresh_token = "disk-refresh"

        def login_oauth(self):
            calls.append("login_oauth")
            return (
                SimpleNamespace(verification_uri_complete="", user_code="ABCD", expires_in=300),
                _NeverCompletes(),
            )

    class Tidal:
        session = Session()
        data = SimpleNamespace(
            access_token="still-good",
            refresh_token="disk-refresh",
            expiry_time=time.time() + 3600,
        )

        def _ensure_token_fresh(self, refresh_window_sec=300):
            calls.append("ensure")
            return False

        def refresh_api_keys(self):
            calls.append("refresh_api_keys")

    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})
    result = settings_api.auth_login(Tidal())

    assert result == {"status": "already_logged_in"}
    assert "login_oauth" not in calls
    assert calls == ["ensure"]


def test_ensure_tidal_logged_in_refreshes_once_then_succeeds():
    from tidal_dl.gui.api import settings as settings_api

    class Session:
        def __init__(self):
            self.checks = 0

        def check_login(self):
            self.checks += 1
            return self.checks > 1

    tidal = SimpleNamespace(
        session=Session(),
        data=SimpleNamespace(access_token="expired", refresh_token="persist-refresh"),
        _ensure_token_fresh=lambda refresh_window_sec=300: True,
    )

    assert settings_api.ensure_tidal_logged_in(tidal) is True
    assert tidal.session.checks == 2


def test_search_401_refreshes_then_retries_without_oauth(monkeypatch):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app
    from tidal_dl.gui.api import search as search_api

    calls = []

    class Session:
        def __init__(self):
            self.checks = 0

        def check_login(self):
            self.checks += 1
            return self.checks > 1

        def login_oauth(self):
            calls.append("login_oauth")
            raise AssertionError("401 retry started login_oauth")

        def search(self, *args, **kwargs):
            return {"tracks": []}

    class FakeTidal:
        def __init__(self):
            self.session = Session()
            self.data = SimpleNamespace(access_token="expired", refresh_token="persist-refresh")

        def _ensure_token_fresh(self, refresh_window_sec=300):
            calls.append("ensure")
            return True

    monkeypatch.setattr(search_api, "Tidal", FakeTidal)
    client = TestClient(create_app(port=8765))
    resp = client.get("/api/search?q=test", headers={"host": "localhost:8765"})

    assert resp.status_code == 200
    assert "login_oauth" not in calls
    assert "ensure" in calls


class _TidalUnauthorized(Exception):
    def __init__(self):
        super().__init__("401 Client Error: Unauthorized for url: https://api.tidal.com/v1/search")
        self.response = SimpleNamespace(status_code=401)


def test_search_tidal_401_then_refresh_succeeds_without_oauth(monkeypatch):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app
    from tidal_dl.gui.api import search as search_api

    calls = []

    class Session:
        def __init__(self):
            self.searches = 0

        def check_login(self):
            return True

        def login_oauth(self):
            calls.append("login_oauth")
            raise AssertionError("Tidal 401 retry started login_oauth")

        def search(self, *args, **kwargs):
            self.searches += 1
            calls.append(("search", self.searches))
            if self.searches == 1:
                raise _TidalUnauthorized()
            return {"tracks": []}

    class FakeTidal:
        def __init__(self):
            self.session = Session()
            self.data = SimpleNamespace(
                access_token="stale-access",
                refresh_token="persist-refresh",
                expiry_time=time.time() + 3600,
            )

        def _ensure_token_fresh(self, refresh_window_sec=300):
            calls.append("ensure")
            return True

        def token_persist(self):
            calls.append("token_persist")

        def logout(self):
            calls.append("logout")
            raise AssertionError("Tidal 401 retry wiped tokens")

    monkeypatch.setattr(search_api, "Tidal", FakeTidal)
    client = TestClient(create_app(port=8765))
    resp = client.get("/api/search?q=test", headers={"host": "localhost:8765"})

    assert resp.status_code == 200
    assert resp.json()["tracks"] == []
    assert "login_oauth" not in calls
    assert "logout" not in calls
    assert ("search", 1) in calls
    assert ("search", 2) in calls
    assert "ensure" in calls


def test_search_invalid_refresh_token_returns_401_and_keeps_tokens(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app
    from tidal_dl.gui.api import search as search_api

    token_path = tmp_path / "token.json"
    token_path.write_text('{"refresh_token":"dead-refresh"}', encoding="utf-8")
    calls = []

    class Session:
        def check_login(self):
            return True

        def login_oauth(self):
            calls.append("login_oauth")
            raise AssertionError("rejected refresh started login_oauth")

        def search(self, *args, **kwargs):
            raise _TidalUnauthorized()

        def token_refresh(self, refresh_token):
            calls.append(("token_refresh", refresh_token))
            return False

    class FakeTidal:
        instances: ClassVar[list] = []

        def __init__(self):
            self.session = Session()
            self.data = SimpleNamespace(
                access_token="stale-access",
                refresh_token="dead-refresh",
                expiry_time=time.time() + 3600,
            )
            self.file_path = str(token_path)
            FakeTidal.instances.append(self)

        def _ensure_token_fresh(self, refresh_window_sec=300):
            calls.append("ensure")
            return False

        def logout(self):
            calls.append("logout")
            token_path.unlink(missing_ok=True)

    monkeypatch.setattr(search_api, "Tidal", FakeTidal)
    client = TestClient(create_app(port=8765))
    resp = client.get("/api/search?q=test", headers={"host": "localhost:8765"})

    assert resp.status_code == 401
    assert resp.json()["detail"] == {
        "message": "Session needs attention. Use Connect to sign in.",
        "auth_state": "needs_attention",
    }
    assert "login_oauth" not in calls
    assert "logout" not in calls
    assert token_path.exists()
    assert "dead-refresh" in token_path.read_text(encoding="utf-8")
    assert FakeTidal.instances[-1].data.refresh_token == "dead-refresh"


def test_auth_status_backs_off_after_transient_refresh_failure():
    from tidal_dl.gui.api import settings as settings_api

    class FlakyTidal:
        def __init__(self):
            self.data = SimpleNamespace(
                access_token="expired-access",
                refresh_token="persist-refresh",
                expiry_time=time.time() - 60,
                account_quality=None,
            )
            self.session = SimpleNamespace(
                user=None,
                refresh_token="persist-refresh",
                login_oauth=lambda: pytest.fail("status started login_oauth"),
            )
            self.ensure_calls = 0

        def _ensure_token_fresh(self, refresh_window_sec=300):
            self.ensure_calls += 1
            raise RuntimeError("tidal timeout")

    tidal = FlakyTidal()
    first = settings_api._local_auth_status(tidal)
    second = settings_api._local_auth_status(tidal)

    assert first["auth_state"] == "expired"
    assert second["auth_state"] == "expired"
    assert tidal.ensure_calls == 1
    assert tidal.data.refresh_token == "persist-refresh"


def test_ensure_tidal_logged_in_false_when_no_tokens():
    from tidal_dl.gui.api import settings as settings_api

    tidal = SimpleNamespace(
        session=SimpleNamespace(check_login=lambda: False, refresh_token=None),
        data=SimpleNamespace(access_token=None, refresh_token=None),
        _ensure_token_fresh=lambda refresh_window_sec=300: False,
    )

    assert settings_api.ensure_tidal_logged_in(tidal) is False


def test_token_keepalive_loop_calls_ensure_until_stopped(monkeypatch):
    from tidal_dl.gui.api import settings as settings_api

    calls = []
    stop = threading.Event()

    def fake_keep():
        calls.append("keep")
        stop.set()

    monkeypatch.setattr(settings_api, "keep_tidal_session_alive", fake_keep)
    settings_api.run_token_keepalive(stop, interval_sec=0.01)

    assert calls == ["keep"]


def test_auth_login_does_not_abort_pending_oauth_on_transient_refresh():
    from tidal_dl.gui.api import settings as settings_api

    class Tidal:
        session = SimpleNamespace(
            refresh_token="persist-refresh",
            login_oauth=lambda: pytest.fail("pending oauth restarted login_oauth"),
        )
        data = SimpleNamespace(
            access_token="expired-access",
            refresh_token="persist-refresh",
            expiry_time=time.time() - 60,
        )

        def _ensure_token_fresh(self, refresh_window_sec=300):
            raise RuntimeError("tidal timeout")

    settings_api._login_state.clear()
    settings_api._login_state.update({
        "status": "pending",
        "user_code": "ABCD",
        "verification_uri": "https://login.tidal.com/device",
        "expires_in": 300,
    })
    settings_api._login_generation = 9

    result = settings_api.auth_login(Tidal())

    assert result["status"] == "pending"
    assert result["user_code"] == "ABCD"
    assert settings_api._login_state["status"] == "pending"
    assert settings_api._login_generation == 9


def test_refresh_session_window_skip_is_not_rejected():
    from tidal_dl.gui.api import settings as settings_api

    class Tidal:
        def __init__(self):
            self.data = SimpleNamespace(
                access_token="still-good",
                refresh_token="persist-refresh",
                expiry_time=time.time() + 3600,
            )
            self.session = SimpleNamespace(refresh_token="persist-refresh")
            self._last_refresh_error = None
            self._last_refresh_outcome = None

        def _ensure_token_fresh(self, refresh_window_sec=300):
            self._last_refresh_error = None
            self._last_refresh_outcome = "skipped"
            return False

    tidal = Tidal()
    assert settings_api.refresh_session(tidal) == settings_api.REFRESH_SKIPPED
    assert settings_api._refresh_backoff_until == 0.0
    assert settings_api.refresh_session(tidal) == settings_api.REFRESH_SKIPPED
    assert settings_api._refresh_backoff_outcome != settings_api.REFRESH_REJECTED

    calls = []

    class LoginTidal(Tidal):
        def _ensure_token_fresh(self, refresh_window_sec=300):
            self._last_refresh_outcome = "skipped"
            return False

        session = SimpleNamespace(
            refresh_token="persist-refresh",
            login_oauth=lambda: calls.append("login_oauth") or pytest.fail("window skip started login_oauth"),
        )

    settings_api._login_state.clear()
    settings_api._login_state.update({"status": "idle"})
    result = settings_api.auth_login(LoginTidal())
    assert result == {"status": "already_logged_in"}
    assert "login_oauth" not in calls


def test_call_tidal_reloads_user_after_refresh_ok():
    from tidal_dl.gui.api import settings as settings_api

    loads = []

    class Session:
        def __init__(self):
            self.user = None
            self.refresh_token = "persist-refresh"

        def check_login(self):
            return self.user is not None

        def load_oauth_session(self, *args, **kwargs):
            loads.append(args)
            self.user = SimpleNamespace(playlists=lambda: [SimpleNamespace(id=1, name="Fav")])
            return True

        def login_oauth(self):
            raise AssertionError("call_tidal started login_oauth")

    tidal = SimpleNamespace(
        session=Session(),
        data=SimpleNamespace(
            access_token="fresh-access",
            refresh_token="persist-refresh",
            token_type="Bearer",
            expiry_time=time.time() + 3600,
        ),
        _last_refresh_error=None,
        _ensure_token_fresh=lambda refresh_window_sec=300: True,
    )

    result = settings_api.call_tidal(tidal, lambda: tidal.session.user.playlists())

    assert loads
    assert result[0].name == "Fav"
    assert tidal.session.user is not None


def test_list_playlists_does_not_crash_when_user_missing_after_refresh(monkeypatch):
    from tidal_dl.gui.api import playlists as playlists_api

    playlists_api._playlist_list_cache["data"] = None
    playlists_api._playlist_list_cache["ts"] = 0.0

    class Session:
        user = None

        def check_login(self):
            return False

        def load_oauth_session(self, *args, **kwargs):
            return True

        def login_oauth(self):
            raise AssertionError("list_playlists started login_oauth")

    tidal = SimpleNamespace(
        session=Session(),
        data=SimpleNamespace(access_token="fresh", refresh_token="persist-refresh", token_type="Bearer", expiry_time=time.time() + 3600),
        _ensure_token_fresh=lambda refresh_window_sec=300: True,
    )
    class _EmptyDB:
        def get_playlist_cover(self, playlist_id):
            return None

        def set_playlist_cover(self, *args, **kwargs):
            return None

        def commit(self):
            return None

        def close(self):
            return None

    monkeypatch.setattr(playlists_api, "get_tidal", lambda: tidal)
    monkeypatch.setattr(playlists_api, "library_db", lambda: _EmptyDB())

    result = playlists_api.list_playlists()

    assert result == {"playlists": []}
