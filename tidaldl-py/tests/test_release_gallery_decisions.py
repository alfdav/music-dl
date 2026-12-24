"""Grouping Decisions survive the v1.8.2 upgrade and later folder changes."""

import sqlite3

import pytest

from tidal_dl.helper import album_grouping
from tidal_dl.helper.library_db import LibraryDB
from tidal_dl.helper.release_gallery import ReleaseGallery

# Produced by v1.8.1's build_local_album_groups for the rows in _add_album.
V181_SIGNATURES = {
    "Blue Nights": "5c74725adfb76a6c4e35b605840fcd7bb919fbc3d6672e0e7aa0a3979697941d",
    "Blue Nights!": "275b9624c499c4fda7e10ec020672d893714f1c5179916cadec8511644270e59",
}


@pytest.fixture
def db(tmp_path):
    library = LibraryDB(tmp_path / "library.db")
    library.open()
    yield library
    library.close()


def _add_album(db, title, folder, *, artist="Zed", track_prefix="T"):
    for number in range(1, 6):
        db.record(
            f"/m/{artist}/{folder}/{number:02d}.flac",
            status="tagged",
            artist=artist,
            title=f"{track_prefix}{number}",
            album=title,
            isrc=f"USABC26000{number:02d}",
            duration=180 + number,
            track_number=number,
            quality="44100Hz/16bit",
            fmt="FLAC",
            metadata_complete=True,
        )
    db.commit()


def _remove_album(db, folder, *, artist="Zed"):
    for number in range(1, 6):
        db.remove(f"/m/{artist}/{folder}/{number:02d}.flac")
    db.commit()


def _rename_folder(db, title, old_folder, new_folder, *, artist="Zed"):
    _remove_album(db, old_folder, artist=artist)
    _add_album(db, title, new_folder, artist=artist)


def _signatures(db):
    return {
        group.album_root_folder.removeprefix("/m/"): group.signature
        for group in album_grouping.build_local_album_groups(db.all_tracks())
    }


def _stored_decision(db, left, right):
    signatures = _signatures(db)
    row = db.get_grouping_assessment(signatures[left], signatures[right])
    return row and row["user_decision"]


def _decide(gallery, left, right, decision, canonical_title=None):
    signatures = _signatures(gallery.db)
    gallery.decide(signatures[left], signatures[right], decision, canonical_title)


