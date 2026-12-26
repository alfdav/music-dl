"""Deterministic local album-release grouping rubric."""

import hashlib
import json
from copy import deepcopy

from tests.album_grouping_fixtures import marcos_witt_split_rows
from tidal_dl.helper.album_grouping import (
    GroupingAssessment,
    _album_artist,
    _cluster_slots,
    _group_signature,
    accepted_components,
    album_root_folder,
    assess_pair,
    build_local_album_groups,
    canonical_title,
    card_id,
    decide_outcome,
    find_candidates,
    weak_evidence_sets,
)
from tidal_dl.helper.release_identity import base_title
from tidal_dl.helper.release_identity import fold as normalize_text


def _row(path: str, *, album: str = "Album", title: str = "Song", track: int = 1, **values) -> dict:
    return {
        "path": path,
        "artist": "Artist",
        "album_artist": "Artist",
        "title": title,
        "album": album,
        "duration": 180,
        "isrc": None,
        "track_number": track,
        "track_total": 10,
        "disc_number": 1,
        "disc_total": 1,
        "release_date": "2020",
        **values,
    }


def _groups(rows: list[dict]):
    return {group.title: group for group in build_local_album_groups(rows)}


def test_candidate_normalization_retains_exact_titles_and_matches_trailing_markers():
    assert normalize_text("  Canción—VIVA  ") == "cancion viva"
    assert base_title("Album (En Vivo) [Remaster]") == "album"

    groups = _groups([
        _row("/a.flac", album="Álbum"),
        _row("/b.flac", album="Album (En Vivo)"),
    ])

    assert {group.title for group in groups.values()} == {"Álbum", "Album (En Vivo)"}
    assert len(find_candidates(list(groups.values()))) == 1


def test_exact_title_groups_keep_distinct_signatures_after_normalization():
    groups = build_local_album_groups([
        _row("/a.flac", album="Álbum"),
        _row("/b.flac", album="Album"),
    ])

    assert groups[0].signature != groups[1].signature


def test_album_artist_falls_back_only_to_one_common_track_artist():
    common = build_local_album_groups([
        {**_row("/a.flac"), "album_artist": None},
        {**_row("/b.flac", track=2), "album_artist": None},
    ])[0]
    mixed = build_local_album_groups([
        {**_row("/c.flac", album="Mixed"), "album_artist": None},
        {**_row("/d.flac", album="Mixed", track=2), "artist": "Other", "album_artist": None},
    ])[0]

    assert common.album_artist == "artist"
    assert mixed.album_artist is None


def test_isrc_overlap_candidate_requires_half_and_at_least_two_slots():
    left_rows = [_row(f"/left/{n}.flac", album="Left", track=n, isrc=f"USAAA20000{n:02d}") for n in range(1, 5)]
    right_rows = [
        _row(f"/right/{n}.flac", album="Unrelated", track=n, isrc=f"USAAA20000{n:02d}" if n < 3 else f"USBBB20000{n:02d}")
        for n in range(1, 5)
    ]

    assert len(find_candidates(build_local_album_groups(left_rows + right_rows))) == 1
    right_rows[1]["isrc"] = "USBBB2000099"
    assert find_candidates(build_local_album_groups(left_rows + right_rows)) == []


def test_marcos_fixture_collapses_duplicate_formats_into_four_partial_slots():
    groups = _groups(marcos_witt_split_rows())

    assert len(groups["25 Concierto Conmemorativo"].slots) == 30
    assert len(groups["25 Concierto Conmemorativo (En Vivo)"].slots) == 4


def test_recording_slots_are_deterministic_and_conflicting_isrc_is_noisy():
    rows = [
        _row("/z.m4a", duration=184, isrc="US-AAA-20-00001"),
        _row("/a.flac", duration=180, isrc="USBBB2000001"),
        _row("/other.flac", duration=190, isrc="USCCC2000001"),
    ]

    forward = build_local_album_groups(rows)[0]
    reverse = build_local_album_groups(list(reversed(rows)))[0]

    assert [slot.key for slot in forward.slots] == [slot.key for slot in reverse.slots]
    assert len(forward.slots) == 2
    assert forward.slots[0].isrcs == {"USAAA2000001", "USBBB2000001"}
    assert forward.slots[0].isrc is None


def test_zero_duration_duplicate_copies_share_one_deterministic_slot():
    rows = [
        _row("/playlist/a.m4a", duration=0, track=None, disc_number=None),
        _row("/backup/a.m4a", duration=0, track=None, disc_number=None),
    ]

    forward = build_local_album_groups(rows)[0]
    reverse = build_local_album_groups(list(reversed(rows)))[0]

    assert len(forward.slots) == 1
    assert forward.slots[0].duration is None
    assert forward.signature == reverse.signature


