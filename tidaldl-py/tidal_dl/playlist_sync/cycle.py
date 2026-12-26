"""One playlist-sync cycle. Nothing here runs unless the caller asks."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any

from tidal_dl.download.api_pacing import TidalApiPacer
from tidal_dl.helper.atomic_io import try_exclusive_file_lock
from tidal_dl.playlist_sync.config import PlaylistSyncConfig, load_config, name_allowed
from tidal_dl.playlist_sync.downloads import DownloadClient, existing_library_file, service_downloader
from tidal_dl.playlist_sync.governor import Governor, is_halt_status, status_code_of
from tidal_dl.playlist_sync.ledger import Ledger, default_ledger_path
from tidal_dl.playlist_sync.matcher import isrc_key, loose_title, normalize_playlist_name
from tidal_dl.playlist_sync.models import (
    AppendResult,
    Candidate,
    CycleReport,
    DownloadResult,
    PlaylistRef,
    PlaylistReport,
    Track,
    VerifyResult,
    candidate_from_mapping,
    candidate_from_track,
    coerce_track,
)
from tidal_dl.playlist_sync.mount import download_path_available
from tidal_dl.playlist_sync.recording import DOUBT_LENGTH_SEC, SAME_LENGTH_SEC, compare, same_recording
from tidal_dl.playlist_sync.sink import PlexSink
from tidal_dl.playlist_sync.source import Source
from tidal_dl.playlist_sync.tags import read_audio_tags
from tidal_dl.playlist_sync.unicode_norm import apply_prefix_map, filesystem_spellings, nfc_path
from tidal_dl.playlist_sync.verdict import Action, LedgerStatus, Outcome, Provenance, Verdict
from tidal_dl.playlist_sync.verify import verify

LibraryLookup = Callable[[Track], list[Candidate]]
SearchFn = Callable[[Track], list[Candidate]]
TagReader = Callable[[str], dict[str, Any] | None]
AuthState = Callable[[], str]


@dataclass
class _Group:
    name: str
    tidal: PlaylistRef | None = None
    apple: PlaylistRef | None = None
    tidal_source: Source | None = None
    apple_source: Source | None = None


class _PlaylistRows:
    """One group's Plex rows with lookups built once, not per source track."""

    def __init__(self, work: _Work, rows: Sequence[Track]) -> None:
        self._work = work
        self.rows = list(rows)
        self.keys = frozenset(item.source_track_id for item in self.rows if item.source_track_id)
        self._by_title: dict[str, list[int]] = {}
        for index, row in enumerate(self.rows):
            title = loose_title(row.title)
            if title:
                self._by_title.setdefault(title, []).append(index)
        self._by_isrc: dict[str, list[int]] | None = None
        self._prepared: dict[int, Track] = {}

    def _isrc_index(self) -> dict[str, list[int]]:
        if self._by_isrc is None:
            index: dict[str, list[int]] = {}
            for position, row in enumerate(self.rows):
                code = _row_isrc(self._work, row)
                if code:
                    index.setdefault(code, []).append(position)
            self._by_isrc = index
        return self._by_isrc

    def matches(self, source_isrc: str, source_loose_title: str) -> list[tuple[Track, Track]]:
        """Rows that can match, in playlist order, paired with their prepared copy."""
        indexes = set(self._by_title.get(source_loose_title, ())) if source_loose_title else set()
        if source_isrc:
            indexes.update(self._isrc_index().get(source_isrc, ()))
        pairs: list[tuple[Track, Track]] = []
        for index in sorted(indexes):
            row = self.rows[index]
            if source_isrc:
                prepared = self._prepared.get(index)
                if prepared is None:
                    prepared = replace(row, isrc=_row_isrc(self._work, row))
                    self._prepared[index] = prepared
            else:
                prepared = replace(row, isrc="")
            pairs.append((row, prepared))
        return pairs


class _Progress:
    """Decisions made so far in one playlist, and the duplicate query over them."""

    def __init__(self) -> None:
        self._placed: list[Verdict] = []

    def place(self, verdict: Verdict) -> None:
        self._placed.append(verdict)

    def prior(self, track: Track) -> Verdict | None:
        """The earlier decision for the same recording, if this playlist has one."""
        for verdict in self._placed:
            if same_recording(track, verdict.track):
                return verdict
        return None

    def mark(self) -> int:
        return len(self._placed)

    def truncate(self, length: int) -> None:
        del self._placed[length:]


@dataclass(frozen=True)
class _Deps:
    """What one cycle may read. Never mutated after construction."""

    cfg: PlaylistSyncConfig
    ledger: Ledger
    sink: PlexSink
    governor: Governor
    day: str
    seen_at: str
    library: LibraryLookup | None
    search: SearchFn | None
    tag_reader: TagReader
    downloads: DownloadClient | None
    path_prefixes: Mapping[str, str]
    file_exists: Callable[[str], bool]


class _Work:
    """One cycle: frozen dependencies plus the state the cycle mutates."""

    def __init__(self, deps: _Deps) -> None:
        self.deps = deps
        self.report = CycleReport()
        self.isrc_by_path: dict[str, str] = {}
        self.recording_downloads: set[str] = set()
        self.plex_find_cache: dict[tuple[Any, ...], list[Track]] = {}
        self._downloads_ready: DownloadClient | None = None

    def client(self) -> DownloadClient:
        if self._downloads_ready is not None:
            return self._downloads_ready
        if self.deps.downloads is not None:
            self._downloads_ready = self.deps.downloads
            return self.deps.downloads
        self._downloads_ready = service_downloader()
        return self._downloads_ready


def read_auth_state(tidal: Any) -> str:
    """Read auth_state from an in-memory session. Does not log in or write tokens."""
    data = getattr(tidal, "data", None)
    access = getattr(data, "access_token", None) if data is not None else None
    if not access:
        return "not_configured"
    expiry = getattr(data, "expiry_time", 0) or 0
    try:
        expiry_value = expiry.timestamp() if hasattr(expiry, "timestamp") else float(expiry)
    except (TypeError, ValueError):
        return "unavailable"
    if expiry_value > 0 and expiry_value <= datetime.now(UTC).timestamp():
        return "expired"
    user = getattr(getattr(tidal, "session", None), "user", None)
    if user is None:
        return "unavailable"
    return "credentials_ready"


def local_day(now: datetime) -> str:
    if now.tzinfo is not None:
        now = now.astimezone()
    return now.date().isoformat()


def cycle_lock_path(ledger_path: str | Path) -> Path:
    """Single-flight lockfile shared by every cycle on the same ledger."""
    path = Path(ledger_path)
    return path.with_name(f"{path.name}.lock")


