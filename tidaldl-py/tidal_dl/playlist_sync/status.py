"""The closed set of ledger statuses the next cycle retries from."""

from __future__ import annotations

from enum import StrEnum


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


LEDGER_STATUS_VALUES = frozenset(status.value for status in LedgerStatus)
