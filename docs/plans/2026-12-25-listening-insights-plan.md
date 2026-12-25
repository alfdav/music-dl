# Listening Insights Plan — a fan of cards that tells you something about you

**Date:** 2026-12-25
**Status:** direction agreed with David; not started
**Goal:** Turn the Home insight fan from 11 cards of totals into five cards, each telling the user one thing about their own listening that they did not already know. Every card ends with a way to play music.
**Scope:** play tracking (`tidaldl-py/tidal_dl/gui/static/player.js`, `tidaldl-py/tidal_dl/gui/api/home.py`), stats (`tidaldl-py/tidal_dl/helper/library_db/`), the fan (`tidaldl-py/tidal_dl/gui/static/views.js`, `style.css`), tests, and `tidaldl-py/docs/design-system.md`.
**Constraints:** no new dependencies; vanilla JS and CSS; the Home bento grid does not change; play history never leaves the machine.

---

## What David decided

- Keep the illusion of a fan of cards.
- Lead with insights that are not obvious. Totals (hours, plays) are fine as supporting detail.
- Cards should reflect the listener and pull them back into the app.
- The mockup below is the look. Mockup, with example data: `docs/plans/2026-12-25-listening-insights-mockup.png`.

David is the owner and the tester. Part of the stored history is testing, so it must be possible to leave old plays out.

## What is wrong today (checked 2026-12-25)

1. **A play can be lost.** `_logPlayEvent` in `player.js` uses a bare `fetch(...).catch(() => {})`. If the backend is down, or rejects the request, the play is gone. It also skips the 403 retry that `api()` has.
2. **The wrong song can be logged.** The `ended` handler logs `state.queue[state.queueIndex]`, not `_playCountTrack`. `feelingLucky()` and the On Repeat tile call `playTrack()` without changing the queue, so for them the two can differ.
3. **Tidal streams have no title.** `play_events` stores `path, artist, genre, duration, played_at`. A streamed play has no path, so its song and album are unknown.
4. **Top artists undercount.** The queries in `home_stats` and `_windowed_stats` join `play_events` to `scanned`, which drops Tidal streams and plays whose file is gone. The shown count can be well below the recorded count.
5. **Hours run high.** A play counts the full track length after 30 seconds. Capping each play at the gap before the next one gives a closer figure.
6. **The fan ignores which tile was clicked.** It always opens on "Total plays".
7. **Left and right arrow keys seek the song** by 10 seconds while the fan is open.
8. **Side cards show clipped text, and the arrows sit on top of cards.**

Failures leave no trace, so past losses cannot be counted.

Rows for an artist named "Test" (`/tmp/test_dedup.flac`) came from the test suite writing to the real database. `tests/conftest.py` now isolates it.

---

## Phase 1 — Never lose a play, and know which song it was

- [ ] Add nullable columns to `play_events` in `library_db/core.py`: `play_key TEXT`, `title TEXT`, `album TEXT`, `tidal_id INTEGER`. Add a unique index on `play_key`.
- [ ] Backfill `title` and `album` once from `scanned`, matching on `path`. Leave the rest NULL.
- [ ] The player creates a `play_key` per playback (`crypto.randomUUID()`) and sends it with title, album, Tidal id and `played_at`.
- [ ] `POST /api/home/play` stores the same `play_key` only once. Keep the 60-second rule only for requests with no `play_key`.
- [ ] If the request fails, keep the play in `localStorage` and send it again on the next play or app start. Cap the list at 500. Use the same 403 retry as `api()`.
- [ ] The `ended` handler logs `_playCountTrack`.

## Phase 2 — Record what was really heard

- [ ] Add `heard_seconds INTEGER`, `source TEXT` and `shuffled INTEGER` to `play_events`.
- [ ] When a track ends, changes, or the page closes, send the same `play_key` again with `heard_seconds`. The server updates that row. Read the time from `audio.played` before `src` changes. Use `keepalive: true` on page close.
- [ ] `source` is the view the queue was built from: `library`, `album`, `artist`, `playlist`, `search`, `recent`, `favorites`, `lucky`, `insight`, `other`.
- [ ] New table `skip_events (id, path, tidal_id, artist, title, heard_seconds, source, skipped_at)`. A skip is the user moving on before 30 seconds. A playback error is not a skip.
- [ ] Skips stay out of `play_events`, so every existing play count stays correct.

