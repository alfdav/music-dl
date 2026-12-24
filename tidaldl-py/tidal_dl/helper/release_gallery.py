"""Release gallery: stamped Release card reads, regroup commit, and Grouping Decisions."""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile

from tidal_dl.helper import album_grouping
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.library_db.utils import _album_track_key, _album_track_preference
from tidal_dl.helper.release_identity import base_title

COVER_NAMES = [
    "cover.jpg", "cover.png", "folder.jpg", "folder.png",
    "front.jpg", "front.png", "album.jpg", "album.png",
]


class IncompleteStamps(RuntimeError):
    """The stamped gallery is incomplete; call regroup before page."""


class StaleAssessment(RuntimeError):
    """The named Local Album Group signatures are no longer current."""


class InvalidDecision(ValueError):
    """Unknown Grouping Decision value."""


class InvalidCanonicalTitle(ValueError):
    """Canonical title is not a current member title."""


@dataclass(frozen=True)
class ReleaseCard:
    id: str
    name: str
    artist: str
    track_count: int
    cover_path: str | None
    cover_art_available: Any
    best_quality: str
    members: tuple[str, ...]
    possible_duplicate: bool
    assessments: tuple[dict, ...]
    tracks: tuple[dict, ...] = ()
    recent_at: int = 0
    recent_source: str = "scan"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "artist": self.artist,
            "track_count": self.track_count,
            "cover_path": self.cover_path,
            "cover_art_available": self.cover_art_available,
            "best_quality": self.best_quality,
            "members": list(self.members),
            "possible_duplicate": self.possible_duplicate,
            "assessments": list(self.assessments),
            "tracks": list(self.tracks),
            "recent_at": self.recent_at,
            "recent_source": self.recent_source,
        }


@dataclass(frozen=True)
class GalleryPage:
    cards: tuple[ReleaseCard, ...]
    total: int


def read_local_art_bytes(file_path: Path) -> tuple[bytes | None, str]:
    """Read embedded or sibling artwork without mutating the audio file."""
    try:
        audio = MutagenFile(str(file_path))
        if audio is not None:
            if hasattr(audio, "pictures") and audio.pictures:
                picture = audio.pictures[0]
                return picture.data, picture.mime or "image/jpeg"
            tags = audio.tags or {}
            for key in tags:
                if str(key).startswith("APIC"):
                    picture = tags[key]
                    return picture.data, picture.mime or "image/jpeg"
            if tags.get("covr"):
                return bytes(tags["covr"][0]), "image/jpeg"
    except Exception:  # noqa: BLE001, S110
        pass
    for name in COVER_NAMES:
        image_path = file_path.parent / name
        if image_path.is_file():
            try:
                return image_path.read_bytes(), "image/png" if name.endswith(".png") else "image/jpeg"
            except OSError:
                return None, "image/jpeg"
    return None, "image/jpeg"


def _assessment_payload(assessment, titles: dict[str, str]) -> dict:
    return {
        "left_signature": assessment.left_signature,
        "right_signature": assessment.right_signature,
        "left_title": titles.get(assessment.left_signature, ""),
        "right_title": titles.get(assessment.right_signature, ""),
        "score": assessment.score,
        "outcome": assessment.outcome,
        "family_scores": assessment.family_scores,
        "diversity_bonus": assessment.diversity_bonus,
        "coverage": assessment.coverage,
        "evidence": [
            {
                "code": item.code,
                "family": item.family,
                "points": item.points,
                "sources": sorted(item.sources),
                "explanation": item.explanation,
            }
            for item in assessment.evidence
        ],
        "vetoes": [
            {"code": veto.code, "explanation": veto.explanation}
            for veto in assessment.vetoes
        ],
        "contradictions": assessment.contradictions,
        "user_decision": assessment.user_decision,
        "user_decision_superseded": assessment.user_decision_superseded,
    }


