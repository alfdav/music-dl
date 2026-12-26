# UX Improvements Plan — music-dl Web/Desktop GUI

> Status: implemented — archived 2026-12-23. Helpers live in `api.js` / `player.js` / `views.js` and are covered by `tidaldl-py/tests/ux-helpers.test.js` and `tidaldl-py/tests/test_static_assets.py`. This file is historical reference only.

**Date:** 2026-12-11
**Scope:** Frontend (`tidaldl-py/tidal_dl/gui/static/`), design system documentation (`tidaldl-py/docs/design-system.md`), and frontend/static tests (`tidaldl-py/tests/`).
**Constraints:** Vanilla JS/CSS (no bundler), direct `<audio src="...">` playback (no Web Audio API), preserve sacred Home bento grid structure, SVG-only icons (no emoji), preserve all existing static/JS test contracts.

---

## Live Inspection Findings (1280×720)

1. **Sidebar overflow (175px clipped):** At `1280×720`, `.sidebar` height is `624px` (`720px - 96px` player bar) while content `scrollHeight` is `799px`, clipping Settings, Sync Library, Tidal connection status, Hi-Res badge, `? for shortcuts`, and version chip off-screen.
2. **Redundant 48px desktop topbar & broken mobile viewport (`≤ 768px`):** Desktop `.main-topbar` repeats the sidebar's `Report bug` link, while `≤ 768px` hides `.sidebar` and `.now-playing` completely and leaves `.lyrics-panel` offset at `left: 240px`.
3. **Unstyled DJAI link:** `"DJAI modules overview"` renders in default browser blue (`#0000EE`) on `#0f0e0d`.
4. **Home Listening Time `"0.0h"` insight & bar label truncation:** Sub-hour weekly daily averages round to `0.0h` directly beneath total listening hours; wide bar charts truncate artist names prematurely.
5. **Search input double focus ring:** Auto-focused `.search-input` receives both global `:focus-visible` outline and `.search-input:focus` border/glow shadow.
6. **Upgrades view inconsistencies:** Uses bold sans `section-title` instead of serif `view-title`, bare text buttons for `Clear Probe Cache` / `Upgrade`, and leaves a 100% progress bar visible after completion.
7. **Favorites view polish:** Redundant single-item breadcrumb `"Favorites"` above `<h1>Favorites</h1>`, `UNKNOWN` quality badge on local FLACs without a `quality` field, and `0:00` instead of `—` when duration is unknown.
8. **Library & Recently Played polish:** Library Artists shows `"1 artists · 8000 tracks"` on paginated slices, lacks `renderTrackHeader()`, and blends action pills with sort tabs. Recently Played uses mismatched mono filter pills and does not re-render when `_syncRecentFromServer()` resolves after navigation.
9. **Queue panel ergonomics:** Lacks track/duration summary, Clear Up Next action, Now Playing vs Up Next sections, auto-scroll to active item, drag/keyboard reordering, `Escape` dismissal, and touch/focus-visible remove buttons.
10. **Search/Library & Track row discoverability:** Missing clear (`×`) button and `Enter`/`Escape` input handling; track actions hidden behind right-click only; hardcoded macOS `"Open in Finder"` / `"Revealed in Finder"` copy.
11. **Downloads view alignment & recovery:** `.dl-active-header` / `.dl-history-header` stretch wider than `700px` `.dl-card` items; idle Pause/Cancel controls remain visible; active items lack `%` progress and per-track cancel; no "Retry Failed (N)" batch action; destructive history clears lack `inlineConfirm`.
12. **Player scrubber & accessibility:** Missing waveform hover timestamp tooltip; `#progress-bar` and `#vol-slider` lack `tabindex="0"`, keyboard arrow controls, and live `aria-valuenow`; missing `aria-current="page"`, `aria-pressed`, menu/dialog focus restoration, and SVG icon instead of `⬆` emoji in upgrade badge.

---

## Implementation Phases

### Phase 1 — Shell, Sidebar Fit (720p), Desktop Topbar & Mobile Viewport
- Tighten `.sidebar` vertical spacing and combine shortcuts hint + version chip into `.sidebar-meta-row` so total sidebar `scrollHeight <= 624px` at `720px` height.
- Hide `.main-topbar` on desktop (`> 768px`) while keeping `.bug-report-link-topbar` in `index.html`.
- Add `#mobile-nav-toggle` and `#sidebar-backdrop` for a slide-in off-canvas drawer on `≤ 768px`, compact visible `.now-playing` on mobile, and `.lyrics-panel { left: 0; }` on `≤ 768px`.

