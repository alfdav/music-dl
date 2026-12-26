"""Static checks for frontend rules that are currently enforced only by prose.

Each checker turns a documented rule into an executable guard so drift fails a test
instead of a review. The doc anchors are:

- ``tidaldl-py/docs/design-system.md:353-354`` — user data goes through
  ``textContent`` / ``textEl()``; ``innerHTML`` only for static SVG icon constants.
- ``tidaldl-py/docs/design-system.md:367``, ``CONTRIBUTING.md:68``,
  ``tidaldl-py/docs/backend-guide.md:832`` — no Web Audio API / signal processing.
- ``tidaldl-py/docs/design-system.md:369`` — no emoji pictographs as icons; typographic arrows/geometric glyphs are allowed.

The checkers are pure functions over file text so they can be mutation-tested:
each one is fed a synthetic violation (must be flagged) and a benign control
(must not be).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = REPO_ROOT / "tidaldl-py" / "tidal_dl" / "gui" / "static"

SOURCE_SUFFIXES = {".js", ".html", ".css"}
SCRIPT_SUFFIXES = {".js", ".html"}

INNERHTML = re.compile(
    r"\.innerHTML\b"
    r"|\[\s*['\"]innerHTML['\"]\s*\]"
    r"|\.insertAdjacentHTML\b"
)

# Web Audio / signal-processing identifiers. The plain <audio> element is allowed;
# these are the APIs that would wrap or process its output.
WEBAUDIO = re.compile(
    r"\b("
    r"AudioContext|webkitAudioContext|OfflineAudioContext|"
    r"AudioWorklet|AudioWorkletNode|"
    r"createMediaElementSource|MediaElementAudioSourceNode|"
    r"createGain|GainNode|createBiquadFilter|BiquadFilterNode|"
    r"createAnalyser|AnalyserNode|createDynamicsCompressor|"
    r"createChannelSplitter|createChannelMerger|createStereoPanner|"
    r"decodeAudioData|ScriptProcessorNode|createScriptProcessor|"
    r"createOscillator|OscillatorNode"
    r")\b"
)

# Emoji code points: pictographs/emoticons/transport/flags, misc symbols and
# dingbats, media-control emoji, and the emoji presentation selector. Typographic
# arrows (U+2190-21FF, U+21BB) and plain geometric glyphs are deliberately excluded.
EMOJI = re.compile(
    "["
    "\U0001F000-\U0001FAFF"  # pictographs, emoticons, transport, flags, symbols
    "\u231A-\u231B"          # watch, hourglass
    "\u23E9-\u23FA"          # media control / timer emoji
    "\u2600-\u27BF"          # misc symbols and dingbats
    "\u2B00-\u2BFF"          # stars, squares, arrows with emoji presentation
    "\uFE0F"                 # emoji presentation selector
    "]"
)


def _strip_js_comments(text: str) -> str:
    """Blank out ``//`` and ``/* */`` comments, preserving line numbers and strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    state = "code"  # code | single | double | template | regex | line_comment | block_comment
    last_sig = ""  # previous significant code char, for regex-vs-division
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if state == "code":
            if ch == "/" and nxt == "/":
                state = "line_comment"
                out.append("  ")
                i += 2
                continue
            if ch == "/" and nxt == "*":
                state = "block_comment"
                out.append("  ")
                i += 2
                continue
            if ch == "/" and not (last_sig.isalnum() or last_sig in ")]_$"):
                # A regex literal such as /["\\()]/ — consume verbatim so quotes
                # inside the character class do not open a bogus string.
                out.append(ch)
                i += 1
                in_class = False
                while i < n:
                    rc = text[i]
                    out.append(rc)
                    if rc == "\\" and i + 1 < n:
                        out.append(text[i + 1])
                        i += 2
                        continue
                    if rc == "[":
                        in_class = True
                    elif rc == "]":
                        in_class = False
                    elif rc == "/" and not in_class:
                        i += 1
                        break
                    i += 1
                while i < n and text[i].isalpha():
                    out.append(text[i])
                    i += 1
                last_sig = "/"
                continue
            if ch == "'":
                state = "single"
            elif ch == '"':
                state = "double"
            elif ch == "`":
                state = "template"
            if not ch.isspace():
                last_sig = ch
            out.append(ch)
            i += 1
            continue
        if state == "line_comment":
            if ch == "\n":
                state = "code"
                out.append("\n")
            else:
                out.append(" ")
            i += 1
            continue
        if state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "code"
                out.append("  ")
                i += 2
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        # Inside a string literal: copy verbatim, honoring backslash escapes.
        out.append(ch)
        if ch == "\\" and i + 1 < n:
            out.append(text[i + 1])
            i += 2
            continue
        if state == "single" and ch == "'":
            state = "code"
            last_sig = ch
        elif state == "double" and ch == '"':
            state = "code"
            last_sig = ch
        elif state == "template" and ch == "`":
            state = "code"
            last_sig = ch
        i += 1
    return "".join(out)


