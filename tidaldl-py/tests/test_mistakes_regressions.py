"""Executable regressions for MISTAKES.md "Prevention" rules.

Each test is named after the prevention it locks in and quotes the entry it
comes from. A failure here means a documented mistake has recurred.
"""

from __future__ import annotations

import ast
import concurrent.futures
import inspect
import re
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from tidalapi.media import Quality


def _ast_calls(func_node: ast.AST, attr: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(func_node)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attr
    ]


# ---------------------------------------------------------------------------
# L101 — bind-all minted the UI secret to any Host-spoofed GET /
# ---------------------------------------------------------------------------


def test_bind_all_requires_operator_secret_and_get_sets_no_cookie(tmp_path, monkeypatch):
    """MISTAKES.md L101: Bind-all starts only with an already-set MUSIC_DL_UI_SECRET.
    GET / sets the cookie only on loopback."""
    from fastapi.testclient import TestClient

    from tidal_dl.gui import create_app
    from tidal_dl.gui.daemon import DaemonMetadata, make_uvicorn_config

    meta = DaemonMetadata.for_current_process(port=8765, mode="browser")
    monkeypatch.setenv("MUSIC_DL_BIND_ALL", "1")
    monkeypatch.delenv("MUSIC_DL_UI_SECRET", raising=False)

    with pytest.raises(RuntimeError, match="MUSIC_DL_UI_SECRET"):
        make_uvicorn_config(meta, bind_all=True)

    monkeypatch.setenv("MUSIC_DL_UI_SECRET", "operator-held-secret")
    app = create_app(port=8765, job_db_path=tmp_path / "jobs.db")
    with TestClient(app) as client:
        index = client.get("/", headers={"host": "localhost:8765"})
        assert index.status_code == 200
        assert "music_dl_ui" not in index.cookies
        assert "music_dl_ui=" not in index.headers.get("set-cookie", "")
        assert "operator-held-secret" not in index.text


# ---------------------------------------------------------------------------
# L693 — Parallel path helper failed CodeQL py/path-injection
# ---------------------------------------------------------------------------


def _patch_library_root(monkeypatch, tmp_path, root):
    from tidal_dl.gui.api import library as library_api
    from tidal_dl.gui.services import db as shared_db
    from tidal_dl.helper import library_index

    class FakeSettings:
        data = type("S", (), {"download_base_path": str(root), "scan_paths": ""})()

    monkeypatch.setattr(library_api, "Settings", FakeSettings)
    monkeypatch.setattr(library_index, "Settings", FakeSettings)
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(shared_db, "path_config_base", lambda: str(tmp_path))
    shared_db.invalidate_library_db()


def test_playback_allowlist_exact_matches_db_before_validate_and_never_resolves_request(
    tmp_path, monkeypatch
):
    """MISTAKES.md L693: Exact-match the request string against the DB
    scanned.path allowlist first. Only then pass the selected DB value into
    validate_audio_path. Never Path.resolve the request string."""
    import unicodedata

    from tidal_dl.gui.api import library as library_api
    from tidal_dl.helper.library_db import LibraryDB

    root = tmp_path / "Music"
    audio = root / "Alizée" / "song.wav"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"RIFF")
    nfc = str(audio)
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd

    db = LibraryDB(tmp_path / "library.db")
    db.open()
    db.record(nfc, status="tagged", artist="Alizée", title="Song", album="LP")
    db.commit()
    db.close()
    _patch_library_root(monkeypatch, tmp_path, root)

    validated_inputs: list[str] = []

    def spy_validate(path_str, allowed_dirs):
        validated_inputs.append(path_str)
        return Path(path_str).resolve()

    monkeypatch.setattr("tidal_dl.gui.security.validate_audio_path", spy_validate)

    resolved_strings: list[str] = []
    orig_resolve = Path.resolve

    def spy_resolve(self, *args, **kwargs):
        resolved_strings.append(str(self))
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", spy_resolve)

    # A request that is not an allowlisted row never reaches validate_audio_path.
    assert library_api._trusted_library_path("/etc/passwd.wav") is None
    assert validated_inputs == []

    # An allowlisted request is passed to validate as the stored DB spelling,
    # not the request spelling.
    assert library_api._trusted_library_path(nfd) == audio.resolve()
    assert validated_inputs == [nfc]
    assert nfd not in resolved_strings
    assert "/etc/passwd.wav" not in resolved_strings


