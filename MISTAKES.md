# Mistakes

> Prevention rules here are enforced by regression tests: [`tidaldl-py/tests/test_mistakes_regressions.py`](tidaldl-py/tests/test_mistakes_regressions.py), [`tidaldl-py/tests/test_static_assets.py`](tidaldl-py/tests/test_static_assets.py), [`tidaldl-py/tests/test_adr_invariants.py`](tidaldl-py/tests/test_adr_invariants.py), and [`tests/test_agent_rules_static.py`](tests/test_agent_rules_static.py). Entries are historical postmortems, not read-time rules.

## 2026-09-29 — Desktop shell attached to a stale sidecar after an update

**What happened:** A 1.7.12 app installed over 1.7.11 still found the Sep 15 `music-dl-server` on port 8765. Health reported `version: 1.7.11` and `mode: tauri-sidecar`. Quitting the old app left that process running, and the new shell would have attached to it.

**Root cause:** `launch_initial_sidecar` reused any ready `daemon.json` server. `DaemonMetadata` and `HealthResponse` dropped `version` and the health `pid`. External servers are not owned, so nothing stopped them.

**Prevention:** Compare trimmed versions and ignore one leading `v`. A different or missing version on a verified `tauri-sidecar` (health pid matches `daemon.json`, and on Unix the process command is this bundle's `music-dl-server`) gets SIGTERM, or `taskkill` on Windows, then the bundled sidecar starts. If it is still answering after about 5 seconds, leave it and spawn on another port. Browser mode and a failed check are never signalled. The same version still attaches.

## 2026-09-29 — Playlist spacer used another playlist's queue-fill total

**What happened:** Leaving playlist B while playlist A was still filling the queue saved A's track count onto B. Coming back, the virtual spacer was A's count times 66px until B's first page arrived (36630px instead of 7920px, or the reverse).

**Root cause:** `navigate()` stored the module-wide `_playlistFillTotal` on every `playlist:*` view. That variable is also written by whichever playlist is loading or filling the queue, so the view being left did not own the number.

**Prevention:** Remember each playlist's own count under its view key when that load learns `num_tracks`, the first page total, or a later page total. Save and restore that count. Leave `_playlistFillTotal` for the live queue-fill message only.

## 2026-09-27 — Upgrade probe held the library write lock across Tidal lookups

**What happened:** Opening a playlist started `/api/upgrade/probe`. From then on the download worker logged "deferred claim; library db locked", and Play on a stale `Artist/Artist - Album` path returned HTTP 500. The player skipped ahead. Time-to-play went from about 0.2 s to several seconds. Blocking `/api/upgrade/*` made the lock go away.

**Root cause:** `probe_isrcs` called `set_probe()` inside the ISRC loop. That INSERT opened a write transaction, and `commit()` ran only after every network probe (sleep plus a Tidal search, up to 50 ISRCs). The same pattern was in `probe_by_meta`. The playback heal's `migrate_path` UPDATE then waited out `busy_timeout=5000` and raised `sqlite3.OperationalError: database is locked`.

**Prevention:** Read the cache and local rows, end any open transaction, do all network and filesystem work with no transaction, then store probe rows in one `write_transaction()`. The layout heal uses a short `BEGIN IMMEDIATE` and closes its connection. If that write cannot lock, the file request still returns the on-disk file and remembers the path in memory.

## 2026-09-27 — A layout scroll cancelled playlist restore, and a later-page retry hammered

**What happened:** Coming back from an album, the browser clamped `#view` onto the short playlist placeholder and fired `scroll`. That was treated as the user scrolling, so the saved offset was dropped. A later-page 429 also retried every 1.5s and toasted every time, and a retry that finished the list never ran the upgrade scan.

**Root cause:** `cancelRestore('scroll')` ran for every scroll, including the clamp. Retry delay was fixed, and `_scanPlaylistUpgrades` was skipped whenever a retry timer was still pending at the end of the first pass.

**Prevention:** Cancel restore only for wheel, touch, pointer/mouse down, scroll keys, and leaving the view. If the track count is already known, size the spacer to `total * 66` before the first page. Later pages use 1.5s, 3s, 6s, 12s, then 24s, capped at 30s, at most 5 automatic retries, one toast per streak. Scan upgrades once when the loaded offset reaches the total. Playlist perf artifacts go to `PLAYLIST_PERF_ARTIFACTS` or the test `tmp_path`.

## 2026-09-27 — A later playlist page 429 replaced rows already on screen

**What happened:** `loadPlaylistTracks` treated every 429 like a first-page failure. After page 1 had painted, a 429 on a later page cleared the list and showed the "Tidal rate limit" empty state.

**Root cause:** The catch always removed `trackList` children. The server already returns HTTP 429 after a capped backoff and leaves earlier pages in the playlist cache, but the client threw that away.

**Prevention:** If any page after the first fails and rows are already rendered, keep those rows, toast `Tidal rate limit — N of M loaded, will retry` (or the non-429 pause toast), and retry that offset on a backoff and on scroll, play, or keyboard. Only a first-page failure may show the empty state. A later-page 429 must stay HTTP 429 and must not drop the cached first page.

## 2026-09-27 — Playlist scroll restore fired while the list was still the placeholder

**What happened:** On the Us playlist the user scrolled `#view` to 20000 and the app saved scrollY 19100. Album then browser-back, album then in-app back, and Home then browser-back all left `#view.scrollTop` around 99–107.

**Root cause:** `_applyPlaylistScrollRestore` and the navigate rAF wrote `scrollTop` while only the loading placeholder was painted (~863 px, clientHeight ~800). The browser clamped the write. The real list reached ~36935 px about 250 ms later and nothing applied the saved offset again.

**Prevention:** Keep a pending restore per view. Size the virtual spacer to `total * PLAYLIST_VIRTUAL_ROW_PX` before assigning `scrollTop`. Re-apply after the first real paint and each page append until the target is within 2 px. A wheel, touch, keyboard, or non-restore scroll cancels it, and leaving the view cancels it. Do not set `scrollTop` to 0 when a saved offset is waiting.

## 2026-09-27 — Pid file published before the bot process object

**What happened:** `test_bot_control_lifespan_starts_and_stops_configured_bot` failed under QA with `running` still false after polling `/api/bot-control/status` for 2s. A second ordering failed the pid-file read after status had already reported running. A gist 403 from `api.github.com` showed up in that stdout and was not the cause.

**Root cause:** #198 writes `discord-bot.pid` and only then assigns `discord_bot_process`. Status that lands in between takes the "no process object" path, reads the pid, and `_pid_alive` uses `os.kill`. The lifespan test's FakeProcess pid is not an OS process, so that path calls `_forget_recorded_pid`. If start has assigned the process by then, forget clears it and `running` stays false. If forget runs first, it deletes the pid file and the later assignment still reports running.

**Prevention:** Hold `_bot_lifecycle_lock` across the pid-file write and both state assignments, and across the status read that may forget a dead pid. `running=True` still means the pid file exists. Do not widen the poll timeout. Tests stub `api.github.com` so lifespan key refresh never dials the network. Do not reformat an existing `"\n".join` of Discord fixture ids to silence FLY002: gitleaks scans added lines (`git log -p -U0`) and flags `discord-client-id` on the snowflake. Leave those lines and mark the join `# noqa: FLY002`.

## 2026-09-27 — Unavailable TIDAL tracks were counted as download failures

**What happened:** Playlist `177cb91d` logged "not available for listening anymore on TIDAL. Skipping" for three La Adictiva tracks, then the summary listed them as FAILED with reason "download failed". The command exited non-zero even though every other track was kept.

**Root cause:** `allow_streaming` is false returns None from `_validate_and_prepare_media`, and `item()` turned every None into `DownloadOutcome.FAILED` with no reason (`items.py` around the validate result).

**Prevention:** Unavailable is `DownloadOutcome.UNAVAILABLE`. The summary lists "Unavailable on TIDAL" with the track names and that reason, separate from failures. Unavailable tracks do not make the exit code non-zero. A real failure still does.

## 2026-09-27 — Resume file check flipped skip_existing during downloads

**What happened:** The "already in this output folder" check set the shared `skip_existing` flag true while other tracks in the same collection were still downloading.

**Root cause:** `track_file_is_in_output` mutated `downloader.skip_existing` so `_prepare_file_paths_and_skip_logic` would set `skip_file`. That flag is process-wide for the downloader, not per call.

**Prevention:** Compute the dest path and call `check_file_exists` on it. Do not write `skip_existing`.

## 2026-09-27 — Live playlist load statted the SMB share and scrolled the wrong box

**What happened:** PR #194 at 15574bec passed mocked CI, then failed on a Mac whose library is an SMB share (`/Volumes/Music`). The 'Us' playlist (555 entries, 440 unique) took 12 s for the first page and about 2 minutes for the list. Scrolling during load blanked the virtual window. Play started at 50 tracks and finished at 441. Home-back restored scroll 20,000 as 44; browser-back restored 0. A stuck Tidal 429 retried forever.

**Root cause:** Display matching still called `match_local_row` → `resolve_live_library_path`, which `stat`s every candidate on the request path. CI's fake DB never touched the filesystem, and a missing local file stats quickly. `.main` is `overflow: hidden`; `#view` is the scroller. Virtual paint, scroll restore, and listeners read `.main.scrollTop`. Page append dropped rows by track id, so playlist repeats never joined the queue. `_fetch_pages` slept on 429 with no retry cap.

**Prevention:** Paginated display stamps are `tracks_by_isrc` plus the indexed `path` only. A test patches `os.stat` / `Path.exists` / `Path.is_file` to raise during first-page stamping, and a second test stamps a 15k-row `library.db` with paths that are not on disk. Scroll save, restore, virtual paint, and the scroll listener all use `_appScrollEl` (`#view` in the real `index.html` / `style.css`). Queue append is by playlist index, keeps duplicates, and splices shuffle pages into the unplayed tail. Leaving after Play keeps filling; opening another playlist toasts `Playlist queue incomplete`. 429s stop after 3 backoff sleeps and return HTTP 429 `Tidal rate limit; playlist tracks paused`.

## 2026-09-27 — Playlist first-page stamp and virtual list dropped playability and queue

**What happened:** Bugbot on #194 at 7707ffb: paginated `_stamp_sql_only` set `is_local` without `path`/`local_path`, so owned tracks looked unplayable. Virtual paint used raw `.main.scrollTop` while chrome sat above `.tracks`. `paintLoaded` reapplied saved scroll on every remaining page. Play/Shuffle snapshotted the first 50 tracks.

**Root cause:** First-page identity skipped `stamp_track`. Virtual range treated parent scroll as list scroll. Restore ran on every paint. Queue used `loaded.slice()` at click and never appended later pages.

**Prevention:** First-page SQL stamp goes through `stamp_track` (no NAS). Paint uses `_playlistListScrollTop(parent.scrollTop, list.offsetTop)` and 66px border-box rows. Restore is one-shot via `_applyPlaylistScrollRestore`. After Play/Shuffle/play-from-here, `_playlistUnqueuedTracks` appends later pages into `queue`/`queueOriginal`. Client `total` never raises cache size above Tidal `num_tracks` or 10_000.

## 2026-09-27 — Refresh persist wrote an empty refresh_token

**What happened:** A live run against a copied config dir left `token.json` with a new access token and `refresh_token` null. The real file was not touched. The copy could no longer refresh, so the next Connect would be a new Tidal seat.

**Root cause:** `tidalapi.Session.token_refresh` stores `access_token` and does not set `refresh_token` (the response often omits it). `Tidal.token_persist` then saved `session.refresh_token`. On a session that had not loaded the refresh token, that value is `None`. `Token.save` still wrote the file because the access token counted as payload.

**Prevention:** A save keeps a non-empty refresh token already on disk when the session value is empty, logs that refusal with secrets redacted, and puts the kept value back on the session. A refresh response that does include a new refresh token still wins. Cover the omit-refresh response and concurrent persists.

## 2026-09-27 — Bind-all minted the UI secret to any Host-spoofed GET /

**What happened:** `server.py` auto-filled `MUSIC_DL_UI_SECRET` before `make_uvicorn_config` fail-closed. `GET /` then `Set-Cookie`d `music_dl_ui`. A client that could reach a `MUSIC_DL_BIND_ALL` listener sent `Host: localhost:<port>` and replayed the cookie as `X-Music-DL-UI`.

**Root cause:** Bind-all treated a missing operator secret as "generate one" and used GET `/` as the delivery path. Host checks do not prove the peer is local.

**Prevention:** Bind-all starts only with an already-set `MUSIC_DL_UI_SECRET`. GET `/` sets the cookie only on loopback. Cover run-does-not-autofill and bind-all GET `/` leaking no cookie.

## 2026-09-27 — Overlay keycaps reused the settings-card fill

**What happened:** The `?` help overlay switched to `shortcut-keycap` chips. Those chips fill with `--bg-warm`, the same token as `.shortcuts-card`, so chords lost their key surface and kept only a faint border.

**Root cause:** The settings strip sits on `--surface` over `--bg`. The overlay card *is* `--bg-warm`. One keycap fill cannot serve both parents.

**Prevention:** `.shortcuts-card .shortcut-keycap` uses `--surface-active` so overlay keys lift off the `--bg-warm` card. Keep the settings strip on `--bg-warm`. Tests lock that the two fills differ. Do not reuse a surface token as both card and keycap. `--bg` on `--bg-warm` is too close to count.

## 2026-09-27 — Cover art made every download look like a 0.00s preview

**What happened:** After a JPEG cover was embedded, ffmpeg's last `time=` was the cover image (`frame=1 … time=00:00:00.00`). A full 16/44.1 FLAC of 216s was refused as a preview.

**Root cause:** `_decoded_audio_seconds` parsed ffmpeg progress after metadata write and did not select the audio stream.

**Prevention:** Read duration with ffprobe JSON on stream `a:0`. Regression test builds a real FLAC, embeds a generated JPEG, and still rejects a real 30s clip of a 216s track.

## 2026-09-27 — "downloading Lossless instead" printed for a refused file

**What happened:** The session-cap notice was shown when the track was refused, so the log claimed a Lossless download that was not kept.

**Root cause:** `_accept_session_capped_cd` called `remember_session_hires_fallback` at stream-info time, before the file was accepted.

**Prevention:** Set `_pending_session_capped_cd` at stream time. `_note_accepted_lossless_fallback` runs only when `item()` outcome is DOWNLOADED.

## 2026-09-27 — Valid Hi-Fi release dates raised AttributeError

**What happened:** Every album `releaseDate` broke Hi-Fi album details and silently fell back to OAuth.

**Root cause:** `_parse_release_date` used `datetime.UTC` while `datetime` was the class. Only `ValueError` was caught, so `AttributeError` escaped.

**Prevention:** Use `timezone.utc`. Test `_parse_release_date("2016-10-21")`. Do not catch `AttributeError`.

## 2026-09-27 — Album and playlist runs exited 0 after track failures

**What happened:** A `QualityMismatchError` in one track was logged and the command still exited 0. The summary showed a failed count and no reason.

**Root cause:** `_process_download_futures` caught every exception, `items()` returned None, and the CLI ignored that result.

**Prevention:** Keep going, record `ExceptionType: message` on `DownloadSummary.failures`, print each one, and return False from `items()` so the command exits non-zero.

## 2026-09-27 — Resume checkpoint ignored --output

**What happened:** A checkpoint keyed only by playlist id made a fresh `--output` folder skip tracks that were not in that folder.

**Root cause:** The checkpoint filename was `{type}_{id}.json`, and a `downloaded` status skipped without checking the dest file.

**Prevention:** Key the checkpoint by collection id plus the resolved output dir. Skip only when that status is downloaded and the file exists in this dir.

## 2026-09-27 — Hi-Fi PREVIEW was saved as a 24-bit download

**What happened:** Track 66024828 from monochrome-api.samidy.com had `assetPresentation: PREVIEW` at HI_RES_LOSSLESS. The FLAC header said 216s; ffmpeg decoded 29.91s. tidal_dl moved the file and `library.db` recorded it as 24-bit. The login probe also printed "downloading Lossless instead" even though that 24-bit clip was what got saved. Hi-Fi LOSSLESS then returned 403.

**Root cause:** `parse_track_payload` dropped `assetPresentation`, so a preview looked like a successful Hi-Res manifest. The session notice was printed when the probe measured LOSSLESS, not when a LOSSLESS file was actually kept.

**Prevention:** Reject `PREVIEW` before save and fall through to the next source (or fail the track if fallback is off). Before `shutil.move`, refuse audio whose audio-stream duration is far short of the catalog duration. Print the Lossless notice only after a file is accepted.

## 2026-09-27 — Playlist copy died on SMB `copystat`

**What happened:** Owned tracks in a playlist are copied into that playlist's dest (the #189 rule: skip only when this job's dest already has the file). One copy raised `PermissionError: [Errno 1]` from `shutil.copystat` because the source is on `/Volumes/Music` with the macOS `arch` flag. `future.result()` was uncaught, so that one track aborted the collection.

