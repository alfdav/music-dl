"""Shared Release and Recording identity: one fold, one edition lexicon."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

_TRAILING_MARKER = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\])\s*$")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_CODEC_BRACKET = re.compile(
    r"\s*\[(?:"
    r"FLAC|ALAC|WAV|AIFF|APE|WV|MP3|AAC|M4A|OGG|OPUS|"
    r"HI-?RES(?:[\s-]*(?:FLAC|LOSSLESS))?|LOSSLESS|HI-?FI|"
    r"\d{2,3}(?:\s*k(?:bps)?)?"
    r")\]\s*$",
    re.IGNORECASE,
)
_FEAT_MARKER = re.compile(
    r"\s*[\(\[]\s*(?:feat(?:uring)?\.?|ft\.?|with)\s+[^\)\]]+[\)\]]",
    re.IGNORECASE,
)
_LEFTOVER_TITLE_MARKER = re.compile(
    r"\s*[\(\[]\s*(?:explicit|clean|bonus(?:\s+track)?|deluxe(?:\s+edition)?)\s*[\)\]]\s*$",
    re.IGNORECASE,
)

# Synonyms collapse to one canonical Edition Token; distinct editions stay distinct.
_EDITION_SYNONYMS = {
    "re-master": "remaster",
    "re-mastered": "remaster",
    "remaster": "remaster",
    "remastered": "remaster",
    "remasters": "remaster",
    "remasterizado": "remaster",
    "remasterizada": "remaster",
    "live": "live",
    "acoustic": "acoustic",
    "unplugged": "acoustic",
    "mono": "mono",
    "stereo": "stereo",
    "deluxe": "deluxe",
    "instrumental": "instrumental",
    "drumless": "drumless",
    "special": "special",
    "expanded": "expanded",
    "extended": "expanded",
    "expandida": "expanded",
    "anniversary": "anniversary",
    "aniversario": "anniversary",
    "bonus": "bonus",
    "digitized": "digitized",
    "digitised": "digitized",
    "atmos": "spatial",
    "spatial": "spatial",
    "clean": "clean",
    "explicit": "explicit",
}
_EDITION_PHRASES = {
    "single edit": "single edit",
    "radio edit": "radio edit",
    "en vivo": "live",
    "dolby atmos": "spatial",
}
_EDITION_KEYS = sorted(set(_EDITION_SYNONYMS) | set(_EDITION_PHRASES), key=len, reverse=True)
_EDITION_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(re.escape(key) for key in _EDITION_KEYS) + r")(?![a-z0-9])"
)


def fold(value: object | None) -> str:
    """Fold text to lowercase alphanumeric words with accents stripped."""
    return _fold_cached(str(value or ""))


@lru_cache(maxsize=8192)
def _fold_cached(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(character for character in decomposed if not unicodedata.combining(character))
    words: list[str] = []
    current: list[str] = []
    for character in plain.casefold():
        if character.isalnum():
            current.append(character)
        elif current:
            words.append("".join(current))
            current = []
    if current:
        words.append("".join(current))
    return " ".join(words)


def base_title(value: object | None) -> str:
    """Fold a title after stripping trailing parenthetical or bracketed markers."""
    return _base_title_cached(str(value or "").strip())


@lru_cache(maxsize=8192)
def _base_title_cached(title: str) -> str:
    while True:
        stripped = _TRAILING_MARKER.sub("", title).strip()
        if stripped == title:
            return _fold_cached(title)
        title = stripped


def compatible_title(left: object | None, right: object | None) -> bool:
    return fold(left) == fold(right) or base_title(left) == base_title(right)


def edition_tokens(*texts: object | None) -> frozenset[str]:
    """Canonical Edition Tokens plus years found in album, path, or title text."""
    tokens: set[str] = set()
    for text in texts:
        if not text:
            continue
        folded = unicodedata.normalize("NFKC", str(text)).casefold()
        for match in _EDITION_PATTERN.finditer(folded):
            key = match.group(0)
            tokens.add(_EDITION_SYNONYMS.get(key) or _EDITION_PHRASES.get(key) or key)
        tokens.update(_YEAR_RE.findall(folded))
    return frozenset(tokens)


def _strip_codec_brackets(name: str) -> str:
    cleaned = name
    while True:
        nxt = _CODEC_BRACKET.sub("", cleaned).rstrip()
        if nxt == cleaned:
            return cleaned
        cleaned = nxt


def recording_title(value: object | None) -> str:
    """Fold a title while keeping remix / live / radio-edit version markers.

    Feature credits and leftover codec brackets are the same recording.
    Stripping every trailing parenthetical would collapse those versions
    onto the original and let shortest-path pick the wrong file.
    """
    title = _strip_codec_brackets(str(value or "").strip())
    while True:
        stripped = _FEAT_MARKER.sub("", title)
        stripped = _LEFTOVER_TITLE_MARKER.sub("", stripped)
        stripped = re.sub(r"\s{2,}", " ", stripped).strip()
        if stripped == title:
            return fold(title)
        title = stripped
