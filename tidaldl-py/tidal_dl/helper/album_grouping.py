"""Pure, deterministic album-release grouping decisions."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path, PurePosixPath

from tidal_dl.helper.release_identity import base_title, compatible_title, edition_tokens
from tidal_dl.helper.release_identity import fold as normalize_text

_ISRC = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")
# Identical to library_scanner._DISC_FOLDER (duplicated to avoid an import cycle).
_DISC_SUBFOLDER = re.compile(r"^(?:cd|disc|disk)[\s._-]*\d+$", re.IGNORECASE)
# Bracketed years and catalog ids, such as "(2011)" or "[123456789]", in folder names.
_NUMERIC_BRACKET = re.compile(r"[\(\[]\s*(\d+)\s*[\)\]]")
_LIVE_MARKER = re.compile(r"\b(?:en vivo|live)\b")
_DISC_WORDS = re.compile(r"\b(?:cd|disc|disk) ?\d+\b")
_QUALITY_BIT_DEPTH = re.compile(r"(?i)(\d+)\s*Hz\s*/\s*(\d+)\s*bit")


def valid_isrc(value: object | None) -> str | None:
    cleaned = re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()
    return cleaned if _ISRC.fullmatch(cleaned) else None


def _integer(value: object | None) -> int | None:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


@dataclass(frozen=True)
class RecordingSlot:
    key: tuple[str, str, int | None, int | None, int]
    rows: tuple[dict, ...]
    duration: int | None
    isrcs: frozenset[str]

    @property
    def isrc(self) -> str | None:
        return next(iter(self.isrcs)) if len(self.isrcs) == 1 else None

    @property
    def sort_key(self) -> tuple[str, str, int, int, int]:
        artist, title, disc, track, ordinal = self.key
        return artist, title, disc or 0, track or 0, ordinal


@dataclass
class LocalAlbumGroup:
    title: str
    rows: tuple[dict, ...]
    slots: tuple[RecordingSlot, ...]
    album_artist: str | None
    signature: str
    album_root_folder: str = ""

    def values(self, field_name: str) -> set[object]:
        return {
            value
            for row in self.rows
            if (value := row.get(field_name)) not in (None, "")
        }

    def confirmed_values(self, field_name: str) -> set[object]:
        counts: Counter[object] = Counter()
        for slot in self.slots:
            values = {
                value
                for row in slot.rows
                if (value := row.get(field_name)) not in (None, "")
            }
            if len(values) == 1:
                counts.update(values)
        threshold = min(3, len(self.slots))
        return {value for value, count in counts.items() if threshold and count >= threshold}


@dataclass(frozen=True)
class EvidenceItem:
    code: str
    family: str
    points: int
    sources: frozenset[str]
    explanation: str


@dataclass(frozen=True)
class Veto:
    code: str
    explanation: str


@dataclass
class GroupingAssessment:
    left_signature: str
    right_signature: str
    score: int = 0
    outcome: str = "separate"
    evidence: list[EvidenceItem] = field(default_factory=list)
    family_scores: dict[str, int] = field(default_factory=dict)
    diversity_bonus: int = 0
    vetoes: list[Veto] = field(default_factory=list)
    contradictions: list[str] = field(default_factory=list)
    isrc_matches: int = 0
    fallback_matches: int = 0
    coverage: float = 0.0
    qualifying_sources: frozenset[str] = frozenset()
    user_decision: str | None = None
    user_decision_superseded: bool = False


def _cluster_slots(rows: Iterable[dict]) -> tuple[RecordingSlot, ...]:
    partitions: dict[tuple[str, str, int | None, int | None], list[dict]] = defaultdict(list)
    for row in rows:
        partitions[(
            normalize_text(row.get("artist")),
            normalize_text(row.get("title")),
            _integer(row.get("disc_number")),
            _integer(row.get("track_number")),
        )].append(row)

    slots: list[RecordingSlot] = []
    for partition, members in sorted(
        partitions.items(),
        key=lambda item: (item[0][0], item[0][1], item[0][2] or 0, item[0][3] or 0),
    ):
        ordered = sorted(
            members,
            key=lambda row: (
                _integer(row.get("duration")) is None,
                _integer(row.get("duration")) or 0,
                str(row.get("path") or ""),
            ),
        )
        clusters: list[list[dict]] = []
        for row in ordered:
            duration = _integer(row.get("duration"))
            joined = False
            for cluster in clusters:
                durations = [_integer(member.get("duration")) for member in cluster]
                known = [item for item in durations if item is not None]
                if duration is None and not known or duration is not None and known and max((*known, duration)) - min((*known, duration)) <= 5:
                    cluster.append(row)
                    joined = True
                if joined:
                    break
            if not joined:
                clusters.append([row])

        clusters.sort(key=lambda cluster: (
            all(_integer(row.get("duration")) is None for row in cluster),
            min((value for row in cluster if (value := _integer(row.get("duration"))) is not None), default=0),
            min(str(row.get("path") or "") for row in cluster),
        ))
        for ordinal, cluster in enumerate(clusters):
            durations = [value for row in cluster if (value := _integer(row.get("duration"))) is not None]
            isrcs = frozenset(
                isrc for row in cluster if (isrc := valid_isrc(row.get("isrc")))
            )
            slots.append(RecordingSlot(
                key=(*partition, ordinal),
                rows=tuple(sorted(cluster, key=lambda row: str(row.get("path") or ""))),
                duration=min(durations) if durations else None,
                isrcs=isrcs,
            ))
    return tuple(sorted(slots, key=lambda slot: slot.sort_key))


def _album_artist(rows: Iterable[dict]) -> str | None:
    rows = tuple(rows)
    embedded = {normalize_text(row.get("album_artist")) for row in rows if normalize_text(row.get("album_artist"))}
    if len(embedded) == 1:
        return next(iter(embedded))
    if embedded:
        return None
    artists = {normalize_text(row.get("artist")) for row in rows if normalize_text(row.get("artist"))}
    return next(iter(artists)) if len(artists) == 1 else None


def _canonical_json_hash(payload: object) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _normalize_path_component(name: str) -> str:
    """Strip trailing spaces/dots so ``Album `` / ``Album.`` collapse with ``Album``."""
    return str(name or "").rstrip(" .")


def _is_disc_subfolder(name: str) -> bool:
    cleaned = _normalize_path_component(str(name or "").strip())
    return bool(cleaned and _DISC_SUBFOLDER.fullmatch(cleaned))


def _normalize_folder_path(folder: PurePosixPath) -> str:
    parts = folder.parts
    if not parts:
        return ""
    if parts[0] == "/":
        rest = [_normalize_path_component(part) for part in parts[1:]]
        return "/" + "/".join(rest) if rest else "/"
    return "/".join(_normalize_path_component(part) for part in parts)


def album_root_folder(path: str | None) -> str:
    """Return the album's root folder, folding trailing multi-disc subfolders."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    parent = PurePosixPath(raw.replace("\\", "/")).parent
    while parent.parts and parent.name and _is_disc_subfolder(parent.name):
        parent = parent.parent
    return _normalize_folder_path(parent)