def run_cycle(
    now: datetime | None = None,
    *,
    settings: Any | None = None,
    sources: Sequence[Source] | None = None,
    sink: PlexSink | None = None,
    ledger: Ledger | None = None,
    downloads: DownloadClient | None = None,
    library: LibraryLookup | None = None,
    search: SearchFn | None = None,
    tag_reader: TagReader | None = None,
    clock: Callable[[], float] | None = None,
    rng: Any | None = None,
    sleep: Callable[[float], None] | None = None,
    pacer: TidalApiPacer | None = None,
    auth_state: AuthState | None = None,
    tidal: Any | None = None,
    force: bool = False,
    download_path_ready: Callable[[str], bool] | None = None,
    path_prefixes: Mapping[str, str] | None = None,
    file_exists: Callable[[str], bool] | None = None,
    plex_session: Any | None = None,
    plex_token_resolver: Callable[[], Any] | None = None,
) -> CycleReport:
    """Plan or run one append-only sync cycle.

    Disabled settings return a report and do no work. Dry-run queues nothing
    and appends nothing. Pass force to run when the setting is off.
    """
    cfg = load_config(settings)
    if not cfg.enabled and not force:
        return CycleReport(halted_reason="disabled")

    owned_ledger = ledger is None
    store: Ledger | None = None
    handle: _LibraryHandle | None = None
    work: _Work | None = None
    locks = ExitStack()
    try:
        moment = now or datetime.now(UTC).astimezone()
        day = local_day(moment)
        if auth_state is None:
            auth_state = (lambda: read_auth_state(tidal)) if tidal is not None else (lambda: "not_configured")
        ledger_path = ledger.path if ledger is not None else default_ledger_path()
        if not locks.enter_context(try_exclusive_file_lock(cycle_lock_path(ledger_path))):
            return CycleReport(halted_reason="already_running")
        store = ledger or Ledger(ledger_path)
        governor = Governor(
            ledger=store,
            day=day,
            max_per_cycle=cfg.max_per_cycle,
            max_per_day=cfg.max_per_day,
            gap_sec_min=cfg.gap_sec_min,
            gap_sec_max=cfg.gap_sec_max,
            auth_state=auth_state,
            sleep=sleep,
            rng=rng,
            pacer=pacer,
            clock=clock,
            persist_counts=not cfg.dry_run,
        )
        if not governor.auth_ok():
            return CycleReport(halted_reason=governor.halted_reason)
        ready = download_path_ready or download_path_available
        if not ready(cfg.download_base_path):
            return CycleReport(halted_reason="download_path_unavailable")

        # An injected lookup is used as-is. Otherwise one connection covers the cycle.
        if library is not None:
            lookup = library
        else:
            handle = _LibraryHandle()
            lookup = handle
        if sink is not None:
            chosen_sink = sink
        else:
            from tidal_dl.playlist_sync.plex_sink import build_plex_sink

            chosen_sink = build_plex_sink(
                cfg,
                store,
                session=plex_session,
                token_resolver=plex_token_resolver,
                clock=clock,
                sleep=sleep,
            )
        work = _Work(
            _Deps(
                cfg=cfg,
                ledger=store,
                sink=chosen_sink,
                governor=governor,
                day=day,
                seen_at=moment.isoformat(),
                library=lookup,
                search=search,
                tag_reader=tag_reader or read_audio_tags,
                downloads=downloads,
                path_prefixes=dict(path_prefixes or {}),
                file_exists=file_exists or os.path.exists,
            )
        )
        begin_cycle = getattr(chosen_sink, "begin_cycle", None)
        if callable(begin_cycle):
            begin_cycle()
        readers = list(sources) if sources is not None else _default_sources(tidal)
        groups = _collect_groups(readers, cfg.allowlist, governor, work.report)
        if not governor.halted_reason:
            for group in groups.values():
                if governor.halted_reason:
                    break
                _sync_group(work, group)
        work.report.halted_reason = governor.halted_reason
        return work.report
    except Exception:
        logging.getLogger(__name__).exception("playlist sync cycle failed")
        report = work.report if work is not None else CycleReport()
        report.halted_reason = "internal_error"
        return report
    finally:
        locks.close()
        if handle is not None:
            handle.close()
        if owned_ledger and store is not None:
            store.close()


def _default_sources(tidal: Any | None) -> list[Source]:
    if tidal is None:
        return []
    from tidal_dl.playlist_sync.tidal_source import TidalSource

    session = getattr(tidal, "session", tidal)
    return [TidalSource(session)]


def _note_source_error(
    report: CycleReport,
    source: str,
    playlist: str | None,
    exc: BaseException,
) -> None:
    report.source_errors.append(
        {
            "source": source,
            "playlist": playlist,
            "status": "source_error",
            "error": type(exc).__name__,
        }
    )


def _collect_groups(
    sources: Sequence[Source],
    allowlist: tuple[str, ...],
    governor: Governor,
    report: CycleReport,
) -> dict[str, _Group]:
    groups: dict[str, _Group] = {}
    for source in sources:
        if governor.halted_reason:
            break
        listed, error = _guard(governor, source.list_playlists)
        if governor.halted_reason:
            break
        if error is not None:
            _note_source_error(report, source.name, None, error)
            continue
        kind = source.name.casefold()
        for playlist in listed:
            if not name_allowed(playlist.name, allowlist):
                continue
            key = normalize_playlist_name(playlist.name)
            group = groups.setdefault(key, _Group(name=playlist.name))
            if kind == "tidal":
                group.tidal = playlist
                group.tidal_source = source
                group.name = playlist.name
            elif kind == "apple":
                group.apple = playlist
                group.apple_source = source
                if group.tidal is None:
                    group.name = playlist.name
    return groups


def _is_plex_error(exc: BaseException) -> bool:
    # Lazy so cycle.py does not import the Plex client while the package loads.
    from tidal_dl.playlist_sync.plex_client import PlexError

    return isinstance(exc, PlexError)


def _halted_by(exc: BaseException, governor: Governor) -> bool:
    """True when the exception is an auth or rate-limit failure that halts the cycle."""
    code = status_code_of(exc)
    if code is None or not is_halt_status(code):
        return False
    governor.note_http(code)
    return True


def _guard(
    governor: Governor,
    call: Callable[[], Any],
    *,
    plex: bool = False,
) -> tuple[Any, BaseException | None]:
    """Run one boundary call.

    A 401 or 429 halts the governor. A Plex transport error halts with
    ``plex_unavailable`` when ``plex`` is set. Any other error is returned so
    the caller can record it and carry on.
    """
    try:
        return call(), None
    except Exception as exc:  # noqa: BLE001 — a boundary error must not stop the cycle
        if plex and _is_plex_error(exc):
            governor.halt("plex_unavailable")
            return None, None
        if _halted_by(exc, governor):
            return None, None
        return None, exc


def _track_snapshot(
    report: PlaylistReport,
    cycle: CycleReport,
    progress: _Progress,
    union: list[Track],
) -> dict[str, Any]:
    return {
        "tracks": len(report.tracks),
        "needs_review": len(report.needs_review),
        "placed": progress.mark(),
        "union": len(union),
        "cycle": {name: len(value) for name, value in vars(cycle).items() if isinstance(value, list)},
        "counters": {name: value for name, value in vars(report).items() if isinstance(value, int)},
    }


def _restore_track_snapshot(
    snapshot: dict[str, Any],
    report: PlaylistReport,
    cycle: CycleReport,
    progress: _Progress,
    union: list[Track],
) -> None:
    del report.tracks[snapshot["tracks"] :]
    del report.needs_review[snapshot["needs_review"] :]
    progress.truncate(snapshot["placed"])
    del union[snapshot["union"] :]
    for name, length in snapshot["cycle"].items():
        del getattr(cycle, name)[length:]
    for name, value in snapshot["counters"].items():
        setattr(report, name, value)


def _note_track_error(
    work: _Work,
    group: _Group,
    report: PlaylistReport,
    progress: _Progress,
    track: Track,
    exc: BaseException,
) -> None:
    name_norm = normalize_playlist_name(group.name)
    row = work.deps.ledger.get_track(track.source, track.source_track_id, name_norm)
    if row is not None and row["status"] == "queued":
        work.deps.ledger.set_status(track, name_norm, LedgerStatus.SEEN, seen_at=work.deps.seen_at)
    _record(work, report, progress, Verdict(
        track=track, action=Action.REVIEW, outcome=Outcome.NEEDS_REVIEW, confidence="review",
        notes=("track_error",), error=type(exc).__name__,
    ))