def test_scorer_matches_isrc_first_then_fallback_and_records_sources():
    left = build_local_album_groups([
        _row("/l1.flac", album="Album", track=1, title="One", isrc="USAAA2000001"),
        _row("/l2.flac", album="Album", track=2, title="Two", isrc=None),
    ])[0]
    right = build_local_album_groups([
        _row("/r1.flac", album="Album (Live)", track=1, title="One", isrc="USAAA2000001"),
        _row("/r2.flac", album="Album (Live)", track=2, title="Two", isrc=None, duration=183),
    ])[0]

    assessment = assess_pair(left, right)

    assert assessment.isrc_matches == 1
    assert assessment.fallback_matches == 1
    assert assessment.family_scores["recording"] == 32
    fallback = next(item for item in assessment.evidence if item.code == "fallback_recordings")
    assert fallback.sources == frozenset({"local_tags", "decoded_audio"})


def test_score_caps_and_clamps_to_100_with_independent_catalogs():
    groups = _groups([
        _row("/a.flac", album="Album", barcode="123", musicbrainz_release_group_id="rg"),
        _row("/b.flac", album="Album (Live)", barcode="123", musicbrainz_release_group_id="rg"),
    ])

    assessment = assess_pair(
        groups["Album"],
        groups["Album (Live)"],
        catalog_results={"tidal": {"same_release": True}, "musicbrainz": {"same_release": True}},
    )

    assert assessment.family_scores["identity"] == 100
    assert assessment.family_scores["catalog"] == 20
    assert assessment.diversity_bonus == 15
    assert assessment.score == 100


def test_thresholds_and_auto_gates_are_exact():
    assert decide_outcome(59) == "separate"
    assert decide_outcome(60) == "review"
    assert decide_outcome(84) == "review"
    assert decide_outcome(85, source_count=2, matched=3, coverage=0.9) == "auto_group"
    assert decide_outcome(85, source_count=1, matched=3, coverage=0.9) == "review"
    assert decide_outcome(95, direct_identity=True) == "auto_group"


def test_confirmed_different_release_ids_and_totals_veto_grouping():
    left_rows = [
        _row(f"/l{n}.flac", album="Album", track=n, musicbrainz_release_id="left", track_total=30)
        for n in range(1, 4)
    ]
    right_rows = [
        _row(f"/r{n}.flac", album="Album (Live)", track=n, musicbrainz_release_id="right", track_total=36)
        for n in range(1, 4)
    ]
    left, right = build_local_album_groups(left_rows + right_rows)

    assessment = assess_pair(left, right, user_decision="group_together")

    assert assessment.outcome == "separate"
    assert {veto.code for veto in assessment.vetoes} >= {"musicbrainz_release_conflict", "track_total_conflict"}
    assert assessment.user_decision_superseded is True


def test_confirmed_positioned_recording_conflict_is_a_veto():
    left = build_local_album_groups([
        _row("/l.flac", album="Album", isrc="USAAA2000001")
    ])[0]
    right = build_local_album_groups([
        _row("/r.flac", album="Album (Live)", isrc="USBBB2000001")
    ])[0]

    assessment = assess_pair(left, right)

    assert "positioned_recording_conflict" in {veto.code for veto in assessment.vetoes}
    assert assessment.outcome == "separate"


def test_user_decision_precedence_and_cover_only_boundary():
    left, right = build_local_album_groups([
        _row(
            "/a.flac", album="Alpha", title="One", artist="Left",
            album_artist=None, duration=None, track=None, track_total=None,
            disc_number=None, disc_total=None, release_date=None,
        ),
        _row(
            "/b.flac", album="Beta", title="Two", artist="Right",
            album_artist=None, duration=None, track=None, track_total=None,
            disc_number=None, disc_total=None, release_date=None,
        ),
    ])

    cover_only = assess_pair(left, right, artwork_digests=({"same"}, {"same"}))
    grouped = assess_pair(left, right, user_decision="group_together")
    separate = assess_pair(left, right, user_decision="keep_separate")

    assert cover_only.score == 3
    assert cover_only.outcome == "separate"
    assert grouped.outcome == "auto_group"
    assert separate.outcome == "separate"


def test_signatures_ignore_copy_format_isrc_and_duration_when_slot_set_is_stable():
    rows = [_row("/a.flac", duration=180, isrc="USAAA2000001")]
    original = build_local_album_groups(rows)[0]
    with_copy = build_local_album_groups(rows + [
        _row("/copy.m4a", duration=184, isrc="USBBB2000001", format="M4A")
    ])[0]
    duration_changed = build_local_album_groups([
        _row("/replacement.flac", duration=300, isrc=None)
    ])[0]
    identity_changed = build_local_album_groups([
        _row("/replacement.flac", title="Different", duration=300, isrc=None)
    ])[0]

    assert original.signature == with_copy.signature == duration_changed.signature
    assert identity_changed.signature != original.signature