def _signature_payload(
    title: str,
    rows: tuple[dict, ...],
    slots: tuple[RecordingSlot, ...],
    album_artist: str | None,
) -> dict[str, object]:
    fields = (
        "release_date", "track_total", "disc_total", "musicbrainz_release_id",
        "musicbrainz_release_group_id", "provider_namespace", "provider_album_id", "barcode",
    )
    return {
        "exact_album": title,
        "album": normalize_text(title),
        "album_artist": album_artist,
        "release": {
            field_name: sorted({str(row[field_name]) for row in rows if row.get(field_name) not in (None, "")})
            for field_name in fields
        },
        "slots": [list(slot.key) for slot in slots],
    }


def _group_signature(
    title: str,
    rows: tuple[dict, ...],
    slots: tuple[RecordingSlot, ...],
    album_artist: str | None,
    root_folder: str = "",
) -> str:
    return _canonical_json_hash({
        "version": 3,
        "album_root_folder": root_folder,
        **_signature_payload(title, rows, slots, album_artist),
    })


def build_local_album_groups(rows: Iterable[dict]) -> list[LocalAlbumGroup]:
    exact: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        album = str(row.get("album") or "").strip()
        if album:
            exact[(album, album_root_folder(row.get("path")))].append(dict(row))
    groups: list[LocalAlbumGroup] = []
    for (title, root_folder), members in sorted(exact.items()):
        ordered = tuple(sorted(members, key=lambda row: str(row.get("path") or "")))
        slots = _cluster_slots(ordered)
        album_artist = _album_artist(ordered)
        groups.append(LocalAlbumGroup(
            title=title,
            rows=ordered,
            slots=slots,
            album_artist=album_artist,
            album_root_folder=root_folder,
            signature=_group_signature(title, ordered, slots, album_artist, root_folder),
        ))
    return groups


