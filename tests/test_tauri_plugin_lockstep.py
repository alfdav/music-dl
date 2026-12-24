"""Deterministic guard for the JS/Rust Tauri plugin version lockstep.

CI runs ``bunx tauri info`` through ``scripts/check_tauri_cli_plugin_versions.py``
from ``.github/workflows/tauri-plugin-lockstep.yml`` and the qa affected-build
job, but that needs ``bun install`` and a network. This test enforces the same
major.minor rule statically from the committed manifests so a Cargo-only bump
cannot drift away from ``@tauri-apps/*`` without failing a fast local check.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_JSON = ROOT / "tidaldl-py" / "package.json"
CARGO_TOML = ROOT / "tidaldl-py" / "src-tauri" / "Cargo.toml"


def major_minor(spec: str) -> tuple[int, int]:
    match = re.search(r"(\d+)\.(\d+)", spec)
    assert match, f"no major.minor version in {spec!r}"
    return int(match.group(1)), int(match.group(2))


def js_tauri_packages() -> dict[str, str]:
    data = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
    return {
        name: spec for name, spec in deps.items() if name.startswith("@tauri-apps/")
    }


def cargo_crate_versions() -> dict[str, str]:
    text = CARGO_TOML.read_text(encoding="utf-8")
    versions: dict[str, str] = {}
    pattern = re.compile(
        r"^\s*(tauri(?:-plugin-[a-z0-9-]+)?)\s*=\s*(.+)$", re.MULTILINE
    )
    for name, value in pattern.findall(text):
        if value.lstrip().startswith("{"):
            match = re.search(r'version\s*=\s*"([^"]+)"', value)
        else:
            match = re.search(r'"([^"]+)"', value)
        if match:
            versions[name] = match.group(1)
    return versions


def rust_crate_for(package: str) -> str | None:
    if package == "@tauri-apps/api":
        return "tauri"
    if package.startswith("@tauri-apps/plugin-"):
        return "tauri-plugin-" + package.removeprefix("@tauri-apps/plugin-")
    return None


def test_js_tauri_packages_match_rust_crate_major_minor():
    packages = js_tauri_packages()
    crates = cargo_crate_versions()

    # Pin the lockstep pairs so a manifest rename cannot silently empty the loop.
    assert "@tauri-apps/api" in packages
    assert "@tauri-apps/plugin-process" in packages
    assert "@tauri-apps/plugin-updater" in packages

    checked = 0
    for package, spec in packages.items():
        crate = rust_crate_for(package)
        if crate is None:
            continue
        assert crate in crates, f"{package} has no matching {crate} crate"
        assert major_minor(spec) == major_minor(crates[crate]), (
            f"{package} {spec} drifted from {crate} {crates[crate]}: "
            "bump both to the same major.minor"
        )
        checked += 1
    assert checked == 3
