# music-dl changelog

## Current naming note

The project is now called `music-dl`.

Migration details:

- primary CLI name: `music-dl`
- compatibility CLI alias: `tidal-dl`
- current config directory: `~/.config/music-dl/`
- legacy config directory: `~/.config/tidal-dl/`
- legacy config is migrated automatically on first run

Recommended install command:

```shell
uv tool install --from git+https://github.com/alfdav/music-dl.git#subdirectory=tidaldl-py music-dl
```

---

## v1.9.1 (2026-12-31)
- Playing a track no longer rewrites library file identity when caching its waveform, so later scans still notice changed files. Waveform peaks are cached only when the stored file identity already matches disk.
- Refreshing Tidal API keys now keeps the OAuth client that owns the current login, and a stored token is no longer retried with the wrong fallback client.
- Failed upgrades now preserve pre-existing lyrics and cover files, including when the replacement lands in another folder or uses a different audio extension.

## v1.9.0 (2026-12-29)
- The desktop app shows one update card instead of a short popup. It lists what changed in the new version, shows download progress with size and time left, explains what to check when an update fails, and offers a Report a problem button that opens GitHub with the check results filled in.
- An album whose songs are spread over several folders, such as an artist folder and a playlist folder, shows as one card again. Copies with different edition names, release years, bit depth, or identifiers stay apart, and so do albums whose own folder names differ. A year on only one folder name no longer splits an album, and a missing "En Vivo" or "Live" no longer does when at least three songs match and none differ. The first launch after this update regroups albums once. Audio files and tags are not changed.
- Hi-Res downloads and upgrades now use a Tidal login client that can stream Hi-Res audio. Existing Tidal Web logins stay on CD until you use **Reset Tidal connection** and sign in again. Upgrades that cannot deliver the requested quality now stop and remove the failed replacement instead of keeping a CD fallback ([#333](https://github.com/alfdav/music-dl/pull/333)).
- The library repairs blank metadata during its normal reconcile pass, reads tags in parallel, and extracts waveforms on first play instead of during scans. Large library lists use **Previous** / **Next** page controls instead of loading every row, and blank titles sort last ([#334](https://github.com/alfdav/music-dl/pull/334)).
- A new **Keep NAS Awake** setting touches configured music folders every 60 seconds so SMB shares stay connected, and refreshes the library when a folder returns ([#334](https://github.com/alfdav/music-dl/pull/334)).

## v1.8.2 (2026-12-24)
- Clean Up can check whether two copies hold the same audio. **Verify audio** compares the audio itself, ignoring tags and cover art, and marks each extra as bit-identical, different, or unverified. An extra whose audio is known to differ from the copy being kept is never removed automatically ([#253](https://github.com/alfdav/music-dl/pull/253)), ([#254](https://github.com/alfdav/music-dl/pull/254)), ([#258](https://github.com/alfdav/music-dl/pull/258)).
- Separate editions no longer collapse into one album card. Albums are grouped by title and folder, disc subfolders fold into their album, and copies with different edition names, bit depth, or audio stay apart. More edition names are recognized, including drumless, en vivo, unplugged, Atmos, clean, and explicit ([#253](https://github.com/alfdav/music-dl/pull/253)), ([#258](https://github.com/alfdav/music-dl/pull/258)), ([#259](https://github.com/alfdav/music-dl/pull/259)).
- A brief read failure on a network share no longer leaves tracks stuck under Unknown Artist. Failed reads are retried on a later scan, rows already damaged this way are repaired on the next scan, and tracks with no artist sort last. More untagged files get their artist and title from the folder or filename. Fixes [#246](https://github.com/alfdav/music-dl/issues/246) ([#253](https://github.com/alfdav/music-dl/pull/253)), ([#254](https://github.com/alfdav/music-dl/pull/254)), ([#258](https://github.com/alfdav/music-dl/pull/258)).
- Tracks stay in the library while their music folder is missing or cannot be read, for example when a NAS is not mounted ([#258](https://github.com/alfdav/music-dl/pull/258)).
- Opening a library page no longer removes rows from the library index. Cleanup of leftover rows runs at startup and after scans instead ([#247](https://github.com/alfdav/music-dl/pull/247)).
- Playlist sync still reports a track as downloaded or already local when Plex is unavailable or the track was removed in Plex ([#244](https://github.com/alfdav/music-dl/pull/244)).
- The first launch after this update upgrades the library index and regroups albums once, so some album cards may split or change. Saved **Group together** and **Keep separate** choices carry over, except a **Group together** choice for an album title that is now split across folders, which needs to be made again. Audio files and tags are not changed ([#253](https://github.com/alfdav/music-dl/pull/253)), ([#258](https://github.com/alfdav/music-dl/pull/258)).
- **Group together** and **Keep separate** choices stay when you rename or move an album folder. If an album is in several folders, each choice applies only to the folder it was made for, and renaming that folder means choosing again ([#274](https://github.com/alfdav/music-dl/pull/274)).
- The macOS source installer clones over HTTPS, so it no longer needs GitHub SSH access ([#264](https://github.com/alfdav/music-dl/pull/264)).
- Security: the desktop app moves to Tauri 2.13.1, which updates `glib` to 0.22.11 on Linux and clears GHSA-wrw7-89jp-8q8g. Building from source now needs Rust 1.92 ([#255](https://github.com/alfdav/music-dl/pull/255)).
- Dependency updates: tauri-plugin-process 2.4.0 ([#255](https://github.com/alfdav/music-dl/pull/255)), tauri-plugin-log 2.10.2 ([#237](https://github.com/alfdav/music-dl/pull/237)), and cookie 0.18.4 ([#229](https://github.com/alfdav/music-dl/pull/229)).

## v1.8.1 (2026-12-14)
- Verified cross-device file transfers (`safe_copy_file` / `safe_move_file` with `.part` staging, `fsync`, and full SHA-256 readback before `os.replace()`) plus `fsync` on merged segments so SMB/cross-mount copy corruptions fail closed instead of writing silent zero-filled audio files ([#239](https://github.com/alfdav/music-dl/issues/239)).
- Tidal album pages now show catalog-vs-local `.upgrade-badge` hints, a **Check for Upgrades** workflow, and a session-quality cap warning when a Lossless session cannot upgrade past CD quality ([#240](https://github.com/alfdav/music-dl/issues/240)).
- Hardened backend cancellation, media integrity, and process management: ticketed cancel ordering with cutoff timestamps and `superseded: true` reporting under enqueue races, stricter FLAC/container integrity checks, and Windows PID start-time verification when adopting or stopping managed child processes.
- The library gallery no longer freezes while it regroups albums. Candidate enumeration was quadratic: 21.2 s for a 1,500-album library, and the same stall appeared in production as a ~26 s skeleton. It is now key-bucketed, 0.019 s on the same library, with identical candidate pairs and order ([#230](https://github.com/alfdav/music-dl/pull/230)).
- The CI performance probe now measures album grouping, fails the run on a regression, and is no longer advisory, so a stall of this class cannot merge unnoticed again ([#234](https://github.com/alfdav/music-dl/pull/234)).
- Fewer redundant reads: the downloader sniffs container headers with a 16-byte read instead of reading each file twice, the GUI stops invalidating its JS/CSS on every page load, and a library rescan re-reads only files whose size, mtime, or inode changed. `POST /library/scan?force=true` keeps the old read-everything behaviour ([#232](https://github.com/alfdav/music-dl/pull/232)).

## v1.8.0 (2026-11-25)
- Playlist sync can append to a Plex music playlist. It is off unless playlist sync is on and a Plex URL and section key are set. The writer never deletes, reorders, or recreates a playlist, and treats a track you removed in Plex as removed for good ([#211](https://github.com/alfdav/music-dl/pull/211)).
- Add `scripts/playlist_sync_share_recover.sh`, a one-shot check that remounts a stale SMB download share once before a playlist fill ([#215](https://github.com/alfdav/music-dl/pull/215)).
- The library opens files by their on-disk name and matches rows by NFC key, so names with accents scan correctly on shares that store a different Unicode form. Fixes [#210](https://github.com/alfdav/music-dl/issues/210) ([#212](https://github.com/alfdav/music-dl/pull/212)).
- Add `music-dl playlist-sync --dry-run`, which runs one playlist sync cycle and prints what it would download, add, or remove. It does not download from Tidal or write to Plex; it only updates `playlist_sync.db` ([#218](https://github.com/alfdav/music-dl/pull/218)).
- A track that appears twice in one source playlist is now marked for review on its second copy instead of being planned as a second Plex add. A file already downloaded for a track is appended even when a later lookup only rates as review, and Tidal and Plex playlist pages no longer return the same entry twice ([#218](https://github.com/alfdav/music-dl/pull/218)).
- Tidal sign-in is sturdier: a stored refresh token is kept when a refresh reply leaves it out, a download started with no session is reported as needing attention instead of queued, a skipped token refresh no longer ends in 401 errors, the login confirm step is bound to the login that started it, and log redaction formatting is fixed. Healthy sessions are left alone ([#197](https://github.com/alfdav/music-dl/pull/197)).
- Account-quality refresh now re-reads the saved token under the file lock. A login, refresh, or reset in another process during the subscription lookup is kept instead of being overwritten by the stale in-memory copy.
- The GUI no longer creates its UI secret when it listens on all interfaces ([#197](https://github.com/alfdav/music-dl/pull/197)).
- The desktop window remembers its size, position, and maximized state between launches and updates.
- The desktop app stops its background server when it quits, including a server it adopted from an earlier version, and the server exits by itself if the app disappears without a clean shutdown. No more orphaned `music-dl-server` processes after a quit, update, or force-close.
- Update checks and download progress stay in the Settings About / Updates card, and a Settings badge marks an available update instead of a full-width banner.
- Library album cards are rebuilt once after catalog enrichment instead of after every lookup, and still rebuild if enrichment fails partway. Fixes [#219](https://github.com/alfdav/music-dl/issues/219) ([#220](https://github.com/alfdav/music-dl/pull/220)).
- Security: the desktop app's rustls dependency is updated to 0.23.46 for a published advisory ([#224](https://github.com/alfdav/music-dl/pull/224)).
- Security: the desktop updater moves to tauri-plugin-updater 2.14.1, which uses `zip` 9.0.5 and clears the critical `zip <= 9.0.4` advisory (Dependabot #36). The desktop MSRV is now Rust 1.90.
- Dependency updates: tauri-plugin-log 2.10.1 ([#221](https://github.com/alfdav/music-dl/pull/221)), tauri-plugin-shell 2.6.0 ([#222](https://github.com/alfdav/music-dl/pull/222)), tauri-plugin-updater 2.14.1, tauri-plugin-single-instance 2.4.5 ([#190](https://github.com/alfdav/music-dl/pull/190)), serde 1.0.229 ([#174](https://github.com/alfdav/music-dl/pull/174)), serde_json 1.0.151 ([#175](https://github.com/alfdav/music-dl/pull/175)), anyio 4.14.2 ([#187](https://github.com/alfdav/music-dl/pull/187)), urllib3 2.8.0 ([#207](https://github.com/alfdav/music-dl/pull/207)) and certifi 2026.10.19 ([#216](https://github.com/alfdav/music-dl/pull/216)).

## v1.7.13 (2026-10-09)
- Library scans no longer stop with `Python int too large to convert to SQLite INTEGER` on filesystems that report 64-bit file IDs (some SMB shares among them). File IDs are stored as signed 64-bit values, so moved folders still heal by identity. One unreadable file is skipped instead of failing the whole scan, an unreadable library folder is reported as an error and the library is kept, unreadable subfolders are no longer pruned as deleted, and older rows get their file identity filled in during a normal scan ([#209](https://github.com/alfdav/music-dl/pull/209)).
- Add the core of an append-only playlist sync. It is off and dry-run by default, nothing schedules it, and it has no endpoint or UI yet; writers, readers and scheduling come in later releases ([#208](https://github.com/alfdav/music-dl/pull/208)).
- After an update, the desktop app replaces a server left running from the previous version instead of attaching to it, but only when that server is verified as the app's own. Unverified servers and browser mode are left alone ([#206](https://github.com/alfdav/music-dl/pull/206)).
- Going back to a playlist while another playlist is still filling the queue keeps that playlist's own track count, so its list is sized correctly before the first page loads. Fixes [#201](https://github.com/alfdav/music-dl/issues/201) ([#204](https://github.com/alfdav/music-dl/pull/204)).

## v1.7.12 (2026-09-27)
- Playlists show the first page of tracks right away instead of waiting for the whole list; the rest loads in pages while you scroll or play. Going back to a playlist restores its scroll position once the list can hold it, and a rate limit on a later page keeps the rows already shown ([#194](https://github.com/alfdav/music-dl/pull/194)).
- Play no longer skips track 1 when its library path is stale. The upgrade probe no longer holds the library write lock during Tidal lookups, and local playback serves the on-disk file even when the path repair cannot get the lock ([#202](https://github.com/alfdav/music-dl/pull/202)).
- When the login session can't stream Hi-Res, downloads keep the delivered Lossless FLAC instead of failing on a quality mismatch, with one notice per session; preview clips are still refused. Tracks TIDAL no longer streams are listed separately as Unavailable on TIDAL and don't make the command exit non-zero; real failures still do. Thanks to @STEPPING3DCAD for reporting in [#188](https://github.com/alfdav/music-dl/issues/188) ([#189](https://github.com/alfdav/music-dl/pull/189)).
- Discord bot control publishes the bot process and its pid file under one lock, so a status check during start no longer forgets a running bot ([#200](https://github.com/alfdav/music-dl/pull/200)).
- Sort imports in `test_static_assets.py` so ruff passes ([#199](https://github.com/alfdav/music-dl/pull/199)).
- Settings → Playback shortcut cards show each key as its own keycap (`⌘ ⇧ Q` on macOS, `Ctrl Shift Q` elsewhere); shortcut behavior is unchanged ([#193](https://github.com/alfdav/music-dl/pull/193)).

## v1.7.11 (2026-09-11)
- Stamp album-detail / album-lookup `is_local` for guest-credit tracks when `album_artist` is missing or joined (`host; guest`), including accent-folded artist identity and Vorbis `ALBUM ARTIST` tags ([#184](https://github.com/alfdav/music-dl/pull/184)).

## v1.7.10 (2026-09-08)
- Waveform bars breathe for any playable local track by fetching peaks from the same path playback uses, not only `is_local` + `local_path` ([#177](https://github.com/alfdav/music-dl/pull/177)).
- Local playback stays live while downloads run; `/api/playback` skips token refresh and serves on-disk files without waiting on shared token or library-index locks ([#178](https://github.com/alfdav/music-dl/pull/178)).
- Upgrade and skip treat same-folder recordings as one ISRC identity: skip when a live sibling already exists, replace twins on upgrade, and migrate the live index path instead of minting `Title.flac` beside `01 - Title.flac` ([#179](https://github.com/alfdav/music-dl/pull/179)).
- Stamp `is_local` from live library identity on search, album lookup, Tidal album tracks, and playlists, then restamp album rows so leftover tags and layout-moved paths hide Download when the file is already here ([#180](https://github.com/alfdav/music-dl/pull/180)).
- Pace Tidal API and auth only; media streams use full CDN bandwidth. GUI workers follow `downloads_concurrent_max` so transfers can overlap while 429s still widen API delay ([#181](https://github.com/alfdav/music-dl/pull/181)).
- Heal stale `Artist/Artist - Album` index paths to `Artist/Album` without wiping play history, even when directory signatures already match the new tree ([#182](https://github.com/alfdav/music-dl/pull/182)).
- Playability honesty: gray local means the claimed file is unplayable; Tidal-only rows stay streamable and are not marked `playable: false` ([#182](https://github.com/alfdav/music-dl/pull/182)).

## v1.7.9 (2026-09-04)
- Keep the current lyric on-screen as it plays and add a manual Sync control; opening lyrics no longer hides heart/download or shifts the player bar ([#168](https://github.com/alfdav/music-dl/pull/168)).
- Heal moved library folders in the background without wiping play history. Vanished in-root rows stay on `missing_since` until reconcile migrates them; local playback retries once after 202/409 ([#169](https://github.com/alfdav/music-dl/pull/169)).
- History reloads after a download finishes so a new done row paints without restarting the app ([#157](https://github.com/alfdav/music-dl/pull/157)).
- Local library search matches accented titles (`Fria` finds `fría`) and keeps tagged remaster titles, albums, and Hz/bit quality in the list ([#158](https://github.com/alfdav/music-dl/pull/158)).
- New downloads keep `Artist/Album/track` and reuse a leftover matching album folder (accent-folded, `Artist - ` prefix and codec brackets stripped) instead of minting another layout. Remastered edition titles stay separate ([#159](https://github.com/alfdav/music-dl/pull/159)).
- Clean Up no longer treats remasters, deluxe/special/expanded editions, or CD rips as duplicates of the original. Same ISRC is not enough; only same-edition folder-layout twins stay auto-cleanable ([#161](https://github.com/alfdav/music-dl/pull/161)).
- Never label lossy AAC as CD lossless. AAC in M4A that reports 44100/16 stays Lossy, not `44100Hz/16bit` ([#162](https://github.com/alfdav/music-dl/pull/162)).
- Skip Upgrade when a cloned ISRC maps to different titles. Playlist dumps that share one ISRC no longer all upgrade to one Tidal track ([#163](https://github.com/alfdav/music-dl/pull/163)).
- Clean Up preview returns in a couple of seconds on large libraries by skipping a full-library `exists()` walk and capping groups ([#164](https://github.com/alfdav/music-dl/pull/164)).
- Library index stores NFC paths and collapses NFC/NFD twins of the same inode so search, album, and artist counts no longer double-count one file ([#165](https://github.com/alfdav/music-dl/pull/165)).
- Hide NAS `#recycle` trash (UGreen, Synology, and any NAS that uses that path component) from library, albums, unified search, and home — including leftover rows when Sync is skipped. Never treat `#recycle` as an artist, never rank those paths first, and do not show an album as Various Artists when it is mostly recycle files ([#166](https://github.com/alfdav/music-dl/pull/166)).
- Drop leftover library rows whose path is outside configured music roots without waiting for a full Sync. Vanished in-root files stay so the path reconciler can heal them ([#167](https://github.com/alfdav/music-dl/pull/167)).
- Give track-row source labels (`tidal` / `local`) breathing room before the download icon so they no longer sit flush ([#156](https://github.com/alfdav/music-dl/pull/156)).

## v1.7.8 (2026-08-31)
- Search accepts a pasted Tidal track, album, artist, or playlist URL (or a bare id) and resolves it for add/download instead of sending the URL to catalog search ([#154](https://github.com/alfdav/music-dl/pull/154)).
- Track search falls back to a close album-title match when Tidal returns no tracks (Clásicos de la Provincia 30 Años); artist-name queries on the Tracks pill keep their track hits.
- Artist drill-in is hybrid: local library albums plus Tidal discography.
- Albums pill search no longer regroups the whole library; local and Tidal album sections stay visually separated.
- Recent-search chips truncate the query so the dismiss control stays visible.
- Search keeps the skeleton while Tidal is still in flight, and host parsing cannot 500 on titles like `100% Pure Love`.
- Home insight cards fill the empty middle from unused `/api/home` facts (streak, most replayed, this-week genre, artist genre/counts, week vs all-time) instead of a hero-only void ([#155](https://github.com/alfdav/music-dl/pull/155)).

## v1.7.7 (2026-08-31)
- Hi-Res downloads write real 24-bit/96 kHz audio when Tidal lists the track as HiRes, instead of falling back to 16-bit/44.1 ([#149](https://github.com/alfdav/music-dl/pull/149), [#148](https://github.com/alfdav/music-dl/issues/148)).
- Hi-Res / lossless streams write a real `.flac` container instead of FLAC stuffed in `.m4a` ([#150](https://github.com/alfdav/music-dl/pull/150)).
- Keep a Tidal session alive from one machine login: tokens live outside the app; `token.json` is never wiped except Reset/logout; a new device-code OAuth is never started while a `refresh_token` can still revive; keepalive refresh plus one refresh+retry on Tidal 401 ([#152](https://github.com/alfdav/music-dl/pull/152)).
- Show now-playing lyrics from Tidal when local files have none, and allow saving a sidecar ([#143](https://github.com/alfdav/music-dl/pull/143)).
- Keep a single Home Continue Listening tile when `/home` retries while the music volume is offline ([#142](https://github.com/alfdav/music-dl/pull/142)).
- Center library sort pill labels and keep chips off the search rail ([#144](https://github.com/alfdav/music-dl/pull/144)).
- Add a quiet back arrow on drill-in views ([#145](https://github.com/alfdav/music-dl/pull/145)).
- Serve the albums gallery from release stamps instead of regrouping the whole library ([#146](https://github.com/alfdav/music-dl/pull/146)).
- Home data tiles open a local insight fan overlay ([#147](https://github.com/alfdav/music-dl/pull/147)).

## v1.7.6 (2026-08-18)
- Skip NAS trash dirs (`#recycle` and similar) from the local library scan ([#131](https://github.com/alfdav/music-dl/pull/131)).
- Stop full-library album grouping on artist and release reads ([#133](https://github.com/alfdav/music-dl/pull/133)).
- Stop post-download scans from walking library trash ([#134](https://github.com/alfdav/music-dl/pull/134)).
- Recently Added shows a loading hint and stays under 250ms warmed ([#137](https://github.com/alfdav/music-dl/pull/137)).
- Library writes no longer lock the download worker ([#135](https://github.com/alfdav/music-dl/pull/135)).
- Keep the library cache intact until Sync Library walk succeeds; skip tag repair on already-complete rows ([#136](https://github.com/alfdav/music-dl/pull/136)).
- Cold boot: sidecar ready before Tidal restore and bot start ([#138](https://github.com/alfdav/music-dl/pull/138)).
- Show artist names on search tiles ([#139](https://github.com/alfdav/music-dl/pull/139)).
- Hide now-playing Download when the track is already local, and name Local vs Tidal on the now-playing bar ([#140](https://github.com/alfdav/music-dl/pull/140)).

## v1.7.5 (2026-08-16)
- Accept Blue Lossless (LOSSLESS FLAC) when Hi-Res is requested but Tidal only publishes the track at a lower lossless tier; lossy AAC is still rejected ([#128](https://github.com/alfdav/music-dl/pull/128)).
- Drive the Downloads Active list and badge from the queue snapshot so a missed SSE event no longer leaves a stale active card.
- Remove the queued Downloads card on Cancel All, including running, retrying, and paused jobs.
- Apply remaining queue counts on progress so the waiting card drops when a job is claimed, and stop cancelled jobs from being rewritten as running or retrying.
- Cancel the job immediately when a retry status cannot be written, instead of leaving it Active through backoff.

## v1.7.4 (2026-08-15)
- Restored Tidal catalog playback and downloads at LOSSLESS / FLAC by preferring the Tidal Web OAuth client, fixing the remaining provider-side failures in [#118](https://github.com/alfdav/music-dl/issues/118) and [#125](https://github.com/alfdav/music-dl/issues/125).
- Changed upgrade jobs to request the quality Tidal actually reports for each track, so CD-quality tracks can upgrade to LOSSLESS FLAC without being rejected for lacking Max quality.
- Updated the sidebar to show connected Tidal sessions in green and replace the server count with the account plan tier using the existing quality colors.
- Existing Tidal sessions created with the Android Auto client must reset their Tidal connection and complete device login again; old tokens remain capped at HIGH / AAC.

## v1.7.3 (2026-08-14)
- Fixed GUI downloads that could report success without creating a usable file, and now preserve the real failure reason across the worker, Downloads UI, and history ([#118](https://github.com/alfdav/music-dl/issues/118)).
- Enforced the selected audio quality as an exact tier and codec contract; mismatches fail before media output is created instead of silently saving lower-quality audio.
- Improved download reliability by isolating per-thread library database connections and committing successful track registration before other writers run.
- Added deterministic, explainable duplicate-album grouping with safety vetoes and persistent user review decisions.
- Fixed Home failing on duplicate tracks with unknown durations, removed an unused full-library grouping pass from Home loading, and made future Home failures visible instead of showing a false empty-library state.
- Added repository privacy checks for local hooks and protected-branch CI.

## v1.7.2 (2026-08-08)
- Fixed Reset Tidal connection in the desktop app by using its in-app confirmation dialog.
- Fixed Tidal token expiry persistence outside UTC and repaired valid affected credentials during reconnect ([#115](https://github.com/alfdav/music-dl/issues/115)).

## v1.7.1 (2026-08-05)
- Fixed local Search and Favorites playback so downloaded tracks use their local files instead of requiring a working Tidal session.
- Added clear local/Tidal source labels and made saved-but-unverified Tidal credentials display neutrally until remote playback is confirmed.
- Fixed Recently Played grouping when the server returns timestamps in seconds.
- Loaded visible artist album artwork immediately while keeping later rows lazy.
- Stopped packaged desktop sidecar descendants when music-dl quits or updates, and isolated tests from the real user library.

## v1.7.0 (2026-08-05)
- Added quality and content filters for the current cached page of Tidal album results, with independent Max, Atmos, and Explicit badges.

## v1.6.9 (2026-07-13)
- Fixed update checks incorrectly offering an older published release to newer
  local or source builds, and made the current version appear without requiring
  a manual update check.
- Added a Settings action to reset stale Tidal credentials locally without
  restarting the app or automatically starting another OAuth request.
- Removed browser-driven Tidal keepalive polling; token refresh now remains
  demand-driven before explicit Tidal-facing actions.
- Made startup and Settings account indicators use local token/expiry state
  instead of provider-backed login validation requests.
- Made Hi-Fi discovery and status checks passive, cached tracker results for 60
  seconds, and removed stale hard-coded fallback instances.
- Serialized Hi-Fi requests across clients, limited rotation to one attempt per
  host, and stopped immediately on authentication, authorization, or rate-limit
  responses.

## v1.6.8 (2026-06-05)

- Hardened upgrade queue handling by validating direct Tidal upgrade paths
  before jobs are enqueued.
- Made library database backups WAL-safe so committed scan/cache rows are
  included in the rolling `library.db.bak` disaster-recovery copy.
- Tightened download/library DB cleanup paths so connections close on mutation
  errors.
- Updated desktop updater, OAuth default behavior, Hi-Fi status probes, and
  Discord bot playback/playlist controls.
- Bumped dependency/security updates for Tauri, `tar`, `urllib3`, `idna`, and
  `starlette`.

## v1.6.7 (2026-05-12)

- Migrate older `library.db` cache schemas that are missing legacy scan columns
  instead of leaving desktop startup stuck at daemon readiness timeout.

## v1.6.5 (2026-05-09)

### Upgrade matching

- Fixed Upgrade fallback matching for tracks whose Tidal artist list includes collaborators or whose local metadata uses collaborator separators such as `feat.`, `ft.`, `featuring`, `with`, `&`, `+`, `/`, comma, or `x`.
- Kept full artist-part matching strict enough to reject shared-prefix wrong artists such as `Drake` versus `Drake Bell`.

### Release automation

- Updated GitHub Actions workflow dependencies to Node 24 runtime-compatible action majors to avoid Node 20 action deprecation warnings.

### Desktop startup recovery

- Quarantine corrupt `~/.config/music-dl/library.db` cache files as `library.db.corrupt-*` and rebuild the schema instead of leaving the desktop app stuck at daemon readiness timeout.

### Desktop updater

- Fixed disabled updater controls caused by false boolean attributes in the GUI helper.
- Open GitHub update actions through the desktop shell external-browser helper.
- Normalize desktop updater state in the GUI and report download progress while staging updates.

## v1.6.3 (2026-05-02)

### Desktop Discord bot fix

- Bundled Discord bot sources into the packaged desktop sidecar.
- Provisioned packaged bot sources into the music-dl config directory before starting the bot.
- Installed bot dependencies on first packaged bot start when `node_modules` is missing.
- Fixed the installed-app error: `Bot deploy failed: Discord bot sources not found`.

## v1.6.2 (2026-05-02)

### Desktop release automation

- Added rolling edge desktop builds from `master` for macOS, Linux, and Windows.
- Added stable release CI support for macOS DMG and updater archive assets.
- Replaced stale rolling edge assets before upload so installers do not pick old builds.
- Documented the stable-versus-edge install flow for internal release candidates.

### DJAI Discord controls

- Added GUI-owned Discord bot lifecycle controls with live PID reuse.
- Kept Discord bot setup and status in the DJAI surface instead of forcing CLI-only setup.

## v1.6.1 (2026-04-25)

### Desktop app fixes

- Replaced the DJAI placeholder with GUI controls to save Discord bot config and start, restart, or shut down the bot service from the browser.
- Hardened the DJAI Discord bot config path so bot tokens are handled as secrets and never returned by the GUI API.
- Clarified existing Discord bot configs in the DJAI view by reusing the same fields as ghost-filled saved fields so CLI-onboarded users do not have to re-enter secrets.
- Show saved non-secret Discord IDs in the DJAI bot config fields while keeping bot tokens hidden.
- Resolve Discord app, server, channel, and user names for human-readable DJAI bot config fields when Discord lookup is available.
- Use human saved-state labels instead of raw placeholder IDs when saved Discord IDs are not real snowflakes.
- Treat placeholder/non-snowflake Discord IDs as invalid so DJAI does not present broken bot configs as ready.
- Let DJAI discover valid legacy CLI `.env` bot configs when the canonical GUI config is missing or stale.
- Added an auto-refreshing DJAI Discord remote panel with search, playlist selection, playback controls, queue view, and repeat controls in the allowed channel.
- Let Discord playlist selection queue saved Tidal playlists without copying IDs and default playlist playback to repeat-all.
- Fixed packaged app startup and login handoff problems found after v1.6.0.
- Added desktop deep-link routing and playback/library quality-of-life fixes from the post-v1.6.0 release branch.
- Persisted recently played local tracks through the backend so the Home view can recover recent playback after relaunch.
- Restored local Tauri `cargo test` reliability by creating a debug-only sidecar placeholder when no packaged backend binary exists.

### Release and installer hardening

- Bumped Python and Tauri package metadata to v1.6.1.
- Hardened the macOS quick installer so it verifies the GitHub release DMG checksum before mounting.

## v1.6.0 (2026)

### Desktop app and daemon reliability

- Added Tauri-side daemon supervision so the desktop app can launch the Python backend, poll health, and report structured startup failures.
- Added daemon metadata endpoints used by the desktop shell to verify backend readiness.
- Documented the daemon runtime path and release behavior for local and packaged desktop builds.

### Download pipeline

- Added persistent download job storage for GUI-triggered work.
- Routed GUI downloads and quality upgrades through the job service instead of transient in-memory handling.
- Added job event publishing and status reads so the frontend and bot can observe real download progress.

### Discord bot

- Documented the private Discord bot command surface, setup flow, and verification commands.
- Documented the bot onboarding wizard, shared-token handoff, and `music-dl gui --setup-bot` flow.
- Clarified that `/play` queues only and `/download` is the explicit download action.

### Release and packaging

- Declared PyInstaller as an optional build extra for desktop packaging.
- Fixed the release manifest publishing job so it checks out the repository before updating release assets.

---

## v3.1.0 (2026)

### Behavior changes

- `duplicate_action` now defaults to `copy` for configs that do not already define the setting, so duplicate ISRC hits prefer copying from an existing local source instead of prompting.

### Playlist M3U generation

- Playlist downloads now always generate a UTF-8 `.m3u8` file with relative paths
- Playlist metadata preservation was tightened so album name, album artist, and artwork survive playlist downloads
- Albums and mixes still respect `playlist_create`
- Existing configs that still use the untouched legacy `- Playlists/...` default are migrated automatically to `Playlists/...` for cleaner library ingestion

### Download correctness fixes

- Fixed live playlist downloads that were saved as `.flac` even when the downloaded container was actually MP4/M4A
- Fixed re-download path handling so canonical filenames are reused instead of drifting into `_01` duplicates when the resolved stream extension changes

### Library scanning

- Added `music-dl scan`
- Added persistent `scan_paths` management through `scan add`, `scan remove`, and `scan show`
- Added `--dry-run`, `--all`, and `--verbose`
- Added ISRC extraction for FLAC, MP3, MP4/M4A, and OGG through `mutagen`
- Added Rich progress and summary output for scan runs
- Added existence checks in `scan show`

### Documentation

- README updated for the current command surface
- Docker documentation added and aligned with the renamed app
- changelog refreshed for the `music-dl` rename

---

## v3.0.0 (2025)

Full CLI rewrite based on the current Typer engine, ported from [tidal-dl-ng](https://github.com/exislow/tidal-dl-ng).

### Core

- Replaced the old CLI with a Typer-based command tree
- Added bare URL shorthand so `music-dl <URL>` works without an explicit `dl` subcommand
- Standardized the package entrypoint around the `music-dl` CLI
- Moved packaging to `pyproject.toml`
- Dropped legacy Python support and now require Python 3.12+

### Authentication

- Added browser-based OAuth login
- Added clickable fallback links when auto-launch is unavailable
- Added token persistence with automatic refresh

### Downloads

- Added `dl --list` for URL files
- Added `dl --output` for a one-off destination override
- Added `dl_fav tracks|albums|artists|videos`
- Added `dl_fav ... --since` for date-filtered favourites
- Added richer summary output after collection downloads
- Added configurable concurrency and randomized delay controls

### Duplicate handling

- Added persistent ISRC duplicate tracking across sessions
- Added duplicate actions such as `copy`, `ask`, `redownload`, and `skip`
- Added index pruning and safer duplicate-state handling

### Paths and templates

- Replaced legacy placeholder formatting with `{token}` templates
- Added multi-disc path helpers such as `{track_volume_num_optional_CD}`
- Added more metadata-aware path tokens for IDs, dates, durations, and explicit flags

### Metadata and media handling

- Expanded metadata writing across FLAC, MP3, and MP4
- Improved lyrics handling
- Improved album artist, disc number, replay gain, and URL tagging
- Added FFmpeg auto-discovery for FLAC extraction and MP4 remuxing

### Removed legacy surface

- Removed the GUI path
- Removed older setup scripts and legacy support modules that no longer matched the current architecture

---

## Legacy history

For older project history before the current rewrite, see the upstream repository:

- [yaronzz/Tidal-Media-Downloader](https://github.com/yaronzz/Tidal-Media-Downloader)