def _strip_v18_columns(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        for column in ("album_pair", "decided_at"):
            conn.execute(
                f"ALTER TABLE album_grouping_assessments DROP COLUMN {column}"
            )
        conn.execute("PRAGMA user_version = 16")
        conn.commit()
    finally:
        conn.close()


def _save_v181_decision(db, decision, canonical_title=None):
    left, right = V181_SIGNATURES.values()
    db.save_grouping_assessment(
        left_signature=left, right_signature=right, score=50, outcome="review",
        evidence=[], vetoes=[], contradictions=[],
    )
    assert db.set_grouping_decision(
        left,
        right,
        decision=decision,
        canonical_title=canonical_title,
    )
    db.commit()


def _names(cards):
    return sorted(card.name for card in cards)


def test_folderless_signatures_match_v181(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    groups = album_grouping.build_local_album_groups(db.all_tracks())
    assert album_grouping.folderless_signatures(groups) == V181_SIGNATURES


def test_undecided_pair_stays_separate(db):
    """Control: only a decision joins this pair."""
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    assert len(ReleaseGallery(db).regroup()) == 2


def test_keep_separate_is_carried_over_and_stays(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    _save_v181_decision(db, "keep_separate")

    gallery = ReleaseGallery(db)
    for _ in range(2):
        cards = gallery.regroup()
        assert _names(cards) == ["Blue Nights", "Blue Nights!"]
        assert {a["user_decision"] for card in cards for a in card.assessments} == {"keep_separate"}


def test_group_together_carries_the_chosen_title(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    _save_v181_decision(db, "group_together", "Blue Nights!")

    assert len(ReleaseGallery(db).regroup()) == 1
    left, right = (group.signature for group in album_grouping.build_local_album_groups(db.all_tracks()))
    assert db.get_grouping_assessment(left, right)["canonical_title"] == "Blue Nights!"


def test_newer_decision_wins_over_the_carried_one(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    _save_v181_decision(db, "keep_separate")
    gallery = ReleaseGallery(db)
    gallery.regroup()

    left, right = (group.signature for group in album_grouping.build_local_album_groups(db.all_tracks()))
    gallery.decide(left, right, "group_together", "Blue Nights")

    assert _names(gallery.regroup()) == ["Blue Nights"]


def test_replaced_choice_does_not_return_after_a_folder_rename(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    _save_v181_decision(db, "group_together", "Blue Nights")
    gallery = ReleaseGallery(db)
    gallery.regroup()
    left, right = (group.signature for group in album_grouping.build_local_album_groups(db.all_tracks()))
    gallery.decide(left, right, "keep_separate")

    for number in range(1, 6):
        db.remove(f"/m/Zed/a/{number:02d}.flac")
    _add_album(db, "Blue Nights", "renamed")

    assert len(gallery.regroup()) == 2


def test_keep_separate_reaches_a_folder_that_appears_later(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    _save_v181_decision(db, "keep_separate")
    gallery = ReleaseGallery(db)
    gallery.regroup()

    _add_album(db, "Blue Nights", "a2")
    gallery.regroup()

    first, second, other = album_grouping.build_local_album_groups(db.all_tracks())
    assert (first.title, second.title, other.title) == ("Blue Nights", "Blue Nights", "Blue Nights!")
    for group in (first, second):
        assert db.get_grouping_assessment(group.signature, other.signature)["user_decision"] == "keep_separate"


@pytest.mark.parametrize(("decision", "carried"), [("keep_separate", 2), ("group_together", 0)])
def test_title_split_across_folders(db, decision, carried):
    """Only keep_separate is safe to apply to every folder an old title covered."""
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights", "a2")
    _add_album(db, "Blue Nights!", "c")
    _save_v181_decision(db, decision, "Blue Nights!" if decision == "group_together" else None)

    ReleaseGallery(db).regroup()

    current = {group.signature for group in album_grouping.build_local_album_groups(db.all_tracks())}
    decided = [
        row for row in db.list_grouping_assessments()
        if row["user_decision"] and {row["left_signature"], row["right_signature"]} <= current
    ]
    assert len(decided) == carried


def test_group_together_stays_after_a_folder_rename(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    gallery = ReleaseGallery(db)
    gallery.regroup()
    left, right = (
        group.signature for group in album_grouping.build_local_album_groups(db.all_tracks())
    )
    gallery.decide(left, right, "group_together", "Blue Nights")

    _rename_folder(db, "Blue Nights", "a", "renamed")

    cards = gallery.regroup()
    assert _names(cards) == ["Blue Nights"]
    assert {
        assessment["user_decision"]
        for card in cards
        for assessment in card.assessments
    } == {"group_together"}


def test_keep_separate_stays_after_a_folder_rename(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    gallery = ReleaseGallery(db)
    gallery.regroup()
    left, right = (
        group.signature for group in album_grouping.build_local_album_groups(db.all_tracks())
    )
    gallery.decide(left, right, "keep_separate")

    _rename_folder(db, "Blue Nights", "a", "renamed")

    cards = gallery.regroup()
    assert _names(cards) == ["Blue Nights", "Blue Nights!"]
    assert {
        assessment["user_decision"]
        for card in cards
        for assessment in card.assessments
    } == {"keep_separate"}


@pytest.mark.parametrize(("old", "new", "cards"), [
    (("group_together", "Blue Nights"), ("keep_separate",), ["Blue Nights", "Blue Nights!"]),
    (("keep_separate",), ("group_together", "Blue Nights"), ["Blue Nights"]),
])
@pytest.mark.parametrize("saved_in_v181", [True, False])
def test_newer_choice_wins_after_tags_revert_and_folder_rename(db, saved_in_v181, old, new, cards):
    """Tags change, choose again, tags change back, rename the folder."""
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    gallery = ReleaseGallery(db)
    if saved_in_v181:
        _save_v181_decision(db, *old)
        gallery.regroup()
    else:
        gallery.regroup()
        _decide(gallery, "Zed/a", "Zed/c", *old)
    before = _signatures(db)

    _add_album(db, "Blue Nights", "a", track_prefix="Song ")
    _add_album(db, "Blue Nights!", "c", track_prefix="Song ")
    gallery.regroup()
    assert not set(before.values()) & set(_signatures(db).values())
    _decide(gallery, "Zed/a", "Zed/c", *new)

    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    assert _signatures(db) == before
    assert _names(gallery.regroup()) == cards

    _rename_folder(db, "Blue Nights", "a", "renamed")
    assert _names(gallery.regroup()) == cards


def test_rename_keeps_the_choice_when_another_artist_shares_the_titles(db):
    for artist in ("Zed", "Yan"):
        _add_album(db, "Blue Nights", "a", artist=artist)
        _add_album(db, "Blue Nights!", "c", artist=artist)
    gallery = ReleaseGallery(db)
    gallery.regroup()
    _decide(gallery, "Zed/a", "Zed/c", "group_together", "Blue Nights")

    _rename_folder(db, "Blue Nights", "a", "renamed")
    _rename_folder(db, "Blue Nights", "a", "renamed", artist="Yan")
    gallery.regroup()

    assert _stored_decision(db, "Zed/renamed", "Zed/c") == "group_together"
    assert _stored_decision(db, "Yan/renamed", "Yan/c") is None


@pytest.mark.parametrize(("kept", "deleted"), [
    (("group_together", "Blue Nights"), ("keep_separate",)),
    (("keep_separate",), ("group_together", "Blue Nights")),
])
def test_deleting_one_copy_keeps_the_choice_made_for_the_other(db, kept, deleted):
    for folder in ("a", "a2"):
        _add_album(db, "Blue Nights", folder)
    _add_album(db, "Blue Nights!", "c")
    gallery = ReleaseGallery(db)
    gallery.regroup()
    _decide(gallery, "Zed/a", "Zed/c", *kept)
    _decide(gallery, "Zed/a2", "Zed/c", *deleted)

    _remove_album(db, "a2")
    gallery.regroup()
    assert _stored_decision(db, "Zed/a", "Zed/c") == kept[0]

    _rename_folder(db, "Blue Nights", "a", "renamed")
    gallery.regroup()
    assert _stored_decision(db, "Zed/renamed", "Zed/c") == kept[0]


def test_new_choice_is_not_carried_when_a_title_splits_across_folders(db):
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    gallery = ReleaseGallery(db)
    gallery.regroup()
    left, right = (
        group.signature for group in album_grouping.build_local_album_groups(db.all_tracks())
    )
    gallery.decide(left, right, "group_together", "Blue Nights")
    assert len(gallery.regroup()) == 1

    _add_album(db, "Blue Nights", "a2")
    cards = gallery.regroup()

    assert len(cards) == 2
    groups = {
        group.album_root_folder: group
        for group in album_grouping.build_local_album_groups(db.all_tracks())
    }
    split_pair = db.get_grouping_assessment(
        groups["/m/Zed/a2"].signature, groups["/m/Zed/c"].signature,
    )
    assert split_pair["user_decision"] is None


def test_v16_migration_keeps_v181_choice(tmp_path):
    db_path = tmp_path / "v16-v181.db"
    db = LibraryDB(db_path)
    db.open()
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    _save_v181_decision(db, "group_together", "Blue Nights")
    db.add_favorite(path="/m/Zed/a/01.flac", artist="Zed", title="T1", album="Blue Nights")
    db.increment_play("/m/Zed/a/01.flac")
    db.commit()
    db.close()

    _strip_v18_columns(db_path)

    migrated = LibraryDB(db_path)
    migrated.open()
    try:
        rows = migrated.list_grouping_assessments()
        assert len(rows) == 1
        assert rows[0]["user_decision"] == "group_together"
        assert rows[0]["canonical_title"] == "Blue Nights"
        assert rows[0]["decided_at"] is None
        assert migrated.is_favorite(path="/m/Zed/a/01.flac")
        assert migrated.get("/m/Zed/a/01.flac")["play_count"] == 1
    finally:
        migrated.close()

    again = LibraryDB(db_path)
    again.open()
    try:
        rows = again.list_grouping_assessments()
        assert len(rows) == 1
        assert _names(ReleaseGallery(again).regroup()) == ["Blue Nights"]
    finally:
        again.close()


def test_migrated_v3_keep_separate_does_not_spread_when_a_title_splits(tmp_path):
    """A migrated 1.8.2 row names one folder pair, so it must not spread."""
    db_path = tmp_path / "v16-v3-split.db"
    db = LibraryDB(db_path)
    db.open()
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    gallery = ReleaseGallery(db)
    gallery.regroup()
    left, right = (
        group.signature for group in album_grouping.build_local_album_groups(db.all_tracks())
    )
    gallery.decide(left, right, "keep_separate")
    db.close()

    _strip_v18_columns(db_path)

    migrated = LibraryDB(db_path)
    migrated.open()
    try:
        row = migrated.get_grouping_assessment(left, right)
        assert row["decided_at"] is None

        _add_album(migrated, "Blue Nights", "a2")
        cards = ReleaseGallery(migrated).regroup()

        assert _names(cards) == ["Blue Nights", "Blue Nights", "Blue Nights!"]
        groups = {
            group.album_root_folder: group
            for group in album_grouping.build_local_album_groups(migrated.all_tracks())
        }
        split_pair = migrated.get_grouping_assessment(
            groups["/m/Zed/a2"].signature, groups["/m/Zed/c"].signature,
        )
        assert split_pair["user_decision"] is None
        original_pair = migrated.get_grouping_assessment(
            groups["/m/Zed/a"].signature, groups["/m/Zed/c"].signature,
        )
        assert original_pair["user_decision"] == "keep_separate"
    finally:
        migrated.close()


def test_v16_migration_keeps_folder_aware_choice(tmp_path):
    db_path = tmp_path / "v16-v3.db"
    db = LibraryDB(db_path)
    db.open()
    _add_album(db, "Blue Nights", "a")
    _add_album(db, "Blue Nights!", "c")
    gallery = ReleaseGallery(db)
    gallery.regroup()
    left, right = (
        group.signature for group in album_grouping.build_local_album_groups(db.all_tracks())
    )
    gallery.decide(left, right, "keep_separate")
    db.add_favorite(path="/m/Zed/a/01.flac", artist="Zed", title="T1", album="Blue Nights")
    db.increment_play("/m/Zed/a/01.flac")
    db.commit()
    db.close()

    _strip_v18_columns(db_path)

    migrated = LibraryDB(db_path)
    migrated.open()
    try:
        row = migrated.get_grouping_assessment(left, right)
        assert row["user_decision"] == "keep_separate"
        assert row["decided_at"] is None
        assert migrated.is_favorite(path="/m/Zed/a/01.flac")
        assert migrated.get("/m/Zed/a/01.flac")["play_count"] == 1
        gallery = ReleaseGallery(migrated)
        assert not gallery.is_stamped()  # the first library read regroups
        assert _names(gallery.regroup()) == ["Blue Nights", "Blue Nights!"]
        _rename_folder(migrated, "Blue Nights", "a", "renamed")
        gallery.regroup()
        assert _stored_decision(migrated, "Zed/renamed", "Zed/c") == "keep_separate"
    finally:
        migrated.close()

    again = LibraryDB(db_path)
    again.open()
    try:
        rows = again.list_grouping_assessments()
        assert {row["user_decision"] for row in rows} == {"keep_separate"}
    finally:
        again.close()
