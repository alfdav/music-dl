"""Download history and job queue."""

from tidal_dl.helper.library_db._common import *

_ACTIVE_JOB_STATUSES = ("running", "indexing", "retrying", "paused")
_FAILED_JOB_STATUSES = ("error", "unavailable", "interrupted")
_TRACKED_JOB_STATUSES = ("queued", *_ACTIVE_JOB_STATUSES)


def read_download_queue_diagnostics(
    conn,
    *,
    failed_since: float | None = None,
) -> dict:
    """Aggregate queue evidence for diagnostics using narrow indexed reads.

    Every statement filters on ``status`` so SQLite uses
    ``idx_download_jobs_status_created`` instead of scanning job history.
    Returns counts and timestamps only; never job payloads.
    """
    placeholders = ", ".join("?" for _ in _TRACKED_JOB_STATUSES)
    counts = {
        row["status"]: int(row["count"])
        for row in conn.execute(
            f"""SELECT status, COUNT(*) AS count FROM download_jobs
                WHERE status IN ({placeholders}) GROUP BY status""",
            _TRACKED_JOB_STATUSES,
        )
    }
    oldest_queued = conn.execute(
        "SELECT MIN(created_at) FROM download_jobs WHERE status = 'queued'"
    ).fetchone()[0]
    active_placeholders = ", ".join("?" for _ in _ACTIVE_JOB_STATUSES)
    oldest_active = conn.execute(
        f"""SELECT MIN(started_at) FROM download_jobs
            WHERE status IN ({active_placeholders})""",
        _ACTIVE_JOB_STATUSES,
    ).fetchone()[0]
    failure_counts: dict[str, int] = {}
    last_failure_at = None
    if failed_since is not None:
        failed_placeholders = ", ".join("?" for _ in _FAILED_JOB_STATUSES)
        for row in conn.execute(
            f"""SELECT status, COUNT(*) AS count, MAX(finished_at) AS last_failure
                FROM download_jobs
                WHERE status IN ({failed_placeholders}) AND finished_at >= ?
                GROUP BY status""",
            (*_FAILED_JOB_STATUSES, failed_since),
        ):
            failure_counts[row["status"]] = int(row["count"] or 0)
            if row["last_failure"] is not None and (
                last_failure_at is None or row["last_failure"] > last_failure_at
            ):
                last_failure_at = row["last_failure"]
    return {
        "queued": counts.get("queued", 0),
        "running": counts.get("running", 0),
        "indexing": counts.get("indexing", 0),
        "retrying": counts.get("retrying", 0),
        "paused_jobs": counts.get("paused", 0),
        "oldest_queued_at": oldest_queued,
        "oldest_active_at": oldest_active,
        "failed_last_24h": failure_counts.get("error", 0),
        "unavailable_last_24h": failure_counts.get("unavailable", 0),
        "interrupted_last_24h": failure_counts.get("interrupted", 0),
        "last_failure_at": last_failure_at,
    }