# ---------------------------------------------------------------------------
# L669 — Playback allowlist loaded every scanned path
# ---------------------------------------------------------------------------


def test_playback_path_only_runs_indexed_where_lookups(tmp_path, monkeypatch):
    """MISTAKES.md L669: Indexed LibraryDB.get(path) / WHERE path = ? only.
    Never SELECT path FROM scanned without a WHERE on the playback path."""
    from tidal_dl.gui.api import library as library_api
    from tidal_dl.gui.api import playback as playback_api
    from tidal_dl.helper.library_db import LibraryDB

    for module in (library_api, playback_api):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value
                if re.search(r"SELECT\s+path\s+FROM\s+scanned", value, re.IGNORECASE):
                    assert re.search(r"WHERE\s+path\s*=", value, re.IGNORECASE), value

    # Behavioral: the allowlist consults LibraryDB.get(path) and never resolves
    # a request that has no allowlisted row.
    get_calls: list[str] = []

    class FakeDB:
        def get(self, path):
            get_calls.append(path)
            return None

    (tmp_path / "library.db").write_bytes(b"")
    monkeypatch.setattr(library_api, "path_config_base", lambda: str(tmp_path))
    monkeypatch.setattr(library_api, "library_db", lambda: FakeDB())

    resolved_strings: list[str] = []
    orig_resolve = Path.resolve

    def spy_resolve(self, *args, **kwargs):
        resolved_strings.append(str(self))
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", spy_resolve)

    assert library_api._exact_scanned_path("/etc/passwd.wav") is None
    assert get_calls == ["/etc/passwd.wav"]
    assert "/etc/passwd.wav" not in resolved_strings

    get_source = inspect.getsource(LibraryDB.get)
    assert "WHERE path = ?" in get_source
    assert "SELECT path FROM scanned" not in get_source


# ---------------------------------------------------------------------------
# L149 — Resume checkpoint ignored --output
# ---------------------------------------------------------------------------


def test_checkpoint_key_is_collection_id_plus_resolved_output_dir(tmp_path):
    """MISTAKES.md L149: Key the checkpoint by collection id plus the resolved
    output dir. Skip only when that status is downloaded and the file exists
    in this dir."""
    from tidal_dl.helper.checkpoint import (
        STATUS_DOWNLOADED,
        DownloadCheckpoint,
        checkpoint_path_for,
        resolved_output_dir,
    )

    config_root = tmp_path / "config"
    dir_a = tmp_path / "out_a"
    dir_b = tmp_path / "out_b"

    path_a = checkpoint_path_for(config_root, "playlist_42", str(dir_a))
    path_b = checkpoint_path_for(config_root, "playlist_42", str(dir_b))
    assert path_a != path_b

    checkpoint = DownloadCheckpoint(
        path=path_a,
        collection_id="playlist_42",
        collection_type="playlist",
        output_dir=resolved_output_dir(str(dir_a)),
    )
    checkpoint.initialize_tracks(["7"])
    checkpoint.mark("7", STATUS_DOWNLOADED)
    checkpoint.save()

    assert path_a.exists()
    assert not path_b.exists()
    assert checkpoint.same_output_dir(str(dir_b)) is False


# ---------------------------------------------------------------------------
# L181 — Logout kept the previous login's Hi-Res cap
# ---------------------------------------------------------------------------


def test_logout_clears_session_quality_cap_and_notice_flag(clear_singletons):
    """MISTAKES.md L181: Clear session_max_quality and the one-notice flag in
    logout(). The next login / restore probes again."""
    from tidal_dl.config import Settings, Tidal

    tidal = Tidal(Settings())
    tidal.session_max_quality = "HI_RES_LOSSLESS"
    tidal._hires_fallback_notice_emitted = True

    with patch("tidal_dl.config._api.getItem", return_value={"valid": "False"}):
        assert tidal.logout() is True

    assert tidal.session_max_quality is None
    assert tidal._hires_fallback_notice_emitted is False


# ---------------------------------------------------------------------------
# L197 — Quality probe timeout still waited on the hung worker
# ---------------------------------------------------------------------------