def _stored_assessment_payload(stored: dict, titles: dict[str, str]) -> dict:
    evidence = stored.get("evidence") or []
    caps = {"identity": 100, "recording": 55, "metadata": 25, "catalog": 20, "weak": 5}
    family_scores = {
        family: min(
            cap,
            sum(int(item.get("points") or 0) for item in evidence if item.get("family") == family),
        )
        for family, cap in caps.items()
    }
    sources = {
        source
        for item in evidence
        if item.get("family") != "weak" and int(item.get("points") or 0) > 0
        for source in item.get("sources") or []
        if source != "filesystem"
    }
    vetoes = stored.get("vetoes") or []
    user_decision = stored.get("user_decision")
    left_signature = stored["left_signature"]
    right_signature = stored["right_signature"]
    left_title = titles.get(left_signature, "")
    right_title = titles.get(right_signature, "")
    # A regroup reports the pair in album-title order; the row keeps the pair
    # sorted by signature, so restore the original side order for parity.
    if left_title and right_title and (left_title, left_signature) > (right_title, right_signature):
        left_signature, right_signature = right_signature, left_signature
        left_title, right_title = right_title, left_title
    return {
        "left_signature": left_signature,
        "right_signature": right_signature,
        "left_title": left_title,
        "right_title": right_title,
        "score": stored["score"],
        "outcome": stored["outcome"],
        "family_scores": family_scores,
        "diversity_bonus": min(15, max(0, len(sources) - 1) * 5),
        "coverage": float(stored.get("coverage") or 0.0),
        "evidence": evidence,
        "vetoes": vetoes,
        "contradictions": stored.get("contradictions") or [],
        "user_decision": user_decision,
        "user_decision_superseded": bool(vetoes and user_decision == "group_together"),
    }


def _card_sort_key(card: ReleaseCard) -> tuple[str, str, str]:
    """Deterministic card ordering so pagination boundaries never shift on ties."""
    return (card.name.casefold(), card.artist.casefold(), card.id)


def _resolve_stamped_album_entries(
    db: LibraryDB,
    summaries: list[dict],
    stamped_titles: dict[str, str] | None = None,
    signature_releases: dict[str, str] | None = None,
    release_names: dict[str, str] | None = None,
) -> list[dict]:
    """Attach stored assessments and canonical titles across every stamped release."""
    by_id = {summary["id"]: summary for summary in summaries}
    titles: dict[str, str] = dict(stamped_titles or {})
    releases: dict[str, str] = dict(signature_releases or {})
    names: dict[str, str] = dict(release_names or {})
    attached: dict[str, list[dict]] = defaultdict(list)
    stored_by_card: dict[str, list[dict]] = defaultdict(list)
    pending: list[tuple[dict, str, str]] = []
    for stored in db.list_grouping_assessments():
        left = stored["left_signature"]
        right = stored["right_signature"]
        # Pairs naming a signature from an older grouping are stale: the last
        # regroup would not have offered them as candidates.
        if releases and (left not in releases or right not in releases):
            continue
        pending.append((stored, left, right))
    for stored, left, right in pending:
        left_release = releases.get(left)
        right_release = releases.get(right)
        if releases and (left_release not in by_id or right_release not in by_id):
            # A release with no surviving rows is no longer a candidate, so a
            # pair that names it must not surface on the release that remains.
            continue
        payload = _stored_assessment_payload(stored, titles)
        card_ids = {left_release, right_release} - {None}
        if not card_ids:
            card_ids = {
                cid
                for cid in (
                    album_grouping.release_id_for_signatures((left,)),
                    album_grouping.release_id_for_signatures((right,)),
                    album_grouping.release_id_for_signatures((left, right)),
                )
                if cid in by_id
            }
        for cid in sorted(cid for cid in card_ids if cid is not None):
            if cid in by_id:
                attached[cid].append(payload)
                stored_by_card[cid].append(stored)
    for assessments in attached.values():
        # Cold order is the regroup's group order: raw album titles, not casefolded.
        assessments.sort(key=lambda item: (
            item["left_title"],
            item["right_title"],
            item["left_signature"],
            item["right_signature"],
        ))
    entries = []
    for summary in summaries:
        members = summary["members"]
        matching = stored_by_card.get(summary["id"], [])
        name = summary.get("name") or names.get(summary["id"]) or (
            members[0] if len(members) == 1 else min(members, key=str.casefold)
        )
        for stored in matching:
            title = stored.get("canonical_title")
            if title in members:
                name = title
                break
        assessments = attached.get(summary["id"], [])
        entries.append({
            "id": summary["id"],
            "name": name,
            "artist": summary["artist"],
            "members": members,
            "possible_duplicate": any(
                item["outcome"] == "review" or item["user_decision_superseded"]
                for item in assessments
            ),
            "assessments": assessments,
        })
    return sorted(entries, key=lambda entry: (
        entry["name"].casefold(),
        entry["artist"].casefold(),
        entry["id"],
    ))