def _sync_group(work: _Work, group: _Group) -> None:
    listed, error = _guard(
        work.deps.governor, lambda: work.deps.sink.list_tracks(group.name), plex=True
    )
    if work.deps.governor.halted_reason:
        return
    if error is not None:
        _note_source_error(work.report, "plex", group.name, error)
        return
    plex_tracks = [
        coerce_track(item, source="plex", playlist_name=group.name) for item in listed
    ]
    tidal_tracks = _load_tracks(work, work_source=group.tidal_source, playlist=group.tidal, name=group.name)
    if work.deps.governor.halted_reason:
        _partial(work, group, plex_tracks, tidal_tracks, [])
        return
    apple_tracks = _load_tracks(work, work_source=group.apple_source, playlist=group.apple, name=group.name)
    if work.deps.governor.halted_reason and not apple_tracks and group.apple is not None:
        _partial(work, group, plex_tracks, tidal_tracks, apple_tracks)
        return
    report = PlaylistReport(
        name=group.name,
        tidal_count=len(tidal_tracks),
        apple_count=len(apple_tracks),
        plex_count=len(plex_tracks),
    )
    union: list[Track] = list(plex_tracks)
    progress = _Progress()
    playlist_rows = _PlaylistRows(work, plex_tracks)
    for track in (*tidal_tracks, *apple_tracks):
        if work.deps.governor.halted_reason:
            break
        snapshot = _track_snapshot(report, work.report, progress, union)
        try:
            _consider(work, group, report, union, progress, playlist_rows, track)
        except Exception as exc:  # noqa: BLE001 — one track must not stop the cycle
            if _halted_by(exc, work.deps.governor):
                break
            _restore_track_snapshot(snapshot, report, work.report, progress, union)
            _note_track_error(work, group, report, progress, track, exc)
    report.union_count = len(union)
    work.report.playlists.append(report)


def _partial(
    work: _Work,
    group: _Group,
    plex_tracks: list[Track],
    tidal_tracks: list[Track],
    apple_tracks: list[Track],
) -> None:
    work.report.playlists.append(
        PlaylistReport(
            name=group.name,
            tidal_count=len(tidal_tracks),
            apple_count=len(apple_tracks),
            plex_count=len(plex_tracks),
            union_count=len(plex_tracks),
        )
    )


def _load_tracks(
    work: _Work,
    *,
    work_source: Source | None,
    playlist: PlaylistRef | None,
    name: str,
) -> list[Track]:
    if work_source is None or playlist is None or work.deps.governor.halted_reason:
        return []
    name_norm = normalize_playlist_name(name)
    stamp = playlist.last_updated or ""
    seen = work.deps.ledger.get_playlist(work_source.name, playlist.source_playlist_id)
    if seen is not None and seen["last_updated_seen"] == stamp:
        return work.deps.ledger.tracks_for(work_source.name, name_norm)
    tracks, error = _guard(work.deps.governor, lambda: list(work_source.list_tracks(playlist)))
    if work.deps.governor.halted_reason:
        return []
    if error is not None:
        _note_source_error(work.report, work_source.name, playlist.name, error)
        return []
    work.deps.ledger.upsert_playlist(work_source.name, playlist.source_playlist_id, name_norm, stamp)
    for track in tracks:
        work.deps.ledger.remember_track(track, name_norm, seen_at=work.deps.seen_at)
    work.deps.ledger.retain_membership(work_source.name, name_norm, {track.source_track_id for track in tracks})
    return tracks


@dataclass(frozen=True)
class _PlexMatch:
    state: str
    candidate: Candidate | None
    result: VerifyResult | None
    same_isrc_review: bool = False


@dataclass
class _TrackContext:
    """One track's world: each fact read at most once, only when a stage asks."""

    work: _Work
    group: _Group
    report: PlaylistReport
    union: list[Track]
    progress: _Progress
    playlist_rows: _PlaylistRows
    track: Track
    name_norm: str

    @cached_property
    def plex_match(self) -> _PlexMatch:
        state, candidate, result = _best(
            self.track, [candidate_from_track(item) for item in self.playlist_rows.rows]
        )
        same_isrc_review = False
        if state == "none" and _same_isrc_on_plex(self.track, self.playlist_rows.rows):
            state = "review"
            same_isrc_review = True
        elif state == "review" and result is not None and "isrc_title_mismatch" in result.reasons:
            same_isrc_review = True
        return _PlexMatch(state, candidate, result, same_isrc_review)

    @cached_property
    def playlist_match(self) -> tuple[str, Track | None, tuple[str, ...]]:
        return _playlist_has_song(self.track, self.playlist_rows)

    @cached_property
    def local_match(self) -> tuple[str, Candidate | None, VerifyResult | None, bool]:
        return _local(self.work, self.track, self.playlist_rows.keys)

    @cached_property
    def notes(self) -> tuple[str, ...]:
        return ("stale_library_row",) if self.local_match[3] else ()

    @cached_property
    def plex_library(self) -> tuple[str, Track | None, Candidate | None, VerifyResult | None] | None:
        return _plex_library(self.work, self.track)

    @cached_property
    def ledger_row(self) -> dict[str, Any] | None:
        return self.work.deps.ledger.get_track(self.track.source, self.track.source_track_id, self.name_norm)

    @cached_property
    def download_choice(self) -> tuple[int | None, Candidate | None, VerifyResult | None, str]:
        return _download_choice(self.work, self.track)

    def record(self, verdict: Verdict) -> None:
        _record(self.work, self.report, self.progress, verdict)

    def append(self, verdict: Verdict, tracks: list[Track], paths: list[str | None]) -> Verdict:
        if self.work.deps.cfg.dry_run:
            return verdict
        _commit(self.work, self.report, verdict)
        result = self.work.deps.sink.append(self.group.name, tracks, paths=paths)
        # An append can scan a folder and change what Plex search returns.
        self.work.plex_find_cache.clear()
        return _settle_append(verdict, result)


def _stage_present_on_playlist(ctx: _TrackContext) -> bool:
    match = ctx.plex_match
    if match.state != "confirmed":
        return False
    ctx.record(Verdict(
        track=ctx.track, action=Action.SKIP_PRESENT, outcome=Outcome.SEEN, confidence="confirmed",
        candidate=match.candidate, result=match.result, candidate_source="plex_playlist",
    ))
    return True


def _stage_removed_in_plex(ctx: _TrackContext) -> bool:
    if not _sync_added_then_removed(ctx.work, ctx.track, ctx.name_norm, ctx.playlist_rows.keys):
        return False
    _note_removed(ctx.work, ctx.report, ctx.progress, ctx.track)
    return True


def _stage_review_on_playlist(ctx: _TrackContext) -> bool:
    match = ctx.plex_match
    if match.state != "review":
        return False
    notes = ("same_isrc_in_plex_playlist",) if match.same_isrc_review else ()
    ctx.record(Verdict(
        track=ctx.track, action=Action.REVIEW, outcome=Outcome.NEEDS_REVIEW, confidence="review",
        candidate=match.candidate, result=match.result, notes=notes,
        candidate_source="plex_playlist", ledger=LedgerStatus.NEEDS_REVIEW,
    ))
    return True


def _stage_present_by_song(ctx: _TrackContext) -> bool:
    state, row, notes = ctx.playlist_match
    if state != "present" or row is None:
        return False
    ctx.record(Verdict(
        track=ctx.track, action=Action.SKIP_PRESENT, outcome=Outcome.SEEN, confidence="confirmed",
        candidate=candidate_from_track(row), notes=notes, candidate_source="plex_playlist",
    ))
    return True


