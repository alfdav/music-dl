"""Pure download/upgrade job status model.

Lives outside the ``gui`` package so the library DB layer can import the
transition table and active-status SQL without pulling in the GUI API (which
would create a circular import). ``tidal_dl.gui.services.job_models`` re-exports
everything here for callers that already import the job dataclasses.
"""

from __future__ import annotations

from enum import StrEnum


class JobKind(StrEnum):
    DOWNLOAD = "download"
    UPGRADE = "upgrade"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    INDEXING = "indexing"
    RETRYING = "retrying"
    DONE = "done"
    SKIPPED = "skipped"
    UNAVAILABLE = "unavailable"
    ERROR = "error"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


# Explicit lifecycle state machine for a download/upgrade job. Every status
# transition the service or library DB performs is listed here; anything else
# is rejected at the DB write boundary. Terminal statuses map to the empty set.
JOB_STATUS_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset(
        {
            JobStatus.QUEUED,
            JobStatus.RUNNING,
            JobStatus.DONE,
            JobStatus.SKIPPED,
            JobStatus.UNAVAILABLE,
            JobStatus.ERROR,
            JobStatus.CANCELLED,
        }
    ),
    JobStatus.RUNNING: frozenset(
        {
            JobStatus.RUNNING,
            JobStatus.RETRYING,
            JobStatus.INDEXING,
            JobStatus.DONE,
            JobStatus.SKIPPED,
            JobStatus.UNAVAILABLE,
            JobStatus.ERROR,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.INDEXING: frozenset(
        {
            JobStatus.INDEXING,
            JobStatus.DONE,
            JobStatus.ERROR,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.RETRYING: frozenset(
        {
            JobStatus.RETRYING,
            JobStatus.INDEXING,
            JobStatus.DONE,
            JobStatus.SKIPPED,
            JobStatus.UNAVAILABLE,
            JobStatus.ERROR,
            JobStatus.CANCELLED,
            JobStatus.INTERRUPTED,
        }
    ),
    JobStatus.DONE: frozenset(),
    JobStatus.SKIPPED: frozenset(),
    JobStatus.UNAVAILABLE: frozenset(),
    JobStatus.ERROR: frozenset(),
    JobStatus.CANCELLED: frozenset(),
    JobStatus.INTERRUPTED: frozenset(),
}


def can_transition(from_status: JobStatus | str, to_status: JobStatus | str) -> bool:
    """Return True when *from_status* may legally move to *to_status*."""
    try:
        source = JobStatus(from_status)
        target = JobStatus(to_status)
    except ValueError:
        return False
    return target in JOB_STATUS_TRANSITIONS[source]


# Derive the canonical active/terminal sets from the transition table so the
# service and the SQL layer share one source of truth.
ACTIVE_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    status for status, targets in JOB_STATUS_TRANSITIONS.items() if targets
)
TERMINAL_JOB_STATUSES: frozenset[JobStatus] = frozenset(
    status for status, targets in JOB_STATUS_TRANSITIONS.items() if not targets
)
# Active jobs already claimed by a worker (as opposed to still queued).
IN_PROGRESS_JOB_STATUSES: frozenset[JobStatus] = ACTIVE_JOB_STATUSES - {JobStatus.QUEUED}


def _status_sql_literal(statuses: frozenset[JobStatus]) -> str:
    ordered = [status.value for status in JobStatus if status in statuses]
    return "(" + ", ".join(f"'{value}'" for value in ordered) + ")"


def _status_sql_values(statuses: frozenset[JobStatus]) -> tuple[str, ...]:
    return tuple(status.value for status in JobStatus if status in statuses)


ACTIVE_JOB_STATUS_SQL: str = _status_sql_literal(ACTIVE_JOB_STATUSES)
IN_PROGRESS_JOB_STATUS_SQL: str = _status_sql_literal(IN_PROGRESS_JOB_STATUSES)
ACTIVE_JOB_STATUS_VALUES: tuple[str, ...] = _status_sql_values(ACTIVE_JOB_STATUSES)
IN_PROGRESS_JOB_STATUS_VALUES: tuple[str, ...] = _status_sql_values(IN_PROGRESS_JOB_STATUSES)

# Cancellation rule: once an upgrade job reaches INDEXING it has already
# replaced the library file and cannot be cancelled (see _execute_upgrade_job).
IRREVOCABLE_UPGRADE_STATUS: JobStatus = JobStatus.INDEXING
CANCELLABLE_JOB_STATUS_SQL: str = (
    f"NOT (kind = '{JobKind.UPGRADE.value}' "
    f"AND status = '{IRREVOCABLE_UPGRADE_STATUS.value}')"
)


def is_irrevocable_upgrade_indexing(
    kind: JobKind | str | None, status: JobStatus | str | None
) -> bool:
    """True for the one active state that cancellation must never touch."""
    try:
        return (
            JobKind(kind) is JobKind.UPGRADE
            and JobStatus(status) is IRREVOCABLE_UPGRADE_STATUS
        )
    except ValueError:
        return False
