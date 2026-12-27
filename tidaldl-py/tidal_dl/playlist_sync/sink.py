"""Plex sink protocol. Every adapter returns an AppendResult."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from tidal_dl.playlist_sync.models import AppendResult, Track


class PlexSink(Protocol):
    def list_tracks(self, name: str) -> list[Track]:
        """Tracks already on the named playlist, in current order."""

    def append(
        self,
        name: str,
        tracks: list[Track],
        paths: Sequence[str | None] | None = None,
    ) -> AppendResult:
        """Append tracks. Never remove or reorder existing rows.

        ``paths`` is the local file for each track, in the same order.
        """

    def find(self, track: Track) -> list[Track]:
        """Candidate tracks already in the Plex library, not only this playlist."""


class NullPlexSink:
    """Used when Plex is not configured. Reports the truth instead of
    pretending appends landed: ``dry_run`` while planning, ``plex_unavailable``
    (which halts the cycle) when a real run is attempted."""

    def __init__(self, *, dry_run: bool = False) -> None:
        self._dry_run = dry_run

    def list_tracks(self, name: str) -> list[Track]:
        return []

    def append(
        self,
        name: str,
        tracks: list[Track],
        paths: Sequence[str | None] | None = None,
    ) -> AppendResult:
        if self._dry_run:
            return AppendResult(status="dry_run")
        return AppendResult(status="plex_unavailable", detail="Plex is not configured")

    def find(self, track: Track) -> list[Track]:
        return []