**Root cause:** `shutil.copy2` treats file-flag copy as part of success, and the collection loop treated any worker exception as fatal.

**Prevention:** `copyfile` the bytes, then `copystat` in its own try. A flag error is a warning and the track stays COPIED. A data-copy error returns FAILED for that track. `_process_download_futures` records FAILED and continues.

## 2026-09-27 — Hi-Fi Track had no session for OAuth fallback

**What happened:** After Hi-Fi failed, `media.get_stream()` raised `AttributeError: 'Track' object has no attribute 'session'` at `streams.py`. Zero of five new tracks downloaded.

**Root cause:** Hi-Fi metadata uses `object.__new__(Track)`, which skips `Track.__init__`. `tidalapi.Track.get_stream` needs `self.session` and `self.requests`.

**Prevention:** `_bind_login_session` on every Hi-Fi track, album, playlist, and mix. If a Track still has no session, load the stream with `session.track(id).get_stream()`. Doubles that replace `get_stream` keep their own method.

## 2026-09-27 — Logout kept the previous login's Hi-Res cap

**What happened:** `logout()` replaced the OAuth session but left `session_max_quality` and `_hires_fallback_notice_emitted` on the Tidal singleton. `ensure_session_max_quality()` skipped the probe because the cap was already set. Reset Tidal connection then a new login kept the previous client's gate.

**Root cause:** Session capability was treated as process-lifetime state, not login-lifetime state.

**Prevention:** Clear `session_max_quality` and the one-notice flag in `logout()`. The next login / restore probes again.

## 2026-09-27 — Probe stored a Hi-Res stamp as capability

**What happened:** `_probe_subscription_quality` stored raw `stream.audio_quality`. A 16/44.1 delivery stamped `HI_RES_LOSSLESS` was classified Hi-Res capable, so `_accept_session_capped_cd` fail-closed again.

**Root cause:** Capability used the vendor stamp, not bit-depth / sample rate. Labels already knew that stamp+16/44.1 is CD.

**Prevention:** Store `delivered_quality_label` (LOSSLESS for 16/44.1). Keep a true 24-bit probe as `HI_RES_LOSSLESS`.

## 2026-09-27 — Quality probe timeout still waited on the hung worker

**What happened:** `future.result(timeout=2)` was followed by `ThreadPoolExecutor` shutdown `wait=True`. A hung `get_stream` blocked silent restore far past `SOURCE_RESOLVE_TIMEOUT_SEC`.

**Root cause:** The timeout only abandoned the future, not the worker.

**Prevention:** `shutdown(wait=False, cancel_futures=True)`. Unprobed stays fail-closed.

## 2026-09-27 — DASH parser dropped AAC-only Hi-Fi streams

**What happened:** `parse_track_payload` always used `select_highest_flac_representation`. AAC-only LOW/HIGH DASH yielded empty URLs, then `_require_exact_quality` raised `QualityMismatchError` and the Hi-Fi path re-raised instead of falling back to OAuth.

**Root cause:** FLAC-first selection had no fallback to the remaining representations.

**Prevention:** `select_best_audio_representation` prefers FLAC, then the highest remaining stream. AAC-only DASH keeps URLs and codecs.

## 2026-09-27 — Preflight dest ignored playlist `{list_pos}`

**What happened:** `dest_already_present` always called prepare with `list_position=0`. The default playlist template uses `{list_pos}`, so preflight looked at `0. Artist - Title` instead of `1. Artist - Title` and never treated the real numbered dest as present.

**Root cause:** Dest rendering dropped the collection index that download uses (`count + 1`).

**Prevention:** Pass 1-based item index and `list_total` into dest check. Skip only the numbered dest this job will write.

## 2026-09-27 — Lazy quality probe raced the stream lock

**What happened:** `_prefer_listed_hires` runs after `stream_lock` is released. `_accept_session_capped_cd` then called OAuth `get_stream` on the probe track with no lock. Parallel collection workers could overlap that probe with an Atmos/normal credential switch.

**Root cause:** The new probe used the shared tidalapi session but skipped the lock that serializes credential changes.

**Prevention:** Hold `stream_lock` around probe `get_stream`. Restore/login probes and lazy probes share that path.

## 2026-09-26 — Preflight skip treated any ISRC as this job's dest

**What happened:** `dest_already_present` reused `_prepare_file_paths_and_skip_logic` `skip_file` and always expanded `format_album`. `skip_file` is also true when the ISRC lives anywhere. Playlists and mixes then skipped their own copies and finished incomplete.

**Root cause:** Dest presence was "ISRC already in the library", not "file exists at this job's dest".

**Prevention:** Pass the collection `file_template`. Call prepare with `bypass_isrc=True`. Skip only when a file exists at this dest, including that dest's legacy `Album/_/` equivalent. An ISRC at another path still copies, matching master.

## 2026-09-26 — Silent restore left session_max unset so the Hi-Res gate fail-closed

**What happened:** Desktop restart and Hi-Fi-down used `allow_interactive_login=False`. That path restored the token and never called `_probe_subscription_quality`. `_accept_session_capped_cd` treats unprobed as strict. A Lossless-only Tidal Web login then raised `QualityMismatchError` after a working session.

**Root cause:** Probe lived only on interactive `login()` and Hi-Fi-up restore. Treating unprobed as strict is correct only after a probe has run.

**Prevention:** `ensure_session_max_quality()` on every session-establishing path. Lazy-probe in `_accept_session_capped_cd` before the gate. Tests: silent restore, restore-then-download, CLI start from an existing token.

## 2026-09-26 — Capped CD was labeled Hi-Res because Tidal stamped HI_RES_LOSSLESS

**What happened:** `_record_last_delivered_quality` stored raw `audio_quality`. A 16/44.1 stream labeled `HI_RES_LOSSLESS` is CD (`delivery_is_cd_lossless`) but jobs/history/complete events said Hi-Res.

**Root cause:** Label was the vendor stamp, not the delivered signal.

**Prevention:** `delivered_quality_label` uses bit-depth/rate. Record LOSSLESS for 16/44.1.

## 2026-09-26 — Collapsing `_` reminted dest and would re-download v1.7 libraries

**What happened:** Empty optional CD segments became `_` from `67c8551` / first release `v1.7.0`. Collapsing that segment changed dest for every single-disc album to `Artist/Album/Track`. `skip_existing` checked only the new dest; `live_identity_paths` only looks in dest parent; `has_live_isrc` helps only if `library.db` already scanned the `_` file and ISRC skip is on.

**Root cause:** Dest identity was the computed path. A released layout is also identity.

**Prevention:** If `Artist/Album/_/Track.ext` exists, dest and skip reuse it. Do not move files. New tracks still mint `Artist/Album/Track`. Cover an existing `_` file in skip-existing tests.

## 2026-09-26 — Empty optional CD token minted a `_` album folder

**What happened:** Live #188 album download of You Want It Darker landed in `Leonard Cohen/You Want It Darker/_/`. Track and album both succeeded; only the folder was wrong.

**Root cause:** Default `format_album` is `{album_artist}/{album_title}/{track_volume_num_optional_CD}/{track_title}`. On a single-disc album the optional token is `""`. `format_path_media` ran `_sanitize_name("")`, which returns `_`. Pre-existing on master; #189 did not touch path templates.

**Prevention:** Empty optional tokens collapse the path segment (`a/{token}/b` → `a/b`). Cover single-disc default album templates and an empty `{track_quality}` segment. Multi-disc still gets `CD2`.

## 2026-09-26 — Treated account HI_RES as “this login can stream Hi-Res”

**What happened:** #189 negotiated catalog / `trackManifests` / DASH correctly, but a Tidal Web session capped at LOSSLESS still hit `QualityMismatchError` on listed Hi-Res tracks (`FLAC_HIRES` offered, Hi-Fi down). The reporter’s first-install Mac failed; another Mac with a Hi-Res-capable login worked. Account `highestSoundQuality` was HI_RES on both.

**Root cause:** Login probe trusted account HI_RES and skipped OAuth `get_stream`. `#148` fail-closed then required unencrypted Hi-Res whenever `FLAC_HIRES` was offered, with no session-max fallback. Quality is a ceiling; the session is what the current client can actually fetch.

**Prevention:** Always probe OAuth delivery. Store `session_max_quality` in-memory. When the session is LOSSLESS-capped, accept delivered CD, label history as LOSSLESS, and emit one notice. Fail-closed only when the session is Hi-Res capable or unprobed. Do not wipe `token.json` or start a new login. Document a future login-client picker; do not implement it here.

## 2026-09-26 — Treated CLI `Tidal.login()` as the GUI login contract

**What happened:** While auditing Tidal auth, `config.py` `login()` looked like it never starts device-code while a `refresh_token` exists. The GUI `POST /auth/login` path still calls `login_oauth()` after a rejected refresh. A spec that praised both as the same law would have hidden the extra-seat bug.

**Root cause:** Two functions named "login" with different rejected-refresh behavior. Tests even require the GUI path to start OAuth (`test_gui_auth_login_uses_oauth_when_refresh_cannot_repair`).

**Prevention:** Cite `Tidal.login()` and `auth_login()` separately. Rejected refresh in the GUI is `needs_attention`, not a new device-code seat. Verify `file:line` against the live line, not the function name.

## 2026-09-26 — Auto-login after 401 and in-place token writes

**What happened:** A 401 in `apiTidal()` called `triggerLogin()`, which started device-code OAuth while a refresh token still existed. `token.json` was also written in place, so a crash could truncate a working session. Recovery deleted a valid `.bak`.

**Root cause:** Login was treated as the 401 recovery path. File writes used truncate-in-place plus destructive bak fallback.

**Prevention:** Refresh once, then show Session needs attention. Device-code starts only from Connect with `confirm: true`. Token writes are temp+fsync+rename+dir fsync at mode 0600. Restore a valid `.bak`; never write an empty token. CLI `dl` prints `music-dl login` and exits.

## 2026-09-26 — Advisory QA hid master failures until enforcement

**What happened:** `.github/workflows/qa.yml` collected check outcomes with `continue-on-error` and scored them without `--enforce`. Master stayed "green" while `python_smoke` (download 401 hole), `security_tests` (bot pid race), stale lyrics/settings contracts, and ruff deductions were already would_block.

**Root cause:** Calibration left the final `qa` job advisory. Status reporting was treated as the merge gate. Publishing `discord_bot_process` before the pid file made `running=True` visible before `discord-bot.pid` existed. Settings field-count and lyrics `lyricsBody` wheel assertions were not updated when #186 and the viewport scroller landed.

**Prevention:** Final `qa` job always passes `--enforce`. Check steps still continue so evidence is complete. Publish the bot pid file and `discord_bot_process` under `_bot_lifecycle_lock` (see 2026-09-27). Writing the pid file first without that lock lets status forget a start whose pid is not alive yet. `running=True` means the pid file exists. Settings field-count tests name the new fields, not a magic number alone. Lyrics detach tests lock the viewport listener. Player-bar invariance is the bun lyrics-sync contract: do not hide `#now-heart` / `#now-download` on `.lyrics-open`. LibraryDB probe ceilings must match GitHub-hosted 10k-probe cost (`visible_scanned_path_sql` + `fold_search`), not a quiet laptop. Do not skip or delete a failing test to go green.

## 2026-09-26 — Playlist pages retried Tidal 429s immediately and lost list state

**What happened:** Concurrent remaining-page fetches had no TooManyRequests handling, so a 429 aborted the load or the other worker kept hammering. The virtual list also lived inside the `playlists` hash, so back from an artist/album remounted the card grid and dropped scroll, focus, and selection.

**Root cause:** `_fetch_pages` called `playlist.tracks()` with no pacer. Playlist detail was not a drill-in view, and virtual paint destroyed focused DOM without a selected index.

**Prevention:** Remaining pages honor `TooManyRequests.retry_after` via `TidalApiPacer.note_429` before retrying. Playlist detail is `playlist:<id>` with saved scroll. Arrow keys move a selected index; volume shortcuts skip `.tracks-virtual` / `.track.selected`.

## 2026-09-26 — Playlist click waited for every track plus a full-library NAS stamp

**What happened:** Clicking a playlist froze the UI for seconds. A mocked Tidal client (50-item pages, 200 ms/request, 15 ms NAS stats) measured 1.9s for 50 tracks and 3.4s for a 500-track playlist that then rendered only the first 50.

**Root cause:** `GET /playlists/{id}/tracks` called `playlist.tracks()` with no limit (Tidal caps ~50–100), loaded `db.all_tracks()`, then `_serialize_track` + `_best_local_row` + `present_playable_path` per row (N+1 SQL and two filesystem stats each). The UI awaited that full payload behind an unstyled `skeleton-row`. Cache was TTL-only, no lastUpdated/ETag.

