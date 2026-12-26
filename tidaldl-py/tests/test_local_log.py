"""Local log file: location, rotation, redaction, event records and safety."""

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from tidal_dl.helper import local_log
from tidal_dl.helper.local_log import (
    MAX_LOG_BYTES,
    MAX_LOG_FILES,
    install_local_logging,
    log_token_refresh,
    path_server_log,
    record_folder_availability,
    record_stream_failure,
    reset_local_logging_for_tests,
)


@pytest.fixture(autouse=True)
def _clean_local_log():
    reset_local_logging_for_tests()
    yield
    reset_local_logging_for_tests()


def test_server_log_path_is_in_config_folder_logs(tmp_path):
    target = install_local_logging()

    assert target == path_server_log() == tmp_path / "logs" / "music-dl.log"
    record_stream_failure("tidal", 503, "no_stream_url")
    assert target.is_file()


def test_log_rotation_keeps_at_most_three_files_of_one_megabyte(tmp_path):
    target = install_local_logging()
    for index in range(6000):
        local_log.logger.info("filler %d %s", index, "x" * 600)

    files = list((tmp_path / "logs").iterdir())
    assert target.is_file()
    assert 2 <= len(files) <= MAX_LOG_FILES
    assert all(path.stat().st_size <= MAX_LOG_BYTES for path in files)


def test_secrets_links_paths_and_titles_never_reach_the_file(tmp_path):
    target = install_local_logging()
    secret_folder = str(tmp_path / "Secret Artist" / "Secret Album")
    local_log.logger.info("Bearer super-secret-token refresh_token=refresh-secret user_code=CODE-1234")
    local_log.logger.info(
        '{"access_token":"json-access-secret","refresh_token":"json-refresh-secret","user_code":"JSON-CODE"}'
    )
    local_log.logger.info("stream link https://example.com/stream/secret-token?signature=abc")
    local_log.logger.info("file /Users/example/Music/Secret Artist/01 Secret Song.flac")
    local_log.logger.info(r"file C:\Users\example\Music\Secret Song.flac")
    record_folder_availability([("download folder", secret_folder, False)])
    record_folder_availability([("download folder", secret_folder, True)])
    log_token_refresh(result="failed", error_type="RequestException", minutes_until_expiry=12)
    record_stream_failure("tidal", 503, "no_stream_url")

    text = target.read_text(encoding="utf-8")

    for secret in (
        "super-secret-token",
        "refresh-secret",
        "CODE-1234",
        "json-access-secret",
        "json-refresh-secret",
        "JSON-CODE",
        "secret-token",
        "signature=abc",
        "Secret Artist",
        "Secret Song",
        "/Users/example",
        "C:\\Users\\example",
        secret_folder,
    ):
        assert secret not in text, secret
    assert "[REDACTED]" in text
    assert "sign-in refresh result=failed error_type=RequestException minutes_until_expiry=12" in text
    assert "stream failed source=tidal status=503 error_type=no_stream_url" in text
    assert "music folder offline: download folder" in text
    assert "music folder online: download folder" in text


def test_folder_transitions_are_recorded_once_through_settings_status(monkeypatch, tmp_path):
    target = install_local_logging()
    folder = tmp_path / "music"
    folder.mkdir()
    fake_settings = SimpleNamespace(
        data=SimpleNamespace(download_base_path=str(folder), scan_paths="")
    )
    from tidal_dl.gui.api import settings as settings_api

    monkeypatch.setattr(settings_api, "Settings", lambda: fake_settings)

    settings_api.settings_status()
    settings_api.settings_status()
    assert target.read_text(encoding="utf-8").count("music folder online: download folder") == 1

    folder.rename(tmp_path / "music-gone")
    settings_api.settings_status()
    settings_api.settings_status()
    text = target.read_text(encoding="utf-8")
    assert text.count("music folder offline: download folder") == 1
    assert str(folder) not in text

    folder.mkdir()
    settings_api.settings_status()
    assert target.read_text(encoding="utf-8").count("music folder online: download folder") == 2


def test_token_refresh_records_result_error_type_and_expiry(tmp_path):
    from tests.test_token_refresh import _make_tidal

    target = install_local_logging()
    tidal = _make_tidal(tmp_path)
    tidal.data.refresh_token = "made-up-refresh-token"
    tidal.data.expiry_time = time.time() + 60

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tidal, "token_persist", lambda: None)
        assert tidal._ensure_token_fresh() is True

    text = target.read_text(encoding="utf-8")
    assert "sign-in refresh result=ok error_type=none minutes_until_expiry=1" in text
    assert "made-up-refresh-token" not in text

    tidal.data.expiry_time = time.time() - 120
    tidal.session.token_refresh.side_effect = requests.RequestException(
        "boom https://example.com/secret?token=made-up-secret"
    )
    assert tidal._ensure_token_fresh() is False
    text = target.read_text(encoding="utf-8")
    assert "sign-in refresh result=failed error_type=RequestException" in text
    assert "minutes_until_expiry=-2" in text
    assert "made-up-secret" not in text
    assert "example.com" not in text


def test_unwritable_log_never_stops_the_app(monkeypatch, tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("MUSIC_DL_CONFIG_DIR", str(blocked))

    assert install_local_logging() is not None
    record_stream_failure("tidal", 503, "no_stream_url")
    log_token_refresh(result="ok", error_type=None, minutes_until_expiry=5)

    monkeypatch.setattr(
        local_log,
        "SafeRotatingFileHandler",
        lambda _path: (_ for _ in ()).throw(OSError("cannot create log")),
    )
    assert install_local_logging(tmp_path) is None
    record_stream_failure("tidal", 503, "no_stream_url")


def test_failed_stream_endpoint_records_status_and_kind(monkeypatch, tmp_path):
    import requests as http_requests
    from fastapi.testclient import TestClient

    from tests.test_gui_playback_error_loop import _set_signed_in
    from tidal_dl.gui import create_app

    _set_signed_in(monkeypatch, True)
    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    monkeypatch.setattr(
        "tidal_dl.gui.api.settings.call_tidal",
        lambda _tidal, _fn: ["https://sp-pr-cf.audio.tidal.com/track.flac"],
    )
    monkeypatch.setattr(http_requests, "get", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    log_path = Path(tmp_path) / "logs" / "music-dl.log"

    with TestClient(app) as client:
        response = client.get("/api/playback/stream/42", headers={"Host": "localhost:8765"})
        assert response.status_code == 503

    text = log_path.read_text(encoding="utf-8")
    assert "stream failed source=tidal status=503 error_type=RuntimeError" in text
    assert "example.com" not in text

    monkeypatch.setattr(
        "tidal_dl.gui.api.settings.call_tidal",
        lambda _tidal, _fn: ["https://evil.example.com/secret-stream.flac"],
    )
    with TestClient(app) as client:
        response = client.get("/api/playback/stream/43", headers={"Host": "localhost:8765"})
        assert response.status_code == 502

    text = log_path.read_text(encoding="utf-8")
    assert "stream failed source=tidal status=502 error_type=untrusted_stream_url" in text
    assert "evil.example.com" not in text


def test_local_stream_failure_records_status_and_kind(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app

    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    log_path = Path(tmp_path) / "logs" / "music-dl.log"

    with TestClient(app) as client:
        response = client.get(
            "/api/playback/local",
            params={"path": "/Users/example/Music/not-allowed.flac"},
            headers={"Host": "localhost:8765"},
        )
        assert response.status_code == 403

    text = log_path.read_text(encoding="utf-8")
    assert "stream failed source=local status=403 error_type=access_denied" in text
    assert "/Users/example" not in text
