"""Audio playback endpoints — Tidal streaming and local file serving."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from tidal_dl.config import Settings, Tidal
from tidal_dl.helper.local_log import record_stream_failure

router = APIRouter()


class _StorageOfflineError(Exception):
    """A library song's configured music folder is not reachable."""


def get_download_paths() -> list[str]:
    """Return all configured directories that may contain audio files."""
    settings = Settings()
    paths = [str(Path(settings.data.download_base_path).expanduser())]
    if settings.data.scan_paths:
        paths.extend(str(Path(p.strip()).expanduser()) for p in settings.data.scan_paths.split(",") if p.strip())
    return paths


def _local_media_type(path: Path) -> str:
    media_types = {
        ".flac": "audio/flac",
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".ogg": "audio/ogg",
        ".wav": "audio/wav",
        ".aac": "audio/aac",
    }
    return media_types.get(path.suffix.lower(), "audio/flac")


def _resolve_on_disk_audio(path: str, allowed: list[str]) -> Path | None:
    """Resolve an already-local file without touching the library DB.

    Download jobs hold SQLite write locks while indexing. Local playback of a
    file that is already on disk under a configured root must not wait on that.
    """
    from tidal_dl.gui.security import resolve_local_audio_path

    resolution = resolve_local_audio_path(path, allowed)
    if resolution.kind == "ok" and resolution.path is not None:
        return resolution.path
    return None


def _resolve_local_playback_path(path: str):
    from tidal_dl.gui.api.library import (
        _library_path_storage_offline,
        _library_row_under_roots,
        _path_in_library,
        _trusted_library_path,
        playback_resolved_path,
        request_playback_path_heal,
    )
    from tidal_dl.gui.security import resolve_local_audio_path

    allowed = get_download_paths()
    if _library_path_storage_offline(path, allowed):
        raise _StorageOfflineError
    candidates = [path]
    cached = playback_resolved_path(path)
    if cached and cached not in candidates:
        candidates.append(cached)

    for candidate in candidates:
        on_disk = _resolve_on_disk_audio(candidate, allowed)
        if on_disk is not None:
            return on_disk

    from tidal_dl.helper.library_reconcile import artist_album_layout_candidate

    for candidate in candidates:
        layout = artist_album_layout_candidate(candidate)
        if not layout or layout in candidates:
            continue
        on_disk = _resolve_on_disk_audio(layout, allowed)
        if on_disk is None:
            continue
        from tidal_dl.gui.api.library import apply_playback_layout_heal

        apply_playback_layout_heal(candidate)
        return on_disk

    for candidate in candidates:
        resolution = resolve_local_audio_path(
            candidate,
            allowed,
            library_trusts_raw_path=_path_in_library(candidate),
            library_resolved_path=_trusted_library_path(candidate),
        )
        if resolution.kind == "ok" and resolution.path is not None:
            return resolution.path

    if _library_path_storage_offline(path, allowed):
        raise _StorageOfflineError

    if not _library_row_under_roots(path):
        raise HTTPException(status_code=403, detail="Access denied")

    heal = request_playback_path_heal(path)
    served = heal.get("path")
    if served:
        on_disk = _resolve_on_disk_audio(served, allowed)
        if on_disk is not None:
            return on_disk
    status = heal.get("status")
    if status == "already_running":
        raise HTTPException(status_code=409, detail="Library reconcile in progress")
    if status in {"started", "debounced"}:
        raise HTTPException(status_code=202, detail="Library reconcile queued")
    raise HTTPException(status_code=403, detail="Access denied")


@router.get("/local")
async def serve_local_file(path: str = Query(..., description="Absolute path to audio file")):
    """Serve a local audio file. Path must be within a configured download directory."""
    from tidal_dl.helper.library_scanner import StorageTimeoutError, run_storage_io

    try:
        validated_path = await run_storage_io(_resolve_local_playback_path, path)
    except (StorageTimeoutError, _StorageOfflineError):
        return JSONResponse(status_code=503, content={"reason": "storage_offline"})
    except HTTPException as exc:
        error_type = {
            400: "invalid_path",
            403: "access_denied",
            409: "reconcile_running",
            202: "reconcile_queued",
        }.get(exc.status_code, f"http_{exc.status_code}")
        record_stream_failure("local", exc.status_code, error_type)
        raise
    return FileResponse(validated_path, media_type=_local_media_type(validated_path))