def folderless_signatures(groups: Iterable[LocalAlbumGroup]) -> dict[str, str]:
    """Map each exact album title to the signature stored through v1.8.1.

    Those releases grouped by title alone, so Local Album Groups that now differ
    only by folder shared one signature. The payload is frozen: it exists to find
    Grouping Decisions saved under it.
    """
    members: dict[str, list[dict]] = defaultdict(list)
    for group in groups:
        members[group.title].extend(group.rows)
    signatures: dict[str, str] = {}
    for title, rows in members.items():
        ordered = tuple(sorted(rows, key=lambda row: str(row.get("path") or "")))
        payload = _signature_payload(title, ordered, _cluster_slots(ordered), _album_artist(ordered))
        signatures[title] = _canonical_json_hash({"version": 1, **payload})
    return signatures


class AlbumPairs:
    """Names two Local Album Groups by artist and title, whatever their folders."""

    def __init__(self, groups: Iterable[LocalAlbumGroup]) -> None:
        self._albums = {group.signature: (group.album_artist or "", group.title) for group in groups}
        self._folders = Counter(self._albums.values())

    def key(self, left_signature: str, right_signature: str) -> str | None:
        """None when either album is missing or in several folders.

        Several folders may hold separate editions, so a Grouping Decision about
        one of them stays with that folder.
        """
        albums = [self._albums.get(left_signature), self._albums.get(right_signature)]
        if any(album is None or self._folders[album] > 1 for album in albums):
            return None
        return json.dumps(sorted(albums), ensure_ascii=False)


def _provider_values(group: LocalAlbumGroup, *, confirmed: bool = False) -> set[tuple[str, str]]:
    rows = group.rows
    pairs = set()
    for row in rows:
        namespace = normalize_text(row.get("provider_namespace"))
        album_id = row.get("provider_album_id")
        if namespace and album_id not in (None, ""):
            pairs.add((namespace, str(album_id)))
    if not confirmed:
        return pairs
    return {
        pair for pair in pairs
        if pair[0] in {normalize_text(value) for value in group.confirmed_values("provider_namespace")}
        and pair[1] in {str(value) for value in group.confirmed_values("provider_album_id")}
    }


def _is_placeholder_album(title: str | None) -> bool:
    cleaned = (title or "").strip().casefold()
    return not cleaned or cleaned == "unknown album"


def _candidate_bucket_keys(group: LocalAlbumGroup) -> Iterator[tuple[object, ...]]:
    """Yield the keys whose sharing is a necessary condition of a candidate pair."""
    if _is_placeholder_album(group.title):
        return
    for value in group.values("musicbrainz_release_id"):
        yield ("musicbrainz", value)
    for namespace, album_id in _provider_values(group):
        yield ("provider", namespace, album_id)
    artist = group.album_artist
    if not artist:
        return
    yield ("title", artist, normalize_text(group.title))
    yield ("base_title", artist, base_title(group.title))
    for slot in group.slots:
        if slot.isrc:
            yield ("isrc", artist, slot.isrc)


def _is_candidate(left: LocalAlbumGroup, right: LocalAlbumGroup) -> bool:
    """The grouping rules. Frozen: candidate semantics must not change here."""
    if _is_placeholder_album(left.title) or _is_placeholder_album(right.title):
        return False
    same_mb = bool(left.values("musicbrainz_release_id") & right.values("musicbrainz_release_id"))
    same_provider = bool(_provider_values(left) & _provider_values(right))
    same_artist = bool(left.album_artist and left.album_artist == right.album_artist)
    title_match = compatible_title(left.title, right.title)
    left_isrcs = {slot.isrc for slot in left.slots if slot.isrc}
    right_isrcs = {slot.isrc for slot in right.slots if slot.isrc}
    overlap = len(left_isrcs & right_isrcs)
    smaller = min(len(left.slots), len(right.slots))
    isrc_candidate = smaller > 0 and overlap >= min(2, smaller) and overlap / smaller >= 0.5
    return same_mb or same_provider or (same_artist and title_match) or (same_artist and isrc_candidate)