**Prevention:** First page is `limit=50` catalog serialize + SQLite identity only. Remaining pages fetch with concurrency 2. Cache invalidates on last_updated/ETag. Local honesty/NAS stats stay on the unpaginated sync path. Paint `skeleton-track` rows immediately and virtualize lists over 80 tracks.

## 2026-09-26 — Shortcut strip showed Cmd/Ctrl as one wide string

**What happened:** Settings Playback shortcut cards used a single amber monospace box per combo (`ArrowLeft`, `Cmd/Ctrl+Shift+Q`). Queue overflowed its card, Forward 10s wrapped, and card widths were uneven.

**Root cause:** Display copied the event-code / cross-platform chord text instead of rendering one keycap per key. Labels sat after the wide key box with no nowrap/ellipsis contract.

**Prevention:** Render platform-specific `kbd.shortcut-keycap` chips (`⌘ ⇧ Q` / `Ctrl Shift Q`) via `_shortcutKeycaps`. Detect OS through Tauri `os.platform` / `plugin:os|platform`, then `navigator.userAgentData.platform` / `navigator.platform`. Never paint `Cmd/Ctrl`. Keep labels sentence-case, nowrap, `min-width: 0`, ellipsis fallback. Shortcut *behavior* stays `metaKey || e.ctrlKey`. Glyphs use `--text` on `--bg-warm` (≥ AA). Symbols get `shortcut-keycap-symbol` at 1.15× letter size. Grid is 3+3 through the default 1440 window and 6 only at ≥1680, when Windows `Ctrl Shift Q` still fits — never `auto-fit` that wraps 6 items as 4+2. Screenshot harness labels stay out of app DOM.

## 2026-09-21 — Empty trackManifests formats and HI_RES+16/44.1 slipped past fail-closed

**What happened:** After the first #188 negotiation pass, a successful OpenAPI probe with `formats=[]` was treated as “Tidal has no Hi-Res,” so listed Hi-Res tracks could write CD. A delivery labeled `HI_RES_LOSSLESS` at 16/44.1 was neither Hi-Res nor CD, so `_prefer_listed_hires` never gated it. Hi-Fi-primary CD returns skipped the gate. DASH picked the first AdaptationSet (AAC before FLAC_HIRES). JSON:API `data` as a list raised `AttributeError`.

**Root cause:** `is not None` on an empty list is “known.” Bit-depth/rate were used only to *deny* Hi-Res, not to *classify* CD. Capability check lived only on the OAuth upgrade path. DASH walked sets in document order.

**Prevention:** Empty/missing formats = unknown → catalog tags. `HI_RES_*` + 16/44.1 = CD. Same fail-closed helper on Hi-Fi-primary. Score FLAC reps across all AdaptationSets. Parse JSON:API data as object or list. Keep `formats` as an OpenAPI array (Tidal Web repeated keys), not a comma-string.

## 2026-09-21 — Treated OAuth LOSSLESS as “Tidal has no Hi-Res”

**What happened:** #188 (desktop + CLI 1.7.11). Max / `HI_RES_LOSSLESS` on listed Hi-Res tracks failed: requested `HI_RES_LOSSLESS`, received `LOSSLESS`, “Hi-Fi has no Hi-Res stream.” Standard lossless still worked. Account `highestSoundQuality` was `HI_RES`.

**Root cause:** Catalog `audioQuality` is often `LOSSLESS` while tags include `HIRES_LOSSLESS`. Tidal Web `playbackinfopostpaywall?audioquality=HI_RES_LOSSLESS` silently returns 16/44.1 BTS. The same user token’s OpenAPI `trackManifests` lists `FLAC_HIRES` (DASH id `FLAC_HIRES,44100,24`, Widevine). `#148` fail-closed then required Hi-Fi. Hi-Fi DASH took `representations[0]` (CD), `LOSSLESS`+24-bit was treated as CD, and `HIFI_QUALITY_MAP.get(..., "LOSSLESS")` could request the wrong tier. Login probe used OAuth `get_stream` on a stale “Dreams” id and warned the subscription was LOSSLESS.

**Prevention:** Negotiate from four signals: request, catalog tags, playbackInfo bit-depth/rate, `trackManifests.formats`. Require unencrypted Hi-Res only when `FLAC_HIRES` is offered (or tags if the probe is missing). Select the `FLAC_HIRES` DASH rep. Accept CD when Tidal has no Hi-Res. Probe `highestSoundQuality` (`HI_RES` = Max). Do not close #188 on fail-closed alone.

## 2026-09-18 — Module-on delete gate kept only Jev-actable extras

**What happened:** After the group-chip checkbox fix, `resolve_delete_paths` kept only ≥0.95 layout_twin / true_dup. Posted engine-auto extras with no cache, missing scorer, or pair error were dropped. Enabling the module blocked ordinary Clean Up.

**Root cause:** Jev auto-check (UI) was copied onto the server allowlist. Design: Jev never auto-deletes unscored; it also never blocks engine/manual cleanup of unscored. Only strip keep_both / insufficient.

**Prevention:** Server strips only those two relations. Unscored / error posted paths stay. UI still auto-checks Jev-actable per extra only; engine `auto` extras with no keep/unclear/error still start checked so missing-scorer Clean Up works.

## 2026-09-18 — Group edition chip drove every extra’s checkbox

**What happened:** Clean Up initialized extra checkboxes from the group `edition_chip` and `status === 'auto'`. `applyAdviceToChecks` matched by shared `g.key` (auto + uncertain cards reuse it) and left missing/error pairs unchanged. Partial cache marked the group `ready`, so one actable sibling auto-checked unscored remasters; reload re-checked `keep_both_editions` autos.

**Root cause:** Aggregate chip is display-only. Act rules are per extra. Group status is not Jev advice.

**Prevention:** Init and sync checkboxes from that extra’s pair / `edition_advice.default_checked`. Auto-check only `layout_twin_extra` / `true_duplicate_candidate` at ≥0.95. Partial cache is not `ready`. Server `resolve_delete_paths` keeps only actable per-path advice when the module is on.

## 2026-09-18 — Shipped DJAI AI docs without a shared “can be wrong” stance

**What happened:** Edition advice and DJAI cards described advisory chips and “never safe to delete” in the Clean Up path, but DJAI overview / bot onboarding / module cards did not share one AI-mistake disclaimer.

**Root cause:** Docs were written around TypeSafe key facts and module placement first. The “AI can err” line was treated as implied by “advisory” instead of being copied into every DJAI surface.

**Prevention:** Keep the same phrases in `djai-modules.md`, `djai-edition-advice.md` (top + How to use), a light pointer in `bot-onboarding.md`, and the Edition advice card. Tests lock the disclaimer strings. Never write “safe to delete” as a promise.

## 2026-09-18 — Assumed nested Artist/Album path is the Clean Up keeper

**What happened:** Edition-advice selective-clean tests labeled `Artist/Album` as keeper and `Artist - Album` as extra. Grouping actually keeps the flatter `Artist - Album` path (`_path_score` prefers fewer slashes). Tests then posted the keeper and asserted the extra vanished.

**Root cause:** Fixture invented keeper/extra instead of reading `_find_duplicate_groups`.

**Prevention:** After seeding layout twins, resolve keeper/extra from grouping. Never assume nested vs flat.

## 2026-09-11 — Joined album_artist missed identity SQL membership

**What happened:** Bugbot on PR #184: `_tag_join` stores multi-value album-artist as `host; guest`, but `tracks_for_album_artist` and the leftover `Album [FLAC]` clause required `fold_search(album_artist)` whole-string equality. Guest rows never entered the album identity pool when the album tag was not an exact title match, so leftover codec-bracket guests kept Download.

**Root cause:** Identity SQL treated the stored credit string as one artist. `filter_album_rows` already kept joined credits via `artists_compatible` substring once a row was in the pool, but the pool query never loaded those rows.

**Prevention:** Parse `;` / `,` list members under `fold_identity` / `fold_search`. SQL uses `credit_includes(album_artist, host)` for album-artist and leftover-codec clauses. Do not unscope leftover `Album [FLAC]` to whole-library title matches. Cover joined host+guest leftover codec, accented members, and Greatest Hits / cross-album ISRC steal.

## 2026-09-09 — Guest-credit album rows never restamped is_local

**What happened:** Tidal album detail/lookup dropped the catalog-wide ISRC stamp, then restamped from `tracks_for_album_identity` → `filter_album_rows`. Host-credited tracks stamped `is_local`. Guest-credited tracks on the same disc (file on disk, History Done, matching ISRC) kept Download. Scanner stored `album_artist` NULL even when ffprobe showed a host;guest album artist.

**Root cause:** `filter_album_rows` required `artists_compatible(host, row.artist) OR artists_compatible(host, row.album_artist)`. Guest rows with a different track artist and empty `album_artist` left the candidate pool, so album-scoped ISRC never saw them. Tag read only looked for `albumartist`/`ALBUMARTIST`/`TPE2`/`aART`, so Vorbis `ALBUM ARTIST` (space) never reached `scanned`.

**Prevention:** After album titles match, keep rows under `/{host_artist}/` and same-folder siblings of a host match. Do not unscope same-title across the library. Persist every album-artist tag alias, including spaced/underscore keys and multi-value lists. Cover host+guest, missing `album_artist`, shared folder + ISRC, Greatest Hits isolation, and scan/register persistence. `fold_identity` already equates accented credits; artist SQL must use `fold_search`, not ASCII `COLLATE NOCASE`, or featured-guest rows stay out of the identity pool once any host credit matches.

## 2026-09-07 — Playback 403’d a successful cheap layout heal

**What happened:** Bugbot on PR #182 after the #180 rebase: `request_playback_path_heal` returned `status: healed` with the dest path, but `_resolve_local_playback_path` only handled `already_running` / `started` / `debounced` and fell through to 403.

**Root cause:** The cheap heal was added to the helper, not to the GET status switch. The first layout loop can miss (no candidate, or dest only via the DB-backed heal) and still succeed inside `request_playback_path_heal`.

**Prevention:** If heal returns a live dest path (`status: healed` or any other success), serve `_resolve_on_disk_audio` of that path. Do not 403 on the status string. Cover a request that skips the first layout loop and only wins via `request_playback_path_heal`.

## 2026-09-07 — Identity rewrite skipped album-lookup persist-heal

**What happened:** After rebasing #182 onto merged #180, `test_album_lookup_persists_artist_album_layout_heal` returned the dest path but left `scanned` on the vanished `Artist - Album` folder.

**Root cause:** `match_local_row` → `with_identity_path` already rewrites `path` via `resolve_live_library_path`. `present_playable_path(dest, db)` then `db.get(dest)` misses and serves the file without `migrate_path`. Persist only runs when the helper sees the scanned key.

**Prevention:** Keep `indexed_path` on identity-rewritten rows. Pass `indexed_path_for_row` into `present_playable_path`. Do not present-heal the already-rewritten dest.

## 2026-09-07 — VA album pool fallback returned unfiltered exact rows

**What happened:** Bugbot on PR #180 after the #179 rebase: `tracks_for_album_identity` ran `filter_album_rows`, then `if exact: return exact` when the filter was empty. VA `album_tracks` is title-only (`WHERE album = ?`), so another artist's same-named album re-entered and album-scoped ISRC could stamp the wrong release.

**Root cause:** The leftover-codec VA test used `Harbor Radio [FLAC]`, which never populated `exact`. The fallback treated "any exact album-tag rows" as a safe last resort. For VA that set is not artist-scoped.

**Prevention:** If `filter_album_rows` rejects the pool, return `[]` or a still-filtered VA fallback. Never return unfiltered `exact`. Cover an exact album-tag foreign file (`Harbor Radio` + `album_artist=Juniper Vale`) in `test_local_identity.py`.

## 2026-09-07 — Featured-artist files missed the identity candidate pool

**What happened:** Bugbot on PR #180: `tracks_for_identity` and `candidate_rows_for_track` queried only the first comma-separated artist, then skipped the album query once any rows existed. A live file tagged as a later featured artist never entered the pool.

**Root cause:** The first credit's rows were treated as "the" candidate set. Featured guests are often tagged under their own artist, not the host.

**Prevention:** Query every comma-separated credit. Always add the album query. Keep title LIKE bounded (`if title and not rows`). Cover a catalog `Host, Guest` credit whose file is tagged only as Guest.

## 2026-09-07 — Album lookup healed the path but left the index stranded

**What happened:** Bugbot on PR #182: `/albums/lookup` called `present_playable_path` without the library DB. A stale `Artist/Artist - Album` path was rewritten on the response, but `scanned` / `play_events` / favorites stayed on the vanished folder. Playback of the rewritten path found the file on disk and skipped cheap heal, so the old row never migrated.

**Root cause:** Heal persist is `db.migrate_path` inside `heal_artist_album_layout_path`. Without `db`, the helper still returns the candidate path.

**Prevention:** Keep one library handle open for album lookup. Pass it to `present_playable_path`. Cover lookup of a vanished `Artist - Album` folder whose dest file is live.

## 2026-09-07 — Tidal-only playable:false grayed catalog rows

**What happened:** Bugbot on PR #182 after the #179 rebase: search/playlist set `playable` to the same boolean as `is_local`. Tidal-only rows arrived with `playable: false`. `trackRowUnplayable` treated any `playable === false` as a dead local and grayed the row at 45% opacity.

**Root cause:** `playable` was used as both "this local file is readable" and "this catalog row is not local." The honesty test only covered a fixture that omitted `playable`.

**Prevention:** Omit `playable` unless there is a local-file opinion. `trackRowUnplayable` may treat `playable === false` as dead only when the row claimed local (`is_local`, `path`, or `local_path`). Cover `{ is_local: false, playable: false, id }` as still Tidal-playable.

## 2026-09-07 — Leftover missing_since blocked a healed live file

**What happened:** Bugbot on PR #182: `present_playable_path` marked a file playable when it was back on disk, but serializers still emitted leftover `missing_since`. `trackIsPlayable` and `_playableLocalPath` rejected any truthy `missing_since`.

**Root cause:** Heal/present is the live-file opinion. `missing_since` on the index row is stale until reconcile commits a clear. The frontend treated the leftover stamp as stronger than `playable: true`.

**Prevention:** If playable, emit `missing_since: None`. If `playable === true`, do not reject on leftover `missing_since`. Cover a live file whose scanned row still has `missing_since`.

## 2026-09-07 — Rebase #182 onto merged #180 dropped one of two products

**What happened:** After PR #180 merged, rebasing #182 onto master conflicted in search/playlist/album serialize. Taking only `stamp_track` would drop `present_playable_path` and playable honesty. Taking only #182 serializers would drop album-scoped identity.

**Root cause:** Both PRs restamp the same API rows. #180 owns identity/`is_local`. #182 owns heal-then-serve and omit-`playable` on Tidal-only.