def _hydrate_stamped_cards(entries: list[dict], gallery_by_id: dict[str, dict]) -> tuple[ReleaseCard, ...]:
    """Combine resolved metadata with stage-2 track/cover aggregates."""
    cards = []
    for entry in entries:
        aggregate = gallery_by_id.get(entry["id"])
        if aggregate is None:
            continue
        cards.append(ReleaseCard(
            id=entry["id"],
            name=entry["name"],
            artist=entry["artist"],
            track_count=aggregate["track_count"],
            cover_path=aggregate["cover_path"],
            cover_art_available=aggregate["cover_art_available"],
            best_quality=aggregate.get("best_quality") or "",
            members=tuple(entry["members"]),
            possible_duplicate=entry["possible_duplicate"],
            assessments=tuple(entry["assessments"]),
        ))
    return tuple(cards)


def _stamped_cards(db: LibraryDB) -> GalleryPage:
    """Unpaged gallery: one aggregate scan, names from the release stamps."""
    with db.read_transaction():
        titles, signature_releases, names = db.stamped_album_index()
        summaries = db.stamped_album_gallery()
        entries = _resolve_stamped_album_entries(
            db, summaries, titles, signature_releases, names,
        )
    cards = _hydrate_stamped_cards(entries, {card["id"]: card for card in summaries})
    return GalleryPage(cards=cards, total=len(cards))


def _stamped_cards_page(
    db: LibraryDB,
    *,
    query: str = "",
    limit: int | None = None,
    offset: int = 0,
) -> GalleryPage:
    """Two-stage gallery query: stage-1 summaries filter/sort, stage-2 hydrates requested slice.

    Both stages read one SQLite snapshot so a concurrent scan or regroup cannot
    drop a release between the total and the page it belongs to.
    """
    with db.read_transaction():
        titles, signature_releases, names = db.stamped_album_index()
        summaries = db.stamped_album_summaries()
        entries = _resolve_stamped_album_entries(
            db, summaries, titles, signature_releases, names,
        )
        if query:
            entries = [
                entry for entry in entries
                if (
                    query in entry["name"].casefold()
                    or query in entry["artist"].casefold()
                    or any(query in member.casefold() for member in entry["members"])
                )
            ]
        total = len(entries)
        end = None if limit is None else offset + limit
        page_entries = entries[offset:end]
        gallery_cards = db.stamped_album_gallery(
            release_ids=[entry["id"] for entry in page_entries],
        ) if page_entries else []
    cards = _hydrate_stamped_cards(page_entries, {card["id"]: card for card in gallery_cards})
    return GalleryPage(cards=cards, total=total)


