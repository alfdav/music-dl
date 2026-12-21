"""Guard the ``LibraryDB`` connection seam.

``LibraryDB`` owns the SQLite connection. Everything that needs rows or writes
asks it a question; reaching for ``._conn`` or ``._path`` from outside
``helper/library_db/`` puts schema and transaction knowledge back into feature
modules, which is exactly what the query mixins exist to prevent.
"""

from __future__ import annotations

import re
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "tidal_dl"
SEAM_DIR = PACKAGE_ROOT / "helper" / "library_db"

# Owns its own connection to a different SQLite file (the playlist-sync ledger).
ALLOWED_PATHS = frozenset(
    {
        PACKAGE_ROOT / "playlist_sync" / "ledger.py",
    }
)

PRIVATE_ATTRIBUTE = re.compile(r"\._(?:conn|path)\b")


def _python_files() -> list[Path]:
    return sorted(path for path in PACKAGE_ROOT.rglob("*.py") if path.is_file())


def test_private_connection_access_stays_inside_library_db():
    offenders: list[str] = []
    for path in _python_files():
        if SEAM_DIR in path.parents or path in ALLOWED_PATHS:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), start=1):
            if PRIVATE_ATTRIBUTE.search(line):
                shown = path.relative_to(PACKAGE_ROOT.parent).as_posix()
                offenders.append(f"{shown}:{number}: {line.strip()}")

    assert not offenders, (
        "LibraryDB's connection is private to helper/library_db/. Ask LibraryDB "
        "for the data instead of reaching through ._conn or ._path:\n"
        + "\n".join(offenders)
    )


def test_library_db_publishes_the_path_accessor():
    """Cache identity reads this instead of the private attribute."""
    from tidal_dl.helper.library_db import LibraryDB

    assert isinstance(LibraryDB.path, property)
