"""Key-value library metadata."""

from tidal_dl.helper.library_db._common import *


class MetaMixin:
    def get_meta(self, key: str) -> str | None:
        """Read a value from the library_meta table."""
        assert self._conn
        row = self._conn.execute(
            "SELECT value FROM library_meta WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None

    def get_metas(self, keys: tuple[str, ...] | list[str]) -> dict[str, str]:
        """Read several library_meta values; missing keys are absent."""
        assert self._conn
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        return {
            row["key"]: row["value"]
            for row in self._conn.execute(
                f"SELECT key, value FROM library_meta WHERE key IN ({placeholders})",
                tuple(keys),
            )
        }

    def set_meta(self, key: str, value: str) -> None:
        """Write a value to the library_meta table."""
        assert self._conn
        self._conn.execute(
            "INSERT OR REPLACE INTO library_meta (key, value) VALUES (?, ?)",
            (key, value),
        )