**Prevention:** Keep both: `playable_library_row_for_isrc` first, then `present_playable_path`, then identity. Heal the matched row, then `stamp_track`. Omit `playable` unless local. Concatenate `MISTAKES.md`. Do not open a new PR.

## 2026-09-07 — Rebase onto #179 dropped one of two search live-row gates

**What happened:** After PR #179 merged, rebasing #180 and #182 onto master conflicted in `search.py` `_live_library_row`. Taking only master would drop identity/heal. Taking only the PR would drop `playable_library_row_for_isrc`.

**Root cause:** Both products replace the same helper. #179 made it the shared playable-ISRC gate (twin-file adopt / download skip). #180 wraps stale index paths with identity; #182 heals `Artist/Artist - Album` then serves a readable file.

**Prevention:** Keep both: call `playable_library_row_for_isrc` first, then identity/heal fallback for stale index paths. Concatenate `MISTAKES.md` entries. Do not take one side of `_live_library_row`.

## 2026-09-07 — Post-migrate ISRC re-register wiped row metadata

**What happened:** Bugbot on PR #179 after the adopt/index fix: `_index_adopted_path` called `register_isrc_path` after a successful `migrate_path`, and `item()` did it again on the final path. `record()` conflict-wrote `artist`/`title`/`album`/`quality`/`duration` to null. Upgrade jobs then `commit`ted those stubs after `register_downloaded_track`.

**Root cause:** `register_isrc_path` is a stub upsert, not a migrate. Re-registering a path that already has a migrated complete row destroys metadata.

**Prevention:** After a successful `migrate_path`, do not `register_isrc_path` that same path. Re-register only when migrate failed or there was no keep-row. Assert adopted rows keep artist/title/album/quality/duration.

## 2026-09-07 — Adopt/rename dropped the live ISRC index row

**What happened:** Bugbot on PR #179: after a replace, `adopt_original_name` renamed the kept file onto the freed original name and `db.remove`d the keep path. Collapse had already deleted the original's row. `has_live_isrc` / search `is_local` stayed false even though the file was on disk.

**Root cause:** The only remaining index write was best-effort `register_downloaded_track`, which needs readable tags and a separate DB connection. Adopt deleted the keep row without migrating it to the final path.

**Prevention:** After adopt/rename, migrate or `register_isrc_path` the final on-disk path. Do not rely on tag registration for live-ISRC. Cover collapse+adopt and `item()` with `register_downloaded_track` patched out in `test_recording_identity.py`.

## 2026-09-07 — Live ISRC recovery treated unplayable siblings as local

**What happened:** Bugbot on PR #179: `has_live_isrc` returned true for a tag-scan sibling under a dead path. Download skip / bot `is_local` then blocked even when search could not resolve a playable indexed library path.

**Root cause:** Recovery and library lookup used different "live" gates. Tag-scan siblings counted as present for skip, but search only accepted an indexed `tracks_by_isrc` row whose file exists and is not under a skipped scan dir.

**Prevention:** One playability helper (`playable_library_row_for_isrc`) for `has_live_isrc`, download skip, and search. A recovered sibling is live only when library lookup can play it. Cover dead-path + unindexed sibling vs indexed playable sibling in `test_recording_identity.py`.

## 2026-09-07 — Identity skip tests used an unresolved album template

**What happened:** First RED run of the upgrade-twin tests asserted against `library/_/{album_title}/Opening.flac`. `{album_artist}` / `{album_title}` never expanded on the Track mock.

**Root cause:** The fixture treated `format_path_media` as a string format. Unresolved tokens are left in the path, so skip/redownload never saw the numbered CD-rip sibling in the same album folder.

**Prevention:** Same-folder identity tests must write `01 - Title.flac` and the template dest in one directory (`{track_title}` → `Title.flac`). Give the Track mock album/artist only when the template actually needs those tokens.

## 2026-09-07 — Shared 429 window never recovered; Hi-Fi stream-info paced only at some callers

**What happened:** Bugbot on PR #181 after `5bcf6e8`: (1) new GUI `Download` instances inherited the widened pacer delays but kept `_rate_limit_hits = 0`, so `_on_successful_track` never halved the shared window; (2) `_get_track_stream_info_hifi` (the actual Hi-Fi stream-info HTTP call) still did not call `_pace_stream_api`. Caller-side pacing in `_prefer_listed_hires` could be skipped by any other path.

**Root cause:** Recovery was a per-instance latch. Hi-Fi pacing lived next to some callers instead of at the request site.

**Prevention:** `TidalApiPacer.note_success` owns the 50-success recovery; any later job can relax the process-wide window. Pace inside `_get_track_stream_info_hifi` so every Hi-Fi stream-info request goes through the shared pacer. Cover both in `test_download_pacing.py`.

## 2026-09-07 — Download 429 backoff reset per job; Hi-Res fallback skipped API pacing

**What happened:** Bugbot on PR #181: (1) `_on_rate_limit_hit` doubled the current `Download` then overwrote the process-wide pacer, so each GUI job started at baseline and a later 429 never reached the 30s cap; `note_429` existed but was unused on the download path. (2) `_prefer_listed_hires` called `_get_track_stream_info_hifi` after paced OAuth without `_pace_stream_api`.

**Root cause:** Per-instance delay was treated as source of truth and synced outward. The extra Hi-Res stream-info request was added beside the paced OAuth call, not through the same pacer helper.

**Prevention:** Escalate via `note_429` on the shared pacer and inherit that window in new `Download` instances. Pace every stream-info request, including Hi-Res fallback, through `_pace_stream_api`. Cover cross-job escalation and the fallback pace in `test_download_pacing.py`.

## 2026-09-07 — Cancel-all and shared session quality raced across GUI workers

**What happened:** Bugbot on PR #181: (1) each worker cleared `_cancel_all` when it saw the flag, so an idle worker could reset it while another was inside `dl.item()`; (2) concurrent GUI workers share the Tidal singleton and `_adjust_quality_settings` raced.

**Root cause:** Cancel was a single boolean with first-observer-clears. Quality was a long-lived mutation of `session.audio_quality` for the whole `item()` call.

**Prevention:** Cancel-all stays set until every worker acks and `_in_flight == 0`. Bind quality only inside `stream_lock` around `get_stream` / Hi-Fi mapping, then restore. Cover both races in `test_download_jobs_service.py` and `test_phase2_resilience.py`.

## 2026-09-07 — StreamMixin stubs and `*_args` overrides broke when API pacing was wired in

**What happened:** `_get_stream_info` called `_pace_tidal_api` on StreamMixin-only test subjects (`OAuthStreamSubject`). `item()` passed `download_delay=` as a keyword into `_download_and_process_media` overrides that only accept `*_args`.

**Root cause:** Pacing lived on `DownloadCore`, not `StreamMixin`. Keyword args are not swallowed by `*_args`.

**Prevention:** Call pacing through a StreamMixin helper that falls back to the shared pacer. Pass new `item()` → mixin arguments positionally so existing `*_args` test doubles keep working.

## 2026-09-07 — Leftover Album [FLAC] tags ignored artist scope on VA compilations

**What happened:** Bugbot on PR #180: `tracks_for_leftover_album_tags` always added an unscoped `album LIKE '{album} [%'` clause. `filter_album_rows` then treated codec-stripped titles as the same release and, for Various Artists, skipped the artist check. Another artist's leftover `Greatest Hits [FLAC]` could stamp `is_local` on a VA compilation.

**Root cause:** Leftover codec-bracket discovery was title-only. VA guest-credit matching correctly skips track-artist equality, so an unscoped leftover LIKE has no second gate.

**Prevention:** Scope leftover `Album [codec]` rows to artist/album_artist. Do not use any-artist `% - Album%` leftovers on VA. `filter_album_rows` rejects leftover codec titles from a solo album_artist on VA lookups. Cover the foreign leftover VA case in `test_local_identity.py`.

## 2026-09-07 — Playlist stamp leaked `_catalog_quality`

**What happened:** Bugbot on PR #180: `stamp_track` writes an internal `_catalog_quality` stash. Search and album APIs call `finish_stamp`; playlist serialization did not. When bounded candidates missed and `all_tracks` fallback hit, the playlist JSON included `_catalog_quality`.

**Root cause:** The stash is a restamp helper, not an API field. Every surface that stamps must finish.

**Prevention:** Playlist track serialization calls `finish_stamp`. Cover the all_tracks fallback in `test_gui_playlist_local_preference.py`.

## 2026-09-07 — Feat strip required the credit to be the last parenthetical

**What happened:** Bugbot on PR #180: `_FEAT_MARKER` only stripped feat/ft/with when it was the last parenthetical. After dropping `base_title` fallback, `Title (feat. X) [Explicit]` and `Title (feat. X) (Bonus Track)` no longer shared a variant with a live file tagged `Title`.

**Root cause:** Version-preserving titles still need leftover metadata suffixes (explicit/clean/bonus) and mid-title feat credits stripped. Those are the same recording; remix/live/radio-edit are not.

**Prevention:** Strip feat/ft/with anywhere, then leftover explicit/clean/bonus suffixes. Keep remix/live/radio-edit. Cover both suffix shapes in `test_local_identity.py`.

## 2026-09-07 — Loose titles stamped remix/live/radio-edit onto the original

**What happened:** Bugbot on PR #180: title identity used `base_title`, which strips every trailing parenthetical. Remix, live, and radio-edit rows shared a key with the original. `_pick_identity_row` then preferred the shortest path, so a live file could lose to the studio cut (or the reverse). Download hid and playback used the wrong recording.

**Root cause:** `_title_variants` and `titles_compatible` treated feat-credit robustness as "strip all parentheticals." Version tokens are different recordings. Shortest-path is only a tie-break inside one recording.

**Prevention:** Identity titles keep remix/live/radio-edit tokens. Strip only feat/ft/with credits and leftover codec brackets. Prefer a version-preserving title match over shortest path. Cover original vs live/remix/radio-edit (and shortest-path) in `test_local_identity.py`.

## 2026-09-07 — Album restamp left another release's quality fields

**What happened:** Bugbot on PR #180: album-scoped `stamp_track` with no match cleared `is_local` and paths but left `quality` / `format` / `codec` from the catalog-wide `_serialize_track` stamp. Shared-ISRC album rows showed another release's on-disk quality while remaining remote.

**Root cause:** `stamp_track(None)` only dropped locality and paths. Local media fields are written by the same function and must be undone together. Catalog quality has to be restored from the Tidal track, not from the leftover on-disk stamp.

**Prevention:** On a miss, clear `format` / `codec` and restore catalog `quality`. Do not re-stash an already-local quality as catalog. Cover the restamp-miss unit and `GET /albums/{id}/tracks` shared-ISRC case in `test_local_identity.py`.

## 2026-09-07 — Guest leftover Artist - Album tags missed the album pool

**What happened:** Bugbot on PR #180: `tracks_for_album_identity` only found guest credits through an exact `tracks_for_albums` title. Leftover `Artist - Album` tags missed that query, and `tracks_for_artist` uses the host artist, so `filter_album_rows` never saw the `album_artist` row. Album pages still showed Download for those live files.

**Root cause:** Discovery was exact album-tag plus host track-artist. Guest leftover rows are keyed by `album_artist` and a leftover album string. `filter_album_rows` already keeps those once they are in the pool.

**Prevention:** Also collect `album_artist` rows and leftover `Artist - Album` / codec-bracket album tags, then let `filter_album_rows` keep the matching release. Cover a guest leftover tag in `test_local_identity.py`.

## 2026-09-07 — Album detail skipped album-scoped restamp

**What happened:** Bugbot on PR #180: `GET /albums/{id}/tracks` stamped `is_local` from catalog-wide ISRC / title+artist via `_serialize_track`. A live file from another release hid Download on this album page.

**Root cause:** `album_lookup` drops that catalog-wide stamp and restamps with `match_local_row(..., album_scoped=True)`. The album-detail endpoint never did.

**Prevention:** Apply the same album-scoped restamp on `album_tracks`. Cover shared-ISRC and title+artist cross-release cases in `test_local_identity.py` against `GET /albums/{id}/tracks`, not only `album_lookup`.

## 2026-09-07 — Album scope_artist replaced track artist and dropped compilations

**What happened:** Bugbot on PR #180: `match_local_row` overwrote the catalog track artist with album `scope_artist`. Various Artists / guest-credit files missed live matches when ISRC did not match.

**Root cause:** Album lookup passed the album artist into title matching. Title+artist compatibility then required the file's track artist to match the album artist, which compilations and guest credits do not.

**Prevention:** Use `scope_artist` only to narrow the release. Title matching uses the catalog track artist. Keep guest rows via `album_artist`. Cover VA / guest / other-album reject cases in `test_local_identity.py`.

## 2026-09-07 — PR 169 missed Artist/Artist - Album → Artist/Album when signatures already matched

**What happened:** After folders were rewritten from `Artist/Artist - Album/` to `Artist/Album/`, `scanned` rows kept the old path. Files were live at the new path. Library/search still painted green local+FLAC, then playback grayed the row because the stored path was dead. Covers 403'd. Incremental reconcile did not heal the library.

**Root cause:** Directory-move matching only paired vanished rows to *unindexed* appeared files, and only when dir-signatures changed. A scan (or any walk) that recorded the new tree without migrating left signatures current, so reconcile early-exited. Same-size `01.flac` fingerprints across albums also blocked 1:1 directory matches. There was no cheap `Artist - ` prefix rewrite. `_db_row_to_track` hardcoded `is_local: True` from the index.

**Prevention:** Deterministic layout candidate `Artist/Artist - Album/file` → `Artist/Album/file`. Run that heal on signature-unchanged reconcile, on playback resolve, and on library/search serialize. Pair layout twins even when size fingerprints collide. Merge play_events/favorites onto an already-indexed dest. Never stamp playable-local unless the path is a readable audio file. Do not mark_missing from GET (remount). Edition suffixes stay on the album folder so remasters are not false-healed.

## 2026-09-07 — List/detail still stamped local+FLAC from SQLite after path heal

**What happened:** `_db_row_to_track` learned to check the file, but `/albums/lookup`, playlist serialize, Home recents, and the green `views.js` badge still trusted `is_local` from the index. Play album queued those rows. `/albums/{id}/tracks` already used `is_file()`.

**Root cause:** Playability was not one helper. Lookup and playlists set `is_local = bool(row)`. Recents hardcoded `True`. The UI never read `playable` or `missing_since`.

**Prevention:** `present_playable_path` is the only stamp. `is_local`/`playable` require a readable audio file (heal first, no `mark_missing` on GET). Play/Shuffle album filters `trackIsPlayable`. Badge and `.track.unplayable` use that helper. Playback GET stays the hard check.

## 2026-09-07 — Layout edition check treated artist name Live as an album edition

