"""The decision about one track, as a value.

A Verdict says what the cycle decided to do with a track and why. It performs
no I/O: the writer in ``cycle.py`` turns it into a report entry, routes it into
the right buckets, and writes the ledger.

An **outcome** is what the report says happened to a track. A **ledger status**
is what the next cycle will retry from. They share some names and are not the
same vocabulary: outcomes include report-only values the ledger would reject.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from tidal_dl.playlist_sync.models import Candidate, Track, VerifyResult


class Action(StrEnum):
    """What the cycle decided to do with a track."""

    APPEND = "append"
    SKIP_PRESENT = "skip_present"
    SKIP_REMOVED = "skip_removed"
    DOWNLOAD = "download"
    REVIEW = "review"
    UNOBTAINABLE = "unobtainable"
    HALTED = "halted"


class Outcome(StrEnum):
    """What the report says happened. Wider than the ledger's vocabulary."""

    SEEN = "seen"
    MATCHED_LOCAL = "matched_local"
    ADDED = "added"
    PENDING_PLEX = "pending_plex"
    DRY_RUN = "dry_run"
    REMOVED_IN_PLEX = "removed_in_plex"
    NEEDS_REVIEW = "needs_review"
    DOWNLOAD_MISMATCH = "download_mismatch"
    UNMATCHED = "unmatched"
    UNOBTAINABLE = "unobtainable"
    FAILED = "failed"
    DEFERRED_CAP = "deferred_cap"
    SKIPPED = "skipped"
    DUPLICATE_IN_SOURCE = "duplicate_in_source"
    DEFERRED_DUPLICATE = "deferred_duplicate"
    PLANNED = "planned"
    PLEX_UNAVAILABLE = "plex_unavailable"
    REFUSED_SMART = "refused_smart"
    UNMAPPED_PATH = "unmapped_path"


class LedgerStatus(StrEnum):
    """What the ledger remembers for the next cycle."""

    SEEN = "seen"
    MATCHED_LOCAL = "matched_local"
    QUEUED = "queued"
    DOWNLOADED = "downloaded"
    ADDED = "added"
    UNMATCHED = "unmatched"
    UNOBTAINABLE = "unobtainable"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"
    DOWNLOAD_MISMATCH = "download_mismatch"


class Provenance(StrEnum):
    """Where a matching copy is, or came from. Drives the report buckets."""

    NONE = "none"
    PLAYLIST = "playlist"
    LEDGER = "ledger"
    LOCAL_LIBRARY = "local_library"
    PLEX_LIBRARY = "plex_library"
    DOWNLOADED = "downloaded"
    REPLAYED = "replayed"


@dataclass(frozen=True)
class Verdict:
    """One track's decision, before the writer records it."""

    track: Track
    action: Action
    outcome: Outcome
    confidence: str
    candidate: Candidate | None = None
    result: VerifyResult | None = None
    notes: tuple[str, ...] = ()
    candidate_source: str | None = None
    provenance: Provenance = Provenance.NONE
    local_path: str | None = None
    ledger: LedgerStatus | None = None
    failure_day: str | None = None
    rating_key: str | None = None
    detail: str | None = None
    error: str | None = None

    def to_entry(self) -> dict[str, Any]:
        reasons = [] if self.result is None else list(self.result.reasons)
        reasons.extend(self.notes)
        entry: dict[str, Any] = {
            "source": self.track.source,
            "source_track": self.track.source_view(),
            "matched_candidate": None if self.candidate is None else self.candidate.to_dict(),
            "fields_matched": [] if self.result is None else self.result.fields_matched(),
            "confidence": self.confidence,
            "action": str(self.action),
            "reasons": reasons,
            "candidate_source": self.candidate_source,
            "status": str(self.outcome),
        }
        if self.detail:
            entry["detail"] = self.detail
        if self.error:
            entry["error"] = self.error
        return entry