def find_candidates(groups: Iterable[LocalAlbumGroup]) -> list[tuple[LocalAlbumGroup, LocalAlbumGroup]]:
    """Group pairs that might be one release.

    Candidate rules are unchanged; only enumeration changed. Instead of scanning every
    pair, each group is filed under the keys that a matching pair would have to share,
    then only the pairs inside each bucket are verified. All-pairs cost was 21 s on a
    1,500-group library; bucketing is effectively linear in library size.
    """
    materialized = list(groups)
    buckets: dict[tuple[object, ...], list[int]] = defaultdict(list)
    for index, group in enumerate(materialized):
        for key in set(_candidate_bucket_keys(group)):
            buckets[key].append(index)

    pairs: set[tuple[int, int]] = set()
    for indexes in buckets.values():
        if len(indexes) < 2:
            continue
        for left_index, right_index in combinations(indexes, 2):
            pairs.add((left_index, right_index))

    return [
        (materialized[left_index], materialized[right_index])
        for left_index, right_index in sorted(pairs)
        if _is_candidate(materialized[left_index], materialized[right_index])
    ]


def _match_recordings(left: LocalAlbumGroup, right: LocalAlbumGroup) -> tuple[int, int]:
    left_open = set(range(len(left.slots)))
    right_open = set(range(len(right.slots)))
    isrc_matches = 0
    for left_index in sorted(left_open, key=lambda index: left.slots[index].sort_key):
        isrc = left.slots[left_index].isrc
        if not isrc:
            continue
        matches = [
            right_index for right_index in right_open
            if right.slots[right_index].isrc == isrc
        ]
        if matches:
            right_index = min(matches, key=lambda index: right.slots[index].sort_key)
            left_open.remove(left_index)
            right_open.remove(right_index)
            isrc_matches += 1

    fallback_matches = 0
    possibilities: list[tuple[int, tuple, int, int]] = []
    for left_index in left_open:
        left_slot = left.slots[left_index]
        for right_index in right_open:
            right_slot = right.slots[right_index]
            la, lt, ld, ln, _ = left_slot.key
            ra, rt, rd, rn, _ = right_slot.key
            if not (la == ra and lt == rt and ln is not None and ln == rn):
                continue
            left_disc = ld if ld is not None else 1
            right_disc = rd if rd is not None else 1
            if left_disc != right_disc:
                continue
            if left_slot.duration is None or right_slot.duration is None:
                continue
            difference = abs(left_slot.duration - right_slot.duration)
            if difference <= 5:
                possibilities.append((difference, (left_slot.sort_key, right_slot.sort_key), left_index, right_index))
    for _, _, left_index, right_index in sorted(possibilities):
        if left_index in left_open and right_index in right_open:
            left_open.remove(left_index)
            right_open.remove(right_index)
            fallback_matches += 1
    return isrc_matches, fallback_matches


def _compatible_date(left: set[object], right: set[object]) -> bool:
    for left_value in left:
        for right_value in right:
            left_text, right_text = str(left_value), str(right_value)
            if left_text == right_text or (
                left_text[:4] == right_text[:4]
                and (len(left_text) == 4 or len(right_text) == 4)
            ):
                return True
    return False


def _conflict(
    left: LocalAlbumGroup,
    right: LocalAlbumGroup,
    field_name: str,
) -> tuple[bool, bool]:
    left_all, right_all = left.values(field_name), right.values(field_name)
    observed = bool(left_all and right_all and left_all.isdisjoint(right_all))
    left_confirmed = left.confirmed_values(field_name)
    right_confirmed = right.confirmed_values(field_name)
    confirmed = bool(left_confirmed and right_confirmed and left_confirmed.isdisjoint(right_confirmed))
    return observed, confirmed


def _group_folder_name(group: LocalAlbumGroup) -> str:
    return PurePosixPath(group.album_root_folder).name


def _edition_conflict(left: LocalAlbumGroup, right: LocalAlbumGroup) -> bool:
    """Whether the titles and root folder names mark two different editions."""
    tokens: list[set[str]] = []
    years: list[set[str]] = []
    for group in (left, right):
        names = (group.title, _group_folder_name(group))
        years.append({
            number for name in names for number in _NUMERIC_BRACKET.findall(name)
            if edition_tokens(number)
        })
        tokens.append(set(edition_tokens(*(_NUMERIC_BRACKET.sub(" ", name) for name in names))))
    # A bracketed year is a release date, so it only conflicts with another year.
    if all(years) and years[0].isdisjoint(years[1]):
        return True
    differing = tokens[0] ^ tokens[1]
    if differing == {"live"}:
        return not _same_live_recordings(left, right)
    return bool(differing)


