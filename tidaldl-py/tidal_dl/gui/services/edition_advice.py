"""Edition advice: one fingerprint-aware pair lookup for preview, scoring, and deletes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from tidal_dl.gui.services import edition_advice_adapter
from tidal_dl.gui.services.edition_advice_policy import (
    aggregate_relation,
    chip_label,
    fingerprint,
    may_auto_act,
)
from tidal_dl.helper.audio_digest import compare_digests

_SCORE_WORKERS = 2


def _item_from_row(row: dict) -> dict:
    return {
        "artist": row.get("artist"),
        "album": row.get("album"),
        "title": row.get("title"),
        "path": row.get("path"),
        "codec": row.get("codec"),
        "format": row.get("format"),
        "quality": row.get("quality"),
        "isrc": row.get("isrc"),
        "album_artist": row.get("album_artist"),
    }


def _row_fingerprint(row: dict | None, path: str) -> str:
    if not row:
        return fingerprint(path, None, None)
    return fingerprint(path, row.get("file_size"), row.get("file_mtime"))


def _pair_payload(
    *,
    path_a: str,
    path_b: str,
    cached: bool,
    result: dict | None = None,
    error: str | None = None,
    audio_match: str | None = None,
) -> dict[str, Any]:
    result = result or {}
    return {
        "path_a": path_a,
        "path_b": path_b,
        "relation": result.get("relation"),
        "confidence": result.get("confidence"),
        "probabilities": result.get("probabilities"),
        "same_isrc_misleading": result.get("same_isrc_misleading"),
        "clarity": result.get("clarity"),
        "model": result.get("model"),
        "usage": result.get("usage"),
        "error": error or result.get("error"),
        "cached": cached,
        "audio_match": audio_match or "unknown",
    }


def _aggregate(pairs: list[dict]) -> dict[str, Any]:
    relations = [p["relation"] for p in pairs if p.get("relation")]
    relation = aggregate_relation(relations)
    confidence = None
    if relation:
        for pair in pairs:
            if pair.get("relation") == relation:
                confidence = pair.get("confidence")
                break
    if relation:
        state = "ready"
    elif any(p.get("error") for p in pairs):
        state = "error"
    else:
        state = "pending"
    return {
        "relation": relation,
        "confidence": confidence,
        "state": state,
        "chip": chip_label(state, relation, confidence),
    }


def _advice_for_extra(pair: dict | None) -> dict[str, Any]:
    pair = pair or {}
    error = pair.get("error")
    relation = pair.get("relation")
    confidence = pair.get("confidence")
    audio_match = pair.get("audio_match") or "unknown"
    checked = (
        (not error)
        and audio_match != "different"
        and may_auto_act(relation, confidence)
    )
    return {
        "relation": relation,
        "confidence": confidence,
        "error": error,
        "audio_match": audio_match,
        "default_checked": checked,
    }


def _lookup_pair(
    db,
    keeper_path: str,
    keeper_row: dict | None,
    extra_path: str,
    extra_row: dict | None,
    *,
    accept_error: bool,
) -> dict[str, Any] | None:
    fp_a = _row_fingerprint(keeper_row, keeper_path)
    fp_b = _row_fingerprint(extra_row, extra_path)
    hit = db.get_edition_advice(
        keeper_path, extra_path, fingerprint_a=fp_a, fingerprint_b=fp_b
    )
    if not hit:
        return None
    if not accept_error and hit.get("error"):
        return None
    return _pair_payload(
        path_a=keeper_path,
        path_b=extra_path,
        cached=True,
        result=hit,
        audio_match=compare_digests(keeper_row, extra_row),
    )


def preview_group(db, group: dict) -> dict[str, dict[str, Any]]:
    """Cache-only view: error rows are hits; never spawns the scorer, never mutates the group."""
    extras = group.get("duplicates") or []
    keeper_path = group["keeper"]["path"]
    keeper_row = db.get(keeper_path)
    extra_rows = db.get_many([extra["path"] for extra in extras])
    pairs_by_path: dict[str, dict] = {}
    advice: dict[str, dict[str, Any]] = {}
    for extra in extras:
        extra_path = extra["path"]
        extra_row = extra_rows.get(extra_path)
        pair = _lookup_pair(
            db, keeper_path, keeper_row, extra_path, extra_row, accept_error=True
        )
        if pair:
            pairs_by_path[extra_path] = pair
        advice[extra_path] = _advice_for_extra(pair)

    pairs = list(pairs_by_path.values())
    if not extras or not pairs:
        chip = {
            "state": "pending",
            "complete": False,
            "relation": None,
            "confidence": None,
            "label": chip_label("pending", None, None),
        }
        return {"chip": chip, "advice": advice}
    agg = _aggregate(pairs)
    complete = len(pairs) >= len(extras)
    state = agg["state"] if complete else "partial"
    return {
        "chip": {
            "state": state,
            "complete": complete,
            "relation": agg["relation"],
            "confidence": agg["confidence"],
            "label": agg["chip"],
        },
        "advice": advice,
    }


def score_group(db, group: dict, *, force: bool = False) -> dict[str, Any]:
    """Score keeper↔each extra. Cached error rows are misses; force rescoring."""
    group_id = group.get("key") or ""
    keeper_path = group["keeper"]["path"]
    keeper_row = db.get(keeper_path) or {"path": keeper_path}
    fp_a = _row_fingerprint(keeper_row, keeper_path)
    item_a = _item_from_row(keeper_row)

    cached_pairs: list[dict] = []
    to_score: list[tuple[str, dict, str]] = []
    for extra in group.get("duplicates") or []:
        extra_path = extra["path"]
        extra_row = db.get(extra_path) or {"path": extra_path}
        fp_b = _row_fingerprint(extra_row, extra_path)
        pair = None
        if not force:
            pair = _lookup_pair(
                db, keeper_path, keeper_row, extra_path, extra_row, accept_error=False
            )
        if pair:
            cached_pairs.append(pair)
        else:
            to_score.append((extra_path, extra_row, fp_b))

    scored: list[dict] = []
    if to_score:
        with ThreadPoolExecutor(max_workers=_SCORE_WORKERS) as pool:
            futures = {
                pool.submit(edition_advice_adapter.score_pair, item_a, _item_from_row(extra_row)): (
                    extra_path,
                    extra_row,
                    fp_b,
                )
                for extra_path, extra_row, fp_b in to_score
            }
            for future in as_completed(futures):
                extra_path, extra_row, fp_b = futures[future]
                try:
                    raw = future.result()
                    db.upsert_edition_advice(
                        path_a=keeper_path,
                        path_b=extra_path,
                        fingerprint_a=fp_a,
                        fingerprint_b=fp_b,
                        relation=raw.get("relation"),
                        confidence=raw.get("confidence"),
                        probabilities=raw.get("probabilities"),
                        same_isrc_misleading=raw.get("same_isrc_misleading"),
                        model=raw.get("model"),
                        usage=raw.get("usage"),
                        error=None,
                        group_id=group_id,
                    )
                    scored.append(
                        _pair_payload(
                            path_a=keeper_path,
                            path_b=extra_path,
                            cached=False,
                            result=raw,
                            audio_match=compare_digests(keeper_row, extra_row),
                        )
                    )
                except edition_advice_adapter.EditionScorerError as exc:
                    db.upsert_edition_advice(
                        path_a=keeper_path,
                        path_b=extra_path,
                        fingerprint_a=fp_a,
                        fingerprint_b=fp_b,
                        error=str(exc),
                        group_id=group_id,
                    )
                    scored.append(
                        _pair_payload(
                            path_a=keeper_path,
                            path_b=extra_path,
                            cached=False,
                            error=str(exc),
                            audio_match=compare_digests(keeper_row, extra_row),
                        )
                    )

    pairs = cached_pairs + scored
    pairs.sort(key=lambda p: p["path_b"])
    return {
        "group_id": group_id,
        "pairs": pairs,
        "aggregate": _aggregate(pairs),
    }


def advice_for_posted(db, group_by_path: dict[str, dict], posted_paths: set[str]) -> dict[str, dict[str, Any]]:
    """Fingerprint-aware advice for extras selected for cleanup (error rows count as hits)."""
    rows: dict[str, dict | None] = {}
    advice: dict[str, dict[str, Any]] = {}
    for path in posted_paths:
        group = group_by_path[path]
        keeper_path = group["keeper"]["path"]
        if keeper_path not in rows:
            rows[keeper_path] = db.get(keeper_path)
        if path not in rows:
            rows[path] = db.get(path)
        pair = _lookup_pair(
            db, keeper_path, rows[keeper_path], path, rows[path], accept_error=True
        )
        entry = _advice_for_extra(pair)
        # Digest match comes from scanned rows, not the optional advice cache hit.
        audio_match = compare_digests(rows[keeper_path], rows[path])
        entry["audio_match"] = audio_match
        if audio_match == "different":
            entry["default_checked"] = False
        advice[path] = entry
    return advice