def test_multi_group_components_require_every_pair_to_be_accepted():
    groups = build_local_album_groups([
        _row("/a.flac", album="A"),
        _row("/b.flac", album="B"),
        _row("/c.flac", album="C"),
    ])
    accepted = {}
    for left, right in ((groups[0], groups[1]), (groups[1], groups[2])):
        accepted[frozenset({left.signature, right.signature})] = GroupingAssessment(
            left.signature, right.signature, score=100, outcome="auto_group",
        )

    components, review = accepted_components(groups, accepted)

    assert [len(component) for component in components] == [1, 1, 1]
    assert review == {group.signature for group in groups}

    accepted[frozenset({groups[0].signature, groups[2].signature})] = GroupingAssessment(
        groups[0].signature, groups[2].signature, score=100, outcome="auto_group",
    )
    components, review = accepted_components(groups, accepted)
    assert [len(component) for component in components] == [3]
    assert review == set()


def test_card_id_and_canonical_title_are_deterministic():
    groups = build_local_album_groups([
        _row("/a.flac", album="Album", track_total=30),
        _row("/b.flac", album="Album (En Vivo)", track_total=None),
    ])

    assert card_id(groups) == card_id(list(reversed(groups)))
    assert card_id(groups).startswith("release:")
    assert canonical_title(groups) == "Album"
    assert canonical_title(groups, user_titles=["Album (En Vivo)"]) == "Album (En Vivo)"
    assert canonical_title(
        groups,
        catalog_titles=[
            {"source": "musicbrainz", "title": "ALBUM"},
            {"source": "tidal", "title": "Album"},
        ],
    ) == "Album"


def test_weak_evidence_sets_use_all_paths_and_are_order_independent():
    rows = [
        _row("/music/Album (Live)/b.flac"),
        _row("/music/Album/a.flac"),
    ]
    artwork = {rows[0]["path"]: b"two", rows[1]["path"]: b"one"}

    forward = weak_evidence_sets(rows, artwork.get)
    reverse = weak_evidence_sets(list(reversed(deepcopy(rows))), artwork.get)

    assert forward == reverse
    assert forward[1] == ("album",)
    assert len(forward[0]) == 2


def test_find_candidates_matches_musicbrainz_release_across_artists():
    rows = [
        _row("/mb/left.flac", album="Left", artist="Alice", album_artist="Alice", musicbrainz_release_id="mb-1"),
        _row("/mb/right.flac", album="Right", artist="Bob", album_artist="Bob", title="Other", musicbrainz_release_id="mb-1"),
    ]
    groups = build_local_album_groups(rows)

    candidates = find_candidates(groups)

    assert [(left.title, right.title) for left, right in candidates] == [("Left", "Right")]


def test_find_candidates_matches_provider_identity_across_titles():
    rows = [
        _row("/prov/left.flac", album="Tidal A", artist="Alice", album_artist="Alice", provider_namespace="tidal", provider_album_id="555"),
        _row("/prov/right.flac", album="Tidal B", artist="Bob", album_artist="Bob", title="Other", provider_namespace="Tidal", provider_album_id=555),
    ]
    groups = build_local_album_groups(rows)

    candidates = find_candidates(groups)

    assert [(left.title, right.title) for left, right in candidates] == [("Tidal A", "Tidal B")]


def test_find_candidates_matches_same_artist_compatible_titles():
    normalized = build_local_album_groups([
        _row("/title/a.flac", album="Álbum"),
        _row("/title/b.flac", album="Album"),
    ])
    base = build_local_album_groups([
        _row("/title/c.flac", album="Album"),
        _row("/title/d.flac", album="Album (En Vivo)"),
    ])

    assert len(find_candidates(normalized)) == 1
    assert len(find_candidates(base)) == 1


def test_find_candidates_matches_same_artist_isrc_overlap():
    left_rows = [_row(f"/showA/{n}.flac", album="Show A", track=n, isrc=f"USAAA20{n:05d}") for n in range(1, 5)]
    right_rows = [_row(f"/showB/{n}.flac", album="Show B", track=n, isrc=f"USAAA20{n:05d}") for n in range(1, 5)]
    right_rows[2]["isrc"] = "USBBB2000003"
    right_rows[3]["isrc"] = "USBBB2000004"

    candidates = find_candidates(build_local_album_groups(left_rows + right_rows))

    assert [(left.title, right.title) for left, right in candidates] == [("Show A", "Show B")]