def _same_live_recordings(left: LocalAlbumGroup, right: LocalAlbumGroup) -> bool:
    """Whether the smaller group's songs are all in the other, so a live marker is only missing.

    One ISRC can be reused for a live take, so lengths must agree as well, and
    at least half of the songs must share an ISRC.
    """
    smaller, larger = sorted((left, right), key=lambda group: len(group.slots))
    available = list(larger.slots)
    isrc_matches = 0
    for slot in smaller.slots:
        same_length = [
            other for other in available
            if slot.duration is not None
            and other.duration is not None
            and abs(slot.duration - other.duration) <= 5
        ]
        match = next((other for other in same_length if slot.isrcs & other.isrcs), None)
        if match:
            isrc_matches += 1
        else:
            match = next((other for other in same_length if slot.key[1] and slot.key[1] == other.key[1]), None)
        if match is None:
            return False
        available.remove(match)
    return len(smaller.slots) >= 3 and isrc_matches >= max(2, len(smaller.slots) / 2)


def _title_without_live(group: LocalAlbumGroup) -> str:
    title = normalize_text(group.title)
    return normalize_text(_LIVE_MARKER.sub(" ", title)) or title


def _album_folder_label(group: LocalAlbumGroup) -> str | None:
    """What an album's own folder adds to the album title, or None for other folders.

    Playlist folders and quality subfolders say nothing about the album. A folder
    belongs to the album when it carries the title or sits in the artist's folder.
    """
    title = _title_without_live(group)
    folder = normalize_text(_NUMERIC_BRACKET.sub(" ", _group_folder_name(group)))
    folder = normalize_text(_DISC_WORDS.sub(" ", folder))
    folder = normalize_text(_LIVE_MARKER.sub(" ", folder)) or folder
    artist = group.album_artist or ""
    named = f" {title} " in f" {folder} "
    in_artist_folder = normalize_text(PurePosixPath(group.album_root_folder).parent.name) == artist
    if not named and not in_artist_folder:
        return None
    label = f" {folder} ".replace(f" {title} ", " ", 1) if named else folder
    return normalize_text(label).removeprefix(artist).strip()


def _same_album(left: LocalAlbumGroup, right: LocalAlbumGroup) -> bool:
    """Whether two folders hold one album by title and artist, even with no song in common.

    Edition, quality, and identifier conflicts are vetoes, checked separately.
    """
    if not left.album_artist or left.album_artist != right.album_artist:
        return False
    if _is_placeholder_album(left.title) or _is_placeholder_album(right.title):
        return False
    if _title_without_live(left) != _title_without_live(right):
        return False
    labels = (_album_folder_label(left), _album_folder_label(right))
    return None in labels or labels[0] == labels[1]


def _lossless_bit_depth_tier(group: LocalAlbumGroup) -> int | None:
    """Return the group's confirmed lossless bit-depth tier, or None if ambiguous."""
    tiers: set[int] = set()
    for row in group.rows:
        match = _QUALITY_BIT_DEPTH.search(str(row.get("quality") or ""))
        if not match:
            continue
        depth = int(match.group(2))
        if depth >= 24:
            tiers.add(24)
        elif depth >= 16:
            tiers.add(16)
    if len(tiers) == 1:
        return next(iter(tiers))
    return None


def _slot_position(slot: RecordingSlot) -> tuple[int, int] | None:
    """Return (disc, track) for veto/position matching.

    Missing disc normalizes to 1 only when a track number is present so
    ``(None, N)`` and ``(1, N)`` share a position without conflating disc 2+.
    """
    disc, track = slot.key[2], slot.key[3]
    if track is None:
        return None
    return (disc if disc is not None else 1, track)


def _slot_audio_digests(slot: RecordingSlot) -> dict[str, str]:
    """Map comparable digest kind -> single lowercased value for the slot.

    Primary ``audio_digest``/``audio_digest_kind`` pairs and tag-stripped
    ``stream_audio_digest`` (kind ``stream_audio_digest``) are all exposed.
    Ambiguous kinds (conflicting values within the slot) are omitted.
    Legacy primary ``stream_blake2b`` is treated as the stream kind.
    """
    by_kind: dict[str, set[str]] = defaultdict(set)
    for row in slot.rows:
        digest = row.get("audio_digest")
        kind = row.get("audio_digest_kind")
        if digest not in (None, "") and kind not in (None, ""):
            kind_s = str(kind).strip()
            value = str(digest).strip().lower()
            if kind_s and value:
                if kind_s == "stream_blake2b":
                    by_kind["stream_audio_digest"].add(value)
                else:
                    by_kind[kind_s].add(value)
        stream = row.get("stream_audio_digest")
        if stream not in (None, ""):
            value = str(stream).strip().lower()
            if value:
                by_kind["stream_audio_digest"].add(value)
    return {kind: next(iter(values)) for kind, values in by_kind.items() if len(values) == 1}