**What happened:** `directory_editions_compatible` tokenized the raw `Artist - Album` folder. Artists named Live or Acoustic injected those words, so the rewrite to `Artist/Album` looked like an edition change and heal skipped a present file.

**Root cause:** Edition tokens were compared before stripping the `Artist - ` prefix. Remaster protection already comes from the exact layout candidate path.

**Prevention:** Layout pairs use `layout_editions_compatible` (compare after the rewrite). Fingerprint directory matches still use the raw folder names. Keep a Live-artist heal test next to the remaster non-heal test.

## 2026-09-07 — Dead index path still played as local, then toasted as Tidal

**What happened:** Honesty set `is_local` false but left `path`. `playTrack` used `local_path || path`, so a dead row still hit `/api/playback/local`. The error handler only retried heal when `is_local` was true, so the miss toasted Tidal-unavailable and set the session flag.

**Root cause:** Path presence was treated as a playable local source. Error classification used the flag, not the request.

**Prevention:** `_playableLocalPath` requires `local_path` or (`is_local` and `path`), and rejects `playable === false` / `missing_since`. Classify audio errors as local when `is_local` or `audio.src` is `/playback/local`.

## 2026-09-07 — Playlist kept another album's live ISRC path

**What happened:** `_serialize_track` stamps `path` from any live ISRC hit. Playlist then preferred an album-scoped dead row, set `is_local` false, and left the other album's path on the payload.

**Root cause:** Honesty only wrote paths on success and never cleared the ISRC stamp.

**Prevention:** Pop `path` / `local_path` after `_serialize_track`. Restamp only when the album-scoped row is a readable file.

## 2026-09-07 — Tidal rows used the dead-local unplayable style

**What happened:** `.unplayable` was `!trackIsPlayable`. Tidal search/album rows are not local, so they rendered at 45% opacity while still streaming.

**Root cause:** Local-file playability was reused as a row-disabled flag.

**Prevention:** `trackRowUnplayable` is `playable === false`, `missing_since`, or a claimed-local row with no path. Tidal-only rows stay full opacity.

## 2026-09-04 — Rust Tauri plugin bump left JS packages behind

**What happened:** After PR #172, edge-desktop aborted on macOS, Windows, and Linux before compile: `tauri-plugin-updater (v2.11.0) : @tauri-apps/plugin-updater (v2.10.1)`.

**Root cause:** The Tauri bump updated Rust `tauri-plugin-*` crates in `Cargo.toml` / `Cargo.lock` but left `@tauri-apps/plugin-updater` at 2.10.1. `bunx tauri build` checks major/minor lockstep first. qa.yml only ran `bunx tauri --version` when `package.json` changed, so a Cargo-only bump never hit that check.

**Prevention:** After bumping Rust Tauri plugins, bump matching `@tauri-apps/*` JS packages (and the lockfile) to the same major.minor. `edge-desktop` / `bunx tauri build` fails before compile if they drift.

## 2026-09-04 — Dependabot could not unlock glib 0.18.5 or rand 0.7.3

**What happened:** Dependabot security updater failed `security_update_not_possible` on master @1d3d780 for transitive `glib` 0.18.5 (GHSA-wrw7-89jp-8q8g) and `rand` 0.7.3 (GHSA-cq8v-f236-94qc). Neither is a direct `Cargo.toml` dep.

**Root cause:** `glib` 0.18 is required by gtk3-rs (`gtk`/`webkit2gtk`) on Tauri 2 Linux. `glib` 0.20 is gtk4-rs only — that is a Tauri 3 / WebKitGTK 6 ABI move. `rand` 0.7 came from `tauri-utils` 2.9.1 `html-manipulation` → `kuchikiki` → `selectors` 0.24 → `phf_generator` 0.8.

**Prevention:** Bump Tauri to 2.11.5 / `tauri-utils` 2.9.3 (`build-2` / `dom_query`) to drop `kuchikiki` and all `rand`. Do not `cargo update -p glib` and do not `[patch]` glib 0.20 onto gtk 0.18. Ignore glib `<0.20` in `.github/dependabot.yml` until Tauri 3 GTK4. Re-run `cargo tree -i glib` / `cargo tree -i rand` after every Tauri minor.

## 2026-09-04 — 165 Alizée search test looked unrooted after 167

**What happened:** Bag integration of #165 + #167 made `GET /api/library/search?q=Alizée` return `total=0`. The 165 fixture inserted `/Volumes/Music/Alizée/...` NFC/NFD twins into the pytest library DB.

**Root cause:** #167 `_library_db()` drops rows outside configured roots. Pytest Settings default to `~/download`, so the live-shaped `/Volumes/Music` twins were treated as leftover QA paths.

**Prevention:** Endpoint tests for in-root NFC/NFD twins must pin `download_base_path` / `scan_paths` to that music root. Do not skip the unrooted purge. Vanished in-root rows stay on `missing_since`.

## 2026-09-03 — Local heal retry looped and replayed a stale track

**What happened:** After 202/409/200 the player always `playTrack`ed the captured track and returned success, so `_consecutiveErrors` never advanced. A user skip during the 30s wait still restarted the old file.

**Root cause:** One-shot heal was not one-shot. In-flight was treated as handled for every error. Reconcile `done` was treated as "file is playable".

**Prevention:** One retry per path. After 202/409, probe again; only play on 200/206. Abort if the queue track changed. A second error on the same path skips.

## 2026-09-03 — Playback allowlist loaded every scanned path

**What happened:** After the CodeQL path-injection fix, `_exact_scanned_path` loaded `SELECT path FROM scanned` and linearly compared, three times per CSRF-exempt GET, including for `/etc/passwd`.

**Root cause:** Treating "do not `Path.resolve` the request" as "do not query by request path". Parameterized `WHERE path = ?` is safe; returning the DB column is the sanitizer.

**Prevention:** Indexed `LibraryDB.get(path)` / `WHERE path = ?` only. Never `SELECT path FROM scanned` without a WHERE on the playback path.

## 2026-09-03 — Player treated 202/409 heal as a skip; Home counted missing rows

**What happened:** GET `/api/playback/local` correctly returned 202/409 without a sync walk, but `audio` error still toasted and auto-skipped. Home recents and collection tiles still joined `scanned` rows with `missing_since` set.

**Root cause:** The player never probed the playback status or polled reconcile. Home stats reused unfiltered `scanned` counts.

**Prevention:** On local media error, probe GET status. 202/409 poll `/library/reconcile/status` then retry the same track. 403 after that may skip. Filter `missing_since IS NULL` on Home/recents `scanned` queries. Do not DELETE vanished in-root rows.

## 2026-09-03 — Reconcile/scan missed remount, restore, and force-refresh

**What happened:** Bugbot found startup reconcile could hide a library on a readable empty mount (no 50% prune guard), Sync left `missing_since` set after a file returned at the same path, scan migrations skipped the playback cache, and the Refresh button inherited the 60s debounce.

**Root cause:** Scan already had remount/restore-adjacent logic; reconcile and the playback cache were wired only to the background job. POST reconcile defaulted to `force=False`.

**Prevention:** Same 50% / 100-row remount skip for mark_missing (and do not replace signatures). Clear `missing_since` for any missing row still on disk after scan, and clear resurfaced rows on the unchanged-signature reconcile exit. Record scan migrations in the playback cache. Refresh POSTs `?force=true`; startup, focus, and library-view paint stay `force=False`.

## 2026-09-03 — Parallel path helper failed CodeQL py/path-injection

**What happened:** `path_string_under_allowed_dirs` called `Path(user).resolve(strict=False)` so missing library rows could be bounded to configured roots. CodeQL reported seven uncontrolled-path flows at that `resolve`.

**Root cause:** CodeQL treats `Path.resolve`/`stat` on request data as a sink. A second helper next to `validate_audio_path` is not a proven sanitizer, even if it later checks `is_relative_to`.

**Prevention:** Exact-match the request string against the DB `scanned.path` allowlist and configured root strings first. Only then pass the selected DB value into `validate_audio_path`. Lexical `..` / encoded / `~` checks stay string-only.

## 2026-09-03 — Playback GET ran synchronous full reconcile on arbitrary paths

**What happened:** `GET /api/playback/local` called `heal_playback_path`, which ran `_run_path_reconcile` synchronously for any DB-trusted path, bypassing `_scan_lock`, debounce, and single-flight guards. Forbidden or non-library paths could trigger expensive walks from a CSRF-exempt GET.

**Root cause:** The backstop optimized for one-request heal and reused the full reconciler inline instead of the guarded background job.

**Prevention:** Only queue reconcile for rows that exist in `scanned` and sit under configured roots. Serve moved files via an in-memory migration cache populated when background reconcile finishes. Return 202 when reconcile is queued/debounced and 409 when one is already running. Compare the request string to the DB allowlist and configured roots first (no filesystem). Only then call `validate_audio_path` on the selected DB path. Never `Path.resolve` a request string in a parallel helper.

## 2026-09-03 — First-run reconcile missed whole-album directory renames

**What happened:** After a live 1.7.8 reorg, 2,426 of 7,634 audio files were stale rows and 1,594 on-disk files had no row. The dominant pattern was whole-album directory renames (strip a redundant `Artist - ` prefix), with vanished and appeared directory counts matching 1:1. The first reconciler only collected vanished rows from stored `scanned_dirs` keys. On upgrade that table is empty, so the 2,426 stale paths were never candidates. Per-file matching was also O(vanished × appeared) and applied every migration in one transaction.

**Root cause:** Change detection treated "no stored signatures" as "every current dir is new" and never set-diffed known paths against the walk. Album-scale renames were then planned as N independent file searches.

**Prevention:** Collect vanished/appeared as a known-vs-walk path set (one `identity_rows` query, walk `audio_names`, no extra file `stat`). Try a directory-move fast path first: unique 1:1 parent dirs with the same member count and basename+size (or basename+duration for legacy `NULL` size). Refuse when directory edition tokens differ. Fall back to an indexed per-file ladder. Commit directory moves atomically, then leftover work in batches of 50, on a background thread with status progress.

## 2026-09-03 — Root-only scan fingerprint skipped nested folder moves

**What happened:** After a live 1.7.8 user reorganized `/Volumes/Music`, 2,426 of 11,970 `scanned` rows (20.3%) pointed at deleted paths. Albums rendered as 2/16 tracks. `POST /api/library/scan` printed "Scan directories unchanged — skipping" because `scan_fingerprint` only hashed configured-root mtimes + row count.

**Root cause:** `scanned.path` was the only identity. Nested moves do not change a root's mtime or the row count, so the fast-path skipped the walk. When a walk did run, vanished paths were pruned and new paths inserted, wiping `play_count` / favorites / `play_events`.

**Prevention:** Persist per-directory signatures (`mtime_ns:audio_count`) in `scanned_dirs`. Reconcile only changed directories. Migrate row identity on a unique strong match. Never skip on root mtime alone. Never merge editions that differ by remaster/year tokens. Mark unresolved vanished rows missing instead of deleting them.

## 2026-09-03 — Synced lyrics looked desynced because auto-scroll geometry was wrong

**What happened:** Live 1.7.8 Adele "Hello" (Tidal track 165814026, `tidal-synced`, 48 lines) highlighted the correct line from `audio.currentTime`, but that line was off-screen for 14/15 probes. The panel sat on line 23 for the first ~35s, which users reported as lyrics desync.

**Root cause:** `.lyrics-synced-viewport` flex-centered a tall list, then JS added a list-relative `translateY` from `activeEl.offsetTop`. It also used `lyricsBody.clientHeight` (padding included, 716px) instead of the viewport (620px), and `Math.max(0, …)` plus `translateY(0)` on gaps froze or snapped the list.

**Prevention:** Drive a real scroll container (`overflow-y: auto`, no flex-center, no transform). Center with `_lyricsScrollTarget` using viewport `clientHeight`/`scrollHeight`, clamp both ends, hold position when no line is active, write `scrollTop` only when the target changes. Do not treat time-selection, playback-rate, or Tidal-vs-local as the first hypothesis when the active index is already correct.

## 2026-09-03 — Programmatic lyrics scroll self-detached; padding-block was width-relative

**What happened:** PR 168 click gate failed. Resizing the browser with lyrics open and playing detached auto-follow even without wheel/keys/pointer — active line went off-screen. At 700×1400, `padding-block: 50%` on `.lyrics-synced-list` resolved against panel width (380px → 182.5px spacer) instead of viewport height (~604px needed); first line sat ~347px off center.

**Root cause:** (A) A single `scrollend` boolean cleared `lyricsProgrammaticScroll`; no-op/interrupted `scrollTo` or layout scroll after clear looked user-driven and detached follow. (B) CSS percentage padding on block axis used width, not height.

**Prevention:** Tag programmatic writes with a generation counter + target; only detach on trusted user wheel/touch/pointer/keyboard or scroll when `lyricsUserScrollPending` is set — never on layout scroll alone. `ResizeObserver` reflows height-relative spacers via `_lyricsEdgeSpacerPx(viewport.clientHeight, lineHeight)` and recenters while attached. Do not use `padding-block: 50%` for vertical centering slack.

## 2026-09-03 — Attached resize left the current lyric 101px above center until the next line

**What happened:** Click gate on PR 168 (`ec50ac9`): 1280×900 → 1000×700 stayed attached and the active line stayed on-screen, but it sat ~101px above center for >8s while paused. Playing trials only recentered when the next lyric activated 5.49–5.66s later.

**Root cause:** With height-relative end padding, `_lyricsScrollTarget` for a mid-list line is `index * step` and does not change with viewport height. `_lyricsWriteScrollTop` skipped whenever the cached target matched, even after scroll-anchoring drifted `scrollTop` by Δpad ≈ Δviewport/2 (~100px). rAF ticks kept skipping until the active index (and therefore the target number) changed.

**Prevention:** Skip a write only when `scrollTop` is already at the target, or when a programmatic write toward that target is in flight. On resize, invalidate the cached target, recompute spacers, then force an instant recenter after two layout frames while attached. While detached, restore the captured reading anchor — do not recenter.

## 2026-09-01 — Library served leftover QA rows outside the music root

**What happened:** Live 1.7.8 search (`Night Watch`) and Recents showed Sting *The Last Ship (Live at the Rijksmuseum)* at `/Users/hackbook/.cache/tactica/music-dl-pr149-qa/...flac`. The file was gone. Art returned 403 because the path was outside `/Volumes/Music`. Settings scan path was only `/Volumes/Music`.

**Root cause:** `scanned` is a shared ledger. Search/Recents return every row. Sync prune waits for a successful walk, and the fingerprint fast-path only drops `#recycle` rows, so leftover rows from an isolated QA profile stayed forever.

**Prevention:** On library open, Recents, and scan start, drop rows whose path is outside configured `download_base_path` / `scan_paths`. Never DELETE vanished in-root rows (or their play history) — those use `missing_since` + reconcile migrate. Skip an unrooted drop when it would remove more than half of a library larger than 100 rows (empty mount / remount). `OSError` on `is_dir()` treats the root as unmounted; a purge `OSError` must not 500 library/search/Recents. Do not delete files on disk. Do not change `#recycle` policy.