def test_find_candidates_rejects_same_artist_unrelated_albums():
    groups = build_local_album_groups([
        _row("/unrelated/a.flac", album="Alpha", title="One"),
        _row("/unrelated/b.flac", album="Beta", title="Two"),
    ])

    assert find_candidates(groups) == []


def test_find_candidates_preserves_input_pair_order():
    ordered = build_local_album_groups([
        _row("/order/a.flac", album="A1", musicbrainz_release_id="mb-x"),
        _row("/order/b1.flac", album="B1", track=1, musicbrainz_release_id="mb-x"),
        _row("/order/b2.flac", album="B1", track=2, musicbrainz_release_id="mb-y"),
        _row("/order/c.flac", album="C1", musicbrainz_release_id="mb-y"),
    ])

    assert [group.title for group in ordered] == ["A1", "B1", "C1"]

    candidates = find_candidates(list(reversed(ordered)))

    assert candidates == [
        (ordered[2], ordered[1]),
        (ordered[1], ordered[0]),
    ]


def test_build_local_album_groups_partitions_by_album_root_folder_and_folds_disc_subfolders():
    rows = [
        _row(
            "/music/Daft Punk/RAM-16bit/01.flac",
            album="Random Access Memories",
            track=1,
            disc_number=1,
            quality="44100Hz/16bit",
        ),
        _row(
            "/music/Daft Punk/RAM-24bit/CD 01/01.flac",
            album="Random Access Memories",
            track=1,
            disc_number=1,
            quality="88200Hz/24bit",
        ),
        _row(
            "/music/Daft Punk/RAM-24bit/disc 2/01.flac",
            album="Random Access Memories",
            track=1,
            disc_number=2,
            quality="44100Hz/24bit",
        ),
        _row(
            "/music/Daft Punk/RAM-24bit/Disk03/01.flac",
            album="Random Access Memories",
            track=1,
            disc_number=3,
            quality="44100Hz/24bit",
        ),
        _row(
            "/music/Daft Punk/RAM-24bit/CD4/01.flac",
            album="Random Access Memories",
            track=1,
            disc_number=4,
            quality="88200Hz/24bit",
        ),
    ]

    groups = build_local_album_groups(rows)

    assert len(groups) == 2
    by_folder = {group.album_root_folder: group for group in groups}
    assert set(by_folder) == {
        "/music/Daft Punk/RAM-16bit",
        "/music/Daft Punk/RAM-24bit",
    }
    assert len(by_folder["/music/Daft Punk/RAM-16bit"].slots) == 1
    assert len(by_folder["/music/Daft Punk/RAM-24bit"].slots) == 4
    assert groups[0].signature != groups[1].signature


def test_edition_token_conflict_vetoes_distinct_editions_across_titles_and_folders():
    studio, en_vivo = build_local_album_groups([
        _row("/music/Artist/Esto/01.flac", album="Esto", isrc="USAAA2000001", provider_namespace="tidal", provider_album_id="1"),
        _row("/music/Artist/Esto (En Vivo)/01.flac", album="Esto (En Vivo)", isrc="USAAA2000001", provider_namespace="tidal", provider_album_id="1"),
    ])
    en_vivo_assessment = assess_pair(studio, en_vivo, user_decision="group_together")
    assert "edition_token_conflict" in {v.code for v in en_vivo_assessment.vetoes}
    assert en_vivo_assessment.outcome == "separate"
    assert en_vivo_assessment.user_decision_superseded is True

    ram_std, ram_drumless = build_local_album_groups([
        _row("/music/Daft Punk/RAM/01.flac", album="Random Access Memories", isrc="USAAA2000001"),
        _row("/music/Daft Punk/RAM (Drumless Edition)/01.flac", album="Random Access Memories", isrc="USAAA2000001"),
    ])
    drumless_assessment = assess_pair(ram_std, ram_drumless)
    assert "edition_token_conflict" in {v.code for v in drumless_assessment.vetoes}
    assert drumless_assessment.outcome == "separate"

    ram_anniv = build_local_album_groups([
        _row("/music/Daft Punk/RAM (10th Anniversary)/01.flac", album="Random Access Memories", isrc="USAAA2000001"),
    ])[0]
    anniv_assessment = assess_pair(ram_std, ram_anniv)
    assert "edition_token_conflict" in {v.code for v in anniv_assessment.vetoes}
    assert anniv_assessment.outcome == "separate"

    live_a, live_b = build_local_album_groups([
        _row("/music/Artist - Album (Live)/01.flac", album="Album (Live)", isrc="USAAA2000001", provider_namespace="tidal", provider_album_id="2"),
        _row("/music/Artist/Album (En Vivo)/01.flac", album="Album (En Vivo)", isrc="USAAA2000001", provider_namespace="tidal", provider_album_id="2"),
    ])
    matching_assessment = assess_pair(live_a, live_b)
    assert "edition_token_conflict" not in {v.code for v in matching_assessment.vetoes}
    assert matching_assessment.outcome == "auto_group"