def find_innerhtml(text: str) -> list[tuple[int, str]]:
    """Return (line, line_text) for every ``.innerHTML`` use outside comments.

    Enforces tidaldl-py/docs/design-system.md:353-354.
    """
    stripped = _strip_js_comments(text)
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(stripped.splitlines(), 1):
        if INNERHTML.search(line):
            hits.append((lineno, line.strip()))
    return hits


def find_webaudio(text: str) -> list[tuple[int, str]]:
    """Return (line, identifier) for every Web Audio API use outside comments.

    Enforces tidaldl-py/docs/design-system.md:367, CONTRIBUTING.md:68, and
    tidaldl-py/docs/backend-guide.md:832.
    """
    stripped = _strip_js_comments(text)
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(stripped.splitlines(), 1):
        for match in WEBAUDIO.finditer(line):
            hits.append((lineno, match.group(0)))
    return hits


def find_emoji_icons(text: str) -> list[tuple[int, str]]:
    """Return (line, emoji) for every literal emoji character outside comments.

    Enforces tidaldl-py/docs/design-system.md:369. JS ``\\uXXXX`` escapes are not
    decoded; the rule targets emoji pasted into the source as icons. Comments are
    stripped first so a commented-out emoji is not flagged.
    """
    stripped = _strip_js_comments(text)
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(stripped.splitlines(), 1):
        for match in EMOJI.finditer(line):
            hits.append((lineno, match.group(0)))
    return hits


# Documented exceptions to design-system.md:354 ("innerHTML only for static SVG
# icon constants"). Every entry is static markup or a hardcoded SVG constant table;
# none carries a user-supplied string. The two views.js entries also concatenate a
# numeric count (missingCount), which is not user-controlled text.
# Keyed by (filename, stripped line text) so moving lines does not stale the list.
INNERHTML_ALLOWLIST: dict[tuple[str, str], str] = {
    ("api.js", "wrapper.innerHTML = pathsMarkup;"):
        "svgIcon(): pathsMarkup is a hardcoded ICONS constant",
    ("api.js", "t.innerHTML = _ctxIcons[key];"):
        "_createSvgIcon(): _ctxIcons[key] is a hardcoded SVG table",
    ("player.js", "tmp.innerHTML = state.playing ? ICONS.pause : ICONS.play;"):
        "play/pause button: ICONS.pause / ICONS.play constants",
    ("views.js", "shuffleBtn.innerHTML = '<svg width=\"14\" height=\"14\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" style=\"vertical-align:-2px;margin-right:4px\"><polyline points=\"16 3 21 3 21 8\"/><line x1=\"4\" y1=\"20\" x2=\"21\" y2=\"3\"/><polyline points=\"21 16 21 21 16 21\"/><line x1=\"15\" y1=\"15\" x2=\"21\" y2=\"21\"/><line x1=\"4\" y1=\"4\" x2=\"9\" y2=\"9\"/></svg>Shuffle';"):
        "shuffle button: static SVG literal + literal label",
    ("views.js", "dlBtn.innerHTML = '<svg width=\"14\" height=\"14\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" style=\"vertical-align:-2px;margin-right:4px\"><path d=\"M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4\"/><polyline points=\"7 10 12 15 17 10\"/><line x1=\"12\" y1=\"15\" x2=\"12\" y2=\"3\"/></svg>Download Album';"):
        "download button: static SVG literal + literal label",
    ("views.js", "dlBtn.innerHTML = '<svg width=\"14\" height=\"14\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" style=\"vertical-align:-2px;margin-right:4px\"><path d=\"M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4\"/><polyline points=\"7 10 12 15 17 10\"/><line x1=\"12\" y1=\"15\" x2=\"12\" y2=\"3\"/></svg>Download Missing';"):
        "download button: static SVG literal + literal label",
    ("views.js", "dlBtn.innerHTML = '<svg width=\"14\" height=\"14\" viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" style=\"vertical-align:-2px;margin-right:4px\"><path d=\"M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4\"/><polyline points=\"7 10 12 15 17 10\"/><line x1=\"12\" y1=\"15\" x2=\"12\" y2=\"3\"/></svg>Download ' + missingCount + ' Missing';"):
        "download button: static SVG literal + numeric missingCount",
    ("views.js", "iconWrap.innerHTML = ICONS.music;"):
        "empty-state icon: ICONS.music constant",
}


