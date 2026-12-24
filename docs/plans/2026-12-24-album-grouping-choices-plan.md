# Keep Album Grouping Choices When Folders Change Plan

**Date:** 2026-12-24
**Status:** Implemented on `feat/explicit-state-machines`, uncommitted as of 2026-12-24. Not yet committed, pushed, or released. Rebased onto origin/master (PR 273 included).
**Scope:** Library database, Release gallery, backend guide, and tests, all under `tidaldl-py/`.

---

## The problem

When you pick **Group together** or **Keep separate** for two albums, music-dl should remember it. In 1.8.2 there are two ways the choice goes wrong:

1. **Folder rename or move (more common).** The choice is lost and the pair returns to its automatic result. Reproduced on the merged 1.8.2 code: a grouped pair splits again after one album's folder is renamed. From reading the code, 1.8.1 did not do this, because it ignored folders.
2. **Old choice returns (rare).** Bugbot reported this on [PR 273](https://github.com/alfdav/music-dl/pull/273#discussion_r5049223457). Four things must happen in order: the tags change, you choose again, the tags return to exactly their old state, and the folder is renamed. The choice from 1.8.1 then replaces the newer one.

Both affect only how album cards are shown. Audio files and tags are not touched. Choosing again corrects the cards.

## The cause

A choice is stored under a fingerprint of each album. Since 1.8.2 the fingerprint includes the folder, so a new folder means a new fingerprint and the saved choice no longer matches. The stored row does not say which albums it was about, so it cannot be matched any other way.

## The fix

1. **Store what the choice was about.** Save the two album titles and the time with each new choice. This is an additive database change, schema 16 to 17.
2. **Fall back to titles.** When a pair has no choice under its current fingerprint, use the newest choice saved for the same two titles. Use a choice from 1.8.1 only when there is no newer one.
3. **Do not guess when a title spans several folders.** A new choice was made for one specific folder, so do not carry it over in that case. An old **Keep separate** from 1.8.1 still applies to every folder, because 1.8.1 treated them as one album.
4. **Remove the clearing code added in PR 273.** Step 2 replaces it.

## File map

- `tidaldl-py/tidal_dl/helper/library_db/core.py`: the schema 17 migration.
- `tidaldl-py/tidal_dl/helper/library_db/scanned.py`: save the titles and time in `set_grouping_decision`, and remove `clear_grouping_decision`.
- `tidaldl-py/tidal_dl/helper/release_gallery.py`: the title lookup in `_build_cards`, and the simpler `decide`.
- `tidaldl-py/docs/backend-guide.md`: the new schema version and columns.

## Tests

- [x] Rename a folder after each kind of choice. The choice stays.
- [x] Run Bugbot's exact four-step sequence. The newer choice wins.
- [x] Split a title across two folders. A new choice is not carried over, and an old **Keep separate** is.
- [x] Upgrade a library from 1.8.1 and one from 1.8.2. Choices, favorites and play counts survive.
- [ ] Run the full suite, plus trial builds for Linux, macOS and Windows.

## What this will not fix

- If you change an album's title tag, you have to choose again. 1.8.1 worked the same way.
- Choices already saved in 1.8.2 have no stored titles. The migration can fill them in only where the fingerprint still matches the current library. If the folder was renamed before the upgrade, that choice stays lost.

## Order of work

- [x] Write the failing tests for both cases.
- [x] Add the migration and store the titles.
- [x] Add the title lookup and remove the clearing code.
- [ ] Open one pull request with only this change, and release it in the next patch version.

## Implementation notes

- Files changed: `tidaldl-py/tidal_dl/helper/library_db/core.py` (schema 17, migration backfill), `tidaldl-py/tidal_dl/helper/library_db/scanned.py` (removed `clear_grouping_decision`; `set_grouping_decision` stores titles and `decided_at`), `tidaldl-py/tidal_dl/helper/release_gallery.py` (`_title_pair_decisions` fallback, `decide`), `tidaldl-py/docs/backend-guide.md`, tests (`test_library_db.py`, `test_release_gallery_decisions.py`), and anchor updates in `tests/test_agent_rules_static.py` and `scripts/audit_agent_text.py`.
- Design decisions beyond the plan: added a `decided_at` column. Legacy 1.8.1 rows are identified by signature pair matching `folderless_signatures` (not by NULL `decided_at`), so migrated 1.8.2 v3 rows stay folder-specific. Newest non-null `decided_at` wins; untimed rows are used only when no timed row exists, with `evaluated_at` as tie-break.
- Verification: focused run 148 passed; full suite 1925 passed, 1 skipped; independent review PASS.
- Known limits: legacy detection relies on v1 signature stability. Untimed migrated row ordering uses `evaluated_at`. Title-pair match is exact string, no case folding.