def _slot_single_audio_digest(slot: RecordingSlot) -> tuple[str, str] | None:
    """Return (kind, digest) when the slot carries exactly one comparable digest."""
    digests = _slot_audio_digests(slot)
    if len(digests) == 1:
        kind, value = next(iter(digests.items()))
        return kind, value
    return None


def _vetoes(left: LocalAlbumGroup, right: LocalAlbumGroup) -> tuple[list[Veto], list[str]]:
    vetoes: list[Veto] = []
    contradictions: list[str] = []
    if _edition_conflict(left, right):
        vetoes.append(Veto(
            "edition_token_conflict",
            "Album titles or root folders carry conflicting edition tokens",
        ))
    left_tier = _lossless_bit_depth_tier(left)
    right_tier = _lossless_bit_depth_tier(right)
    if left_tier is not None and right_tier is not None and left_tier != right_tier:
        vetoes.append(Veto(
            "bit_depth_tier_conflict",
            "Confirmed lossless bit-depth tiers disagree",
        ))
    for field_name, code in (
        ("musicbrainz_release_id", "musicbrainz_release_conflict"),
        ("barcode", "barcode_conflict"),
        ("track_total", "track_total_conflict"),
        ("disc_total", "disc_total_conflict"),
    ):
        observed, confirmed = _conflict(left, right, field_name)
        if confirmed:
            vetoes.append(Veto(code, f"Confirmed {field_name} values disagree"))
        elif observed:
            contradictions.append(code)

    left_providers, right_providers = _provider_values(left, confirmed=True), _provider_values(right, confirmed=True)
    if any(namespace == other_namespace and album_id != other_id
           for namespace, album_id in left_providers
           for other_namespace, other_id in right_providers):
        vetoes.append(Veto("provider_release_conflict", "Confirmed provider album identities disagree"))

    left_positions: dict[tuple[int, int], list[RecordingSlot]] = defaultdict(list)
    right_positions: dict[tuple[int, int], list[RecordingSlot]] = defaultdict(list)
    for slot in left.slots:
        position = _slot_position(slot)
        if position is not None:
            left_positions[position].append(slot)
    for slot in right.slots:
        position = _slot_position(slot)
        if position is not None:
            right_positions[position].append(slot)
    shared_positions = sorted(left_positions.keys() & right_positions.keys())
    for position in shared_positions:
        isrcs = {
            isrc
            for slot in (*left_positions[position], *right_positions[position])
            if (isrc := slot.isrc)
        }
        if len(isrcs) > 1:
            vetoes.append(Veto(
                "positioned_recording_conflict",
                f"Disc/track {position} has different verified ISRCs",
            ))
            break
    for position in shared_positions:
        left_by_kind: dict[str, set[str]] = defaultdict(set)
        right_by_kind: dict[str, set[str]] = defaultdict(set)
        for slot in left_positions[position]:
            for kind, value in _slot_audio_digests(slot).items():
                left_by_kind[kind].add(value)
        for slot in right_positions[position]:
            for kind, value in _slot_audio_digests(slot).items():
                right_by_kind[kind].add(value)
        shared_kinds = sorted(left_by_kind.keys() & right_by_kind.keys())
        if any(len(left_by_kind[kind] | right_by_kind[kind]) > 1 for kind in shared_kinds):
            vetoes.append(Veto(
                "positioned_audio_digest_conflict",
                f"Disc/track {position} has different comparable audio digests",
            ))
            break
    return vetoes, contradictions


def decide_outcome(
    score: int,
    *,
    source_count: int = 0,
    matched: int = 0,
    coverage: float = 0.0,
    direct_identity: bool = False,
    same_album: bool = False,
    vetoes: Iterable[Veto] = (),
    contradictions: Iterable[str] = (),
    user_decision: str | None = None,
) -> str:
    if tuple(vetoes) or user_decision == "keep_separate":
        return "separate"
    if user_decision == "group_together":
        return "auto_group"
    if tuple(contradictions):
        return "review"
    if same_album:
        return "auto_group"
    if score >= 85:
        if direct_identity or (source_count >= 2 and matched >= 3 and coverage >= 0.9):
            return "auto_group"
        return "review"
    return "review" if score >= 60 else "separate"