### Phase 2 — Live Visual Consistency & Copy Fixes
- Style `.djai-modules-docs` with `--accent`.
- Format sub-hour daily averages in `_listeningInsight` as minutes (`~Xm`) or omit when negligible; widen `.mini-bar-label` inside wide/hero tiles.
- Remove double outline on `.search-input:focus-visible`.
- Update Upgrades view to `view-title`, bordered button chrome, and hide progress bar when idle/complete.
- Remove single-item breadcrumb on Favorites, pass `format`/`codec` to avoid `UNKNOWN` on local FLACs, and show `—` for `duration <= 0`.
- Fix Library Artists header count/pluralization, add `renderTrackHeader()`, visually separate Library action pills, unify `.recent-filter-pill` with `.pill`, and re-render `#recent` after `_syncRecentFromServer()`.

### Phase 3 — Queue Panel Ergonomics & Reordering
- Add pure testable helpers `_moveQueueItem`, `_clearUpNext`, `_formatQueueMeta`.
- Add `.queue-meta` summary and `#queue-clear` button in `.queue-header`.
- Group queue items into **Played**, **Now Playing**, and **Up Next** sections; auto-scroll active item into view; add drag handle + HTML5 drag/drop + `Alt+ArrowUp`/`Alt+ArrowDown` reorder; apply `a11yClick`, focus/touch-visible remove buttons, `Escape` close with focus restore, and `aria-expanded` / `aria-hidden`.

### Phase 4 — Search, Library & Track Row Discoverability
- Add `_attachSearchClearButton` (`×` clear button) and `Enter`/`Escape` key handling to Search and Library inputs.
- Extract `_buildTrackContextMenuItems` and add an 11th column `.track-more-btn` (`•••`) on `.track` / `.track-header` (preserving `cols[8] === 84px`).
- Add platform-aware `_revealActionLabel` / `_revealedToastText` (`Finder` / `Explorer` / `Files`).

### Phase 5 — Downloads View Alignment, Batch Recovery & Safe Clearing
- Constrain `.dl-active-header`, `.dl-history-header`, `.dl-empty`, `.dl-empty-state` to `max-width: 700px`.
- Hide `#dl-queue-controls` when no downloads are active/queued.
- Add `%` progress text and per-track `.dl-item-cancel` (`POST /api/downloads/cancel` with `track_ids`).
- Add **Retry Failed (N)** button (`POST /api/download`) and `inlineConfirm` on history clear actions, disabling empty clear buttons.

### Phase 6 — Player Scrubber Preview, Accessibility & Design System Sync
- Add `.progress-hover-tip` hover timestamp on `#progress-bar`.
- Make `#progress-bar` and `#vol-slider` keyboard-operable (`tabindex="0"`, arrow/Home/End keys, live `aria-valuenow` / `aria-valuetext`).
- Add `aria-current="page"` on active `.nav-item`, `a11yClick` on `#shortcuts-hint`, `#nav-sync-library`, `#connection-tidal`, `.crumb-link`, and `aria-pressed` on player toggles/hearts.
- Add `role="menu"` / `role="menuitem"`, arrow navigation, and focus restoration to `showContextMenu`, `inlineConfirm`, and `toggleShortcutsHelp`.
- Replace `⬆` emoji in `_setPlaylistUpgradeBadge` with SVG `ICONS.arrowUp`.
- Sync `tidaldl-py/docs/design-system.md`.

---

## Verification Checklist
- `cd tidaldl-py && PYTHONNOUSERSITE=1 uv run --extra test python -m pytest tests/test_static_assets.py tests/test_gui_lyrics_frontend.py tests/test_gui_context_menu_icons.py tests/test_gui_api.py tests/test_downloads.py tests/test_public_branding.py -q`
- `cd tidaldl-py && bun test tests/player-decisions.test.js tests/lyrics-sync.test.js tests/shortcut-strip.test.js tests/playlist-known-count.test.js tests/ux-helpers.test.js`
- `uv run --project tidaldl-py ruff check --no-fix --select E9,F63,F7,F82 tidaldl-py/tidal_dl tidaldl-py/tests scripts tests`
- Live browser verification at `1280×720` and `640×800`.
