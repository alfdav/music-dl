"""Grouping Decisions saved through v1.8.1 survive the folder-aware signatures."""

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


def _add_album(db, title, folder):
    for number in range(1, 6):
        db.record(
            f"/m/Zed/{folder}/{number:02d}.flac",
            status="tagged",
            artist="Zed",
            title=f"T{number}",
            album=title,
            isrc=f"USABC26000{number:02d}",
            duration=180 + number,
            track_number=number,
            quality="44100Hz/16bit",
            fmt="FLAC",
            metadata_complete=True,
        )
    db.commit()


def _save_v181_decision(db, decision, canonical_title=None):
    left, right = V181_SIGNATURES.values()
    db.save_grouping_assessment(
        left_signature=left, right_signature=right, score=50, outcome="review",
        evidence=[], vetoes=[], contradictions=[],
    )
    assert db.set_grouping_decision(left, right, decision=decision, canonical_title=canonical_title)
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