def test_quality_probe_shutdown_does_not_wait_for_hung_worker(monkeypatch):
    """MISTAKES.md L197: shutdown(wait=False, cancel_futures=True). Unprobed
    stays fail-closed."""
    from tidal_dl.config import SOURCE_RESOLVE_TIMEOUT_SEC, Settings, Tidal

    recorded: dict = {}

    class FakeFuture:
        def result(self, timeout=None):
            recorded["result_timeout"] = timeout
            raise TimeoutError("probe hung")

    class FakePool:
        def __init__(self, max_workers=None):
            recorded["max_workers"] = max_workers

        def submit(self, fn):
            recorded["submitted"] = fn
            return FakeFuture()

        def shutdown(self, wait=None, cancel_futures=None):
            recorded["shutdown"] = (wait, cancel_futures)

    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", FakePool)

    tidal = Tidal(Settings())
    monkeypatch.setattr(tidal, "refresh_account_quality", lambda: "")
    tidal.session_max_quality = None

    tidal._probe_subscription_quality()

    assert callable(recorded["submitted"])
    assert recorded["result_timeout"] == SOURCE_RESOLVE_TIMEOUT_SEC
    assert recorded["shutdown"] == (False, True)
    assert tidal.session_max_quality is None


# ---------------------------------------------------------------------------
# L221 — Lazy quality probe raced the stream lock
# ---------------------------------------------------------------------------


def test_lazy_quality_probe_holds_stream_lock_around_get_stream():
    """MISTAKES.md L221: Hold stream_lock around probe get_stream. Restore/login
    probes and lazy probes share that path."""
    from tidal_dl.config import Tidal
    from tidal_dl.download.streams import StreamMixin

    class RecordingLock:
        def __init__(self):
            self._lock = threading.Lock()
            self._held = False
            self.held_during_get_stream = None

        def __enter__(self):
            self._lock.acquire()
            self._held = True
            return self

        def __exit__(self, *_args):
            self._held = False
            self._lock.release()
            return False

    lock = RecordingLock()

    class ProbeSession:
        audio_quality = Quality.hi_res_lossless

        def track(self, _track_id):
            def get_stream(_self):
                lock.held_during_get_stream = lock._held
                return SimpleNamespace(audio_quality=Quality.high_lossless)

            return type("Track", (), {"get_stream": get_stream})()

    class LazySubject(StreamMixin):
        def __init__(self, tidal):
            self.tidal = tidal

    tidal = SimpleNamespace(
        settings=SimpleNamespace(data=SimpleNamespace(quality_audio=Quality.hi_res_lossless)),
        session=ProbeSession(),
        stream_lock=lock,
    )
    tidal._probe_subscription_quality = lambda: Tidal._probe_subscription_quality(tidal)
    subject = LazySubject(tidal)

    assert subject._accept_session_capped_cd() is True
    assert lock.held_during_get_stream is True
    assert tidal.session_max_quality == "LOSSLESS"


# ---------------------------------------------------------------------------
# L173 — Hi-Fi Track had no session for OAuth fallback
# ---------------------------------------------------------------------------


def test_every_hifi_object_binds_the_login_session():
    """MISTAKES.md L173: _bind_login_session on every Hi-Fi track, album,
    playlist, and mix. If a Track still has no session, load the stream with
    session.track(id).get_stream(). Doubles that replace get_stream keep their
    own method."""
    from tidal_dl.constants import MediaType
    from tidal_dl.helper.tidal import instantiate_media

    request = object()
    session = SimpleNamespace(request=request)
    track_item = {
        "id": 66024828,
        "title": "If I Didn't Have Your Love",
        "duration": 216,
        "artist": {"name": "Leonard Cohen"},
    }

    class Client:
        def track_info(self, track_id):
            return {"data": dict(track_item, id=track_id)}

        def album(self, album_id, limit=100, offset=0):
            return {
                "data": {
                    "id": album_id,
                    "title": "Album",
                    "numberOfTracks": 1,
                    "items": [{"item": dict(track_item)}],
                }
            }

        def playlist(self, playlist_id, limit=100, offset=0):
            return {
                "playlist": {"uuid": playlist_id, "title": "Mine", "numberOfTracks": 1},
                "items": [{"item": dict(track_item)}],
            }

        def mix(self, mix_id, limit=100, offset=0):
            return {
                "mix": {"id": mix_id, "title": "Mix"},
                "items": [{"item": dict(track_item)}],
            }

    client = Client()
    for media_type in (MediaType.TRACK, MediaType.ALBUM, MediaType.PLAYLIST, MediaType.MIX):
        media = instantiate_media(
            session,
            media_type,
            "1",
            hifi_client=client,
            prefer_hifi=True,
            oauth_fallback=False,
        )
        assert media.session is session, media_type
        assert media.requests is request, media_type
        if media_type is not MediaType.TRACK:
            for track in media.items():
                assert track.session is session, media_type
                assert track.requests is request, media_type


