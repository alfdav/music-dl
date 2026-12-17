"""Agent guidance must not point at files that are missing or untracked.

``AGENTS.md`` and the ``docs/agents/`` files are load-bearing: an agent follows their
pointers instead of searching. A pointer to a file that only exists in someone's working
tree - or was renamed - sends every future run somewhere that does not exist.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDANCE = (REPO_ROOT / "AGENTS.md", REPO_ROOT / "CLAUDE.md", *(REPO_ROOT / "docs" / "agents").glob("*.md"))

# Backticked repo-relative paths with a folder component and a file extension.
# Bare names (``qa.yml``) and directories are left alone: prose mentions them in ways
# that do not resolve as paths from the repo root.
FENCE = re.compile(r"```.*?```", re.DOTALL)
SPAN = re.compile(r"`([^`]+)`")
PATH_IN_SPAN = re.compile(r"[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-/]+")
PLACEHOLDER = set("<>*?…")
# Documented as optional: the domain doc tells agents to proceed silently when it is absent.
OPTIONAL = {"docs/adr/"}


def _referenced_paths() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in GUIDANCE:
        if not path.exists():
            continue
        text = FENCE.sub("", path.read_text(encoding="utf-8"))  # fenced examples are not pointers
        origin = path.relative_to(REPO_ROOT).as_posix()
        for span in SPAN.finditer(text):
            for match in PATH_IN_SPAN.finditer(span.group(1)):
                token = match.group(0).rstrip(".,;:")
                if PLACEHOLDER & set(token):
                    continue
                found.setdefault(token, set()).add(origin)
    return found


def _tracked() -> set[str]:
    result = subprocess.run(
        ["git", "ls-files"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    )
    return set(result.stdout.split())


def _is_path_like(token: str) -> bool:
    """A repo path, not a GitHub slug: a directory marker or a file extension."""
    return token.endswith("/") or "." in token.rsplit("/", 1)[-1]


def test_guidance_pointers_exist_and_are_tracked():
    tracked = _tracked()
    problems: list[str] = []
    for token, mentioned_in in sorted(_referenced_paths().items()):
        if token in OPTIONAL or not _is_path_like(token):
            continue
        named_in = ", ".join(sorted(mentioned_in))
        resolved = REPO_ROOT / token
        if not resolved.exists():
            resolved = REPO_ROOT / "tidaldl-py" / token
        if not resolved.exists():
            problems.append(f"{token}: does not exist (named in {named_in})")
            continue
        relative = resolved.relative_to(REPO_ROOT).as_posix()
        is_tracked = any(entry == relative or entry.startswith(f"{relative}/") for entry in tracked)
        if not is_tracked:
            problems.append(
                f"{token}: exists but is untracked, so a fresh clone has no such file "
                f"(named in {named_in})"
            )
    assert not problems, (
        "Agent guidance points at files every run relies on; keep them real and committed:\n"
        + "\n".join(problems)
    )