def _stage_review_by_song(ctx: _TrackContext) -> bool:
    state, row, notes = ctx.playlist_match
    if state != "review":
        return False
    ctx.record(Verdict(
        track=ctx.track, action=Action.REVIEW, outcome=Outcome.NEEDS_REVIEW, confidence="review",
        candidate=candidate_from_track(row) if row is not None else None, notes=notes,
        candidate_source="plex_playlist", ledger=LedgerStatus.NEEDS_REVIEW,
    ))
    return True


def _stage_doubt_on_playlist(ctx: _TrackContext) -> bool:
    state, row, _notes = ctx.playlist_match
    if state != "doubt":
        return False
    # A confirmed local copy that is itself on the playlist settles it.
    local_state, copy, _checked, _stale = ctx.local_match
    if local_state == "confirmed" and _copy_on_playlist(ctx.work, copy, ctx.playlist_rows.keys):
        ctx.record(Verdict(
            track=ctx.track, action=Action.SKIP_PRESENT, outcome=Outcome.SEEN, confidence="confirmed",
            candidate=copy, notes=("present_by_path",), candidate_source="plex_playlist",
        ))
        return True
    ctx.record(Verdict(
        track=ctx.track, action=Action.REVIEW, outcome=Outcome.NEEDS_REVIEW, confidence="review",
        candidate=candidate_from_track(row) if row is not None else None,
        notes=("possible_playlist_duplicate",), candidate_source="plex_playlist",
        ledger=LedgerStatus.NEEDS_REVIEW,
    ))
    return True


def _stage_present_by_ledger_key(ctx: _TrackContext) -> bool:
    if not _ledger_key_on_playlist(ctx.work, ctx.track, ctx.name_norm, ctx.playlist_rows.keys):
        return False
    ctx.record(Verdict(
        track=ctx.track, action=Action.SKIP_PRESENT, outcome=Outcome.SEEN, confidence="confirmed",
        notes=("present_by_ledger_key",), candidate_source="plex_playlist",
        provenance=Provenance.LEDGER,
    ))
    return True


def _stage_duplicate_in_source(ctx: _TrackContext) -> bool:
    prior = ctx.progress.prior(ctx.track)
    if prior is None:
        return False
    # A review match already copies "review". An ISRC confirm copied "append",
    # and the dry-run then planned a second Plex add for the same recording.
    action = prior.action
    confidence = prior.confidence
    if action in (Action.APPEND, Action.DOWNLOAD):
        action = Action.REVIEW
        confidence = "review"
    ctx.record(Verdict(
        track=ctx.track, action=action, outcome=Outcome.DUPLICATE_IN_SOURCE,
        confidence=confidence, notes=("duplicate_in_source",),
    ))
    return True


def _stage_present_by_local_path(ctx: _TrackContext) -> bool:
    local_state, candidate, result, _stale = ctx.local_match
    if local_state != "confirmed":
        return False
    if not _copy_on_playlist(ctx.work, candidate, ctx.playlist_rows.keys):
        return False
    ctx.record(Verdict(
        track=ctx.track, action=Action.SKIP_PRESENT, outcome=Outcome.SEEN, confidence="confirmed",
        candidate=candidate, result=result, notes=("present_by_path",),
        candidate_source="plex_playlist",
    ))
    return True


def _stage_append_local(ctx: _TrackContext) -> bool:
    local_state, candidate, result, _stale = ctx.local_match
    if local_state != "confirmed":
        return False
    ctx.union.append(ctx.track)
    local_path = candidate.path if candidate is not None else None
    verdict = Verdict(
        track=ctx.track, action=Action.APPEND, outcome=Outcome.MATCHED_LOCAL, confidence="confirmed",
        candidate=candidate, result=result, candidate_source="local_library",
        provenance=Provenance.LOCAL_LIBRARY, local_path=local_path,
        ledger=LedgerStatus.MATCHED_LOCAL,
    )
    ctx.record(ctx.append(verdict, [ctx.track], [local_path]))
    return True


def _stage_review_local(ctx: _TrackContext) -> bool:
    local_state, candidate, result, _stale = ctx.local_match
    if local_state != "review":
        return False
    if _saved_file_retry(ctx):
        return True
    ctx.union.append(ctx.track)
    ctx.record(Verdict(
        track=ctx.track, action=Action.REVIEW, outcome=Outcome.NEEDS_REVIEW, confidence="review",
        candidate=candidate, result=result, candidate_source="local_library",
        provenance=Provenance.LOCAL_LIBRARY, ledger=LedgerStatus.NEEDS_REVIEW,
    ))
    return True


def _stage_plex_library(ctx: _TrackContext) -> bool:
    local_state, _candidate, _result, _stale = ctx.local_match
    if local_state != "none":
        return False
    hit = ctx.plex_library
    if ctx.work.deps.governor.halted_reason:
        return True
    if hit is None:
        return False
    state, plex_track, choice, verified = hit
    if state == "confirmed" and plex_track is not None:
        ctx.union.append(ctx.track)
        verdict = Verdict(
            track=ctx.track, action=Action.APPEND, outcome=Outcome.MATCHED_LOCAL,
            confidence="confirmed", candidate=choice, result=verified, notes=ctx.notes,
            candidate_source="plex_library", provenance=Provenance.PLEX_LIBRARY,
            ledger=LedgerStatus.MATCHED_LOCAL,
        )
        ctx.record(ctx.append(verdict, [plex_track], [None]))
        return True
    if state == "review":
        if _saved_file_retry(ctx):
            return True
        ctx.union.append(ctx.track)
        ctx.record(Verdict(
            track=ctx.track, action=Action.REVIEW, outcome=Outcome.NEEDS_REVIEW,
            confidence="review", candidate=choice, result=verified, notes=ctx.notes,
            candidate_source="plex_library", ledger=LedgerStatus.NEEDS_REVIEW,
        ))
        return True
    return False


def _stage_ledger_row(ctx: _TrackContext) -> bool:
    row = ctx.ledger_row
    if not row:
        return False
    if _retry_saved_file(ctx.work, ctx.group, ctx.report, ctx.union, ctx.progress, ctx.track, row):
        return True
    status = row["status"]
    if status == "download_mismatch":
        ctx.union.append(ctx.track)
        ctx.record(Verdict(
            track=ctx.track, action=Action.REVIEW, outcome=Outcome.DOWNLOAD_MISMATCH,
            confidence="review", notes=(*ctx.notes, "download_mismatch"),
            ledger=LedgerStatus.DOWNLOAD_MISMATCH,
        ))
        return True
    if row["last_failure_day"] == ctx.work.deps.day and status == "unobtainable":
        ctx.union.append(ctx.track)
        ctx.record(Verdict(
            track=ctx.track, action=Action.UNOBTAINABLE, outcome=Outcome.UNOBTAINABLE,
            confidence="reject", notes=ctx.notes, ledger=LedgerStatus.UNOBTAINABLE,
        ))
        return True
    if row["last_failure_day"] == ctx.work.deps.day and status == "failed":
        ctx.union.append(ctx.track)
        ctx.record(Verdict(
            track=ctx.track, action=Action.DOWNLOAD, outcome=Outcome.FAILED, confidence="reject",
            notes=ctx.notes,
        ))
        return True
    return False


def _stage_unavailable(ctx: _TrackContext) -> bool:
    if ctx.track.available:
        return False
    ctx.union.append(ctx.track)
    ctx.record(Verdict(
        track=ctx.track, action=Action.UNOBTAINABLE, outcome=Outcome.UNOBTAINABLE,
        confidence="reject", notes=ctx.notes, failure_day=ctx.work.deps.day,
        ledger=LedgerStatus.UNOBTAINABLE,
    ))
    return True


