# Known test failures

Test behavior that differs on a clean checkout. Check here before treating a failure as a regression.

## Environment prerequisites

Tests that shell out to `ffmpeg`/`ffprobe` to synthesize audio skip with `ffmpeg not installed` (or `ffmpeg/ffprobe not installed`) when either binary is missing from `PATH`. Those tests live in `test_duplicates.py`, `test_flac_container.py`, `test_hires_flac_quality.py`, `test_lossy_quality_label.py`, and `test_scan_new_downloads.py`. CI installs ffmpeg, so they run there; locally, install it (`brew install ffmpeg`, `apt-get install ffmpeg`) to exercise them.

## macOS: NFC/NFD filenames on the default filesystem

Some Unicode-path tests simulate an NFC/NFD hardlink pair (`Alizée` composed vs decomposed). On APFS both spellings name one directory entry, so the second `os.link` raises `FileExistsError` even though the strings differ. The tests now treat that `EEXIST` as the filesystem mapping both spellings to one entry, and verify via `os.stat` that both paths resolve to the same inode and device. They do not create distinct directory entries on APFS; that is the intended simulation on this filesystem. These tests pass on APFS; no action needed.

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