def _static_files() -> list[Path]:
    output = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "tidaldl-py/tidal_dl/gui/static"],
        cwd=REPO_ROOT,
    ).decode()
    return [
        REPO_ROOT / relative
        for relative in output.split("\0")
        if relative and (REPO_ROOT / relative).suffix in SOURCE_SUFFIXES
    ]


def test_static_files_do_not_use_innerhtml_for_user_data():
    """tidaldl-py/docs/design-system.md:353-354."""
    offenders: list[str] = []
    for path in _static_files():
        if path.suffix not in SCRIPT_SUFFIXES:
            continue
        for lineno, line in find_innerhtml(path.read_text(encoding="utf-8")):
            if (path.name, line) not in INNERHTML_ALLOWLIST:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {line}")
    assert not offenders, (
        "innerHTML must only be used for static SVG icon constants "
        "(tidaldl-py/docs/design-system.md:353-354):\n" + "\n".join(offenders)
    )


def test_innerhtml_allowlist_entries_are_static_and_current():
    """Allowlisted innerHTML lines must still exist and be static SVG markup.

    Guards the design-system.md:354 exceptions against silently hiding dynamic
    innerHTML or going stale when lines move.
    """
    by_name = {path.name: path for path in _static_files()}
    problems: list[str] = []
    for (name, snippet), reason in INNERHTML_ALLOWLIST.items():
        path = by_name.get(name)
        if path is None:
            problems.append(f"{name}: {snippet[:60]}: file is no longer tracked")
            continue
        matches = [
            line
            for _, line in find_innerhtml(path.read_text(encoding="utf-8"))
            if line == snippet
        ]
        if not matches:
            problems.append(
                f"{name}: snippet no longer occurs ({reason}): {snippet[:60]}"
            )
            continue
        if ".innerHTML" not in snippet:
            problems.append(f"{name}: no .innerHTML in snippet ({reason}): {snippet[:60]}")
            continue
        if not any(token in snippet for token in ("<svg", "ICONS.", "_ctxIcons", "pathsMarkup")):
            problems.append(f"{name}: not static SVG markup ({reason}): {snippet[:60]}")
    assert not problems, "Stale or non-static innerHTML allowlist entries:\n" + "\n".join(problems)


