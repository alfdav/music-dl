"""Deterministic guard for the glib Dependabot advisory rule.

MISTAKES.md (2026-09-04) says to ignore glib <0.20 in .github/dependabot.yml
until Tauri 3/GTK4. Tauri 2.13.1 moved the Linux webview to gtk 0.19 / glib
0.22.11 and cleared GHSA-wrw7-89jp-8q8g, so the ignore was intentionally
dropped (commit 000617c9). The durable invariant is therefore: the lock must
not resolve a vulnerable glib, and if it ever does the ignore must be back.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CARGO_TOML = ROOT / "tidaldl-py" / "src-tauri" / "Cargo.toml"
CARGO_LOCK = ROOT / "tidaldl-py" / "src-tauri" / "Cargo.lock"
DEPENDABOT = ROOT / ".github" / "dependabot.yml"

# GHSA-wrw7-89jp-8q8g / RUSTSEC-2024-0429: affected >=0.15.0,<0.20.0.
GLIB_AFFECTED_LOW = (0, 15, 0)
GLIB_AFFECTED_HIGH = (0, 20, 0)


def parse_version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def lock_package_version(name: str) -> str | None:
    text = CARGO_LOCK.read_text(encoding="utf-8")
    match = re.search(
        r'\[\[package\]\]\nname = "' + re.escape(name) + r'"\nversion = "([^"]+)"',
        text,
    )
    return match.group(1) if match else None


def dependabot_ignores(name: str) -> bool:
    text = DEPENDABOT.read_text(encoding="utf-8")
    return bool(
        re.search(
            r"-\s*dependency-name:\s*" + re.escape(name) + r"\s*$",
            text,
            re.MULTILINE,
        )
    )


def test_cargo_lock_parsing_finds_tauri_stack():
    # Sanity check so a lockfile format change cannot make the glib checks
    # below silently pass by never finding a package.
    assert lock_package_version("tauri") is not None


def test_cargo_lock_does_not_resolve_vulnerable_glib():
    version = lock_package_version("glib")
    if version is None:
        return  # no glib dependency at all: nothing to guard
    parsed = parse_version(version)
    assert not (
        GLIB_AFFECTED_LOW <= parsed < GLIB_AFFECTED_HIGH
    ), f"Cargo.lock resolves glib {version}, affected by GHSA-wrw7-89jp-8q8g"


def test_dependabot_ignores_glib_below_0_20_if_lock_resolves_it():
    version = lock_package_version("glib")
    if version is None:
        return
    if parse_version(version) < GLIB_AFFECTED_HIGH:
        assert dependabot_ignores("glib"), (
            f"glib {version} is below 0.20 but .github/dependabot.yml does not "
            "ignore glib; Dependabot will retry security_update_not_possible"
        )


def test_cargo_toml_has_no_direct_or_patched_glib():
    # The rule forbids both a direct glib bump and a [patch] of glib 0.20 onto
    # the gtk3 stack; neither belongs in the manifest.
    assert "glib" not in CARGO_TOML.read_text(encoding="utf-8")
