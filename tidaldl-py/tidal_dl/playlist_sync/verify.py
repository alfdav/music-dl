"""Strict source-to-candidate checks. Review is never treated as present."""

from __future__ import annotations

import re
from typing import Protocol

from tidal_dl.playlist_sync.matcher import strip_accents, strip_safe_suffixes
from tidal_dl.playlist_sync.models import VerifyResult
from tidal_dl.playlist_sync.recording import DOUBT_LENGTH_SEC, SAME_LENGTH_SEC, compare

# Markers that make a candidate a different recording unless the source has them too.
VERSION_MARKERS: tuple[str, ...] = (
    "cover",
    "karaoke",
    "tribute",
    "in the style of",
    "originally performed by",
    "instrumental",
    "live",
    "remix",
    "remixed",
    "sped up",
    "slowed",
    "8-bit",
    "8 bit",
    "en vivo",
    "en directo",
    "version",
    "tributo",
    "homenaje",
    "remezcla",
    "remezclado",
    "acelerada",
    "acelerado",
    "estilo de",
    "originalmente interpretada por",
)


def _marker_pattern(marker: str) -> re.Pattern[str]:
    parts = marker.split()
    body = r"[\s-]+".join(re.escape(part) for part in parts)
    return re.compile(rf"(?<!\w){body}(?!\w)")


_MARKER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (strip_accents(marker).casefold(), _marker_pattern(strip_accents(marker).casefold()))
    for marker in dict.fromkeys(VERSION_MARKERS)
)


class _Side(Protocol):
    title: str
    artist: str
    album: str
    duration: float | None
    isrc: str | None
    version: str


def _marker_text(title: str, version: str, album: str) -> str:
    parts = []
    for part in (title, version, album):
        if not part:
            continue
        cleaned = strip_safe_suffixes(strip_accents(part).casefold())
        if cleaned:
            parts.append(cleaned)
    return " ".join(parts)


def markers_in(title: str, version: str = "", album: str = "") -> set[str]:
    text = _marker_text(title, version, album)
    return {name for name, pattern in _MARKER_PATTERNS if pattern.search(text)}


def _duration_state(delta: float | None) -> str:
    if delta is None:
        return "missing"
    if delta <= SAME_LENGTH_SEC:
        return "ok"
    if delta <= DOUBT_LENGTH_SEC:
        return "borderline"
    return "reject"


def verify(source_track: _Side, candidate: _Side) -> VerifyResult:
    """Compare one source row to one candidate. confirmed is the only pass.

    With equal ISRCs, the lead artist is enough ("Lead, Guest" matches
    "Lead"). Without an ISRC match the full artist rule applies. Equal ISRCs
    with a different lead artist or a different title go to review.
    """
    evidence = compare(source_track, candidate)
    artist_ok = (bool(evidence.source_artist) and evidence.artist_equal) or (
        evidence.isrc_equal and bool(evidence.source_lead) and evidence.lead_equal
    )
    title_ok = evidence.title_equal
    isrc_ok = evidence.isrc_equal
    duration_state = _duration_state(evidence.duration_delta)
    duration_ok = duration_state == "ok"
    source_markers = markers_in(source_track.title, source_track.version, source_track.album)
    candidate_markers = markers_in(candidate.title, candidate.version, candidate.album)
    version_ok = candidate_markers <= source_markers

    reasons: list[str] = []
    if not version_ok:
        confidence = "reject"
        reasons.append("version_marker")
    elif evidence.isrc_conflict:
        confidence = "reject"
        reasons.append("isrc_mismatch")
    elif evidence.isrc_equal and not artist_ok:
        confidence = "review"
        reasons.append("isrc_artist_mismatch")
    elif not artist_ok:
        confidence = "reject"
        reasons.append("artist_mismatch")
    elif evidence.isrc_equal and not title_ok:
        # Same recording code, different title, e.g. "(Live)" on one side only.
        confidence = "review"
        reasons.append("isrc_title_mismatch")
    elif not title_ok:
        confidence = "reject"
        reasons.append("title_mismatch")
    elif duration_state == "borderline":
        confidence = "review"
        reasons.append("duration_borderline")
    elif duration_state == "missing":
        confidence = "review"
        reasons.append("duration_missing")
    elif duration_state == "reject":
        confidence = "reject"
        reasons.append("duration_mismatch")
    else:
        confidence = "confirmed"

    return VerifyResult(
        artist_ok=artist_ok,
        title_ok=title_ok,
        duration_ok=duration_ok,
        isrc_ok=isrc_ok,
        version_ok=version_ok,
        confidence=confidence,
        reasons=tuple(reasons),
    )