def _stage_download(ctx: _TrackContext) -> bool:
    download_id, candidate, result, choice = ctx.download_choice
    if choice == "review":
        ctx.union.append(ctx.track)
        ctx.record(Verdict(
            track=ctx.track, action=Action.REVIEW, outcome=Outcome.NEEDS_REVIEW, confidence="review",
            candidate=candidate, result=result, notes=ctx.notes,
            candidate_source="tidal_search" if ctx.track.source.casefold() == "apple" else None,
            ledger=LedgerStatus.NEEDS_REVIEW,
        ))
        return True
    if choice == "unmatched" or download_id is None:
        ctx.union.append(ctx.track)
        ctx.record(Verdict(
            track=ctx.track, action=Action.REVIEW, outcome=Outcome.UNMATCHED, confidence="reject",
            notes=ctx.notes, ledger=LedgerStatus.UNMATCHED,
        ))
        return True
    ctx.union.append(ctx.track)
    source = "tidal_search" if ctx.track.source.casefold() == "apple" else None
    if ctx.work.deps.cfg.dry_run:
        _plan_download(
            ctx.work, ctx.report, ctx.progress, ctx.track, candidate, result,
            notes=ctx.notes, candidate_source=source,
        )
    else:
        _run_download(
            ctx.work, ctx.group, ctx.report, ctx.progress, ctx.track, download_id,
            candidate, result, notes=ctx.notes, candidate_source=source,
            expected_status=(ctx.ledger_row or {}).get("status"),
        )
    return True


_STAGES = (
    _stage_present_on_playlist,
    _stage_removed_in_plex,
    _stage_review_on_playlist,
    _stage_present_by_song,
    _stage_review_by_song,
    _stage_doubt_on_playlist,
    _stage_present_by_ledger_key,
    _stage_duplicate_in_source,
    _stage_present_by_local_path,
    _stage_append_local,
    _stage_review_local,
    _stage_plex_library,
    _stage_ledger_row,
    _stage_unavailable,
    _stage_download,
)


def _consider(
    work: _Work,
    group: _Group,
    report: PlaylistReport,
    union: list[Track],
    progress: _Progress,
    playlist_rows: _PlaylistRows,
    track: Track,
) -> None:
    """Decide one track by walking the precedence stages in order."""
    ctx = _TrackContext(
        work=work,
        group=group,
        report=report,
        union=union,
        progress=progress,
        playlist_rows=playlist_rows,
        track=track,
        name_norm=normalize_playlist_name(group.name),
    )
    for stage in _STAGES:
        if stage(ctx):
            return


def _deferred_by_cap(work: _Work) -> bool:
    return work.deps.governor.halted_reason is None and not work.deps.governor.can_download()


def _recording_key(track: Track) -> str:
    code = isrc_key(track.isrc)
    if code:
        return code
    return f"{track.source}:{track.source_track_id}"


def _skip_duplicate_download(
    work: _Work,
    report: PlaylistReport,
    progress: _Progress,
    track: Track,
    candidate: Candidate | None,
    result: VerifyResult | None,
    notes: tuple[str, ...],
    *,
    candidate_source: str | None,
) -> bool:
    key = _recording_key(track)
    if key not in work.recording_downloads:
        return False
    _record(work, report, progress, Verdict(
        track=track, action=Action.DOWNLOAD, outcome=Outcome.DEFERRED_DUPLICATE,
        confidence="confirmed", candidate=candidate, result=result,
        notes=(*notes, "downloaded_this_cycle"), candidate_source=candidate_source,
    ))
    return True


def _plan_download(
    work: _Work,
    report: PlaylistReport,
    progress: _Progress,
    track: Track,
    candidate: Candidate | None,
    result: VerifyResult | None,
    notes: tuple[str, ...] = (),
    *,
    candidate_source: str | None = None,
) -> None:
    if _skip_duplicate_download(
        work, report, progress, track, candidate, result, notes, candidate_source=candidate_source
    ):
        return
    verdict = Verdict(
        track=track, action=Action.DOWNLOAD, outcome=Outcome.PLANNED, confidence="confirmed",
        candidate=candidate, result=result, notes=notes, candidate_source=candidate_source,
    )
    if not work.deps.governor.can_download():
        deferred = Outcome.DEFERRED_CAP if _deferred_by_cap(work) else Outcome.SKIPPED
        _record(work, report, progress, replace(verdict, outcome=deferred))
        return
    work.recording_downloads.add(_recording_key(track))
    work.deps.governor.cycle_count += 1
    report.to_download += 1
    _record(work, report, progress, replace(verdict, ledger=LedgerStatus.SEEN))


def _run_download(
    work: _Work,
    group: _Group,
    report: PlaylistReport,
    progress: _Progress,
    track: Track,
    download_id: int,
    candidate: Candidate | None,
    result: VerifyResult | None,
    notes: tuple[str, ...] = (),
    *,
    candidate_source: str | None = None,
    expected_status: str | None = None,
) -> None:
    if _skip_duplicate_download(
        work, report, progress, track, candidate, result, notes, candidate_source=candidate_source
    ):
        return
    planned = Verdict(
        track=track, action=Action.DOWNLOAD, outcome=Outcome.PLANNED, confidence="confirmed",
        candidate=candidate, result=result, notes=notes, candidate_source=candidate_source,
    )
    name_norm = normalize_playlist_name(report.name)
    if not work.deps.ledger.claim_queued(
        track, name_norm, seen_at=work.deps.seen_at, expected_status=expected_status
    ):
        _record(work, report, progress, replace(
            planned, outcome=Outcome.SKIPPED, notes=(*notes, "already_claimed"),
        ))
        return

    def once() -> DownloadResult:
        client = work.client()
        bind = getattr(client, "bind_lookup", None)
        if callable(bind):
            bind(track, work.deps.library, work.deps.file_exists)
        client.enqueue_download([download_id])
        return client.wait_for(download_id)

    outcome = work.deps.governor.download(once)
    if outcome is None:
        deferred = Outcome.DEFERRED_CAP if _deferred_by_cap(work) else Outcome.SKIPPED
        _record(work, report, progress, replace(planned, outcome=deferred, ledger=LedgerStatus.SEEN))
        return

    report.to_download += 1
    if is_halt_status(outcome.http_status) or outcome.status != "completed":
        _record(work, report, progress, Verdict(
            track=track, action=Action.DOWNLOAD, outcome=Outcome.FAILED, confidence="reject",
            candidate=candidate, result=result, notes=notes, candidate_source=candidate_source,
            failure_day=work.deps.day, ledger=LedgerStatus.FAILED,
        ))
        return

    # Claim the recording only once a download actually completed, so a cap
    # deferral or failure leaves sibling playlists free to try it.
    work.recording_downloads.add(_recording_key(track))
    checked, file_path = _post_download(work, track, outcome)
    if checked is None:
        path = file_path or None
        verdict = Verdict(
            track=track, action=Action.APPEND, outcome=Outcome.ADDED, confidence="confirmed",
            candidate=candidate, result=result, notes=notes, candidate_source=candidate_source,
            provenance=Provenance.DOWNLOADED, local_path=path, ledger=LedgerStatus.DOWNLOADED,
        )
        _commit(work, report, verdict)
        verdict = _settle_append(verdict, work.deps.sink.append(group.name, [track], paths=[path]))
        work.plex_find_cache.clear()
        _record(work, report, progress, verdict)
        return

    mismatch_candidate, mismatch = checked
    _record(work, report, progress, Verdict(
        track=track, action=Action.REVIEW, outcome=Outcome.DOWNLOAD_MISMATCH,
        confidence=mismatch.confidence, candidate=mismatch_candidate, result=mismatch,
        notes=notes, candidate_source="downloaded_file", provenance=Provenance.DOWNLOADED,
        failure_day=work.deps.day, ledger=LedgerStatus.DOWNLOAD_MISMATCH,
    ))