# ---------------------------------------------------------------------------
# L853 — Bugbot: album fallback, empty-before-Tidal, hostname ValueError
# ---------------------------------------------------------------------------


def test_hostname_catches_value_error_and_album_fallback_requires_no_artist_match():
    """MISTAKES.md L853: Album fallback only when track search is empty or the
    query is not a strong artist match on those hits. Catch ValueError in
    _hostname."""
    from tidal_dl.gui.api.search import _use_album_title_fallback
    from tidal_dl.gui.tidal_ref import _hostname, looks_like_web_url

    assert _hostname("[::1%]") == ""
    assert looks_like_web_url("[::1%]") is False

    carlos_track = SimpleNamespace(
        name="La gota fría",
        full_name="La gota fría",
        artists=[SimpleNamespace(name="Carlos Vives")],
    )
    # A strong artist query keeps the track hits; it does not trigger album fallback.
    assert _use_album_title_fallback("Carlos Vives", [carlos_track]) is False
    # Empty track search and an album-title query both fall back.
    assert _use_album_title_fallback("Carlos Vives", []) is True
    assert _use_album_title_fallback("La gota fría", [carlos_track]) is False
    assert _use_album_title_fallback("Clásicos de la Provincia", [carlos_track]) is True


# ---------------------------------------------------------------------------
# L485 — Identity skip tests used an unresolved album template
# ---------------------------------------------------------------------------


def test_same_folder_identity_tests_use_resolved_template_dest(tmp_path):
    """MISTAKES.md L485: Same-folder identity tests must write
    `01 - Title.flac` and the template dest in one directory
    (`{track_title}` -> `Title.flac`). Guard against unresolved tokens in the
    rendered dest."""
    from tests.test_recording_identity import (
        _download_for_paths,
        _make_track,
        _render_same_folder_dest,
    )

    dl = _download_for_paths(tmp_path, skip_existing=True)
    try:
        track = _make_track(901, "US-LIB-00-00901", name="Opening")
        dest, _ext, _skip_file, _skip_download = _render_same_folder_dest(
            dl, track, "{track_title}"
        )
        assert "{" not in str(dest) and "}" not in str(dest)
        assert dest.name == "Opening.flac"

        # The guard must reject a template token the Track mock cannot resolve.
        with pytest.raises(AssertionError, match="unresolved template token"):
            _render_same_folder_dest(dl, track, "{track_title}/{bogus_token}")
    finally:
        dl._library_db.close()


# ---------------------------------------------------------------------------
# L517 — StreamMixin stubs and *_args overrides broke when API pacing was wired in
# ---------------------------------------------------------------------------


def test_item_passes_mixin_arguments_positionally(tmp_path):
    """MISTAKES.md L517: Pass new item() -> mixin arguments positionally so
    existing *_args test doubles keep working."""
    from tidal_dl.download.items import ItemMixin
    from tidal_dl.model.downloader import DownloadOutcome

    tree = ast.parse(textwrap.dedent(inspect.getsource(ItemMixin.item)))
    for attr in ("_download_and_process_media", "_perform_post_processing"):
        calls = _ast_calls(tree, attr)
        assert calls, f"item() no longer calls {attr}"
        for call in calls:
            assert not call.keywords, f"item() passes keyword args to {attr}: {ast.dump(call)}"

    # Behavioral: a double that accepts only positional *_args still runs when
    # every item() option is supplied.
    from tests.test_downloads import _successful_item, _successful_track

    media_path = tmp_path / "downloads" / "track.wav"
    downloader = _successful_item(tmp_path, media_path)
    try:
        outcome, output_path = downloader.item(
            file_template="{track_title}",
            media=_successful_track(902, "US-TST-24-00902"),
            video_download=False,
            download_delay=True,
            quality_audio=Quality.high_lossless,
            quality_video=None,
            is_parent_album=False,
            list_position=1,
            list_total=2,
            event_stop=threading.Event(),
        )
        assert outcome is DownloadOutcome.DOWNLOADED
        assert output_path == media_path
    finally:
        downloader._library_db.close()
