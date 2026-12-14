from __future__ import annotations

import logging
import os
import platform
import re
import subprocess
import time
from typing import Any

from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_db.utils import _local_quality_rank

logger = logging.getLogger("music-dl.upgrade")


def norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def tier_rank_for_quality(
    q: str | None,
    fmt: str | None = None,
    codec: str | None = None,
) -> int:
    return _local_quality_rank(q, fmt, codec)


_GUI_SESSION: bool | None = None


def _gui_session_available() -> bool:
    """True for a logged-in Aqua session, detected without an AppleScript probe.

    A TCC Automation prompt would block that probe and then cache "no Finder",
    which must never turn into permanent deletes for every later duplicate.
    """
    global _GUI_SESSION
    if _GUI_SESSION is None:
        try:
            probe = subprocess.run(
                ["launchctl", "managername"],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            _GUI_SESSION = probe.returncode == 0 and probe.stdout.strip() == "Aqua"
        except Exception:  # noqa: BLE001
            _GUI_SESSION = False
    return _GUI_SESSION


def trash_file(path: str) -> None:
    """Move *path* to the Finder Trash, or delete it when no GUI session exists.

    With a GUI session the file is never permanently deleted: a refused or
    unanswered AppleScript leaves it in place for a retry. Headless processes
    (daemon, tests, packaged sidecar without a session) delete directly instead
    of paying the Finder timeout per file.
    """
    if not os.path.exists(path):
        return

    if platform.system() == "Darwin" and _gui_session_available():
        posix = path.replace('"', '\\"')
        try:
            subprocess.run(
                ["osascript", "-e", f'tell application "Finder" to delete POSIX file "{posix}"'],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except subprocess.TimeoutExpired:
            logger.warning("Finder did not respond; kept %s in place", path)
            return
        except Exception:  # noqa: BLE001
            logger.warning("Could not ask Finder to trash %s; kept it in place", path)
            return
        if os.path.exists(path):
            logger.warning("Finder did not move %s to the Trash; kept it in place", path)
        return

    try:
        os.remove(path)
    except OSError:
        logger.warning("Failed to delete old file: %s", path)


def cleanup_replaced_track_files(
    db: LibraryDB, *, old_path: str, new_path: str, isrc: str | None = None
) -> list[str]:
    from tidal_dl.helper.recording_identity import collapse_folder_identity

    old_row = db.get(old_path) if old_path else None
    resolved_isrc = isrc or (old_row.get("isrc") if old_row else None)
    extra = [old_path] if old_path else []
    return collapse_folder_identity(
        db,
        isrc=resolved_isrc,
        keep_path=new_path,
        extra_paths=extra,
        trash=trash_file,
    )


def resolve_tidal_album(
    session: Any, album_name: str, artist_hint: str, isrcs: list[str]
) -> tuple[Any, list] | tuple[None, list]:
    from tidalapi.album import Album

    norm_album = norm(album_name)
    isrc_set = {isrc.upper() for isrc in isrcs if isrc}
    if not norm_album or not isrc_set:
        return None, []

    try:
        query = f"{album_name} {artist_hint}".strip()
        results = session.search(query, models=[Album], limit=10)
        albums = results.get("albums", []) if isinstance(results, dict) else []
        if not albums:
            albums = getattr(results, "albums", []) or []
    except Exception:
        logger.exception("Album search failed for %r", album_name)
        return None, []

    for candidate in albums:
        candidate_name = norm(getattr(candidate, "name", "") or "")
        if candidate_name != norm_album:
            continue

        try:
            album_tracks = []
            if hasattr(candidate, "tracks"):
                album_tracks = candidate.tracks() or []
            if not album_tracks and hasattr(candidate, "items"):
                album_tracks = candidate.items() or []
            if not album_tracks:
                continue

            for track in album_tracks:
                track_isrc = getattr(track, "isrc", None)
                if track_isrc and track_isrc.upper() in isrc_set:
                    return candidate, album_tracks

        except Exception:  # noqa: BLE001
            logger.debug("Failed to fetch tracks for album %s", getattr(candidate, "id", "?"))
            continue

        time.sleep(2)

    return None, []