class DownloadsMixin:
    def record_download(
        self,
        *,
        track_id: int,
        name: str,
        artist: str | None = None,
        album: str | None = None,
        status: str,
        error: str | None = None,
        started_at: float | None = None,
        finished_at: float | None = None,
        cover_url: str | None = None,
        quality: str | None = None,
        ) -> None:
        """Record a download completion (success or failure)."""
        assert self._conn
        self._conn.execute(
            """INSERT INTO download_history (track_id, name, artist, album, status, error, started_at, finished_at, cover_url, quality)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (track_id, name, artist, album, status, error, started_at, finished_at, cover_url, quality),
        )

    def download_history(self, limit: int = 50) -> list[dict]:
        """Return recent download history."""
        assert self._conn
        rows = self._conn.execute(
            "SELECT * FROM download_history ORDER BY finished_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def latest_job_row(self, track_id: int) -> dict | None:
        """Most recent download job row for a track, whatever its status."""
        assert self._conn
        row = self._conn.execute(
            """SELECT * FROM download_jobs
               WHERE track_id = ?
               ORDER BY created_at DESC, id DESC
               LIMIT 1""",
            (track_id,),
        ).fetchone()
        return dict(row) if row else None

    def latest_history_row(self, track_id: int) -> dict | None:
        """Most recent completed-history row for a track."""
        assert self._conn
        row = self._conn.execute(
            """SELECT track_id, name, artist, status, error, started_at, finished_at
               FROM download_history
               WHERE track_id = ?
               ORDER BY finished_at DESC, id DESC
               LIMIT 1""",
            (track_id,),
        ).fetchone()
        return dict(row) if row else None

    def new_path_for_finished_job(self, track_id: int, finished_at: float) -> str | None:
        """Path a finished job wrote for a track, if the job recorded one."""
        assert self._conn
        row = self._conn.execute(
            """SELECT new_path FROM download_jobs
               WHERE track_id = ? AND new_path IS NOT NULL
                 AND finished_at = ?
               ORDER BY id DESC
               LIMIT 1""",
            (track_id, finished_at),
        ).fetchone()
        return row["new_path"] if row and row["new_path"] else None

    def clear_download_history(self, status: str | None = None) -> int:
        """Delete download history entries. If status is given, only delete that status."""
        assert self._conn
        with self.write_transaction():
            if status == "error":
                cur = self._conn.execute(
                    "DELETE FROM download_history WHERE status IN ('error', 'unavailable')"
                )
            elif status:
                cur = self._conn.execute("DELETE FROM download_history WHERE status = ?", (status,))
            else:
                cur = self._conn.execute("DELETE FROM download_history")
            return cur.rowcount

    def create_download_job_if_not_active(
        self,
        *,
        kind: str,
        track_id: int,
        name: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        cover_url: str | None = None,
        quality: str | None = None,
        old_path: str | None = None,
        metadata_json: str | None = None,
        ) -> int | None:
        """Create a queued job unless the track already has active work."""
        assert self._conn
        now = time.time()
        with self.write_transaction(immediate=True):
            active = self._conn.execute(
                """SELECT 1 FROM download_jobs
                   WHERE track_id = ?
                     AND status IN ('queued', 'running', 'indexing', 'retrying', 'paused')
                   LIMIT 1""",
                (track_id,),
            ).fetchone()
            if active:
                return None

            cur = self._conn.execute(
                """INSERT INTO download_jobs
                   (kind, status, track_id, name, artist, album, cover_url,
                    quality, old_path, metadata_json, created_at)
                   VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    kind,
                    track_id,
                    name,
                    artist,
                    album,
                    cover_url,
                    quality,
                    old_path,
                    metadata_json,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def get_download_job(self, job_id: int | None) -> dict | None:
        """Return a download job by ID."""
        if job_id is None:
            return None
        assert self._conn
        row = self._conn.execute(
            "SELECT * FROM download_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        return dict(row) if row else None

    def update_download_job(self, job_id: int, **fields) -> None:
        """Update allowed fields on one download job."""
        assert self._conn
        if not fields:
            return
        unknown = set(fields) - DOWNLOAD_JOB_FIELDS
        if unknown:
            raise ValueError(f"Unknown download job fields: {sorted(unknown)}")
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.write_transaction():
            self._conn.execute(
                f"UPDATE download_jobs SET {assignments} WHERE id = ?",
                (*fields.values(), job_id),
            )

    def update_download_job_if_active(self, job_id: int, **fields) -> bool:
        """Conditionally update one job only while it remains in an active state."""
        assert self._conn
        if not fields:
            return False
        unknown = set(fields) - DOWNLOAD_JOB_FIELDS
        if unknown:
            raise ValueError(f"Unknown download job fields: {sorted(unknown)}")
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.write_transaction(immediate=True):
            cur = self._conn.execute(
                f"""UPDATE download_jobs
                    SET {assignments}
                    WHERE id = ?
                      AND status IN ('queued', 'running', 'indexing', 'retrying', 'paused')""",
                (*fields.values(), job_id),
            )
            return cur.rowcount == 1

    def complete_download_job(
        self,
        *,
        job_id: int,
        job_status: str,
        history_status: str,
        track_id: int,
        name: str,
        artist: str | None = None,
        album: str | None = None,
        error: str | None = None,
        started_at: float | None = None,
        finished_at: float | None = None,
        cover_url: str | None = None,
        quality: str | None = None,
        new_path: str | None = None,
        progress: float = 100.0,
    ) -> bool:
        """Atomically transition an active job to terminal status and insert history.

        Returns False without modifying history if the job was already cancelled
        or finalized before this transaction acquired the write lock.
        """
        assert self._conn
        actual_finished = time.time() if finished_at is None else finished_at
        with self.write_transaction(immediate=True):
            cur = self._conn.execute(
                """UPDATE download_jobs
                   SET status = ?,
                       progress = ?,
                       quality = COALESCE(?, quality),
                       new_path = COALESCE(?, new_path),
                       error = ?,
                       finished_at = ?
                   WHERE id = ?
                     AND status IN ('queued', 'running', 'indexing', 'retrying', 'paused')""",
                (
                    job_status,
                    progress,
                    quality,
                    new_path,
                    error,
                    actual_finished,
                    job_id,
                ),
            )
            if cur.rowcount != 1:
                return False

            self.record_download(
                track_id=track_id,
                name=name,
                artist=artist,
                album=album,
                status=history_status,
                error=error,
                started_at=started_at,
                finished_at=actual_finished,
                cover_url=cover_url,
                quality=quality,
            )
            return True

    def claim_next_download_job(self, *, kind: str | None = None) -> dict | None:
        """Atomically claim the oldest queued job."""
        assert self._conn
        now = time.time()
        where = "status = 'queued'"
        params: list = []
        if kind is not None:
            where += " AND kind = ?"
            params.append(kind)
        with self.write_transaction(immediate=True):
            row = self._conn.execute(
                f"""SELECT id FROM download_jobs
                   WHERE {where}
                   ORDER BY created_at, id
                   LIMIT 1""",
                params,
            ).fetchone()
            if not row:
                return None

            job_id = row["id"]
            cur = self._conn.execute(
                """UPDATE download_jobs
                   SET status = 'running', started_at = COALESCE(started_at, ?)
                   WHERE id = ? AND status = 'queued'""",
                (now, job_id),
            )
            if cur.rowcount != 1:
                self._conn.rollback()
                return None

            claimed = self._conn.execute(
                "SELECT * FROM download_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            return dict(claimed) if claimed else None

    def recover_download_jobs(self) -> int:
        """Mark jobs that were active during shutdown as interrupted."""
        assert self._conn
        now = time.time()
        with self.write_transaction():
            cur = self._conn.execute(
                """UPDATE download_jobs
                   SET status = 'interrupted', finished_at = COALESCE(finished_at, ?)
                   WHERE status IN ('running', 'indexing', 'retrying', 'paused')""",
                (now,),
            )
            return int(cur.rowcount)

    def has_active_download_job(self, track_id: int) -> bool:
        """Return True if a track has active queued/running work."""
        assert self._conn
        row = self._conn.execute(
            """SELECT 1 FROM download_jobs
               WHERE track_id = ?
                 AND status IN ('queued', 'running', 'indexing', 'retrying', 'paused')
               LIMIT 1""",
            (track_id,),
        ).fetchone()
        return row is not None

    def active_download_job_count(self) -> int:
        """Return count of queued or in-progress jobs."""
        assert self._conn
        row = self._conn.execute(
            """SELECT COUNT(*) FROM download_jobs
               WHERE status IN ('queued', 'running', 'indexing', 'retrying', 'paused')"""
        ).fetchone()
        return int(row[0])

    def cancel_queued_download_jobs(self, track_ids: list[int]) -> int:
        """Cancel queued jobs for specific track IDs."""
        cancelled_queued, _ = self.cancel_track_ids_returning_targets(track_ids)
        return len(cancelled_queued)

    def find_cancellable_job_targets(
        self,
        track_ids: list[int],
        *,
        busy_timeout_ms: int = 100,
    ) -> list[tuple[int, int]]:
        """Return eligible ``(job_id, track_id)`` targets via a short WAL read query."""
        assert self._conn
        if not track_ids:
            return []
        unique_ids = list(dict.fromkeys(int(track_id) for track_id in track_ids))
        placeholders = ",".join("?" for _ in unique_ids)
        self._conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        try:
            rows = self._conn.execute(
                f"""SELECT id, track_id FROM download_jobs
                    WHERE track_id IN ({placeholders})
                      AND status IN ('queued', 'running', 'indexing', 'retrying', 'paused')
                      AND NOT (kind = 'upgrade' AND status = 'indexing')
                    ORDER BY id""",
                tuple(unique_ids),
            ).fetchall()
            return [(int(row["id"]), int(row["track_id"])) for row in rows]
        finally:
            self._conn.execute("PRAGMA busy_timeout=5000")

    def cancel_job_ids_returning_targets(
        self, job_ids: list[int]
    ) -> tuple[list[tuple[int, int, str, str]], list[tuple[int, int]]]:
        """Cancel queued jobs among *job_ids* and report cancelled-queued vs in-flight targets."""
        assert self._conn
        if not job_ids:
            return [], []
        unique_ids = list(dict.fromkeys(int(job_id) for job_id in job_ids))
        placeholders = ",".join("?" for _ in unique_ids)
        now = time.time()
        with self.write_transaction(immediate=True):
            queued_rows = self._conn.execute(
                f"""SELECT id, track_id, kind, name FROM download_jobs
                    WHERE status = 'queued' AND id IN ({placeholders})
                    ORDER BY id""",
                tuple(unique_ids),
            ).fetchall()
            cancelled_queued = [
                (
                    int(r["id"]),
                    int(r["track_id"]),
                    str(r["kind"] or "download"),
                    str(r["name"] or f"Track {r['track_id']}"),
                )
                for r in queued_rows
            ]
            if cancelled_queued:
                queued_ids = [item[0] for item in cancelled_queued]
                queued_placeholders = ",".join("?" for _ in queued_ids)
                self._conn.execute(
                    f"""UPDATE download_jobs
                        SET status = 'cancelled', finished_at = ?
                        WHERE status = 'queued' AND id IN ({queued_placeholders})""",
                    (now, *queued_ids),
                )
            active_rows = self._conn.execute(
                f"""SELECT id, track_id FROM download_jobs
                    WHERE status IN ('running', 'indexing', 'retrying', 'paused')
                      AND NOT (kind = 'upgrade' AND status = 'indexing')
                      AND id IN ({placeholders})
                    ORDER BY id""",
                tuple(unique_ids),
            ).fetchall()
            in_flight_active = [(int(r["id"]), int(r["track_id"])) for r in active_rows]
            return cancelled_queued, in_flight_active

    def cancel_track_ids_returning_targets(self, track_ids: list[int]) -> tuple[list[int], list[int]]:
        """Cancel queued jobs for *track_ids* and report cancelled-queued vs in-flight IDs."""
        assert self._conn
        if not track_ids:
            return [], []
        unique_ids = list(dict.fromkeys(int(track_id) for track_id in track_ids))
        placeholders = ",".join("?" for _ in unique_ids)
        now = time.time()
        with self.write_transaction(immediate=True):
            queued_rows = self._conn.execute(
                f"""SELECT DISTINCT track_id FROM download_jobs
                    WHERE status = 'queued' AND track_id IN ({placeholders})""",
                tuple(unique_ids),
            ).fetchall()
            cancelled_queued = [int(r["track_id"]) for r in queued_rows]
            if cancelled_queued:
                self._conn.execute(
                    f"""UPDATE download_jobs
                        SET status = 'cancelled', finished_at = ?
                        WHERE status = 'queued' AND track_id IN ({placeholders})""",
                    (now, *unique_ids),
                )
            active_rows = self._conn.execute(
                f"""SELECT DISTINCT track_id FROM download_jobs
                    WHERE status IN ('running', 'indexing', 'retrying', 'paused')
                      AND NOT (kind = 'upgrade' AND status = 'indexing')
                      AND track_id IN ({placeholders})""",
                tuple(unique_ids),
            ).fetchall()
            in_flight_active = [int(r["track_id"]) for r in active_rows]
            return cancelled_queued, in_flight_active

    def max_download_job_id(self, *, busy_timeout_ms: int = 100) -> int:
        """Return highest job primary key via a short WAL read (0 when empty)."""
        assert self._conn
        self._conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        try:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id FROM download_jobs"
            ).fetchone()
            return int(row["max_id"]) if row else 0
        finally:
            self._conn.execute("PRAGMA busy_timeout=5000")

    def cancel_all_queued_download_jobs(self, *, max_job_id: int | None = None) -> int:
        """Cancel every cancellable unfinished job (optionally capped at *max_job_id*)."""
        assert self._conn
        now = time.time()
        with self.write_transaction(immediate=True):
            if max_job_id is not None:
                cur = self._conn.execute(
                    """UPDATE download_jobs
                       SET status = 'cancelled', finished_at = ?
                       WHERE id <= ?
                         AND status IN ('queued', 'running', 'indexing', 'retrying', 'paused')
                         AND NOT (kind = 'upgrade' AND status = 'indexing')""",
                    (now, int(max_job_id)),
                )
            else:
                cur = self._conn.execute(
                    """UPDATE download_jobs
                       SET status = 'cancelled', finished_at = ?
                       WHERE status IN ('queued', 'running', 'indexing', 'retrying', 'paused')
                         AND NOT (kind = 'upgrade' AND status = 'indexing')""",
                    (now,),
                )
            return int(cur.rowcount)

    def download_queue_diagnostics(self, *, failed_since: float | None = None) -> dict:
        """Queue evidence for diagnostics; see :func:`read_download_queue_diagnostics`."""
        assert self._conn
        return read_download_queue_diagnostics(self._conn, failed_since=failed_since)

    def download_jobs_snapshot(self) -> dict:
        """Return current running jobs and queued count for API snapshots."""
        assert self._conn
        rows = self._conn.execute(
            """SELECT * FROM download_jobs
               WHERE status IN ('running', 'indexing', 'retrying', 'paused')
               ORDER BY created_at, id"""
        ).fetchall()
        queued = self._conn.execute(
            "SELECT COUNT(*) FROM download_jobs WHERE status = 'queued'"
        ).fetchone()[0]
        return {
            "active": [dict(row) for row in rows],
            "queued_count": int(queued),
        }
