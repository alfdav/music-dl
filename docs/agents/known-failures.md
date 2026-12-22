# Known test failures

Tests that fail on a clean checkout. Check here before treating a failure as a regression.

## Environment prerequisites

Tests that shell out to `ffmpeg`/`ffprobe` to synthesize audio skip with `ffmpeg not installed` (or `ffmpeg/ffprobe not installed`) when either binary is missing from `PATH`. Those tests live in `test_duplicates.py`, `test_flac_container.py`, `test_hires_flac_quality.py`, `test_lossy_quality_label.py`, and `test_scan_new_downloads.py`. CI installs ffmpeg, so they run there; locally, install it (`brew install ffmpeg`, `apt-get install ffmpeg`) to exercise them.

## macOS: NFC/NFD filenames collide on the default filesystem

Six tests write two files whose names differ only in Unicode normalization (`Alizée` composed vs decomposed). APFS treats both spellings as one file, so the second link raises:

```text
FileExistsError: [Errno 17] File exists: ".../Alizée/..." -> ".../Alize\u0301e/..."
```

- `tests/test_library_path_reconcile.py::TestUnicodePathIdentity::test_nfc_row_and_nfd_walk_are_not_a_move`
- `tests/test_library_unicode_paths.py::TestCollapseExistingTwins::test_same_inode_nfc_nfd_pair_collapses_without_rewriting_disk`
- `tests/test_library_unicode_paths.py::TestCollapseExistingTwins::test_trusted_path_accepts_nfd_after_collapse`
- `tests/test_library_unicode_paths.py::TestScanDoesNotCreateTwins::test_scan_indexes_hardlinked_nfc_nfd_pair_once`
- `tests/test_library_unicode_paths.py::TestScanDoesNotCreateTwins::test_scan_does_not_readd_nfd_when_nfc_already_known`
- `tests/test_library_unicode_paths.py::TestScanDoesNotCreateTwins::test_scan_collapses_leftover_sqlite_twins`

They pass on case-sensitive filesystems, which is what CI runs.

## Prove a failure is pre-existing

Baseline against a pristine checkout instead of reasoning about it:

```shell
git worktree add --detach /tmp/head master
cd /tmp/head/tidaldl-py
/path/to/venv/bin/python -c "import tidal_dl; print(tidal_dl.__file__)"   # must point into /tmp/head
/path/to/venv/bin/python -m pytest tests/<file>.py::<test>
git worktree remove /tmp/head --force
```

The `import tidal_dl` check matters: an editable install resolves back to the working tree, so a run that skips it proves nothing.
