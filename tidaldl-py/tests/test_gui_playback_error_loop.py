from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
from tests.gui_js_source import read_gui_js


def test_local_errors_and_track_unavailable_skip_but_network_and_auth_errors_stop():
    source = read_gui_js()

    assert "String(audio.src || '').includes('/playback/local')" in source
    assert "if (!current || !attemptedLocal) {" in source
    assert "toast('Tidal stream unavailable \\u2014 try again later', 'error');" in source
    assert "toast(label + ' unavailable', 'error');" in source
    assert "const canAutoSkip = state.queueIndex < state.queue.length - 1;" in source
    assert "setTimeout(() => { state.queueIndex++; playTrack(state.queue[state.queueIndex]); }, 800);" in source
    assert "async function _retryLocalPlaybackAfterHeal(track, resumeAt)" in source
    assert "if (status === 202 || status === 409)" in source
    assert "await _waitForReconcileIdle(token, track);" in source
    assert "if (_localHealAttempted === key) return false;" in source
    assert "if (token !== _localHealToken || !_sameQueueTrack(track)) return true;" in source
    # track_unavailable reuses the local skip rule and stops after 3 in a row.
    assert "if (reason === 'track_unavailable') {" in source
    assert "toast('Multiple songs unavailable', 'error');" in source
    # network retries once after 2 seconds from the remembered second.
    assert "const _REMOTE_RETRY_DELAY_MS = 2000;" in source
    assert "playTrack(track, resumeAt);" in source
    # needs_attention stops and shows a message with a Connect button.
    assert "if (reason === 'needs_attention') {" in source
    assert "_showNeedsAttentionToast();" in source
    assert "const connectBtn = textEl('button', 'Connect', 'banner-action');" in source
    assert "triggerLogin();" in source


def test_play_after_error_reloads_current_track_at_last_position():
    source = read_gui_js()

    assert "let _lastPlaybackTime = 0;" in source
    assert "_lastPlaybackTime = audio.currentTime || 0;" in source
    assert "if (audio.error) {" in source
    assert "playTrack(current, _lastPlaybackTime);" in source
    assert "if (resumeAt > 0) audio.currentTime = resumeAt;" in source


def test_rejected_play_returns_button_to_paused():
    source = read_gui_js()

    assert (
        "audio.play().catch(() => {\n"
        "    state.playing = false;\n"
        "    updatePlayButton();\n"
        "  });"
    ) in source
    assert (
        "audio.muted = false;\n"
        "      state.playing = false;\n"
        "      updatePlayButton();\n"
        "      toast('Unable to play track', 'error');"
    ) in source


def test_media_keys_and_keyboard_share_the_play_button():
    source = read_gui_js()

    assert "btnPlay.addEventListener('click', _togglePlayback);" in source
    assert "navigator.mediaSession.setActionHandler('play', () => { if (!state.playing) btnPlay.click(); });" in source
    assert "navigator.mediaSession.setActionHandler('pause', () => { _cancelStorageWait(); if (state.playing) btnPlay.click(); });" in source
    assert "case 'Space':" in source
    assert "case 'KeyK':" in source
    assert "btnPlay.click();" in source


def test_shuffle_uses_queue_order_instead_of_random_next():
    source = read_gui_js()

    assert "if (state.shuffle) {\n    state.queueIndex = Math.floor(Math.random() * state.queue.length);" not in source
    assert "state.queueIndex = (state.queueIndex + 1) % state.queue.length;" in source
    assert "let _queueEntrySeq = 0;" in source
    assert "function _cloneQueueTrack(track, entryId)" in source
    assert "function _reshuffleCurrentQueue()" in source
    assert "function _restoreOriginalQueueOrder()" in source
    assert "function _findTrackIndex(list, track)" in source
    assert "if (a._queueEntryId != null && b._queueEntryId != null) {" in source
    assert "const idx = current ? _findTrackIndex(state.queueOriginal, current) : 0;" in source
    assert "state.queueOriginal = state.queueOriginal.filter(t => _trackKey(t) !== removedKey);" in source
    assert "const removedBeforeCurrent = state.queue.slice(0, state.queueIndex).filter(t => _trackKey(t) === removedKey).length;" in source
    assert "if (removedBeforeCurrent) state.queueIndex -= removedBeforeCurrent;" in source
    assert "else if (state.queueIndex >= state.queue.length) state.queueIndex = state.queue.length - 1;" in source
    assert "state.queueOriginal = (data.queueOriginal && data.queueOriginal.length > 0) ? data.queueOriginal : data.queue.slice();" in source


class _FakeUpstream:
    def __init__(self, *, url="https://sp-pr-cf.audio.tidal.com/track.flac", status_code=200, body=b"fLaC", content_type="audio/flac"):
        self.url = url
        self.status_code = status_code
        self.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
        self._body = body
        self.closed = False

    def iter_content(self, chunk_size=65536):
        yield self._body

    def close(self):
        self.closed = True