def _post_download(
    work: _Work,
    track: Track,
    outcome: DownloadResult,
) -> tuple[tuple[Candidate, VerifyResult] | None, str]:
    looked_up = apply_prefix_map(outcome.path or "", work.deps.path_prefixes)
    opened = _path_opens(work, looked_up) if looked_up else ""
    if not opened:
        opened = looked_up
    if not opened:
        opened = _existing_library_path(work, track) or ""
    if not opened:
        return _downloaded_file_not_found(), ""
    tags = work.deps.tag_reader(opened)
    if not tags:
        empty = Candidate(id=opened, title="", artist="", duration=None, isrc=None)
        return (empty, verify(track, empty)), opened
    candidate = candidate_from_mapping({**tags, "id": opened, "path": opened})
    result = verify(track, candidate)
    if result.confidence == "confirmed":
        return None, opened
    return (candidate, result), opened


def _existing_library_path(work: _Work, track: Track) -> str | None:
    """On-disk path of an ISRC library row whose file is still on disk."""
    return existing_library_file(work.deps.library, track, work.deps.file_exists)


def _downloaded_file_not_found() -> tuple[Candidate, VerifyResult]:
    empty = Candidate(id="", title="", artist="", duration=None, isrc=None)
    result = VerifyResult(
        artist_ok=False,
        title_ok=False,
        duration_ok=False,
        isrc_ok=False,
        version_ok=False,
        confidence="reject",
        reasons=("downloaded_file_not_found",),
    )
    return empty, result


def _download_choice(
    work: _Work,
    track: Track,
) -> tuple[int | None, Candidate | None, VerifyResult | None, str]:
    if track.source.casefold() == "apple":
        return _apple_choice(work, track)
    track_id = _as_int(track.source_track_id)
    if track_id is None:
        return None, None, None, "unmatched"
    return track_id, None, None, "download"


def _apple_choice(
    work: _Work,
    track: Track,
) -> tuple[int | None, Candidate | None, VerifyResult | None, str]:
    if work.deps.search is None:
        return None, None, None, "unmatched"
    passing: list[tuple[Candidate, VerifyResult]] = []
    borderline: list[tuple[Candidate, VerifyResult]] = []
    for candidate in work.deps.search(track) or []:
        result = verify(track, candidate)
        if result.confidence == "confirmed":
            passing.append((candidate, result))
        elif result.confidence == "review":
            borderline.append((candidate, result))
    if len(passing) > 1 or borderline:
        candidate, result = (passing or borderline)[0]
        if len(passing) > 1:
            result = replace(result, reasons=(*result.reasons, "multiple_search_matches"))
        return None, candidate, result, "review"
    if len(passing) == 1:
        candidate, result = passing[0]
        track_id = _as_int(candidate.id)
        if track_id is None:
            return None, candidate, result, "unmatched"
        return track_id, candidate, result, "download"
    return None, None, None, "unmatched"


def _local(
    work: _Work,
    track: Track,
    keys: frozenset[str] = frozenset(),
) -> tuple[str, Candidate | None, VerifyResult | None, bool]:
    """Return match state plus whether every library row pointed at a missing file.

    When several local copies confirm, the copy already on the playlist wins.
    """
    if work.deps.library is None:
        return "none", None, None, False
    stale = False
    live: list[Candidate] = []
    for candidate in work.deps.library(track) or []:
        spellings = [item for item in filesystem_spellings(candidate.path) if item]
        live_path = next((item for item in spellings if work.deps.file_exists(item)), "")
        if not live_path:
            stale = True
            continue
        if live_path != candidate.path:
            candidate = replace(candidate, path=live_path)
        live.append(candidate)
    state, chosen, result = _best(track, live)
    if state == "confirmed" and len(live) > 1 and keys and not _copy_on_playlist(work, chosen, keys):
        for candidate in live:
            if candidate is chosen or not _copy_on_playlist(work, candidate, keys):
                continue
            checked = verify(track, candidate)
            if checked.confidence == "confirmed":
                return "confirmed", candidate, checked, False
    if state != "none":
        return state, chosen, result, False
    return "none", None, None, stale


def _copy_on_playlist(work: _Work, candidate: Candidate | None, keys: set[str]) -> bool:
    """True when this local file is a Plex item already on the playlist."""
    if candidate is None or not candidate.path:
        return False
    local = str(getattr(work.deps.cfg, "plex_local_prefix", "") or "")
    server = str(getattr(work.deps.cfg, "plex_server_prefix", "") or "")
    if not local or not server:
        return False
    mapped = apply_prefix_map(nfc_path(candidate.path), {local: server})
    key = work.deps.ledger.get_plex_rating_key(mapped)
    return key is not None and key in keys


def _path_opens(work: _Work, path: str) -> str:
    """Spelling that opens, or empty. NFC stays the key for maps and the ledger."""
    for spelling in filesystem_spellings(path):
        if spelling and work.deps.file_exists(spelling):
            return spelling
    return ""


def _mapped_local_path(work: _Work, server_path: str) -> str:
    """Plex server path to the local path. Comparisons stay on NFC."""
    if not server_path:
        return ""
    server = str(getattr(work.deps.cfg, "plex_server_prefix", "") or "")
    local = str(getattr(work.deps.cfg, "plex_local_prefix", "") or "")
    if server and local:
        return apply_prefix_map(nfc_path(server_path), {server: local})
    return nfc_path(server_path)


def _row_isrc(work: _Work, row: Track) -> str:
    """ISRC on the row, or from its audio tags. Cached per NFC path for the cycle."""
    direct = isrc_key(row.isrc)
    if direct:
        return direct
    local = _mapped_local_path(work, row.path)
    if not local:
        return ""
    key = nfc_path(local)
    if key in work.isrc_by_path:
        return work.isrc_by_path[key]
    opened = _path_opens(work, local)
    found = ""
    if opened:
        try:
            tags = work.deps.tag_reader(opened)
        except Exception:  # noqa: BLE001 — a bad tag read is a missing ISRC, not a cycle stop
            tags = None
        if isinstance(tags, dict):
            found = isrc_key(None if tags.get("isrc") is None else str(tags.get("isrc")))
    work.isrc_by_path[key] = found
    return found


def _artist_decoration_note(artist: str) -> str:
    """Report hint only. Never used to skip or confirm a row."""
    text = artist or ""
    if "●" in text or "4.40" in text or "440" in text:
        return "artist_decoration"
    return ""


def _isrc_notes(row: Track, note: str) -> tuple[str, ...]:
    extra = _artist_decoration_note(row.artist)
    if extra:
        return (note, extra)
    return (note,)


def _ledger_key_on_playlist(
    work: _Work,
    track: Track,
    name_norm: str,
    keys: frozenset[str],
) -> bool:
    """True when this source row's saved rating key is still on the playlist."""
    row = work.deps.ledger.get_track(track.source, track.source_track_id, name_norm)
    if row is None:
        return False
    key = row.get("plex_rating_key")
    if key is None or str(key) == "":
        return False
    return str(key) in keys


