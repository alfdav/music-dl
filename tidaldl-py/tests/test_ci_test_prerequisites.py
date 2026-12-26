"""Every binary the suite shells out to must be provisioned by CI.

The first CI run of the full Python suite failed 24 tests because the runner had no
``ffmpeg``: the tests synthesize audio with it, and nothing connected that fact to the
workflow. This walks the suites for the binary name a test actually executes, then
requires a step in ``qa.yml`` that installs it.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "qa.yml"
TEST_ROOTS = (REPO_ROOT / "tidaldl-py" / "tests", REPO_ROOT / "tests")

# Binary -> (qa.yml step that provides it, text that step must contain besides its own
# name). Add an entry when a test starts running a new tool; the failure says the same.
PROVIDED_BY = {
    "ffmpeg": ("Install ffmpeg", "ffmpeg"),  # the package also ships ffprobe
    "ffprobe": ("Install ffmpeg", "ffmpeg"),
    "git": ("Checkout", "actions/checkout"),  # present on every runner
    "sh": ("Checkout", "actions/checkout"),  # present on every runner
}

SPAWNERS = frozenset({"run", "Popen", "check_output", "check_call", "call", "which"})


def _literal_argv0(call: ast.Call) -> str | None:
    """Return the binary for ``subprocess.run(["x", ...])``, ``run("x ...")`` or ``which("x")``."""
    if not call.args:
        return None
    head = call.args[0]
    if isinstance(head, ast.Constant) and isinstance(head.value, str):
        return head.value.split()[0] if head.value.strip() else None
    if isinstance(head, (ast.List, ast.Tuple)) and head.elts:
        first = head.elts[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


def _invoked_binaries() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for root in TEST_ROOTS:
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name not in SPAWNERS:
                    continue
                binary = _literal_argv0(node)
                if binary:
                    found.setdefault(binary, set()).add(path.relative_to(REPO_ROOT).as_posix())
    return found


def _step_body(workflow: str, step_name: str) -> str | None:
    """The step's text with its own ``- name:`` line removed, so a name cannot satisfy a check."""
    marker = f"      - name: {step_name}\n"
    start = workflow.find(marker)
    if start == -1:
        return None
    end = workflow.find("\n      - name:", start + 1)
    block = workflow[start:] if end == -1 else workflow[start:end]
    return block[len(marker) :]


def test_ci_provisions_every_binary_the_suite_runs():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    problems: list[str] = []
    for binary, files in sorted(_invoked_binaries().items()):
        used_by = ", ".join(sorted(files))
        provider = PROVIDED_BY.get(binary)
        if provider is None:
            problems.append(
                f"{binary}: no PROVIDED_BY entry — install it in qa.yml, then map it to the "
                f"step and package that provide it (used by {used_by})"
            )
            continue
        step_name, token = provider
        body = _step_body(workflow, step_name)
        if body is None:
            problems.append(f"{binary}: step {step_name!r} is missing from qa.yml (used by {used_by})")
        elif token not in body:
            problems.append(
                f"{binary}: step {step_name!r} does not install it — {token!r} appears nowhere "
                f"in that step (used by {used_by})"
            )
    assert not problems, (
        "The full suite runs in CI, so every binary it executes must be installed there:\n"
        + "\n".join(problems)
    )