def _set_signed_in(monkeypatch, signed_in):
    import tidal_dl.gui.api.settings as settings_api

    monkeypatch.setattr(
        settings_api,
        "_persisted_refresh_token",
        lambda _tidal: "made-up-refresh" if signed_in else None,
    )
    monkeypatch.setattr(settings_api, "_session_logged_in", lambda _session: signed_in)


def _stream_client(tmp_path):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app

    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    return TestClient(app)


def test_upstream_error_status_is_never_sent_as_200(monkeypatch, tmp_path):
    import requests as http_requests

    _set_signed_in(monkeypatch, True)
    upstream = _FakeUpstream(status_code=500, body=b"error", content_type="text/html")
    monkeypatch.setattr(
        "tidal_dl.gui.api.settings.call_tidal",
        lambda _tidal, _fn: ["https://sp-pr-cf.audio.tidal.com/track.flac"],
    )
    monkeypatch.setattr(http_requests, "get", lambda _url, **_kw: upstream)

    with _stream_client(tmp_path) as client:
        resp = client.get("/api/playback/stream/42", headers={"Host": "localhost:8765"})

    assert resp.status_code == 503
    assert resp.json() == {"reason": "network"}
    assert upstream.closed is True


def test_signed_in_network_failure_returns_network_without_preview(monkeypatch, tmp_path):
    import requests as http_requests

    _set_signed_in(monkeypatch, True)

    def fail_call(_tidal, _fn):
        raise http_requests.ConnectionError("made-up network down")

    monkeypatch.setattr("tidal_dl.gui.api.settings.call_tidal", fail_call)

    def no_preview(url, **_kw):
        raise AssertionError("preview must not be requested for a signed-in listener: " + url)

    monkeypatch.setattr(http_requests, "get", no_preview)

    with _stream_client(tmp_path) as client:
        resp = client.get("/api/playback/stream/42", headers={"Host": "localhost:8765"})

    assert resp.status_code == 503
    assert resp.json() == {"reason": "network"}


def test_signed_in_auth_failure_returns_needs_attention(monkeypatch, tmp_path):
    from tidal_dl.gui.api.settings import _needs_attention_error

    _set_signed_in(monkeypatch, True)

    def fail_call(_tidal, _fn):
        raise _needs_attention_error()

    monkeypatch.setattr("tidal_dl.gui.api.settings.call_tidal", fail_call)

    with _stream_client(tmp_path) as client:
        resp = client.get("/api/playback/stream/42", headers={"Host": "localhost:8765"})

    assert resp.status_code == 401
    assert resp.json() == {"reason": "needs_attention"}


def test_unavailable_track_returns_track_unavailable(monkeypatch, tmp_path):
    from tidalapi.exceptions import StreamNotAvailable

    _set_signed_in(monkeypatch, True)

    def fail_call(_tidal, _fn):
        raise StreamNotAvailable("made-up unavailable")

    monkeypatch.setattr("tidal_dl.gui.api.settings.call_tidal", fail_call)

    with _stream_client(tmp_path) as client:
        resp = client.get("/api/playback/stream/42", headers={"Host": "localhost:8765"})

    assert resp.status_code == 404
    assert resp.json() == {"reason": "track_unavailable"}


def test_signed_out_listener_still_gets_preview(monkeypatch, tmp_path):
    import requests as http_requests

    from tidal_dl.gui.api.settings import _needs_attention_error

    _set_signed_in(monkeypatch, False)

    def fail_call(_tidal, _fn):
        raise _needs_attention_error()

    monkeypatch.setattr("tidal_dl.gui.api.settings.call_tidal", fail_call)
    preview = _FakeUpstream(
        url="https://listening-test.tidal.com/v1/tracks/42/preview",
        status_code=200,
        body=b"mp4a",
        content_type="audio/mp4",
    )
    preview.url = "https://listening-test.tidal.com/v1/tracks/42/preview"
    monkeypatch.setattr(http_requests, "get", lambda _url, **_kw: preview)

    with _stream_client(tmp_path) as client:
        resp = client.get("/api/playback/stream/42", headers={"Host": "localhost:8765"})

    assert resp.status_code == 200
    assert resp.content == b"mp4a"


def test_expired_cdn_url_and_timeout_statuses_are_network_not_unavailable(monkeypatch, tmp_path):
    import requests as http_requests

    _set_signed_in(monkeypatch, True)
    monkeypatch.setattr(
        "tidal_dl.gui.api.settings.call_tidal",
        lambda _tidal, _fn: ["https://sp-pr-cf.audio.tidal.com/track.flac"],
    )

    with _stream_client(tmp_path) as client:
        for status_code in (403, 408):
            monkeypatch.setattr(
                http_requests,
                "get",
                lambda _url, _code=status_code, **_kw: _FakeUpstream(status_code=_code, body=b"error"),
            )
            resp = client.get("/api/playback/stream/42", headers={"Host": "localhost:8765"})
            assert resp.status_code == 503
            assert resp.json() == {"reason": "network"}