def test_bit_depth_tier_conflict_ignores_sample_rate_within_same_tier():
    sixteen = build_local_album_groups([
        _row(
            "/music/Daft Punk/RAM-16/01.flac",
            album="Random Access Memories",
            track=1,
            quality="44100Hz/16bit",
            isrc="USAAA2000001",
            provider_namespace="tidal",
            provider_album_id="ram",
        ),
        _row(
            "/music/Daft Punk/RAM-16/02.flac",
            album="Random Access Memories",
            track=2,
            quality="44100Hz/16bit",
            isrc="USAAA2000002",
            provider_namespace="tidal",
            provider_album_id="ram",
        ),
    ])[0]
    twenty_four_mixed = build_local_album_groups([
        _row(
            "/music/Daft Punk/RAM-24/CD 01/01.flac",
            album="Random Access Memories",
            track=1,
            disc_number=1,
            quality="88200Hz/24bit",
            isrc="USAAA2000001",
            provider_namespace="tidal",
            provider_album_id="ram",
        ),
        _row(
            "/music/Daft Punk/RAM-24/CD 02/01.flac",
            album="Random Access Memories",
            track=1,
            disc_number=2,
            quality="44100Hz/24bit",
            isrc="USAAA2000002",
            provider_namespace="tidal",
            provider_album_id="ram",
        ),
    ])[0]
    same_tier_hires = build_local_album_groups([
        _row(
            "/music/Daft Punk/RAM-24-twin/01.flac",
            album="Random Access Memories",
            track=1,
            quality="96000Hz/24bit",
            isrc="USAAA2000001",
            provider_namespace="tidal",
            provider_album_id="ram",
        ),
        _row(
            "/music/Daft Punk/RAM-24-twin/02.flac",
            album="Random Access Memories",
            track=2,
            quality="48000Hz/24bit",
            isrc="USAAA2000002",
            provider_namespace="tidal",
            provider_album_id="ram",
        ),
    ])[0]

    assert len(twenty_four_mixed.slots) == 2
    conflicted = assess_pair(sixteen, twenty_four_mixed)
    assert "bit_depth_tier_conflict" in {v.code for v in conflicted.vetoes}
    assert conflicted.outcome == "separate"

    same_tier = assess_pair(twenty_four_mixed, same_tier_hires)
    assert "bit_depth_tier_conflict" not in {v.code for v in same_tier.vetoes}