def _playlist_has_song(
    track: Track,
    playlist_rows: _PlaylistRows,
) -> tuple[str, Track | None, tuple[str, ...]]:
    """Is this song already on the playlist as another file?

    Same ISRC and lengths within 3 s is present, whatever the artist spelling
    or title. Same ISRC with lengths more than 3 s apart, or with a length
    missing, is review and never an add. A different known ISRC does not skip
    the title rules: the same loose title, lead artist, and length is review,
    not present. A live tag on exactly one side ("live", "en vivo", "ao vivo")
    is another recording. With no ISRC to compare, a different known lead
    artist is another song.
    """
    source_isrc = isrc_key(track.isrc)
    isrc_review: Track | None = None
    isrc_unknown: Track | None = None
    same_title_other_isrc: Track | None = None
    doubt: Track | None = None
    for row, prepared in playlist_rows.matches(source_isrc, loose_title(track.title)):
        evidence = compare(track, prepared)
        if evidence.isrc_equal:
            if evidence.duration_delta is None:
                isrc_unknown = isrc_unknown or row
                continue
            if evidence.duration_delta <= SAME_LENGTH_SEC:
                return "present", row, _isrc_notes(row, "present_by_isrc")
            isrc_review = isrc_review or row
            continue
        if not evidence.loose_title_equal:
            continue
        known = evidence.source_artist_known and evidence.candidate_artist_known
        if known and not evidence.lead_equal:
            continue
        if evidence.duration_delta is None:
            doubt = doubt or row
            continue
        if evidence.duration_delta > DOUBT_LENGTH_SEC:
            continue
        if evidence.duration_delta > SAME_LENGTH_SEC or not known:
            doubt = doubt or row
            continue
        if evidence.isrc_conflict:
            # Same loose title and lead, length within 3 s, but not the same code.
            # Only a live tag on exactly one side is another recording.
            if evidence.live_tag_differs:
                continue
            same_title_other_isrc = same_title_other_isrc or row
            continue
        return "present", row, ("present_by_title_length",)
    if isrc_review is not None:
        return "review", isrc_review, _isrc_notes(isrc_review, "isrc_length_mismatch")
    if isrc_unknown is not None:
        return "review", isrc_unknown, _isrc_notes(isrc_unknown, "isrc_length_unknown")
    if same_title_other_isrc is not None:
        return "review", same_title_other_isrc, ("possible_playlist_duplicate",)
    if doubt is not None:
        return "doubt", doubt, ()
    return "none", None, ()


def _plex_library(
    work: _Work,
    track: Track,
) -> tuple[str, Track | None, Candidate | None, VerifyResult | None] | None:
    finder = getattr(work.deps.sink, "find", None)
    if finder is None:
        return None
    key = (track.source, track.source_track_id, track.title, track.artist, track.duration, track.isrc)
    if key in work.plex_find_cache:
        found = list(work.plex_find_cache[key])
    else:
        found, error = _guard(work.deps.governor, lambda: list(finder(track) or []), plex=True)
        if error is not None:
            raise error
        if not found:
            if not work.deps.governor.halted_reason:
                work.plex_find_cache[key] = []
            return None
        found = list(found)
        work.plex_find_cache[key] = list(found)
    if not found:
        return None
    state, candidate, result = _judge(track, [candidate_from_track(item) for item in found])
    if state == "none":
        return None
    chosen = None
    if candidate is not None:
        chosen = next((item for item in found if item.source_track_id == candidate.id), found[0])
    return state, chosen, candidate, result


def _judge(
    track: Track,
    candidates: list[Candidate],
) -> tuple[str, Candidate | None, VerifyResult | None]:
    confirmed: list[tuple[Candidate, VerifyResult]] = []
    review: list[tuple[Candidate, VerifyResult]] = []
    for candidate in candidates:
        result = verify(track, candidate)
        if result.confidence == "confirmed":
            confirmed.append((candidate, result))
        elif result.confidence == "review":
            review.append((candidate, result))
    if len(confirmed) > 1 or review:
        pair = confirmed[0] if confirmed else review[0]
        candidate, result = pair
        if len(confirmed) > 1:
            result = replace(result, reasons=(*result.reasons, "multiple_plex_matches"))
        return "review", candidate, result
    if len(confirmed) == 1:
        return "confirmed", confirmed[0][0], confirmed[0][1]
    return "none", None, None


def _best(
    track: Track,
    candidates: list[Candidate],
) -> tuple[str, Candidate | None, VerifyResult | None]:
    review: tuple[Candidate, VerifyResult] | None = None
    for candidate in candidates:
        result = verify(track, candidate)
        if result.confidence == "confirmed":
            return "confirmed", candidate, result
        if result.confidence == "review" and review is None:
            review = (candidate, result)
    if review is not None:
        return "review", review[0], review[1]
    return "none", None, None


def _same_isrc_on_plex(track: Track, plex_tracks: list[Track]) -> bool:
    code = isrc_key(track.isrc)
    if not code:
        return False
    return any(isrc_key(item.isrc) == code for item in plex_tracks)


def _record(
    work: _Work,
    report: PlaylistReport,
    progress: _Progress,
    verdict: Verdict,
) -> dict[str, Any]:
    """The single writer. Turns a decision into every side effect it causes."""
    entry = verdict.to_entry()
    report.tracks.append(entry)
    progress.place(verdict)
    _route(work, report, verdict, entry)
    name_norm = normalize_playlist_name(report.name)
    if verdict.ledger is not None:
        work.deps.ledger.set_status(
            verdict.track,
            name_norm,
            verdict.ledger,
            seen_at=work.deps.seen_at,
            last_failure_day=verdict.failure_day,
            plex_rating_key=verdict.rating_key,
            local_path=verdict.local_path,
        )
    elif verdict.outcome is Outcome.REMOVED_IN_PLEX and verdict.rating_key:
        work.deps.ledger.set_plex_rating_key(verdict.track, name_norm, verdict.rating_key)
    return entry


def _commit(work: _Work, report: PlaylistReport, verdict: Verdict) -> None:
    """Write the ledger before an append, so a raised append leaves a retryable row."""
    if verdict.ledger is None:
        return
    work.deps.ledger.set_status(
        verdict.track,
        normalize_playlist_name(report.name),
        verdict.ledger,
        seen_at=work.deps.seen_at,
        local_path=verdict.local_path,
    )


# Outcomes that still describe a copy already on disk or just downloaded.
# A later Plex settle must not drop that copy out of its provenance bucket.
_HELD_COPY = {
    Outcome.ADDED,
    Outcome.MATCHED_LOCAL,
    Outcome.PENDING_PLEX,
    Outcome.DRY_RUN,
    Outcome.FAILED,
    Outcome.REFUSED_SMART,
    Outcome.UNMAPPED_PATH,
    Outcome.REMOVED_IN_PLEX,
    Outcome.PLEX_UNAVAILABLE,
}