## Phase 3 — Correct the numbers, and allow a fresh start

- [ ] Top artist, top artists and this-week artists count from `play_events` alone. Use `scanned` only for covers, track counts and album counts.
- [ ] Most replayed and top album use the stored title and album when the file is gone or was streamed.
- [ ] Hours per play: `heard_seconds` when present, else the smaller of the track length and the gap before the next play. Use the same rule for `weekly_activity`.
- [ ] New setting **Count listening since** (a date, empty by default), stored in `library_meta` as `insights_since`. All listening stats ignore earlier plays. Nothing is deleted, and clearing the date brings them back.

## Phase 4 — Five insights from one endpoint

- [ ] `GET /api/home/insights` returns `{"cards": [...]}`. The fan calls it when it opens, so Home's first paint does no extra work.
- [ ] Each card: `id`, `title`, `headline`, `body`, optional `chart`, and `action` (`label` plus the tracks to play).
- [ ] A card without enough data is left out. Never invent one.

| Card | What it says | Needs at least | Action |
|---|---|---|---|
| Your eras | Top artist of each of the last 6 months with data | 2 months with 20 plays each | Play the latest era |
| Your clock | The 6 hours in a row with the most plays, and their share | 50 plays | Play what you play at that time |
| Never played | An owned artist with no recorded plays, plus two more | 1 artist with 10 tracks | Play that artist |
| On repeat | Most plays of one song in one day | 5 plays in a day | Play that song |
| New to you | Artists first heard in the last 90 days | 3 artists, and 30 days of earlier history | Play the newest |

Rules:
- Hours and days use the machine's local time.
- **Your clock** wording by the middle of the window: 5 to 10 morning, 11 to 13 midday, 14 to 17 afternoon, 18 to 21 evening, otherwise night. Under 40% share: "You listen around the clock".
- **On repeat** looks at the last 90 days first, then all counted plays.
- **Never played** looks at all plays, even those before the start date. Match the artist inside combined names such as "Justice, Djo". It shows a different artist each day, from the ten with the most tracks.

## Phase 5 — The new fan

- [ ] Five cards at most. The center card has its title, headline, one or two lines of proof, an optional chart, and one action button.
- [ ] Side cards show only their title, on the visible edge. Card backgrounds are solid, and nothing is clipped.
- [ ] Below the fan: `‹ previous card's name`, `2 of 5`, `next card's name ›`. At least 48px tall, gold text and border. No dots, and no arrows on the cards.
- [ ] Clicking a side card brings it to the center. Left and right arrow keys move the cards and do not reach the player while the fan is open.
- [ ] The close button is an × at the top right. Escape and a click outside still close.
- [ ] The fan opens on the card that matches the tile: Genre opens Your eras, Listening time opens Your clock, Tracks and Albums open Never played. If that card is missing, open the first.
- [ ] Fewer than five cards still form a centered fan. One card shows no arrows. No cards shows: "Play some music and this fills in."
- [ ] Reduced motion shows the same fan without movement.
- [ ] Remove the old card builders, dots and their CSS. Update `tidaldl-py/docs/design-system.md`.

---

## Order

Phases 1, 2 and 3 run in order. Phase 4 needs phase 3. Phase 5 needs phase 4. Phase 1 goes first because plays missed today cannot be filled in later.

## Verification

- `cd tidaldl-py && PYTHONNOUSERSITE=1 uv run --extra test pytest tests/test_home.py tests/test_api_endpoints.py`
- `cd tidaldl-py && bun test tests/views-decisions.test.js tests/player-decisions.test.js`
- Look at the fan in the running app at 1280×720 and 900px wide.

## Out of scope

- Importing history from other services.
- Fixing playback breakages. David is handling reliability separately.
- Recording plays from the Discord bot. They belong to everyone in the voice channel, not one listener.
- Cards about skips. Phase 2 collects the data; cards can come once there is some.