def test_positioned_audio_digest_conflict_and_unverified_do_not_veto():
    left_conflict, right_conflict = build_local_album_groups([
        _row(
            "/music/Artist/Album-A/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-B/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    conflicted = assess_pair(left_conflict, right_conflict)
    assert "positioned_audio_digest_conflict" in {v.code for v in conflicted.vetoes}
    assert conflicted.outcome == "separate"

    left_unverified, right_unverified = build_local_album_groups([
        _row(
            "/music/Artist/Album-C/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-D/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    unverified = assess_pair(left_unverified, right_unverified)
    assert "positioned_audio_digest_conflict" not in {v.code for v in unverified.vetoes}
    assert unverified.outcome == "auto_group"

    left_identical, right_identical = build_local_album_groups([
        _row(
            "/music/Artist/Album-E/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="cccccccccccccccccccccccccccccccc",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-F/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="cccccccccccccccccccccccccccccccc",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    identical = assess_pair(left_identical, right_identical)
    assert "positioned_audio_digest_conflict" not in {v.code for v in identical.vetoes}
    assert identical.outcome == "auto_group"


def test_layout_twins_without_conflicts_still_auto_group():
    flat, nested = build_local_album_groups([
        _row(
            "/music/Artist - Album/01.flac",
            album="Album",
            track=1,
            title="One",
            isrc="USAAA2000001",
            quality="44100Hz/16bit",
            audio_digest="dddddddddddddddddddddddddddddddd",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="twin",
        ),
        _row(
            "/music/Artist - Album/02.flac",
            album="Album",
            track=2,
            title="Two",
            isrc="USAAA2000002",
            quality="44100Hz/16bit",
            audio_digest="eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="twin",
        ),
        _row(
            "/music/Artist/Album/CD 1/01.flac",
            album="Album",
            track=1,
            title="One",
            isrc="USAAA2000001",
            quality="44100Hz/16bit",
            audio_digest="dddddddddddddddddddddddddddddddd",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="twin",
        ),
        _row(
            "/music/Artist/Album/CD 1/02.flac",
            album="Album",
            track=2,
            title="Two",
            isrc="USAAA2000002",
            quality="44100Hz/16bit",
            audio_digest="eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="twin",
        ),
    ])

    assert flat.album_root_folder != nested.album_root_folder
    assessment = assess_pair(flat, nested)
    assert assessment.vetoes == []
    assert assessment.outcome == "auto_group"


def test_positioned_digest_case_and_stream_kinds():
    left_case, right_case = build_local_album_groups([
        _row(
            "/music/Artist/Album-Case-A/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-Case-B/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    case_only = assess_pair(left_case, right_case)
    assert "positioned_audio_digest_conflict" not in {v.code for v in case_only.vetoes}

    left_stream, right_stream = build_local_album_groups([
        _row(
            "/music/Artist/Album-Stream-A/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            stream_audio_digest="1111111111111111111111111111111111111111111111111111111111111111",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-Stream-B/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            stream_audio_digest="2222222222222222222222222222222222222222222222222222222222222222",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    stream_conflict = assess_pair(left_stream, right_stream)
    assert "positioned_audio_digest_conflict" in {v.code for v in stream_conflict.vetoes}
    assert stream_conflict.outcome == "separate"

    left_mixed, right_mixed = build_local_album_groups([
        _row(
            "/music/Artist/Album-Mixed-A/01.flac",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            stream_audio_digest="cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-Mixed-B/01.m4a",
            album="Album",
            track=1,
            isrc="USAAA2000001",
            audio_digest="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            audio_digest_kind="stream_blake2b",
            stream_audio_digest="cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    mixed = assess_pair(left_mixed, right_mixed)
    assert "positioned_audio_digest_conflict" not in {v.code for v in mixed.vetoes}


def test_missing_disc_normalizes_with_disc_one_for_position_vetoes():
    left_none, right_one = build_local_album_groups([
        _row(
            "/music/Artist/Album-None/01.flac",
            album="Album",
            track=1,
            disc_number=None,
            isrc="USAAA2000001",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-One/01.flac",
            album="Album",
            track=1,
            disc_number=1,
            isrc="USBBB2000001",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    isrc_veto = assess_pair(left_none, right_one)
    assert "positioned_recording_conflict" in {v.code for v in isrc_veto.vetoes}

    left_digest, right_digest = build_local_album_groups([
        _row(
            "/music/Artist/Album-None-D/01.flac",
            album="Album",
            track=1,
            disc_number=None,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-One-D/01.flac",
            album="Album",
            track=1,
            disc_number=1,
            isrc="USAAA2000001",
            audio_digest="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    digest_veto = assess_pair(left_digest, right_digest)
    assert "positioned_audio_digest_conflict" in {v.code for v in digest_veto.vetoes}

    left_d2, right_d1 = build_local_album_groups([
        _row(
            "/music/Artist/Album-D2/01.flac",
            album="Album",
            track=1,
            disc_number=2,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Album-D1/01.flac",
            album="Album",
            track=1,
            disc_number=1,
            isrc="USBBB2000001",
            audio_digest="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            audio_digest_kind="flac_md5",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    no_false = assess_pair(left_d2, right_d1)
    assert "positioned_recording_conflict" not in {v.code for v in no_false.vetoes}
    assert "positioned_audio_digest_conflict" not in {v.code for v in no_false.vetoes}


def test_album_root_folder_folds_underscore_hyphen_and_dot_disc_separators():
    """Disc_1 / CD-1 / CD.1 must fold like CD1 / Disc 1 (aligned with scanner)."""
    assert album_root_folder("/music/Artist/Album/Disc_1/01.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album/CD-1/01.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album/CD.1/01.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album/Disk_02/track.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album/CD-1/Disc_2/01.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album/CD.1./01.flac") == "/music/Artist/Album"

    rows = [
        _row("/music/Artist/Album/Disc_1/01.flac", album="Album", track=1, disc_number=1),
        _row("/music/Artist/Album/CD-1/02.flac", album="Album", track=2, disc_number=1),
        _row("/music/Artist/Album/CD.1/03.flac", album="Album", track=3, disc_number=1),
    ]
    groups = build_local_album_groups(rows)
    assert len(groups) == 1
    assert groups[0].album_root_folder == "/music/Artist/Album"


def test_mixed_none_and_disc_one_slots_at_same_position_union_isrcs_and_digests():
    """A group with both (None, N) and (1, N) slots must not drop either when vetoing."""
    # Left keeps two slots at position (1, 1): disc missing + disc 1, conflicting ISRCs.
    left_conflict, right_conflict = build_local_album_groups([
        _row(
            "/music/Artist/Left-Mixed/a.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=None,
            isrc="USAAA2000001",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Left-Mixed/b.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=1,
            isrc="USBBB2000001",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Right-Mixed/c.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=1,
            isrc="USBBB2000001",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    # build_local_album_groups partitions by album_root_folder; force two groups via folders.
    assert left_conflict.album_root_folder != right_conflict.album_root_folder
    # Ensure left really holds both disc-normalized positions (overwrite bug would keep one).
    assert len(left_conflict.slots) == 2
    isrc_veto = assess_pair(left_conflict, right_conflict)
    assert "positioned_recording_conflict" in {v.code for v in isrc_veto.vetoes}

    left_digest, right_digest = build_local_album_groups([
        _row(
            "/music/Artist/Left-Dig/a.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=None,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            stream_audio_digest="streamaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Left-Dig/b.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=1,
            isrc="USAAA2000001",
            audio_digest="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            audio_digest_kind="flac_md5",
            stream_audio_digest="streambbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Right-Dig/c.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=1,
            isrc="USAAA2000001",
            audio_digest="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            audio_digest_kind="flac_md5",
            stream_audio_digest="streambbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    assert len(left_digest.slots) == 2
    digest_veto = assess_pair(left_digest, right_digest)
    assert "positioned_audio_digest_conflict" in {v.code for v in digest_veto.vetoes}

    left_ok, right_ok = build_local_album_groups([
        _row(
            "/music/Artist/Left-Ok/a.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=None,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            stream_audio_digest="streamaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Left-Ok/b.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=1,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            stream_audio_digest="streamaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
        _row(
            "/music/Artist/Right-Ok/c.flac",
            album="Album",
            title="Song",
            track=1,
            disc_number=1,
            isrc="USAAA2000001",
            audio_digest="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            audio_digest_kind="flac_md5",
            stream_audio_digest="streamaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            provider_namespace="tidal",
            provider_album_id="same",
        ),
    ])
    assert len(left_ok.slots) == 2
    no_veto = assess_pair(left_ok, right_ok)
    assert "positioned_recording_conflict" not in {v.code for v in no_veto.vetoes}
    assert "positioned_audio_digest_conflict" not in {v.code for v in no_veto.vetoes}


def test_album_root_folder_nested_discs_trailing_punctuation_and_signature_v3():
    assert album_root_folder("/music/Artist/Album/CD1/Disc 2/01.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album/Disk2/CD 01/track.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album /01.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album./CD1/01.flac") == "/music/Artist/Album"
    assert album_root_folder("/music/Artist/Album /CD 2/01.flac") == "/music/Artist/Album"

    rows = [
        _row("/music/Artist/Album /01.flac", album="Punct", track=1),
        _row("/music/Artist/Album./Disc 1/02.flac", album="Punct", track=2, disc_number=1),
        _row("/music/Artist/Album/CD1/CD2/03.flac", album="Punct", track=3, disc_number=2),
    ]
    groups = build_local_album_groups(rows)
    assert len(groups) == 1
    assert groups[0].album_root_folder == "/music/Artist/Album"

    ordered = tuple(sorted(rows, key=lambda row: str(row.get("path") or "")))
    slots = _cluster_slots(ordered)
    artist = _album_artist(ordered)
    sig_v3 = _group_signature("Punct", ordered, slots, artist, "/music/Artist/Album")
    # Rebuild payload with version 2 must differ
    fields = (
        "release_date", "track_total", "disc_total", "musicbrainz_release_id",
        "musicbrainz_release_group_id", "provider_namespace", "provider_album_id", "barcode",
    )
    payload_v2 = {
        "version": 2,
        "exact_album": "Punct",
        "album": normalize_text("Punct"),
        "album_root_folder": "/music/Artist/Album",
        "album_artist": artist,
        "release": {
            field_name: sorted({str(row[field_name]) for row in ordered if row.get(field_name) not in (None, "")})
            for field_name in fields
        },
        "slots": [list(slot.key) for slot in slots],
    }
    encoded = json.dumps(payload_v2, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    sig_v2 = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    assert sig_v3 == groups[0].signature
    assert sig_v3 != sig_v2


def _untagged(path: str, album: str, title: str, *, artist: str = "Artist", isrc=None, duration=200, **values) -> dict:
    """A row as older scans stored it: no album artist, track numbers, totals, or date."""
    return _row(
        path, album=album, title=title, artist=artist, isrc=isrc, duration=duration,
        **{
            "album_artist": None, "track_number": None, "track_total": None,
            "disc_number": None, "disc_total": None, "release_date": None, **values,
        },
    )


def _pair_outcomes(rows: list[dict]) -> dict[frozenset[str], str]:
    return {
        frozenset({left.album_root_folder, right.album_root_folder}): assess_pair(left, right).outcome
        for left, right in find_candidates(build_local_album_groups(rows))
    }


def _outcome(*rows: dict) -> str:
    (outcome,) = _pair_outcomes(list(rows)).values()
    return outcome


def test_album_spread_over_artist_and_playlist_folders_is_one_album():
    outcomes = _pair_outcomes([
        _untagged("/m/- Playlists/Mix/60 - Song.flac", "12/34", "Song", isrc="USAAA2000001"),
        _untagged("/m/Artist/12-34/Song.m4a", "12/34", "Song", isrc="USAAA2000001"),
        _untagged("/m/Artist/12_34/07 - Song.flac", "12/34", "Song", isrc="USAAA2000001"),
    ])

    assert len(outcomes) == 3
    assert set(outcomes.values()) == {"auto_group"}


def test_same_album_needs_no_song_in_common():
    assert _outcome(
        _untagged("/m/- Playlists/Mix/1.flac", "Album", "One", isrc="USAAA2000001"),
        _untagged("/m/Artist/Album/2.flac", "Album", "Two", isrc="USAAA2000002"),
    ) == "auto_group"
    assert _outcome(
        _untagged("/m/Artist/Greatest Songs CD1/1.flac", "Greatest Songs", "One"),
        _untagged("/m/Artist/Greatest Songs CD2/1.flac", "Greatest Songs", "Two"),
    ) == "auto_group"


def test_albums_sharing_a_title_stay_separate_when_their_own_folders_differ():
    for left, right in (
        ("Weezer (Blue Album)", "Weezer (Green Album)"),
        ("Weezer", "Weezer (Green Album)"),
        ("Blue Album", "Green Album"),
        ("Weezer (1994)", "Weezer (2001)"),
    ):
        assert _outcome(
            _untagged(f"/m/Weezer/{left}/1.flac", "Weezer", "One", artist="Weezer"),
            _untagged(f"/m/Weezer/{right}/1.flac", "Weezer", "Two", artist="Weezer"),
        ) == "separate", (left, right)


def test_year_on_one_folder_name_only_does_not_split_an_album():
    assert _outcome(
        _untagged("/m/Artist/Album [123456789] [2011]/1.flac", "Album", "One"),
        _untagged("/m/Artist/Album/1.flac", "Album", "One"),
    ) == "auto_group"
    assert _outcome(
        _untagged("/m/Artist/Album (2022 Mix)/1.flac", "Album", "One"),
        _untagged("/m/Artist/Album/1.flac", "Album", "One"),
    ) == "separate"


def test_same_album_still_respects_bit_depth_and_keep_separate():
    rows = [
        _untagged("/m/Artist/Album/1.flac", "Album", "One", quality="44100Hz/16bit"),
        _untagged("/m/- Playlists/Mix/1.flac", "Album", "One", quality="96000Hz/24bit"),
    ]
    assert _outcome(*rows) == "separate"
    rows[1]["quality"] = "44100Hz/16bit"
    left, right = build_local_album_groups(rows)
    assert assess_pair(left, right).outcome == "auto_group"
    assert assess_pair(left, right, user_decision="keep_separate").outcome == "separate"


def _concert(folder: str, album: str, songs: list[tuple[str, str | None, int]]) -> list[dict]:
    return [
        _untagged(f"{folder}/{index}.flac", album, title, isrc=isrc, duration=duration)
        for index, (title, isrc, duration) in enumerate(songs)
    ]


def test_missing_live_marker_is_ignored_only_when_the_recordings_match():
    full = _concert("/m/Artist/Concert [2011]", "Concert", [
        ("First song", "USAAA2000001", 201),
        ("Second song", "USAAA2000002", 212),
        ("Third song", "USAAA2000003", 223),
        ("Fourth song", "USAAA2000004", 234),
        ("Fifth song", "USAAA2000005", 245),
    ])
    marked = [
        ("First Song", "USAAA2000001", 201),
        ("Second Song", "USAAA2000012", 212),
        ("Third Song", "USAAA2000013", 224),
        ("Fourth song", "USAAA2000004", 235),
    ]
    playlist = _concert("/m/- Playlists/Mix", "Concert (En Vivo)", marked)
    folder = _concert("/m/Artist/Concert (En Vivo)", "Concert (En Vivo)", marked)
    assert set(_pair_outcomes(full + playlist + folder).values()) == {"auto_group"}

    longer_take = [(title, isrc, duration + 30) for title, isrc, duration in marked]
    assert _outcome(*full, *_concert("/m/Artist/Concert (En Vivo)", "Concert (En Vivo)", longer_take)) == "separate"
    no_ids = [(title, None, duration) for title, _, duration in marked]
    assert _outcome(*full, *_concert("/m/Artist/Concert (En Vivo)", "Concert (En Vivo)", no_ids)) == "separate"
