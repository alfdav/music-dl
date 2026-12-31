"""Tidal.lossless_fallback_stream: Web-client token minted from primary refresh token."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import requests
from tidalapi.media import Quality

from tidal_dl.config import Tidal


class FakeWebSession:
    def __init__(self, stream, refresh_ok=True, load_ok=True, track_error=None, refresh_error=None):
        self.config = SimpleNamespace(client_id="", client_secret="")
        self.token_type = None
        self.access_token = None
        self.refresh_token = None
        self.expiry_time = None
        self.audio_quality = None
        self.refresh_ok = refresh_ok
        self.load_ok = load_ok
        self.track_error = track_error
        self.refresh_error = refresh_error
        self.stream = stream
        self.refreshed = []
        self.loaded = []
        self.track_calls = []

    def token_refresh(self, refresh_token):
        self.refreshed.append(refresh_token)
        if self.refresh_error is not None:
            raise self.refresh_error
        if not self.refresh_ok:
            return False
        self.access_token = "minted-access"
        # tidalapi returns a naive utcnow()-based expiry.
        self.expiry_time = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=4)
        return True

    def load_oauth_session(self, token_type, access_token, refresh_token, expiry_time, **_kw):
        self.loaded.append((token_type, access_token, refresh_token))
        return self.load_ok

    def track(self, track_id):
        self.track_calls.append(track_id)
        if self.track_error is not None:
            raise self.track_error
        return SimpleNamespace(get_stream=lambda: self.stream)


def _tidal(web_session):
    tidal = Tidal.__new__(Tidal)
    tidal.is_pkce = False
    tidal.session = SimpleNamespace(
        token_type="Bearer",
        access_token="primary-access",
        refresh_token="primary-refresh",
        expiry_time=datetime.now(UTC) + timedelta(hours=4),
        audio_quality=Quality.hi_res_lossless,
    )
    tidal._new_session = lambda: web_session
    return tidal


def _stream(quality=Quality.high_lossless):
    return SimpleNamespace(audio_quality=quality)


def test_mints_web_token_and_fetches_stream():
    web = FakeWebSession(_stream())
    tidal = _tidal(web)

    result = tidal.lossless_fallback_stream(SimpleNamespace(id=2317867))

    assert result is web.stream
    assert web.config.client_id == "4N3n6Q1x95LL5K7p"
    assert web.refreshed == ["primary-refresh"]
    assert web.loaded == [("Bearer", "minted-access", "primary-refresh")]
    assert web.track_calls == ["2317867"]
    assert web.audio_quality == Quality.hi_res_lossless


def test_reuses_minted_web_session_until_expiry():
    web = FakeWebSession(_stream())
    tidal = _tidal(web)

    tidal.lossless_fallback_stream(SimpleNamespace(id=1))
    tidal.lossless_fallback_stream(SimpleNamespace(id=2))

    assert len(web.refreshed) == 1
    assert web.track_calls == ["1", "2"]


def test_refresh_failure_returns_none():
    web = FakeWebSession(_stream(), refresh_ok=False)
    tidal = _tidal(web)

    assert tidal.lossless_fallback_stream(SimpleNamespace(id=1)) is None
    assert web.track_calls == []


def test_load_failure_returns_none():
    web = FakeWebSession(_stream(), load_ok=False)
    tidal = _tidal(web)

    assert tidal.lossless_fallback_stream(SimpleNamespace(id=1)) is None


def test_stream_error_returns_none_and_clears_cache():
    web = FakeWebSession(_stream(), track_error=ValueError("boom"))
    tidal = _tidal(web)

    assert tidal.lossless_fallback_stream(SimpleNamespace(id=1)) is None
    assert getattr(tidal, "_web_lossless_session", None) is None


def test_missing_refresh_token_returns_none():
    web = FakeWebSession(_stream())
    tidal = _tidal(web)
    tidal.session.refresh_token = ""

    assert tidal.lossless_fallback_stream(SimpleNamespace(id=1)) is None
    assert web.refreshed == []


def test_refresh_exception_returns_none():
    web = FakeWebSession(_stream(), refresh_error=requests.RequestException("network"))
    tidal = _tidal(web)

    assert tidal.lossless_fallback_stream(SimpleNamespace(id=1)) is None
    assert getattr(tidal, "_web_lossless_session", None) is None


def test_web_client_session_returns_none():
    web = FakeWebSession(_stream())
    tidal = _tidal(web)
    tidal.session.config = SimpleNamespace(client_id="4N3n6Q1x95LL5K7p")

    assert tidal.lossless_fallback_stream(SimpleNamespace(id=1)) is None
    assert web.refreshed == []


def test_lossy_requested_quality_returns_none():
    web = FakeWebSession(_stream())
    tidal = _tidal(web)
    tidal.session.audio_quality = Quality.low_320k

    assert tidal.lossless_fallback_stream(SimpleNamespace(id=1)) is None
    assert web.refreshed == []
