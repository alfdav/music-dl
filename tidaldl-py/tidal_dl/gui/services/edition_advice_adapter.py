"""Scorer adapter for Edition advice: the sidecar call sits behind this seam."""

from __future__ import annotations

from tidal_dl.gui.services.edition_scorer import EditionScorerError, score_pair

__all__ = ["EditionScorerError", "score_pair"]