def assess_pair(
    left: LocalAlbumGroup,
    right: LocalAlbumGroup,
    *,
    user_decision: str | None = None,
    catalog_results: Mapping[str, Mapping[str, object]] | None = None,
    artwork_digests: tuple[set[str], set[str]] | None = None,
    directory_names: tuple[set[str], set[str]] | None = None,
) -> GroupingAssessment:
    evidence: list[EvidenceItem] = []

    def add(code: str, family: str, points: int, sources: Iterable[str], explanation: str) -> None:
        if points > 0:
            evidence.append(EvidenceItem(code, family, points, frozenset(sources), explanation))

    same_mb = bool(left.values("musicbrainz_release_id") & right.values("musicbrainz_release_id"))
    same_provider = bool(_provider_values(left) & _provider_values(right))
    if same_mb:
        add("musicbrainz_release", "identity", 100, {"local_tags"}, "Same MusicBrainz Release ID")
    if same_provider:
        add("provider_release", "identity", 95, {"local_tags"}, "Same provider album identity")
    if left.values("barcode") & right.values("barcode"):
        add("barcode", "identity", 80, {"local_tags"}, "Same barcode")
    if left.values("musicbrainz_release_group_id") & right.values("musicbrainz_release_group_id"):
        add("musicbrainz_release_group", "identity", 20, {"local_tags"}, "Same release group")

    isrc_matches, fallback_matches = _match_recordings(left, right)
    smaller = min(len(left.slots), len(right.slots))
    if smaller:
        add("isrc_recordings", "recording", math.floor(40 * isrc_matches / smaller), {"local_tags"}, "Matching ISRC slots")
        add(
            "fallback_recordings",
            "recording",
            math.floor(25 * fallback_matches / smaller),
            {"local_tags", "decoded_audio"},
            "Matching artist, title, position, and duration slots",
        )

    if left.album_artist and left.album_artist == right.album_artist:
        add("album_artist", "metadata", 6, {"local_tags"}, "Same normalized album artist")
    if compatible_title(left.title, right.title):
        add("album_title", "metadata", 5, {"local_tags"}, "Compatible album title")
    if _compatible_date(left.values("release_date"), right.values("release_date")):
        add("release_date", "metadata", 4, {"local_tags"}, "Compatible release date")
    if left.values("track_total") & right.values("track_total"):
        add("track_total", "metadata", 6, {"local_tags"}, "Same embedded track total")
    if left.values("disc_total") & right.values("disc_total"):
        add("disc_total", "metadata", 4, {"local_tags"}, "Same embedded disc total")

    for source in ("tidal", "musicbrainz"):
        if (catalog_results or {}).get(source, {}).get("same_release") is True:
            add(f"{source}_catalog", "catalog", 10, {source}, f"{source.title()} confirms one release")

    if artwork_digests and artwork_digests[0] & artwork_digests[1]:
        add("artwork", "weak", 3, {"filesystem"}, "Artwork digest sets intersect")
    if directory_names and directory_names[0] & directory_names[1]:
        add("directory", "weak", 2, {"filesystem"}, "Normalized parent directories intersect")

    caps = {"identity": 100, "recording": 55, "metadata": 25, "catalog": 20, "weak": 5}
    family_scores = {
        family: min(cap, sum(item.points for item in evidence if item.family == family))
        for family, cap in caps.items()
    }
    qualifying_sources = frozenset(
        source
        for item in evidence
        if item.family != "weak" and item.points > 0
        for source in item.sources
        if source != "filesystem"
    )
    diversity_bonus = min(15, max(0, len(qualifying_sources) - 1) * 5)
    score = min(100, sum(family_scores.values()) + diversity_bonus)
    vetoes, contradictions = _vetoes(left, right)
    matched = isrc_matches + fallback_matches
    coverage = matched / smaller if smaller else 0.0
    direct_identity = same_mb or same_provider
    outcome = decide_outcome(
        score,
        source_count=len(qualifying_sources),
        matched=matched,
        coverage=coverage,
        direct_identity=direct_identity,
        same_album=_same_album(left, right),
        vetoes=vetoes,
        contradictions=contradictions,
        user_decision=user_decision,
    )
    return GroupingAssessment(
        left.signature,
        right.signature,
        score=score,
        outcome=outcome,
        evidence=evidence,
        family_scores=family_scores,
        diversity_bonus=diversity_bonus,
        vetoes=vetoes,
        contradictions=contradictions,
        isrc_matches=isrc_matches,
        fallback_matches=fallback_matches,
        coverage=coverage,
        qualifying_sources=qualifying_sources,
        user_decision=user_decision,
        user_decision_superseded=bool(vetoes and user_decision == "group_together"),
    )