def test_static_files_have_no_webaudio():
    """tidaldl-py/docs/design-system.md:367, CONTRIBUTING.md:68, backend-guide.md:832."""
    offenders: list[str] = []
    for path in _static_files():
        if path.suffix not in SCRIPT_SUFFIXES:
            continue
        for lineno, name in find_webaudio(path.read_text(encoding="utf-8")):
            offenders.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {name}")
    assert not offenders, (
        "No Web Audio API / signal processing in the frontend "
        "(tidaldl-py/docs/design-system.md:367):\n" + "\n".join(offenders)
    )


def test_static_files_have_no_emoji_icons():
    """tidaldl-py/docs/design-system.md:369."""
    offenders: list[str] = []
    for path in _static_files():
        for lineno, emoji in find_emoji_icons(path.read_text(encoding="utf-8")):
            offenders.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {emoji!r}")
    assert not offenders, (
        "No emoji pictographs as icons (tidaldl-py/docs/design-system.md:369):\n"
        + "\n".join(offenders)
    )


# ---- Mutation-proof checks: each checker must catch a real violation and pass a control ----


def test_find_innerhtml_flags_dynamic_assignment():
    violating = "el.innerHTML = '<b>' + userTrackName + '</b>';\n"
    hits = find_innerhtml(violating)
    assert hits, "checker failed to flag dynamic innerHTML"
    assert hits[0][0] == 1


def test_find_innerhtml_flags_bracket_notation():
    for violating in (
        "el[\"innerHTML\"] = userTrackName;\n",
        "el['innerHTML'] += userTrackName;\n",
    ):
        hits = find_innerhtml(violating)
        assert hits, f"checker failed to flag bracket innerHTML: {violating!r}"
        assert hits[0][0] == 1


def test_find_innerhtml_flags_insert_adjacent_html():
    violating = "el.insertAdjacentHTML('beforeend', userTrackName);\n"
    hits = find_innerhtml(violating)
    assert hits, "checker failed to flag insertAdjacentHTML"
    assert hits[0][0] == 1


def test_find_innerhtml_ignores_comments_and_benign_text():
    benign = (
        "// never use innerHTML for user data\n"
        "/* innerHTML is only for static SVG */\n"
        "// el[\"innerHTML\"] = x; el.insertAdjacentHTML('beforeend', x);\n"
        "el.textContent = userTrackName;\n"
        "const icon = svgIcon(ICONS.music);\n"
        "const url = 'http://example.test/a//b';\n"
    )
    assert find_innerhtml(benign) == []


def test_find_webaudio_flags_audio_context():
    violating = "const ctx = new (window.AudioContext || window.webkitAudioContext)();\n"
    hits = find_webaudio(violating)
    assert hits, "checker failed to flag AudioContext"
    assert {name for _, name in hits} >= {"AudioContext", "webkitAudioContext"}


def test_find_webaudio_flags_signal_processing():
    violating = "const src = ctx.createMediaElementSource(audioEl);\n"
    assert find_webaudio(violating), "checker failed to flag createMediaElementSource"


def test_find_webaudio_ignores_comments_and_audio_element():
    benign = (
        "// The <audio> element is NEVER wrapped in an AudioContext.\n"
        "/* createMediaElementSource would touch the signal path */\n"
        "const audio = document.getElementById('audio');\n"
        "audio.play();\n"
    )
    assert find_webaudio(benign) == []


def test_find_emoji_icons_flags_emoji_literal():
    violating = "btn.textContent = '\U0001F3B5';\n"
    hits = find_emoji_icons(violating)
    assert hits, "checker failed to flag emoji icon"
    assert hits[0][0] == 1


def test_find_emoji_icons_ignores_typographic_arrows():
    benign = (
        "// idle player title -> feeling lucky\n"
        "refreshBtn.textContent = '\u21bb';\n"
        "const label = a + ' \u2194 ' + b;\n"
    )
    assert find_emoji_icons(benign) == []


def test_find_emoji_icons_ignores_emoji_in_comments():
    benign = (
        "// old icon was \U0001F3B5, now SVG only\n"
        "/* \U0001F3B5 */\n"
        "const label = 'Play';\n"
    )
    assert find_emoji_icons(benign) == []