## 2026-09-01 — NFC/NFD path twins double-counted one inode

**What happened:** Live 1.7.8 Zeratool `GET /api/library/search?q=Alizée` returned two rows for one FLAC. `os.stat` inodes matched. Album/artist counts were 2x.

**Root cause:** macOS `os.walk` yields NFD (`Alizée`). Tags/downloads record NFC (`Alizée`). `scanned.path` is a raw-string PK, so both rows survived. `known_paths()` set-diff treated them as different files.

**Prevention:** Index `unicodedata.normalize("NFC", path)`. Collapse existing NFC/NFD (or same-inode NFC-equal) twins on open/scan. Do not rewrite files or rename artist folders. Teach 169 allowlist / `_exact_scanned_path` / path lookups to accept both forms without treating them as a move.

## 2026-09-01 — Upgrade treated a cloned playlist ISRC as identity

**What happened:** Live 1.7.8 `GET /api/upgrade/scan/status?include_results=true` showed Aylaylay, Golpe De Alabanza, La Hermanda, and Patras all with `isrc: USJ3V1497673` / `tidal_track_id: 241908392`. Distinct playlist rips would have upgraded to one Tidal track.

**Root cause:** Probe cache and match are ISRC-keyed. Playlist dumps clone one ISRC onto many titles. `_probe_tidal_isrc` accepted the first ISRC hit without a title check, then scan/status/start reused that one Tidal id.

**Prevention:** Do not match Upgrade on ISRC alone when titles differ. Prefer title+artist+duration. Colliding ISRC across different titles is UNCERTAIN / skip. Never Upgrade All from a shared Tidal id. Sample-one remains law. Clean Up duplicates is a separate ticket.

## 2026-09-01 — Flat `Artist - Album` plus a disc folder minted a leftover layout

**What happened:** `_canonicalize_album_dirs` only split `Artist - Album [FLAC]` when it was the sole parent. `.../CD1/track` treated the leftover folder as the artist and `CD1` as the album, then minted `Artist - Album/CD1`.

**Root cause:** Flat leftover detection was gated on `len(dir_parts) == 1`.

**Prevention:** Split a first-segment `Artist - Album` (codec brackets stripped) even when later segments are disc extras. Test both reuse and mint for that shape.

## 2026-09-01 — Root reuse treated `Album [FLAC]` as an artist match

**What happened:** `_find_legacy_album_dir` reused a music-root folder if it had a trailing codec bracket, even with no `Artist - ` prefix. `Greatest Hits [FLAC]` would steal a Billy Idol download.

**Root cause:** Codec brackets were treated as enough leftover signal at the library root.

**Prevention:** Root reuse requires a stripped `Artist - ` prefix. Codec-only folders under an artist dir can still match.

## 2026-09-01 — ruff --fix resorted a star-import barrel

**What happened:** `ruff check` on download writers auto-sorted `_common.py` `__all__` and imports because `fix = true` is set in pyproject.

**Root cause:** Touching a barrel file for one export re-lints the whole unsorted list.

**Prevention:** Import the new helper at the call site. Do not `--fix` files whose only job is re-export.

## 2026-09-01 — Lossy AAC labeled as CD 16/44.1 lossless

**What happened:** Live 1.7.8 upgrade scan showed Los Hermanos `04 Aylaylay.m4a` as `current_quality: "44100Hz/16bit"`. `afinfo` on disk was AAC ~292 kbps. Badge/API looked like CD lossless.

**Root cause:** `_read_metadata` wrote `sample_rate/bits_per_sample` whenever mutagen exposed `bits_per_sample`. AAC MP4 still reports 44100/16. Upgrade results returned that string without codec, so the jump label echoed the CD lossless fact.

**Prevention:** Codec/container first. Hz/bit only after the codec is lossless. Persist `AAC` for lossy M4A. Unknown M4A stays `M4A`, never `44100Hz/16bit`. Rewrite stored AAC Hz/bit on the way out of upgrade scan.

## 2026-09-01 — Clean Up preview timed out on an 11.8k library

**What happened:** Live 1.7.8 Zeratool `GET /api/duplicates/preview` sat ~30s and never painted. No `POST /api/duplicates/clean` was sent.

**Root cause:** `_preview_sync` called `_prune_stale`, which `os.path.exists` every scanned path. On a NAS that is a full-library stat. Grouping also mixed `#recycle` path-component trash with live extras.

**Prevention:** Preview is a UI read. Do not prune/stat the library. Skip `#recycle` directory-component rows first (UGreen/Synology/any NAS trash, not a title substring). Cap returned groups. Leave Clean Up grouping and deletion on the existing `_find_duplicate_groups` default / PR 161 edition-safe law.

## 2026-08-31 — Track-row source label kissed the download icon

**What happened:** Tetrarch on live 1.7.8 saw duration `3:35`, then lowercase `tidal`, then a download-tray icon sitting on the final `l`. Duration-to-source looked fine. Search, library, and album tracks share that row.

**Root cause:** `.track-actions` is a 40px grid column holding both the source-tag and a 40px `.dl-btn`, with `display: flex` and no `gap`.

**Prevention:** Flex-gap the actions cluster using the 12px track-row rhythm. Size the actions column for label + gap + icon (84px). No extra letter-spacing on `.tidal-tag`; the shared `.source-tag` chip keeps its 0.5px tracking. Cover with a CSS contract test.

## 2026-08-31 — History stayed on the old card after a successful download

**What happened:** Live `/api/downloads/history` returned two done rows (La gota fría + The Call) but Downloads History still painted only the old The Call card until a full app restart.

**Root cause:** v1.7.5 moved Active updates to the queue snapshot. SSE `complete`/`error`/`cancelled` call `_dlComplete` + `refreshActiveDownloads`, and never `updateActiveDownload`, so `_scheduleHistoryReload` (only wired from that dead path, Cancel All, and `queue_cancelled`) never ran.

**Prevention:** Schedule the existing history debounce from `_dlComplete`. Keep a 2-item `/downloads/history` fixture test so both cards paint, newest first.

## 2026-08-31 — Library search missed `fría` and hid the remaster

**What happened:** Tetrarch searched Library for `Fria` and got four identical 16-bit `La Gota Fria` / `Clasicos de la Provincia` rows. The 24-bit remaster `La gota fría (Remastered 30 años)` was in the DB but did not match.

**Root cause:** `tracks_page` used ASCII `LIKE` on title/artist/album. `í` does not match `i`. The remastered row already stored the full tagged title/album/Hz-bit; search never returned it.

**Prevention:** Fold query and stored text (`NFKD` + strip combining marks) in the SQL `LIKE`. Test `q=Fria` and `q=gota fria` at `tracks_page` / `GET /api/library`. Do not rewrite tagged remaster titles to the short name. One `fold_search` UDF on concatenated title/artist/album is ~40ms p95 on the 10k QA probe; raise that search ceiling instead of adding a schema column.

## 2026-08-31 — Clean Up treated remasters, deluxe editions, and CD rips as extras

**What happened:** Live 1.7.8 `/api/duplicates/preview` grouped 3027 ISRC+album sets and would have deleted 4513 extras. Quality-rank kept a 24-bit Tidal file over a 16-bit CD rip of the same ISRC+album, playlist FLACs were grouped with a deluxe m4a, and 34 groups had remaster/deluxe tokens that differed between keeper and extra.

**Root cause:** `_find_duplicate_groups` keyed on ISRC+album (or title+artist) then sorted by `_tier_rank_for_quality`. Same ISRC is not the same edition. A unique CD rip or remaster loses to a higher-ranked twin.

**Prevention:** Auto-extra only for folder-layout twins of the same edition (Artist - Album vs Artist/Album, or a `#recycle` copy) with matching edition tokens, same album, and same quality class. Remaster/deluxe/special/expanded/anniversary/bonus/digitized, bit-depth/sample-rate/format mismatch, or a `- Playlists` path marks the group UNCERTAIN and excludes it from `total_duplicates` and Clean Up. Never keep `#recycle` over a live path. Never keep lossy over lossless.

## 2026-08-31 — 1.7.8 still served `/Volumes/Music/#recycle/...` as artist, search, and VA

**What happened:** Live 1.7.8 Zeratool 2026-08-31 still showed `GET /api/library?sort=artist` starting with `artist: "#recycle"` (untagged wavs under `/Volumes/Music/#recycle/High Bit Rate/...`), `GET /api/search?q=Carlos%20Vives%20Fria` ranking the `#recycle` La Gota Fria first, and Various Artists *Hybrid Theory* with 38 tracks (36 under `#recycle/.../Hybrid Theory 20th Anniversary Edition/`). `#recycle` is a NAS recycle/trash path component (UGreen, Synology, and any NAS that uses it), not a Synology-only name.

**Root cause:** Untagged files take the first relative folder as artist, so `#recycle` wins. `tracks_by_isrc` / search attach `ORDER BY path ASC`, and `#` sorts before live copies. Album grouping counts leftover recycle rows (`#recycle` + tagged deluxe artists) as extra artists, so Hybrid Theory becomes Various Artists. Walk skip and fingerprint sweep already existed; leftover rows stayed visible until Sync, and `/api/search` never filtered them.

**Prevention:** Drop skipped-directory rows on first library/home/search DB open (no walk). Filter those paths out of library/albums/search/home/`tracks_by_isrc`. Never use a skipped path component as path-fallback artist. Prefer live files in unified search. Keep Recycle *titles*. Do not brand `#recycle` as Synology-only. Do not delete disk files or POST `/api/duplicates/clean`.

## 2026-08-31 — Bugbot: album fallback, empty-before-Tidal, hostname ValueError

**What happened:** Artist-name track search (Carlos Vives) replaced real track hits with a self-titled album. Local-empty paint showed `No results found` while Tidal was still in flight. `urlparse(...).hostname` can raise `ValueError` on broken IPv6 zones / trailing `%`, which would 500 `/api/search`.

**Root cause:** Album-title fallback ran whenever titles scored `< 0.7`, including artist queries. `paint()` treated `tidalData === null` as settled empty. Host parse had no `ValueError` guard.

**Prevention:** Album fallback only when track search is empty or the query is not a strong artist match on those hits. Keep the skeleton while Tidal is pending and local is empty. Catch `ValueError` in `_hostname`.

## 2026-08-31 — Albums search skipped the local/Tidal divider

**What happened:** Albums pill Search showed one Your Library card (Various Artists) then "Tidal Albums 50 albums" flush against the card. The header collided with the local gallery.

**Root cause:** `renderUnifiedSearchResults` skipped `.search-divider` when `type === 'albums'` because albums already paint a "Tidal Albums" h3. The local `.album-gallery` has no bottom margin, so that h3 sat on the card. `.results-header` also used `align-items: baseline`, so the count sat off the title.

**Prevention:** Show the divider whenever local results and a Tidal section both exist, including albums (`originalTidalItems.length > 0`). Keep `.album-gallery + .search-divider` padding. Center `.results-header` (`align-items: center`). Singularize `1 result`.

## 2026-08-31 — CodeQL flagged `"tidal.com/" in url` as incomplete sanitization

**What happened:** PR 154's `looks_like_web_url` used `"tidal.com/" in raw` so a scheme-less Tidal paste would not go to `session.search`. CodeQL High: Incomplete URL substring sanitization (`py/incomplete-url-substring-sanitization`).

**Root cause:** A path can contain the substring (`https://evil.example/tidal.com/track/1`) without the host being Tidal. Substring host checks are the CodeQL pattern.

**Prevention:** Parse the host (`urlparse`, then `hostname == "tidal.com"` or `.endswith(".tidal.com")`). Scheme-prefixed queries still count as URLs so they never hit `session.search`. `parse_tidal_ref` still requires a Tidal host at the start of the string, so a planted path is `None` and Search returns the recognized-URL error.

## 2026-08-31 — Search hid a live Tidal album and froze the Albums pill

**What happened:** Pasting `https://tidal.com/track/330865538/u` or searching the album title `Clásicos de la Provincia 30 Años (Remastered & Expanded)` returned 0 tracks even though Tidal had album 330865537 / track 330865538. Artist cards routed to local-only `/library/artist/{name}/albums`. Albums pill for `Los Grandes Del Vallenato` sat on the skeleton for ~26s.

**Root cause:** Search sent the raw URL/id to `session.search`. Track search never fell back to album search. Artist drill-in ignored Tidal ids. `doSearch` awaited `/library/search` first, and album library search called `_album_cards(db)` on the whole library.

**Prevention:** Parse Tidal URLs/ids and resolve with `session.track/album/artist/playlist`. Never `session.search(url)`. When track search misses a title, fetch tracks from a close album-name match. Artist view is hybrid (local + `/artists/{id}/albums`). Fire library and Tidal search in parallel and bound library album search to SQL `all_albums(q, limit)` — never full-library grouping. Truncate recent-search query text so the dismiss x stays visible.

## 2026-08-31 — Listening-time fact rounded week and all-time to different precision

**What happened:** The insight line kept this-week hours at one decimal and `Math.round` on all-time. A 2.4h week of 2.4h all-time read `2.4h this week of 2h all-time`. Under 0.5h all-time rounded to `0h`.

**Root cause:** Two formatters for the same unit. Calendar-week hours can equal or (after rounding) exceed all-time.

**Prevention:** Format both sides with the same one-decimal amount. Cap displayed week hours at all-time. Test week==all-time (2.4), all-time under 0.5h, and week hours above all-time.

## 2026-08-31 — Home insight cards showed a hero and left the listening facts unused

**What happened:** The Home insight fan already had `/api/home` fields (`streak`, `most_replayed`, `this_week.most_replayed` / `genre_breakdown`, `top_artist.genre` / `album_count` / `track_count`, `weekly_activity`). Cards rendered a gold hero and label, then a void. Total plays, this week, and listening time taught almost nothing.

**Root cause:** `_homeInsightCards` treated unused payload keys as optional extras instead of the middle of the card. The test loader later started at `_homeInsightFacts` and omitted sibling helpers (`_homePushFact`), so extracted tests threw `not defined`.

**Prevention:** Fill each insight card with 1–3 facts from the already-loaded `/home` payload. Skip missing or zero values. Empty library stays empty — never invent numbers. When a views.js test extracts a helper, include the sibling functions it calls. Do not add API fields when the fact is already on first-paint `/home`.

## 2026-08-31 — Bugbot: refresh success treated as a live session, skip treated as rejected

**What happened:** PR 152 stayed merge-blocked. Startup persist after a Hi-Fi-only `resolve_source` could write an empty `token.json`. `login_token` / `call_tidal` / `require_tidal` treated `_ensure_token_fresh` True as a usable session without `load_oauth_session` / `check_login`, so `session.user` stayed unset and `list_playlists` crashed. `auth_login` mapped a non-rejected refresh to expired and aborted an in-flight device-code wait. Reset raced keepalive persist. A window skip (`False` because the token was still inside the window) was cached as `REFRESH_REJECTED` and could start `login_oauth`.