def _route(work: _Work, report: PlaylistReport, verdict: Verdict, entry: dict[str, Any]) -> None:
    """Bucket routing derived from the decision, never from the call site."""
    cycle = work.report
    outcome = verdict.outcome
    if outcome in _HELD_COPY:
        if verdict.provenance is Provenance.DOWNLOADED:
            cycle.downloaded.append(entry)
        if verdict.provenance in (Provenance.LOCAL_LIBRARY, Provenance.PLEX_LIBRARY):
            report.already_local += 1
    if outcome in (Outcome.ADDED, Outcome.MATCHED_LOCAL):
        cycle.added.append(entry)
    elif outcome is Outcome.NEEDS_REVIEW:
        report.needs_review.append(entry)
        cycle.needs_review.append(entry)
    elif outcome is Outcome.DOWNLOAD_MISMATCH:
        report.needs_review.append(entry)
        cycle.needs_review.append(entry)
        # Only a mismatch found on this cycle's download is new; a retry of an
        # already-recorded mismatch is reviewed without re-reporting it.
        if verdict.provenance is Provenance.DOWNLOADED:
            cycle.download_mismatch.append(entry)
    elif outcome is Outcome.UNMATCHED:
        report.unmatched += 1
        cycle.unmatched.append(entry)
    elif outcome is Outcome.UNOBTAINABLE:
        report.unobtainable += 1
        cycle.unobtainable.append(entry)
    elif outcome is Outcome.DUPLICATE_IN_SOURCE:
        report.duplicates_in_source += 1
    elif outcome is Outcome.REMOVED_IN_PLEX:
        report.removed_in_plex += 1
        cycle.removed_in_plex.append(entry)
    elif outcome is Outcome.PENDING_PLEX:
        cycle.pending_plex.append(entry)
    elif outcome is Outcome.DEFERRED_CAP:
        report.to_download += 1
        cycle.skipped.append(entry)
    elif outcome is Outcome.PLEX_UNAVAILABLE:
        work.deps.governor.halt("plex_unavailable")
    elif outcome in (Outcome.FAILED, Outcome.REFUSED_SMART, Outcome.UNMAPPED_PATH):
        if verdict.action is Action.DOWNLOAD:
            cycle.skipped.append(entry)
        else:
            cycle.plex_errors.append(entry)
    elif outcome in (Outcome.SKIPPED, Outcome.DEFERRED_DUPLICATE):
        cycle.skipped.append(entry)


_APPEND_OK = {"added", "already_present"}
_PLEX_ERRORS = {"refused_smart", "unmapped_path", "failed"}


def _settle_append(verdict: Verdict, result: AppendResult) -> Verdict:
    """Fold the sink's answer back into the decision."""
    status = result.status
    rating = str(result.rating_keys[0]) if result.rating_keys else None
    if status in _APPEND_OK:
        return replace(verdict, outcome=Outcome.ADDED, ledger=LedgerStatus.ADDED, rating_key=rating)
    if status == "pending_plex":
        return replace(verdict, outcome=Outcome.PENDING_PLEX)
    if status == "removed_in_plex":
        return replace(
            verdict,
            action=Action.SKIP_REMOVED,
            outcome=Outcome.REMOVED_IN_PLEX,
            candidate=None,
            result=None,
            notes=("removed_in_plex",),
            ledger=None,
            rating_key=rating,
        )
    if status == "dry_run":
        return replace(verdict, outcome=Outcome.DRY_RUN, ledger=None)
    if status == "plex_unavailable":
        return replace(
            verdict,
            action=Action.HALTED,
            outcome=Outcome.PLEX_UNAVAILABLE,
            candidate=None,
            result=None,
            notes=("plex_unavailable",),
            ledger=None,
            detail=result.detail or None,
        )
    return replace(
        verdict,
        outcome=Outcome(status),
        detail=result.detail or None,
        ledger=verdict.ledger if status in _PLEX_ERRORS else None,
    )


def _sync_added_then_removed(
    work: _Work,
    track: Track,
    name_norm: str,
    keys: frozenset[str],
) -> bool:
    """True when sync added this rating key and the playlist no longer has it."""
    row = work.deps.ledger.get_track(track.source, track.source_track_id, name_norm)
    if row is None:
        return False
    key = row.get("plex_rating_key")
    if key is None or str(key) == "":
        return False
    rating_key = str(key)
    if rating_key not in work.deps.ledger.plex_added_keys(name_norm):
        return False
    return rating_key not in keys


def _note_removed(
    work: _Work,
    report: PlaylistReport,
    progress: _Progress,
    track: Track,
) -> None:
    _record(work, report, progress, Verdict(
        track=track, action=Action.SKIP_REMOVED, outcome=Outcome.REMOVED_IN_PLEX,
        confidence="confirmed", notes=("removed_in_plex",),
    ))


def _file_is_missing(work: _Work, local_path: str) -> bool:
    return _path_opens(work, local_path) == ""


def _note_file_missing(
    work: _Work,
    report: PlaylistReport,
    progress: _Progress,
    track: Track,
) -> None:
    _record(work, report, progress, Verdict(
        track=track, action=Action.REVIEW, outcome=Outcome.NEEDS_REVIEW, confidence="review",
        notes=("file_missing",),
    ))


def _saved_file_retry(ctx: _TrackContext) -> bool:
    """Append a downloaded file even when a later lookup only rates as review."""
    row = ctx.ledger_row
    if not row:
        return False
    return _retry_saved_file(ctx.work, ctx.group, ctx.report, ctx.union, ctx.progress, ctx.track, row)


def _retry_saved_file(
    work: _Work,
    group: _Group,
    report: PlaylistReport,
    union: list[Track],
    progress: _Progress,
    track: Track,
    row: dict[str, Any],
) -> bool:
    """Retry a saved file into Plex. A missing download is reviewed, not queued."""
    status = str(row["status"])
    local_path = str(row.get("local_path") or "")
    opened = _path_opens(work, local_path) if local_path else ""
    if status == "downloaded":
        union.append(track)
        _replay_append(work, group, report, progress, track, opened or local_path, LedgerStatus.DOWNLOADED)
        return True
    if status == "matched_local" and opened:
        union.append(track)
        _replay_append(work, group, report, progress, track, opened, LedgerStatus.MATCHED_LOCAL)
        return True
    return False


def _replay_append(
    work: _Work,
    group: _Group,
    report: PlaylistReport,
    progress: _Progress,
    track: Track,
    local_path: str,
    ledger: LedgerStatus,
) -> None:
    if _file_is_missing(work, local_path):
        _note_file_missing(work, report, progress, track)
        return
    if work.deps.cfg.dry_run:
        _record(work, report, progress, Verdict(
            track=track, action=Action.APPEND, outcome=Outcome.PENDING_PLEX,
            confidence="confirmed", provenance=Provenance.REPLAYED, local_path=local_path,
        ))
        return
    verdict = Verdict(
        track=track, action=Action.APPEND, outcome=Outcome.ADDED, confidence="confirmed",
        provenance=Provenance.REPLAYED, local_path=local_path, ledger=ledger,
    )
    verdict = _settle_append(verdict, work.deps.sink.append(group.name, [track], paths=[local_path]))
    work.plex_find_cache.clear()
    _record(work, report, progress, verdict)


def _as_int(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


class _LibraryHandle:
    """One library.db read for a cycle. Opened on the first ISRC lookup."""

    def __init__(self) -> None:
        self._db: Any | None = None

    def __call__(self, track: Track) -> list[Candidate]:
        if not track.isrc:
            return []
        if self._db is None:
            self._db = open_library_db()
        return library_candidates(self._db, track)

    def close(self) -> None:
        database = self._db
        self._db = None
        if database is not None:
            database.close()


def open_library_db() -> Any:
    """Open library.db for one read. The caller closes it."""
    from pathlib import Path

    from tidal_dl.helper.library_db import LibraryDB
    from tidal_dl.helper.path import path_config_base

    database = LibraryDB(Path(path_config_base()) / "library.db")
    database.open()
    return database


def library_candidates(db: Any, track: Track) -> list[Candidate]:
    """ISRC lookup against an open library database. Closes nothing."""
    if not track.isrc or not hasattr(db, "tracks_by_isrc"):
        return []
    rows = db.tracks_by_isrc(track.isrc) or []
    return [candidate_from_mapping(dict(row)) for row in rows if row]