class ReleaseGallery:
    """Release cards over one LibraryDB. Reads never write; regroup is the commit."""

    def __init__(self, db: LibraryDB) -> None:
        self.db = db

    def is_stamped(self) -> bool:
        return self.db.release_stamps_complete()

    def page(
        self,
        *,
        q: str = "",
        limit: int | None = None,
        offset: int = 0,
    ) -> GalleryPage:
        """Read stamped Release cards without writing. Raises IncompleteStamps on a cold index."""
        if not self.is_stamped():
            raise IncompleteStamps("release stamps are incomplete; call regroup first")
        query = q.strip().casefold()
        if limit is None and offset == 0 and not query:
            return _stamped_cards(self.db)
        return _stamped_cards_page(self.db, query=query, limit=limit, offset=offset)

    def cards(
        self,
        rows: Sequence[dict],
        *,
        artwork: bool = False,
    ) -> tuple[ReleaseCard, ...]:
        """Read-only Release cards for a scoped row set; writes nothing."""
        return self._build_cards(rows, include_artwork=artwork, persist=False)

    def regroup(
        self,
        rows: Sequence[dict] | None = None,
        *,
        artwork: bool = False,
    ) -> tuple[ReleaseCard, ...]:
        """Grouping Assessment commit: assess, save Assessments, and stamp release ids."""
        return self._build_cards(rows, include_artwork=artwork, persist=True)

    def decide(
        self,
        left_signature: str,
        right_signature: str,
        decision: str,
        canonical_title_value: str | None = None,
    ) -> None:
        """Persist one Grouping Decision and regroup the affected Local Album Groups."""
        if decision not in {"group_together", "keep_separate"}:
            raise InvalidDecision("Invalid grouping decision")
        groups = {
            group.signature: group
            for group in album_grouping.build_local_album_groups(self.db.all_tracks())
        }
        left = groups.get(left_signature)
        right = groups.get(right_signature)
        if left is None or right is None:
            raise StaleAssessment("Grouping assessment is stale")
        if decision == "group_together" and canonical_title_value not in {left.title, right.title}:
            raise InvalidCanonicalTitle("Canonical title must be a current member title")
        if not self.db.set_grouping_decision(
            left_signature,
            right_signature,
            decision=decision,
            canonical_title=canonical_title_value,
            left_title=left.title,
            right_title=right.title,
            decided_at=time.time(),
        ):
            raise StaleAssessment("Grouping assessment is stale")
        self.db.commit()
        # Full-library regroup is the commit point: a pair decision can change
        # components that transitively touch other Local Album Groups, so every
        # release_id stamp must be rewritten together.
        self.regroup()

    def _title_pair_decisions(
        self,
        groups: Sequence[album_grouping.LocalAlbumGroup],
    ) -> dict[frozenset[str], dict]:
        """Decided assessments keyed by unordered pair of stored album titles.

        A folder change rewrites the pair signatures, so the title pair is the
        stable identity. The newest non-null ``decided_at`` wins; legacy rows
        with a NULL timestamp apply only when no timed row exists for the pair.
        A row is legacy folderless only when its signatures match the frozen
        v1 folderless signatures of its titles: a migrated v3 row also has a
        NULL timestamp, but it names one folder.
        """
        v1_signatures = album_grouping.folderless_signatures(groups)
        by_pair: dict[frozenset[str], list[dict]] = defaultdict(list)
        for row in self.db.list_grouping_assessments():
            if not row.get("user_decision"):
                continue
            left_title = row.get("left_title")
            right_title = row.get("right_title")
            if not left_title or not right_title:
                continue
            v1_left = v1_signatures.get(left_title)
            v1_right = v1_signatures.get(right_title)
            legacy_folderless = (
                v1_left is not None
                and v1_right is not None
                and frozenset({row["left_signature"], row["right_signature"]})
                == frozenset({v1_left, v1_right})
            )
            by_pair[frozenset({left_title, right_title})].append({
                **row,
                "legacy_folderless": legacy_folderless,
            })
        resolved: dict[frozenset[str], dict] = {}
        for pair, rows in by_pair.items():
            timed = [row for row in rows if row.get("decided_at") is not None]
            candidates = timed or rows
            winner = max(candidates, key=lambda row: (
                row.get("decided_at") if row.get("decided_at") is not None else -1.0,
                row.get("evaluated_at") or 0.0,
                row["pair_key"],
            ))
            if (
                not winner["legacy_folderless"]
                and winner.get("decided_at") is None
                and any(
                    row["legacy_folderless"]
                    and row["user_decision"] == winner["user_decision"]
                    for row in rows
                )
            ):
                # The regroup copied a legacy decision onto the current v3 pair;
                # it keeps the legacy folderless scope.
                winner = {**winner, "legacy_folderless": True}
            resolved[pair] = winner
        return resolved

    def _build_cards(
        self,
        rows: Sequence[dict] | None,
        *,
        include_artwork: bool,
        persist: bool,
    ) -> tuple[ReleaseCard, ...]:
        db = self.db
        tracks = db.all_tracks() if rows is None else list(rows)
        groups = album_grouping.build_local_album_groups(tracks)
        titles = {group.signature: group.title for group in groups}
        assessments = {}
        stored_rows = {}
        pending_saves: list[tuple] = []
        # Only a whole-library build sees every folder an old signature covered.
        carried = self._title_pair_decisions(groups) if rows is None else {}
        title_counts = Counter(group.title for group in groups)
        for left, right in album_grouping.find_candidates(groups):
            stored = db.get_grouping_assessment(left.signature, right.signature)
            direct = stored if stored and stored.get("user_decision") else None
            candidate = carried.get(frozenset({left.title, right.title}))
            adopted = None
            if candidate is not None and candidate["pair_key"] != (direct or {}).get("pair_key"):
                split_title = title_counts[left.title] > 1 or title_counts[right.title] > 1
                carry = False
                if candidate.get("legacy_folderless"):
                    # Legacy folderless rows: keep_separate applies to every
                    # folder; an old "group" choice no longer says which
                    # folder it meant once one title spans several folders.
                    if not (candidate["user_decision"] == "group_together" and split_title):
                        carry = True
                elif not split_title:
                    # A folder-specific choice (new or migrated v3) names one
                    # folder pair; do not spread it to another folder that now
                    # shares a title.
                    carry = True
                # A timed choice beats a legacy direct row, and the newest timed
                # choice wins when a folder change restored an older pair.
                if carry and (
                    direct is None
                    or direct.get("decided_at") is None
                    or (
                        candidate.get("decided_at") is not None
                        and candidate["decided_at"] >= direct["decided_at"]
                    )
                ):
                    adopted = candidate
            if adopted:
                stored = {
                    **(stored or {}),
                    "user_decision": adopted["user_decision"],
                    "canonical_title": adopted["canonical_title"],
                }
            stored_rows[frozenset({left.signature, right.signature})] = stored
            cached_artwork = bool(stored and any(
                item.get("code") == "artwork" for item in stored.get("evidence", [])
            ))
            artwork_digests = None
            if include_artwork:
                artwork_digests = (
                    set(album_grouping.weak_evidence_sets(
                        left.rows, lambda path: read_local_art_bytes(Path(path))[0]
                    )[0]),
                    set(album_grouping.weak_evidence_sets(
                        right.rows, lambda path: read_local_art_bytes(Path(path))[0]
                    )[0]),
                )
            elif cached_artwork:
                artwork_digests = ({"cached"}, {"cached"})
            assessment = album_grouping.assess_pair(
                left,
                right,
                user_decision=stored.get("user_decision") if stored else None,
                catalog_results=stored.get("catalog") if stored else None,
                artwork_digests=artwork_digests,
                directory_names=(
                    {base_title(Path(row["path"]).parent.name) for row in left.rows},
                    {base_title(Path(row["path"]).parent.name) for row in right.rows},
                ),
            )
            pair = frozenset({left.signature, right.signature})
            assessments[pair] = assessment
            payload = _assessment_payload(assessment, titles)
            pending_saves.append((left, right, assessment, stored, payload, adopted))
        components, clique_review = album_grouping.accepted_components(groups, assessments)
        card_dicts: list[dict] = []
        stamp_cards: list[dict] = []
        for component in components:
            signatures = {group.signature for group in component}
            component_assessments = [
                assessment
                for pair, assessment in assessments.items()
                if pair & signatures
            ]
            selected_titles = [
                stored["canonical_title"]
                for pair, stored in stored_rows.items()
                if stored and stored.get("canonical_title") and pair <= signatures
            ]
            component_tracks = [row for group in component for row in group.rows]
            ordered = sorted(component_tracks, key=_album_track_preference)
            distinct: dict[tuple[str, str], dict] = {}
            for row in ordered:
                distinct.setdefault(_album_track_key(row), row)
            presented = sorted(distinct.values(), key=lambda row: (
                row.get("disc_number") or 0,
                row.get("track_number") or 0,
                row.get("path") or "",
            ))
            artists = {str(row.get("artist")) for row in component_tracks if row.get("artist")}
            cover = min(
                component_tracks,
                key=lambda row: (not bool(row.get("art_available")), row.get("path") or ""),
            )
            possible_duplicate = bool(
                signatures & clique_review
                or any(assessment.outcome == "review" for assessment in component_assessments)
                or any(assessment.user_decision_superseded for assessment in component_assessments)
            )
            card_dicts.append({
                "id": album_grouping.card_id(component),
                "name": album_grouping.canonical_title(component, user_titles=selected_titles),
                "artist": next(iter(artists)) if len(artists) == 1 else "Various Artists",
                "track_count": len(presented),
                "cover_path": cover.get("path"),
                "cover_art_available": cover.get("art_available"),
                "best_quality": max((str(row.get("quality") or "") for row in component_tracks), default=""),
                "members": sorted(group.title for group in component),
                "possible_duplicate": possible_duplicate,
                "assessments": [
                    _assessment_payload(assessment, titles) for assessment in component_assessments
                ],
                "tracks": presented,
                "recent_at": max((int(row.get("scanned_at") or 0) for row in component_tracks), default=0),
                "recent_source": "scan",
            })
            stamp_cards.append({
                "id": card_dicts[-1]["id"],
                "name": card_dicts[-1]["name"],
                "signatures": [(group.signature, group.title) for group in component],
                "tracks": component_tracks,
            })
        if persist and (assessments or card_dicts or rows is None):
            with db.write_transaction(immediate=True):
                if rows is None:
                    db.clear_release_ids()
                for left, right, assessment, stored, payload, adopted in pending_saves:
                    db.save_grouping_assessment(
                        left_signature=left.signature,
                        right_signature=right.signature,
                        score=assessment.score,
                        outcome=assessment.outcome,
                        evidence=payload["evidence"],
                        vetoes=payload["vetoes"],
                        contradictions=assessment.contradictions,
                        catalog=stored.get("catalog") if stored else None,
                        coverage=payload["coverage"],
                    )
                    if adopted:
                        db.set_grouping_decision(
                            left.signature,
                            right.signature,
                            decision=adopted["user_decision"],
                            canonical_title=adopted["canonical_title"],
                            left_title=left.title,
                            right_title=right.title,
                            decided_at=adopted.get("decided_at"),
                        )
                db.stamp_release_ids(stamp_cards)
        cards = tuple(
            ReleaseCard(
                id=card["id"],
                name=card["name"],
                artist=card["artist"],
                track_count=card["track_count"],
                cover_path=card["cover_path"],
                cover_art_available=card["cover_art_available"],
                best_quality=card["best_quality"],
                members=tuple(card["members"]),
                possible_duplicate=card["possible_duplicate"],
                assessments=tuple(card["assessments"]),
                tracks=tuple(card["tracks"]),
                recent_at=card["recent_at"],
                recent_source=card["recent_source"],
            )
            for card in card_dicts
        )
        return tuple(sorted(cards, key=_card_sort_key))
