"""Evidence about whether two rows describe the same recording.

The comparison runs once per pair. Policies above it — the strict check in
``verify``, the playlist presence check, and the union dedupe — read the same
evidence and differ only in the thresholds and reason codes they apply.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from tidal_dl.playlist_sync.matcher import (
    artist_unknown,
    has_live_tag,
    isrc_key,
    lead_artist,
    loose_title,
    normalize_artist,
    normalize_title,
)

# Within SAME_LENGTH_SEC the two rows are the same length. Up to
# DOUBT_LENGTH_SEC they are still plausible, and a presence check calls that
# doubt rather than a match.
SAME_LENGTH_SEC = 3.0
DOUBT_LENGTH_SEC = 5.0


class _Named(Protocol):
    artist: str
    title: str
    duration: float | None
    isrc: str | None


@dataclass(frozen=True)
class Evidence:
    """What comparing two rows says, before any policy reads it."""

    source_isrc: str
    candidate_isrc: str
    source_title: str
    candidate_title: str
    source_loose_title: str
    candidate_loose_title: str
    source_artist: str
    candidate_artist: str
    source_lead: str
    candidate_lead: str
    source_artist_known: bool
    candidate_artist_known: bool
    live_tag_differs: bool
    duration_delta: float | None

    @property
    def isrc_equal(self) -> bool:
        return bool(self.source_isrc) and self.source_isrc == self.candidate_isrc

    @property
    def isrc_conflict(self) -> bool:
        return (
            bool(self.source_isrc)
            and bool(self.candidate_isrc)
            and self.source_isrc != self.candidate_isrc
        )

    @property
    def title_equal(self) -> bool:
        return bool(self.source_title) and self.source_title == self.candidate_title

    @property
    def loose_title_equal(self) -> bool:
        return bool(self.source_loose_title) and self.source_loose_title == self.candidate_loose_title

    @property
    def artist_equal(self) -> bool:
        return self.source_artist == self.candidate_artist

    @property
    def lead_equal(self) -> bool:
        return self.source_lead == self.candidate_lead


def compare(source: _Named, candidate: _Named) -> Evidence:
    delta = None
    if source.duration is not None and candidate.duration is not None:
        delta = abs(float(source.duration) - float(candidate.duration))
    return Evidence(
        source_isrc=isrc_key(source.isrc),
        candidate_isrc=isrc_key(candidate.isrc),
        source_title=normalize_title(source.title),
        candidate_title=normalize_title(candidate.title),
        source_loose_title=loose_title(source.title),
        candidate_loose_title=loose_title(candidate.title),
        source_artist=normalize_artist(source.artist),
        candidate_artist=normalize_artist(candidate.artist),
        source_lead=lead_artist(source.artist),
        candidate_lead=lead_artist(candidate.artist),
        source_artist_known=not artist_unknown(source.artist),
        candidate_artist_known=not artist_unknown(candidate.artist),
        live_tag_differs=has_live_tag(source.title) != has_live_tag(candidate.title),
        duration_delta=delta,
    )


def same_recording(left: _Named, right: _Named) -> bool:
    """True when two rows are the same recording for union dedupe.

    Both ISRCs present: equal codes only. A missing ISRC falls back to
    normalised primary artist + title and duration within 3 seconds.
    """
    evidence = compare(left, right)
    if evidence.source_isrc and evidence.candidate_isrc:
        return evidence.isrc_equal
    if not evidence.artist_equal or evidence.source_title != evidence.candidate_title:
        return False
    if evidence.duration_delta is None:
        return False
    return evidence.duration_delta <= SAME_LENGTH_SEC