**Root cause:** Persist ran on restore-true without checking that a refresh/access token still existed. Refresh-ok was confused with a loaded user. Window-skip `False` was collapsed into rejected. `logout` did not take `_token_fresh_lock`.

**Prevention:** Persist after restore only if refresh_token or access_token is still present. After refresh-ok, reload the session (`_reload_oauth_session` / `check_login`) before returning success. `list_playlists` returns `[]` when `session.user` is missing. Distinguish skip vs rejected vs failed; never arm rejected backoff on a window skip; never start `login_oauth` from a cached skip. `logout`/Reset take the same lock as persist. Non-rejected refresh must not abort a pending device-code wait. Never wipe `token.json` and never start `login_oauth` while a refresh_token can still revive.

## 2026-08-31 — Tidal 401 after fail-silent refresh sent the UI back to login

**What happened:** `TokenRefreshMiddleware` swallowed refresh errors, then search/download/playlists/albums raised 401 `"Not logged in to Tidal"`. UI `apiTidal` / `_isTidalAuthError` treated that as login-required even when `refresh_token` was still valid. `GET /auth/status` also re-hit Tidal on every poll after a transient refresh failure.

**Root cause:** Routes trusted local `check_login()` or wrapped a Tidal 401 as 502/401 without one refresh+retry. Transient refresh failure was not backed off, so status polls hammered Tidal.

**Prevention:** One shared `call_tidal`: on Tidal 401, refresh once and retry. 401/expired only if refresh is rejected. Transient failure → 503 + 30s backoff so status/middleware cannot hammer Tidal. Do not wipe `token.json` and do not start `login_oauth` on this path. Only Reset deletes tokens.

## 2026-08-31 — Tidal status asked for a new login while refresh_token could revive

**What happened:** After one machine login, overnight or a restart could show `auth_state=expired` / "log in". Clicking login started a new device-code OAuth flow even when `token.json` still had a refresh_token. Extra device-code logins look like account sharing.

**Root cause:** `GET /auth/status` reported local expiry without calling `_ensure_token_fresh`. The UI only polls status and never `/auth/keepalive`. `POST /auth/login` required `check_login()` before refresh, so a dead-looking session skipped the persisted refresh_token and called `login_oauth()`. Middleware already refreshed Tidal-facing routes, but skipped `/api/auth`, and nothing ran on an idle sidecar.

**Prevention:** Status revives from refresh_token before reporting login-required. Login tries `_ensure_token_fresh` / `token_refresh` before `login_oauth()`. A refresh exception while a refresh_token exists must return `expired`, not device-code. Sidecar startup plus a 30-minute server interval call the same helper so a closed UI still persists. Tidal-facing routes refresh-and-retry once on a failed `check_login` (`ensure_tidal_logged_in`). `login_token(delete_on_failure=True)` must not unlink `token.json` while a refresh_token remains — only Reset / `logout()` wipes. `not_configured` only when both access and refresh are missing. Tokens stay in `path_file_token()` under the per-user config dir, not the download folder. A binary update (`install_update`) replaces the app and restarts the sidecar; it does not delete `token.json`. Do not rotate the bundled OAuth `clientId`s — that would force a world-wide re-login.

## 2026-08-30 — HiRes FLAC landed as `.m4a` (FLAC stuffed in MP4)

**What happened:** After #149, Zeratool downloaded tidal 534789853 via Hi-Fi. ffprobe showed 24/96 FLAC plus an MJPEG cover stream, but the path ended in `.m4a`. Best quality is a real `*.flac`.

**Root cause:** Shared mux/extension path, not discovery. Hi-Fi hardcoded `requires_flac_extraction=False`. BTS/DASH often labels FLAC as `audio/mp4`. `_detect_downloaded_audio_extension` then saw `ftyp` and *renamed* the dest to `.m4a` instead of extracting native FLAC. Mutagen wrote an MP4 `covr` (ffprobe: mjpeg). OAuth already extracted when codecs=FLAC and the container was not `.flac`; Hi-Fi skipped that plan. Dummy `extension_guess` also defaulted empty tags to `.m4a`.

**Prevention:** If the audio codec is FLAC, dest is `.flac` and MP4-boxed FLAC is extracted (`-map 0:a -vn -acodec copy`) before metadata. Empty codec + dest `.m4a` still extracts when the box has `fLaC`/`dfLa`. Cover stays as FLAC PICTURE, not ffmpeg MJPEG→PNG. Detect must not flip boxed FLAC to `.m4a`. Extract failure fails closed. Dummy guess for lossless settings is `.flac`.

## 2026-08-30 — Archify --repo-root rejected a matching GitHub origin

**What happened:** `archify validate/deliver architecture --repo-root` failed with `repository-evidence/origin-mismatch` even though `meta.repository.url` was `https://github.com/alfdav/music-dl`.

**Root cause:** Cloud Agent `~/.gitconfig` sets `url.https://x-access-token:…@github.com/.insteadOf https://github.com/`. `git remote get-url origin` therefore returns the token URL, and Archify's slug compare treats that as a different origin.

**Prevention:** For Archify evidence commands, run with `GIT_CONFIG_GLOBAL` pointed at an empty config (and `GIT_CONFIG_SYSTEM=/dev/null`) so `get-url` returns the public HTTPS origin. Keep the token `insteadOf` for push. Do not put the token URL in `meta.repository`.

## 2026-08-26 — Listed-HiRes downloads wrote 16-bit/44.1 FLAC

**What happened:** First-install desktop (v1.7.6) and Tetrarch live on SHA 15ba50a listed Sting — The Last Ship (tidal 534789853) as HiRes. The download wrote Mutagen-tagged FLAC at 16-bit/44.1 kHz / ~765 kb/s. Settings: `hifi_api_instances` empty, `hifi_instances []`, `hifi_health` None, active source oauth. Probe: requested `HI_RES_LOSSLESS`, delivered `LOSSLESS`.

**Root cause:** OAuth `get_stream` already sends `audioquality=HI_RES_LOSSLESS` and this client still returns `LOSSLESS` 16/44.1. Empty `hifi_api_instances` auto-discovers, but `discover_instances` only read tracker `streaming`. Live tracker JSON had `streaming: []` (hosts 504) and a live host under `api`. Discover returned [] → resolve fell back to OAuth → fail-closed or a 16/44.1 write. Catalog tags still list Hi-Res.

**Prevention:** Auto-discover `streaming` first, then tracker `api` when streaming is empty. Resolve/health then treat Hi-Fi as available and download Hi-Res from that host. Fail-closed only after that discovery still has no Hi-Res stream. Do not close #148 on synthetic tests or fail-closed alone.

## 2026-08-18 — Home insight fan would outlive a sidebar navigate

**What happened:** The fan overlay mounts on `.main` so it can cover the Home pane without a hash view. `navigate()` only tears down `#view`. Leaving the overlay on `.main` would keep the fan up after Home was gone.

**Root cause:** Overlay host ≠ view container. `#view` is replaced; `.main` is not.

**Prevention:** Call `_closeHomeInsightFan()` at the start of `navigate(view, opts)`. Sidebar `{ jump: true }` then closes the overlay. Keep `_navStack` / `.nav-back`. Do not restore the old `function navigate(view)`. Do not add a hash route for the fan.

## 2026-08-18 — Library sort pills sat low in the gold capsule

**What happened:** Library Artist / Album / Title / Plays chips used `.filter-pills` / `.pill`. Active Plays sat low in the gold capsule (more space above the letters than below). Search type chips had the same chrome: the active chip also sat flush against the search field’s gold curve.

**Root cause:** `.pill` is a 36px box with padding but was not a flex-centered box, so the label did not sit in the capsule. `.filter-pills` had horizontal padding only (`0 2px`). A 36px pill and the focused input’s 4px gold glow met across the 16px `.search-area` gap. PR 132 already named both defects and the CSS fix, but that branch stayed behind master and was never re-applied.

**Prevention:** Flex-center every `.pill` label (`display: flex; align-items: center; justify-content: center`) and `align-items: center` the row. Keep `.filter-pills` top padding (`8px 2px 0`) so an active chip cannot meet a rounded gold control above it. Do not give `.pill.active` a different height or padding. Leave `.album-search-filters .pill` at 28px. `button.pill` (Play/Shuffle, grouping, load-more) shares this chrome.

## 2026-08-18 — Library remount lost Plays, search, and the way back

**What happened:** Tetrarch opened a song/album cell from Library → Plays, landed on the album, and had no way back to that Plays list. Library and Plays in the sidebar were the only exits, and both felt like starting over.

**Root cause:** `navigate()` remounts and only saved `scrollY` in `_viewState`. Breadcrumbs are destination jumps, not a stack — album crumbs go to Library. `renderLibrary` wiped `libraryQuery` on every mount and reloaded albums/artists with `''`, so even a Library remount dropped search. `librarySort` survived as a global, but the Plays context still felt gone because there was no previous-view pop.

**Prevention:** Keep a `_navStack` of `{ view, librarySort, libraryQuery, scrollY }`. Default `navigate()` pushes the outgoing snapshot. `{ jump: true }` / `{ replace: true }` (sidebar, Sync Library) clear the stack. `{ back: true }` pops and restores library sort/query before `renderLibrary`. Do not wipe `libraryQuery` on mount. Show a quiet `.nav-back` chevron on drill-ins only when the stack is non-empty. Do not treat sidebar clicks as stack pops.

## 2026-08-18 — Albums gallery regrouped the whole library on every paint

**What happened:** Library sort pill "Album" called `GET /api/library/albums` and sat ~16–25s with zero bytes on a ~12k-row / ~1565-album library. `GET /api/library` was ~22ms.

**Root cause:** `all_albums` always called `_album_cards(db)` with no row subset. That is `db.all_tracks()` plus `find_candidates` = `combinations(N albums, 2)` (~1.2M pairs) and `assess_pair` for every pair. Scan/enrichment had already stamped `release_id` and stored assessments; the gallery ignored both. The same full-library grouping cost was already forbidden on artist click (PR 133) and Home/recent-albums (PR 137).

**Prevention:** When `release_stamps_complete()`, build gallery cards from stamped `release_id` groups. Do not call `all_tracks()` or `find_candidates` on the whole library. Attach stored `album_grouping_assessments` by reconstructing `release:` ids from left/right signatures so possible_duplicate / review / members / Various Artists / cover_url stay correct. Avoid correlated cover-art subqueries. Cold after v9 migrate (stamps incomplete): one full `_album_cards(db)` that writes every stamp, then later paints use the stamp path. A grouping decision restamps only the pair. Lock the warmed 12k gallery to the same <250ms budget as artist/release/recent-albums.

## 2026-08-18 — Lyrics panel stayed empty for years

**What happened:** Opening Lyrics on now-playing (including library files with no `.lrc` / tags, and Tidal-only streams) showed nothing. Live 1.7.6 `GET /api/lyrics/local` returned `{mode: none}` because download settings `lyrics_embed` and `lyrics_file` default off, so `metadata_write` never called `track.lyrics()`.

**Root cause:** The player was local-only (`is_local` + a disk path) and never asked Tidal. Tidal already had the sanctioned lyrics object (`text` / `subtitles`) on the download path. The panel and the library stayed empty unless someone opted into download-time writes.

**Prevention:** Keep `read_local_lyrics` first. If local is `none` and Tidal is signed in, fetch via `track.lyrics()` and cache. Enable `#btn-lyrics` for Tidal-only now-playing. Do not silently flip `lyrics_embed` / `lyrics_file`. Offer panel **Save lyrics** so a sidecar can be written for offline local playback. No Genius/web scrape.

## 2026-08-18 — Home showed two identical Continue Listening tiles

**What happened:** After v1.7.6 the Tetrarch saw two resume tiles on Home for the same track (Huelepega / Sandy, PAPO — Otra Vez) with Resume 1:58 and Resume 1:59. The pair appeared when `/Volumes/Music` was unmounted or unreachable. After a quit/reopen with the volume up, Home was one tile again. Footer `#now-playing` was not the extra copy.

**Root cause:** `renderHome` appends a `.home-wrap` before `await /home`. When the music volume is down, `/home` is slow or retried (NAS `Path.is_dir()`/`stat`, or a second navigate while the first fetch is still in flight). The second paint appended another wrap instead of replacing. `_renderContinueListening` and `_renderRecentStrip` were also append-only. `_initApp` can paint `.home-recent-section` when `/home/recent` wins the race, then `renderHome` paints it again on the same wrap. `volume_available === false` correctly adds the offline banner; that path must still leave one resume tile.

**Prevention:** At most one `.home-wrap` in the view container, one `.continue-card`, and one `.home-recent-section`. A later paint — including an overlapping delayed `/home` with `volume_available: false` — removes the previous node and appends the new one. Offline banner + one Continue Listening tile is fine; two resume tiles is not. Keep the live eyebrow **Continue Listening**. Do not add a second Now Playing section. Decision-test the delayed offline `/home` race, not only a generic second navigate.

## 2026-08-18 — Artist search tiles showed photos with no name

**What happened:** Searching Tetrarch (David Diaz) by Artist showed a grid of square photos and no readable name under or on the tiles.

**Root cause:** Search already put `item.name` in `.album-card-title`. A later `.album-card-art { height: 100%; object-fit: cover }` rule, meant for `img` inside `.album-card-art-wrap`, also hit Tidal’s sibling `div.album-card-art`. Grid stretch plus `.album-card { overflow: hidden }` then clipped `.album-card-meta`. Tidal search images used `alt: ''`.

**Prevention:** Keep square art with `aspect-ratio: 1`. Scope `height: 100%; object-fit: cover` to `.album-card-art-wrap .album-card-art`. Set `align-items: start` on `.album-grid` / `.album-gallery` so cards grow for the caption. Artist `img` alt is the name; the legend is visible title text, not overlay-only.

## 2026-08-18 — Now-playing Download shown for a file already in the library

**What happened:** Playing a downloaded track (Huelepega / Sandy, PAPO / Otra Vez) still showed `#now-download` on the now-playing bar. Repeat-one and mid-play did not matter. The footer treated the queue item as a Tidal download target.

**Root cause:** `updateNowPlayingButtons` hid Download only when `current.is_local` was truthy. Tidal-shaped queue items (search, album tracks, Show on Tidal) often have an `id` and omit `is_local` even when the same recording is on disk. `album_lookup` then forced `is_local = False` and only restored it on a `(title, artist, album)` triple against Tidal's album string, without stamping `path` / `local_path`. A leftover ISRC `path` from `_serialize_track` was ignored by the player, which also streams unless `is_local` is set.