def _iter_stream_and_close(resp: Any, chunk_size: int = 65536):
    try:
        yield from resp.iter_content(chunk_size=chunk_size)
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()


def _close_response(resp: Any) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        close()


def _validated_stream_response(resp: Any, *, default_media_type: str):
    from tidal_dl.gui.security import validate_stream_url

    final_url = getattr(resp, "url", None)
    if isinstance(final_url, str) and final_url and not validate_stream_url(final_url):
        _close_response(resp)
        raise HTTPException(status_code=502, detail="Untrusted stream source")

    status_code = getattr(resp, "status_code", 200)
    if not isinstance(status_code, int) or status_code < 200 or status_code >= 400:
        _close_response(resp)
        raise HTTPException(status_code=502, detail="Upstream stream error")

    resp_headers = getattr(resp, "headers", None) or {}
    content_type = resp_headers.get("Content-Type", default_media_type)
    out_headers: dict[str, str] = {}
    for key in ("Content-Length", "Content-Range", "Accept-Ranges"):
        val = resp_headers.get(key)
        if val:
            out_headers[key] = str(val)
    return StreamingResponse(
        _iter_stream_and_close(resp),
        status_code=status_code,
        media_type=content_type,
        headers=out_headers,
    )


_STREAM_REASON_STATUS = {"needs_attention": 401, "network": 503, "track_unavailable": 404}


def _stream_failure_response(reason: str) -> JSONResponse:
    return JSONResponse(status_code=_STREAM_REASON_STATUS[reason], content={"reason": reason})


def _upstream_error_reason(status_code: int) -> str:
    if status_code == 401:
        return "needs_attention"
    if status_code in (404, 410):
        return "track_unavailable"
    # 403 (expired CDN URL), 408 and 5xx/429 are transient, not missing songs.
    if status_code in (403, 408, 429) or status_code >= 500:
        return "network"
    return "track_unavailable"


def _stream_error_reason(exc: BaseException) -> str:
    from tidalapi.exceptions import (
        AssetNotAvailable,
        AuthenticationError,
        ManifestDecodeError,
        MPDNotAvailableError,
        ObjectNotFound,
        StreamNotAvailable,
        TooManyRequests,
        UnknownManifestFormat,
        URLNotAvailable,
    )

    if isinstance(exc, AuthenticationError):
        return "needs_attention"
    if isinstance(exc, TooManyRequests):
        return "network"
    if isinstance(
        exc,
        (
            StreamNotAvailable,
            URLNotAvailable,
            AssetNotAvailable,
            ObjectNotFound,
            ManifestDecodeError,
            UnknownManifestFormat,
            MPDNotAvailableError,
        ),
    ):
        return "track_unavailable"
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return _upstream_error_reason(status)
    return "network"


def _track_stream_urls(tidal: Tidal, track_id: int) -> list:
    track = tidal.session.track(track_id)
    stream = track.get_stream()
    return stream.get_stream_manifest().get_urls()


