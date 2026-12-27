"""Download management — trigger downloads, SSE progress, history."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

router = APIRouter()


def _job_service(request: Request):
    return request.app.state.download_jobs


class DownloadRequest(BaseModel):
    track_ids: list[int] = []


@router.post("/download")
def download(req: DownloadRequest, request: Request) -> dict:
    """Trigger download of one or more tracks."""
    if not req.track_ids:
        raise HTTPException(status_code=400, detail="Provide track_ids")

    from tidal_dl.config import Tidal
    from tidal_dl.gui.api.settings import require_tidal

    require_tidal(Tidal())

    from tidal_dl.download.streams import QualityMismatchError

    try:
        return _job_service(request).enqueue_download(req.track_ids)
    except (QualityMismatchError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/downloads/pause")
def pause_downloads(request: Request) -> dict:
    """Pause the download queue. Current track finishes, then queue waits."""
    return _job_service(request).pause()


@router.post("/downloads/resume")
def resume_downloads(request: Request) -> dict:
    """Resume the download queue."""
    return _job_service(request).resume()


class CancelRequest(BaseModel):
    track_ids: list[int] | None = None


@router.post("/downloads/cancel")
def cancel_downloads(request: Request, req: CancelRequest | None = None) -> dict:
    """Cancel downloads. If track_ids given, cancel those; otherwise cancel all."""
    from tidal_dl.gui.services.download_job_service import CancelTargetBusyError

    try:
        return _job_service(request).cancel(req.track_ids if req else None)
    except CancelTargetBusyError as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": "1"},
        ) from exc


@router.get("/downloads/queue-state")
def queue_state(request: Request) -> dict:
    """Return the current queue control state."""
    return _job_service(request).queue_state()


@router.get("/downloads/active/snapshot")
def downloads_snapshot(request: Request) -> dict:
    """Return current in-progress downloads (non-SSE).

    Only returns actively-downloading items individually; queued items
    are summarised as a count to keep payloads small for large queues.
    """
    return _job_service(request).snapshot()


@router.get("/downloads/active")
async def downloads_sse(request: Request) -> StreamingResponse:
    """Server-Sent Events stream for download progress."""
    service = _job_service(request)
    try:
        queue = service.events.subscribe()
    except RuntimeError:
        raise HTTPException(status_code=429, detail="Too many SSE connections")

    async def event_stream():
        try:
            initial = await asyncio.to_thread(service.initial_events)
            for event in initial:
                yield f"data: {_json(event)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30)
                    yield f"data: {_json(event)}\n\n"
                except TimeoutError:
                    yield f"data: {_json({'type': 'ping'})}\n\n"
        finally:
            service.events.unsubscribe(queue)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/downloads/history")
def downloads_history(limit: int = Query(50, ge=1, le=500)) -> dict:
    """Recent download history from DB, enriched with local file paths."""
    from tidal_dl.gui.services.db import library_db

    db = library_db()
    try:
        history = db.download_history(limit)

        # Enrich with exact local file path (prefer attempt-matched job.new_path, then exact album match)
        for entry in history:
            file_path = None
            track_id = entry.get("track_id")
            finished_at = entry.get("finished_at")
            if track_id is not None and entry.get("status") in ("done", "skipped") and finished_at is not None:
                new_path = db.new_path_for_finished_job(track_id, float(finished_at))
                if new_path:
                    live = db.get(new_path)
                    if live and live.get("missing_since") is None:
                        file_path = live["path"]

            if file_path is None:
                name = entry.get("name")
                artist = entry.get("artist")
                album = entry.get("album")
                if name and artist and album:
                    file_path = db.path_by_release_identity(name, artist, album)

            entry["file_path"] = file_path
    finally:
        db.release_transaction()
    return {"downloads": history}


class DeleteTrackRequest(BaseModel):
    path: str


def _validated_library_path(requested: str) -> Path:
    """Validate a client-supplied path against the configured download root."""
    from tidal_dl.config import Settings
    from tidal_dl.gui.security import validate_audio_path

    s = Settings()
    bp = s.data.download_base_path if hasattr(s.data, "download_base_path") else ""
    allowed = [str(Path(bp).expanduser())] if bp else []
    validated = validate_audio_path(requested, allowed)
    if validated is None:
        raise HTTPException(status_code=400, detail="Invalid path")
    return validated


@router.delete("/library/track")
def delete_track(req: DeleteTrackRequest) -> dict:
    """Delete a track file from disk and remove from library DB."""
    import os
    import platform
    import subprocess

    file_path = _validated_library_path(req.path)

    # Delete from disk. file_path is validated by validate_audio_path above.
    # Suppression must sit ON the flagged line — comments on their own line
    # above are not honored by CodeQL (the previous placement left alerts
    # #23/#30 open on master, and the moved lines failed this PR's check).
    if file_path.exists():  # codeql[py/path-injection] — validated above
        try:
            os.remove(str(file_path))  # codeql[py/path-injection] — validated above
        except OSError:
            if platform.system() == "Darwin":
                posix = str(file_path).replace('"', '\\"')
                result = subprocess.run(
                    ["osascript", "-e", f'tell application "Finder" to delete POSIX file "{posix}"'],
                    capture_output=True,
                    check=False,
                )
                # A failed Finder delete must not fall through to the DB
                # removal below — the row would vanish while the file stays.
                # (Return-code only: an exists() re-check would introduce a
                # new CodeQL path-injection sink on the request-derived path —
                # the block above already carries that accepted alert.)
                if result.returncode != 0:
                    raise HTTPException(status_code=500, detail="Failed to delete file")
            else:
                raise HTTPException(status_code=500, detail="Failed to delete file")

    # Remove from library DB
    from tidal_dl.gui.services.db import library_db

    db = library_db()
    db.remove(str(file_path))
    db.commit()

    return {"status": "deleted", "path": str(file_path)}


class RevealRequest(BaseModel):
    path: str


@router.post("/downloads/reveal")
def reveal_in_finder(req: RevealRequest) -> dict:
    """Reveal a file in Finder (macOS) or file manager."""
    import platform
    import subprocess

    file_path = _validated_library_path(req.path)
    # file_path is validated by validate_audio_path above.
    # codeql[py/path-injection]
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    system = platform.system()
    if system == "Darwin":
        subprocess.Popen(["open", "-R", str(file_path)])
    elif system == "Windows":
        subprocess.Popen(["explorer", "/select,", str(file_path)])
    else:
        # Linux: open containing folder
        subprocess.Popen(["xdg-open", str(file_path.parent)])

    return {"status": "ok"}


@router.delete("/downloads/history")
def clear_history(status: str | None = None) -> dict:
    """Clear download history. Optional ?status=done or ?status=error filter."""
    if status is not None and status not in ("done", "error"):
        raise HTTPException(status_code=400, detail="status must be 'done' or 'error'")

    from tidal_dl.gui.services.db import library_db

    return {"deleted": library_db().clear_download_history(status)}


def _json(obj: Any) -> str:
    return json.dumps(obj)
