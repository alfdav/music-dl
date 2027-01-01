"""Shared imports for library_db mixins."""

from __future__ import annotations

import datetime
import pathlib
import sqlite3
import time

from tidal_dl.helper.library_db.utils import (
    ALBUM_ORDER_CASE_SQL,
    ARTIST_ORDER_CASE_SQL,
    DOWNLOAD_JOB_FIELDS,
    SCANNED_ROW_COLUMNS,
    TITLE_ORDER_CASE_SQL,
    _album_track_key,
    _album_track_preference,
    _is_sqlite_corruption,
    _quarantine_corrupt_db,
    canonical_library_path,
    fold_search_text,
    library_path_forms,
    library_path_lookup_keys,
    sqlite_int64,
)

__all__ = [
    "ALBUM_ORDER_CASE_SQL",
    "ARTIST_ORDER_CASE_SQL",
    "DOWNLOAD_JOB_FIELDS",
    "SCANNED_ROW_COLUMNS",
    "TITLE_ORDER_CASE_SQL",
    "_album_track_key",
    "_album_track_preference",
    "_is_sqlite_corruption",
    "_quarantine_corrupt_db",
    "canonical_library_path",
    "datetime",
    "fold_search_text",
    "library_path_forms",
    "library_path_lookup_keys",
    "pathlib",
    "sqlite3",
    "sqlite_int64",
    "time",
]