@router.get("/stream/{track_id}")
def stream_tidal_track(track_id: int, request: Request):
    """Proxy a Tidal stream to the browser. Signed-out listeners get 401 needs_attention."""
    import requests as http_requests

    from tidal_dl.gui.api.settings import _persisted_refresh_token, _session_logged_in, call_tidal
    from tidal_dl.gui.security import validate_stream_url

    tidal = Tidal()
    signed_in = bool(_persisted_refresh_token(tidal) or _session_logged_in(getattr(tidal, "session", None)))
    range_header = request.headers.get("range")
    req_kwargs: dict[str, Any] = {"stream": True, "timeout": 30, "allow_redirects": True}
    if range_header:
        req_kwargs["headers"] = {"Range": range_header}

    def _full_stream():
        return _track_stream_urls(tidal, track_id)

    reason = "track_unavailable"
    error_type = "no_stream_url"
    try:
        urls = call_tidal(tidal, _full_stream)
        if urls:
            stream_url = urls[0]
            if not validate_stream_url(stream_url):
                raise HTTPException(status_code=502, detail="Untrusted stream source")
            resp = http_requests.get(stream_url, **req_kwargs)
            status_code = getattr(resp, "status_code", 200)
            if isinstance(status_code, int) and status_code >= 400:
                _close_response(resp)
                error_type = "upstream_http_error"
                reason = _upstream_error_reason(status_code)
            else:
                return _validated_stream_response(resp, default_media_type="audio/flac")
    except HTTPException as exc:
        if exc.status_code == 502:
            record_stream_failure("tidal", 502, "untrusted_stream_url")
            raise
        error_type = f"http_{exc.status_code}"
        reason = "needs_attention" if exc.status_code == 401 else "network"
    except Exception as exc:  # noqa: BLE001
        error_type = type(exc).__name__
        reason = _stream_error_reason(exc)

    if not signed_in:
        reason = "needs_attention"
    record_stream_failure("tidal", _STREAM_REASON_STATUS[reason], error_type)
    return _stream_failure_response(reason)


@router.get("/bot-stream/{token}")
def serve_bot_stream(token: str):
    """Serve audio for a bot-signed stream token (local or Tidal-backed)."""
    import requests as http_requests

    from tidal_dl.gui.security import validate_stream_url, verify_bot_stream_token

    payload = verify_bot_stream_token(token)
    if payload is None:
        record_stream_failure("bot", 403, "invalid_stream_token")
        raise HTTPException(status_code=403, detail="Invalid or expired stream token")

    kind = payload.get("kind")
    if kind == "local":
        path_str = payload.get("path", "")
        from tidal_dl.gui.api.library import _trusted_library_path
        from tidal_dl.gui.security import resolve_local_audio_path

        allowed = get_download_paths()
        trusted = _trusted_library_path(path_str)
        resolution = resolve_local_audio_path(
            path_str,
            allowed,
            library_trusts_raw_path=trusted is not None,
            library_resolved_path=trusted,
        )
        if resolution.kind != "ok" or resolution.path is None:
            record_stream_failure("bot", 403, "local_access_denied")
            raise HTTPException(status_code=403, detail="Access denied")
        validated = resolution.path
        media_types = {
            ".flac": "audio/flac",
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".ogg": "audio/ogg",
            ".wav": "audio/wav",
            ".aac": "audio/aac",
            ".wma": "audio/x-ms-wma",
        }
        media_type = media_types.get(validated.suffix.lower(), "audio/flac")
        return FileResponse(validated, media_type=media_type)

    if kind == "tidal":
        try:
            track_id = int(payload.get("track_id", ""))
        except (ValueError, TypeError):
            record_stream_failure("bot", 400, "invalid_track_id")
            raise HTTPException(status_code=400, detail="Invalid track_id in token")

        from tidal_dl.gui.api.settings import call_tidal

        tidal = Tidal()

        def _bot_urls():
            return _track_stream_urls(tidal, track_id)

        try:
            urls = call_tidal(tidal, _bot_urls)
            if not urls:
                record_stream_failure("bot", 503, "no_stream_url")
                raise HTTPException(status_code=503, detail="No stream available")
            stream_url = urls[0]
            if not validate_stream_url(stream_url):
                record_stream_failure("bot", 502, "untrusted_stream_url")
                raise HTTPException(status_code=502, detail="Untrusted stream source")
            resp = http_requests.get(stream_url, stream=True, timeout=30, allow_redirects=True)
            # Re-validate the FINAL url: an allowed *.tidal.com link can still
            # redirect anywhere, and proxies must never follow it blindly.
            final_url = getattr(resp, "url", None)
            if isinstance(final_url, str) and final_url and not validate_stream_url(final_url):
                record_stream_failure("bot", 502, "untrusted_redirect_target")
                resp.close()
                raise HTTPException(status_code=502, detail="Untrusted stream source")
            # Reject CDN errors before piping body — otherwise the bot
            # gets a broken source and can't distinguish it from audio.
            if resp.status_code >= 400:
                record_stream_failure("bot", 502, f"upstream_http_{resp.status_code}")
                resp.close()
                raise HTTPException(
                    status_code=502,
                    detail=f"Upstream stream returned {resp.status_code}",
                )
            headers = {}
            if resp.headers.get("Content-Length"):
                headers["Content-Length"] = resp.headers["Content-Length"]
            return StreamingResponse(
                _iter_stream_and_close(resp, chunk_size=8192),
                media_type=resp.headers.get("Content-Type", "audio/flac"),
                headers=headers,
            )
        except HTTPException:
            raise
        except Exception as exc:
            record_stream_failure("bot", 503, type(exc).__name__)
            raise HTTPException(status_code=503, detail=f"Stream failed: {exc}") from exc

    record_stream_failure("bot", 400, "unknown_stream_kind")
    raise HTTPException(status_code=400, detail="Unknown stream kind")