def accepted_components(
    groups: Iterable[LocalAlbumGroup],
    assessments: Mapping[frozenset[str], GroupingAssessment],
) -> tuple[list[list[LocalAlbumGroup]], set[str]]:
    groups = list(groups)
    by_signature = {group.signature: group for group in groups}
    adjacency = {group.signature: set() for group in groups}
    for pair, assessment in assessments.items():
        if assessment.outcome == "auto_group" and len(pair) == 2:
            left, right = tuple(pair)
            if left in adjacency and right in adjacency:
                adjacency[left].add(right)
                adjacency[right].add(left)

    seen: set[str] = set()
    components: list[list[LocalAlbumGroup]] = []
    review: set[str] = set()
    for signature in sorted(adjacency):
        if signature in seen:
            continue
        stack, component = [signature], set()
        while stack:
            current = stack.pop()
            if current in component:
                continue
            component.add(current)
            stack.extend(adjacency[current] - component)
        seen.update(component)
        complete = all(
            assessments.get(frozenset({left, right})) is not None
            and assessments[frozenset({left, right})].outcome == "auto_group"
            for left, right in combinations(component, 2)
        )
        if len(component) > 1 and not complete:
            review.update(component)
            components.extend([[by_signature[item]] for item in sorted(component)])
        else:
            components.append([by_signature[item] for item in sorted(component)])
    return components, review


def release_id_for_signatures(signatures: Iterable[str]) -> str:
    return "release:" + _canonical_json_hash(sorted(signatures))


def card_id(groups: Iterable[LocalAlbumGroup]) -> str:
    return release_id_for_signatures(group.signature for group in groups)


def canonical_title(
    groups: Iterable[LocalAlbumGroup],
    *,
    user_titles: Iterable[str] = (),
    catalog_titles: Iterable[Mapping[str, object]] = (),
) -> str:
    groups = list(groups)
    group_titles = {group.title for group in groups}
    selected = {normalize_text(title) for title in user_titles if title in group_titles}
    if len(selected) == 1:
        normalized = next(iter(selected))
        return min(title for title in group_titles if normalize_text(title) == normalized)

    catalogs = [dict(item) for item in catalog_titles if item.get("title")]
    source_order = {"tidal": 0, "musicbrainz": 1}
    direct = [item for item in catalogs if item.get("direct")]
    if direct:
        return str(min(direct, key=lambda item: (
            source_order.get(str(item.get("source")), 99),
            normalize_text(item["title"]),
            str(item["title"]),
        ))["title"])
    counts = Counter(normalize_text(item["title"]) for item in catalogs)
    agreed = {title for title, count in counts.items() if count >= 2}
    if agreed:
        return str(min(
            (item for item in catalogs if normalize_text(item["title"]) in agreed),
            key=lambda item: (
                source_order.get(str(item.get("source")), 99),
                normalize_text(item["title"]),
                str(item["title"]),
            ),
        )["title"])

    def local_rank(group: LocalAlbumGroup) -> tuple:
        totals = [_integer(value) for value in group.values("track_total")]
        trusted = min((value for value in totals if value), default=None)
        ratio = len(group.slots) / trusted if trusted else -1.0
        return (trusted is not None, ratio, len(group.slots), -len(normalize_text(group.title)))

    best_rank = max(local_rank(group) for group in groups)
    tied = [group.title for group in groups if local_rank(group) == best_rank]
    return min(tied, key=lambda title: (normalize_text(title), title))


def weak_evidence_sets(
    rows: Iterable[dict],
    artwork_loader: Callable[[str], bytes | None],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    digests: set[str] = set()
    directories: set[str] = set()
    for row in rows:
        path = str(row.get("path") or "")
        artwork = artwork_loader(path)
        if artwork:
            digests.add(hashlib.sha256(artwork).hexdigest())
        directory = base_title(Path(path).parent.name)
        if directory:
            directories.add(directory)
    return tuple(sorted(digests)), tuple(sorted(directories))