**Prevention:** Hide `#now-download` when `is_local`, `path` / `local_path`, or the audio src is `/api/playback/local`. Stamp `is_local` plus `path` / `local_path` from album-scoped title+artist (the queried release's files), never ISRC. Clicking Download on a local track toasts "Already in your library" and must not enqueue again. The now-playing bar must name the source: `#now-source` uses the track-row `source-tag` chip and prefers the audio src (`/api/playback/local` → local, `/api/playback/stream/` → tidal) over queue flags.

## 2026-08-18 — Now-playing bar did not name Local vs Tidal

**What happened:** While a downloaded track played, the footer showed title, artist — album, and quality, but not whether audio came from the file or a Tidal stream.

**Root cause:** Track rows already paint `source-tag` / `local-tag` / `tidal-tag`. The now-playing bar did not. Queue `is_local` alone is also the wrong signal; a library match should play `/api/playback/local`.

**Prevention:** Paint `#now-source` in `.now-sub-row` with those classes and the text `local` or `tidal`. Prefer audio src, then on-disk flags vs Tidal id. Hide when idle.

## 2026-08-18 — Cold boot waited on Tidal before the sidecar was ready

**What happened:** Tauri stayed on the spinner until lifespan finished a serial Tidal `resolve_source` (Hi-Fi health, gist key refresh, OAuth restore, quality probe). Each of those calls could use the 45s download timeout against a 30s health poll. Home then awaited `/home/recent` before `navigate('home')`, and first `/api/home` paid a NAS `Path.is_dir()`/`stat` plus unused extras (completionist join, peak hours, format breakdown, best-streak, week-vs-last).

**Root cause:** Lifespan treated Tidal network and optional bot install as ready-path work. The worker already recovered before claim, but ready was written only after Tidal returned. The Home body gated first paint on a 4ms recent fetch that was not required to show the existing “Loading your library…” hint.

**Prevention:** Ready after migrate + download-job recovery. Restore Tidal silently after ready (`allow_interactive_login=False`); start the Discord bot after ready. Cap Hi-Fi / gist / quality-probe timeouts at ~2s. Do not await `/home/recent` before navigating Home. First `/api/home` returns the tiles Home actually renders and must not probe NAS or compute unused extras. Never group or scan on boot.

## 2026-08-18 — Sync Library spent minutes mutagen-reading already-tagged rows

**What happened:** After mark-and-sweep, isolated Mac Sync preserved 11,974 / 8,554 good / 3,420 skipped rows and named phases worked. First increment was 0.46s. Then `phase=repairing` sat on Synology tag reads (279/8402 at 46s; 1871/3002 at 188s). The old 90s 0/0 hang became a long repair.

**Root cause:** `_background_scan` called `_reconcile_library_rows` before the walk. `metadata_repair_worklist` selected `metadata_complete != 1 OR codec IS NULL`. Schema v7 sets `metadata_complete=0` on every non-unreadable row when release columns are added, so thousands of already-tagged tracks were mutagen-read on the NAS.

**Prevention:** Worklist is placeholder/missing identity only. Stamp complete identity in a cheap DB update. Do not open `#recycle` or already-tagged files. Discover/walk first; leftover repair is after first progress. No start-of-scan deletes.

## 2026-08-18 — Fingerprint sweep write skipped `write_transaction` after rebase onto 135

**What happened:** Rebasing scan-safety onto `717ec5a` applied the fingerprint fast-path sweep as `set_meta` + `commit`. That commit predates PR 135’s writer helper.

**Root cause:** The follow-up commit only added the DB-only recycle drop. It did not go through the new `write_transaction` contract that 135 added for every short library persist.

**Prevention:** After rebasing scanner work onto the lock-contention helper, wrap remaining `set_meta` / `record` / `remove` persists in `write_transaction`. Keep mark-and-sweep (no start-of-scan deletes) and 135’s short writer bursts together.

## 2026-08-17 — Sync Library deleted cache rows before the walk finished

**What happened:** On a clean copy of the real Mac library DB (schema v9, 11,974 rows), Sync Library stayed on `Scanning...` for 90s with `/api/library/scan/status` stuck at `{"scanning":true,"scanned":0,"total":0,"done":false}`. The isolated cache shrank to 8,554 rows before the process exited. Stale `#recycle` tracks stayed visible because the walk never completed.

**Root cause:** `_background_scan` backed up the DB, then called `drop_skipped_scan_paths()` and committed deletes before reconcile/walk finished. Status was only reset after that pre-walk work, so a Synology-backed reconcile or a locked backup looked like a 0/0 black hole. Writer transactions also stayed open across mutagen/ffmpeg reads (commit every 50 records), and full-library `_album_cards(include_artwork=True)` ran on the scan thread. A matching scan fingerprint also skipped the walk entirely, so stale `#recycle` rows could survive a later Sync.

**Prevention:** Never delete or age `scanned` rows at scan start. Mark-and-sweep skipped/stale paths only after a successful traversal, including the unchanged-fingerprint fast path (DB-only drop, no walk). An interrupted or failed scan must preserve the previous good cache. Do not read or repair rows under skipped directories. Expose a named `phase` immediately and increment `scanned` during discovery even when `total` is unknown. Stage metadata outside a writer transaction; commit short batches only. Keep the skipped-directory list centralized in `library_scanner.py`. Do not hold the scan busy state on full-library album grouping.

## 2026-08-17 — Recently Added stayed blank while a cover-art subquery scanned the library

**What happened:** Recently Added showed only the search shell and filter pills for ~3s. Warmed `/library/recent-albums` was 2.998s / 3.007s on the 11,974-row Mac library after PR 133 cut grouping from 25–53s to ~2.5–3s.

**Root cause:** The remaining cost was not page grouping. `recent_albums_page` `GROUP BY album`'d the whole library with a correlated cover-art subquery that `SCAN`ned the path PK once per album (~500–800ms on a local 12k/1.5k fixture; ~3s on NAS-backed SQLite). The endpoint then discarded that cover data and used `_album_cards`. The route also awaited the API before painting any results copy, so the wait was a blank shell.

**Prevention:** Page recency without per-album cover-art subqueries. Group only the current page titles plus already-stamped release members. Do not call `tracks_for_artist` for every page artist. Paint a Home-style `home-loading-hint` before the fetch. Lock the warmed 12-item page to the same <250ms budget as artist/release.

## 2026-08-17 — Library grouping held the SQLite writer lock until the download worker died

**What happened:** The Mac release-candidate gate saw repeated `sqlite3.OperationalError: database is locked` for minutes. A source-profile worker died at `BEGIN IMMEDIATE` while library API / scan writes were in flight. Port 8878 looked like a long scan; it was lock contention. Live v1.7.5 was left untouched.

**Root cause:** `_album_cards` called `save_grouping_assessment` inside the candidate loop. The first INSERT opened an implicit write transaction. Later `assess_pair` CPU, artwork reads, more inserts, `clear_release_ids`, and `stamp_release_ids` all ran before `commit()`. Scan/index paths did the same: `db.record()` then metadata/waveform/genre I/O before the next commit. API, scanner, enrichment, and `DownloadJobService` each open their own `LibraryDB` connection. WAL readers are fine; one reserved writer blocks every other `BEGIN IMMEDIATE`. The worker’s claim is uncaught, so a 5-second busy timeout killed the thread instead of retrying.

**Prevention:** Compute grouping, filesystem/network I/O, metadata reads, and callbacks first. Persist in one short `write_transaction`. Never hold a SQLite writer lock across that work. Multiple `LibraryDB` connections serialize writes at that helper (`BEGIN IMMEDIATE` + per-db lock). Retry a transient lock *outside* the process lock with a short acquire busy timeout — do not sit in `PRAGMA busy_timeout=5000` while holding that lock. The download worker must catch a remaining lock error and keep running to a terminal job state.

## 2026-08-17 — Post-download `rglob` walked Synology `#recycle` and stalled the worker

**What happened:** After a track finished, Downloads History showed Done while Active stayed on "Waiting to start...". The worker was busy. On a Synology library, `scan_new_downloads` used `Path.rglob("*")` on the configured download root, so it recursively entered `#recycle` and other trash trees. Large deleted folders kept the next jobs queued and pegged the worker.

**Root cause:** Local library indexing already skipped trash-like directory names through `is_skipped_scan_dir` / `os.walk` pruning. The post-download indexer did not. It also marked the job `done` and wrote History before that walk finished, so the UI looked idle while the worker was still scanning.

**Prevention:** Index the completed file path(s) directly. If a walk is required, reuse the centralized skip helpers and prune those directories. Keep the job in an `indexing` status (and show that status) until post-processing finishes, then mark `done`.

## 2026-08-17 — Full-library album grouping on a single-artist/release read

**What happened:** Artist page and release detail took 25–53s each on a 12k-row library. SQLite itself was instant. A bad release id 404'd in ~50s.

**Root cause:** `artist_albums`, `artist_album_tracks`, and `release_tracks` called `_album_cards(db)`, which is not just “group everything.” On the live Mac it ran `build_local_album_groups(db.all_tracks())` on 11,844 rows, then `find_candidates` = `combinations(1565 albums, 2)` = 1,223,830 pairs, then `assess_pair` plus SQLite writes. In-flight CPU was 98% in `normalize_text()` (`unicodedata.combining`). After the release-tracks GET, `renderLocalAlbumDetail` re-fetched artist albums only for cover. Artist/album “loading” used `skeleton-row`, which has no CSS, so the wait was a blank page. “1 albums” was both the Home hero tile and the gallery count.

**Prevention:** Group only the rows for that artist, the current recent-albums page, or a stamped release id. Do not call full-library grouping on those reads. After v9 migrate, `release_id` is NULL; a stamp miss for a real hash must recover with one full `_album_cards(db)` that writes every stamp, then return the card. A miss on a complete index 404s without walking. Skip the artist-albums cover fetch when the release payload already has `cover_url`. Use a visible Home-style loading hint, not an unstyled `skeleton-row`. Singularize both the hero tile and the gallery count.

## 2026-08-16 — Local scan indexed Synology `#recycle` as an artist

**What happened:** Artists view showed a `#recycle` heading with deleted NAS files (WAV titles like `08 Menu Groove Edit`) as if they were a real library artist.

**Root cause:** The local folder walk used `rglob("*")` with no directory-name skip. Recycle and system dirs (`#recycle`, `@eaDir`, `$RECYCLE.BIN`, `.Trash`, `lost+found`, …) were treated as music. When tags were missing, the first relative path part became the artist, so `#recycle` appeared as an artist. Duplicate scoring already penalized `#recycle` paths; the indexer did not skip them.

**Prevention:** Skip those directory names at the walk (whole component, case-insensitive). Do not match the word recycle in a track title. Drop already-indexed rows whose path contains a skipped dir so a rescan does not keep them. Hidden-dot albums stay indexed unless the name is an explicit skip.

## 2026-08-15 — Progress SSE skipped the queue counts that clear the waiting card

**What happened:** Claiming a queued job emits `progress` (and that payload already includes `queued_count`). The Active list only re-snapshotted on non-`progress` events, so the “Waiting to start…” summary stayed beside the now-running track until a later terminal or queue event.

**Root cause:** The client treated `progress` as a per-card paint and ignored the queue envelope. Separately, Cancel All marked `running`/`retrying` rows cancelled, but `_update_job` / `_mark_retrying` wrote those statuses back and broadcast `progress`, which redrew the job in Active.

**Prevention:** Apply `queued_count` / `active_count` / `paused` from progress payloads. Do not write an active job status, or emit downloading/retrying progress, after cancel has been requested or the row is already `cancelled`. If `_update_job` refuses `retrying`, `_mark_retrying` must mark cancelled and the retry loop must return — do not sleep and continue.

## 2026-08-15 — Exact quality match rejected valid Blue Lossless

**What happened:** Settings default to `HI_RES_LOSSLESS`. Tracks that Tidal only publishes as Blue Lossless failed the download gate, sat on "Waiting to start...", and could not be requeued. The Downloads badge also stayed at 1 after Clear Done / Clear All.

**Root cause:** `_require_exact_quality` required the delivered tier to equal the setting. Tidal already returns the best available stream at or below the request, so LOSSLESS FLAC was treated as a mismatch. The nav badge was a local increment/decrement that double-counted `batch_queued` and never synced from queue state, so Clear History could not hide it.

**Prevention:** Treat lossless settings as a family + ceiling. Accept FLAC `LOSSLESS`/`HI_RES`/`HI_RES_LOSSLESS` when lossless was requested; still reject AAC/HIGH. The Downloads Active list and badge are projections of `/downloads/active/snapshot` and `/downloads/queue-state`. Do not accumulate SSE cards; `batch_queued.count` is remaining queued jobs, not the last enqueue size.

## 2026-08-15 — Treated local playback as the core hello-world

**What happened:** During Cloud Agent environment setup, the first end-to-end demo indexed a synthetic local FLAC and played it in the GUI. That path works without Tidal. Catalog search, stream, and download do not.

**Root cause:** `/api/auth/status` was `not_configured` (`token.json` has null tokens). `/api/search` returns `401 Not logged in to Tidal` in that state. The UI still indexes and searches the local library, so it looks like “search works” while Tidal actions do nothing.

**Prevention:** Before claiming the product works end to end, call `GET /api/auth/status` and require `logged_in: true`. Then exercise a Tidal catalog search and a download. Local scan/playback is only a fallback when Tidal is intentionally out of scope.

## 2026-08-15 — Treated HIGH/M4A as a successful download

**What happened:** After Tidal login, `HI_RES_LOSSLESS` downloads failed with a quality mismatch. I switched `quality_audio` to `HIGH` so an M4A file landed. The user needs FLAC.

**Root cause:** This account is Hi-Res Premium (`highestSoundQuality: HI_RES`), but every OAuth client this app can use (`playbackinfopostpaywall`) still returns `HIGH` / `MP4A`. The exact-quality gate then errors, or a HIGH setting “succeeds” as lossy M4A. Public Hi-Fi API instances (the FLAC path) were all down.

**Prevention:** Do not lower quality to make a download succeed. Check subscription + raw `audioQuality`/`codecs`. FLAC requires a lossless delivery (`LOSSLESS`/`HI_RES_LOSSLESS` + `flac`), not a completed HIGH job.

## 2026-08-15 — Treated a live Tidal login as a gray "credentials saved" chip

**What happened:** After a real login, the sidebar Tidal chip stayed gray. `/api/auth/status` returns `logged_in: true` with `auth_state: credentials_ready`. The UI treated `credentials_ready` as a saved-but-offline state before the connected/green case.

**Root cause:** The presentation helper assumed `credentials_ready` meant "token on disk, session not verified." The local-only status endpoint now uses that state for a valid unexpired token.

**Prevention:** A saved unexpired token is connected. Use the default green `.connection-dot` for `logged_in` / `credentials_ready`. Keep gray only for an explicit saved-but-unverified state, which this API no longer has.