def _waveform_cache_fresh(row: dict, path: Path) -> bool:
    size = row.get("file_size")
    mtime = row.get("file_mtime")
    if size is None or mtime is None:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    return int(size) == st.st_size and int(mtime) == int(st.st_mtime)


def _waveform_for_path(path: str):
    from tidal_dl.gui.api.library import (
        _library_path_storage_offline,
        _path_in_library,
        _trusted_library_path,
    )
    from tidal_dl.gui.security import resolve_local_audio_path
    from tidal_dl.gui.services.db import library_db
    from tidal_dl.helper.waveform import extract_both, peaks_from_json, peaks_to_json

    allowed = get_download_paths()
    if _library_path_storage_offline(path, allowed):
        raise _StorageOfflineError
    validated_path = _resolve_on_disk_audio(path, allowed)
    if validated_path is None:
        resolution = resolve_local_audio_path(
            path,
            allowed,
            library_trusts_raw_path=_path_in_library(path),
            library_resolved_path=_trusted_library_path(path),
        )
        if resolution.kind != "ok" or resolution.path is None:
            raise HTTPException(status_code=400, detail="Invalid path")
        validated_path = resolution.path

    db = library_db()
    try:
        row = db.get(path) or db.get(str(validated_path))
        stored_path = row["path"] if row and row.get("path") else str(validated_path)

        if (
            row
            and row.get("waveform")
            and row.get("waveform_hires")
            and _waveform_cache_fresh(row, validated_path)
        ):
            display = peaks_from_json(row["waveform"])
            hires = peaks_from_json(row["waveform_hires"])
            if display and hires:
                return {"peaks": display, "hires": hires}

        # Not cached — extract on demand (single ffmpeg decode) and store
        both = extract_both(validated_path)
        if both:
            from tidal_dl.helper.library_db.utils import sqlite_int64

            identity = {}
            try:
                st = validated_path.stat()
            except OSError:
                st = None
            if st is not None:
                identity = {
                    "file_size": st.st_size,
                    "file_mtime": int(st.st_mtime),
                    "file_inode": sqlite_int64(st.st_ino),
                    "file_device": sqlite_int64(st.st_dev),
                }
            db.set_waveform(
                stored_path,
                peaks_to_json(both[0]),
                peaks_to_json(both[1]),
                **identity,
            )
    finally:
        db.release_transaction()

    if not both:
        raise HTTPException(status_code=404, detail="Could not extract waveform")
    return {"peaks": both[0], "hires": both[1]}


@router.get("/waveform")
async def get_waveform(path: str = Query(..., description="Absolute path to audio file")):
    """Return pre-computed waveform peaks (display + hires) for a local track.

    Display peaks (~100) define the static bar shape.
    Hires peaks (~10/sec) drive per-frame animation during playback.
    Both are extracted on first play and cached in the library DB.
    """
    from tidal_dl.helper.library_scanner import StorageTimeoutError, run_storage_io

    try:
        return await run_storage_io(_waveform_for_path, path)
    except (StorageTimeoutError, _StorageOfflineError):
        return JSONResponse(status_code=503, content={"reason": "storage_offline"})
