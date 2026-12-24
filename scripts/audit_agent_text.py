#!/usr/bin/env python3
"""Measure which agent-facing text in this repo earns its context window.

Stdlib only, deterministic, no network. Run from anywhere:

    python3 scripts/audit_agent_text.py

It enumerates tracked instruction-bearing docs, estimates their token cost,
classifies how they enter an agent's context (ALWAYS / POINTERED / ON-DEMAND),
and scans the test suite for citations of each doc as a *lower bound* on test
enforcement. The report is printed to stdout and written to
``output/agent-text-audit.md`` (gitignored).
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_PATH = REPO_ROOT / "output" / "agent-text-audit.md"

TOKEN_FACTOR = 1.3

# Paths that are gitignored local scratch and must never be audited even if a
# stale tracked entry exists.
IGNORED_PREFIXES = ("context/", "openspec/", ".claude/", ".superpowers/", ".docs/")

# Completed/historical plans moved out of the live doc tree. They are not
# instruction-bearing: their rules live in tests, so they are not audited.
ARCHIVED_PREFIXES = ("docs/plans/archive/", "tidaldl-py/docs/archive/")

# Generated changelog noise: reported as excluded rather than audited.
EXCLUDED_FILES = {
    "tidaldl-py/updatelog.md": "generated changelog",
}

ALWAYS_FILES = ("AGENTS.md", "CLAUDE.md")

# Test files whose citations of docs are verified conversions of a documented
# rule into an executable test. ``lines`` is the anchor set; empty means
# file-level enforcement (the whole doc is the contract). Provenance is
# re-checked against the test text: PROVEN-BY-MUTATION is only reported when the
# test file actually contains a mutation/checker harness.
VERIFIED_MAPPINGS: tuple[tuple[str, str, tuple[int, ...], str], ...] = (
    (
        "tests/test_agent_rules_static.py",
        "tidaldl-py/docs/design-system.md",
        (353, 367, 369),
        "MUTATION-PROVEN",
    ),
    ("tests/test_agent_rules_static.py", "CONTRIBUTING.md", (68,), "MUTATION-PROVEN"),
    (
        "tests/test_agent_rules_static.py",
        "tidaldl-py/docs/backend-guide.md",
        (832,),
        "MUTATION-PROVEN",
    ),
    (
        "tidaldl-py/tests/test_adr_invariants.py",
        "docs/adr/0003-transient-read-errors-never-settle-metadata.md",
        (),
        "ENFORCED",
    ),
    (
        "tidaldl-py/tests/test_adr_invariants.py",
        "docs/adr/0004-release-gallery-reads-never-write.md",
        (),
        "ENFORCED",
    ),
    (
        "tidaldl-py/tests/test_adr_invariants.py",
        "docs/adr/0005-library-access-never-purges-on-read.md",
        (),
        "ENFORCED",
    ),
    (
        "tidaldl-py/tests/test_adr_invariants.py",
        "docs/adr/0006-two-tier-lazy-audio-digest.md",
        (),
        "ENFORCED",
    ),
    (
        "tidaldl-py/tests/test_mistakes_regressions.py",
        "MISTAKES.md",
        (101, 693, 669, 149, 181, 197, 221, 173, 853, 485, 517),
        "ENFORCED",
    ),
    (
        "tidaldl-py/tests/test_static_assets.py",
        "MISTAKES.md",
        (109, 813, 957, 997),
        "MUTATION-PROVEN",
    ),
)

# A citing test file is mutation-proven only if it contains an executable
# harness marker: a checker test class, or an assert carrying a synthetic-
# violation message. Bare prose ("Mutation-proof" in a docstring) does not
# count.
MUTATION_INDICATOR = re.compile(
    r"\bclass\s+TestCssContractCheckers\b"
    r"|\bassert\s[^;]{0,300}?,\s*\(?\s*[fFrRbB]{0,2}[\"'][^\"']*"
    r"(?:checker must reject|checker failed to flag)",
    re.IGNORECASE,
)


def _git(*args: str) -> list[str]:
    output = subprocess.check_output(
        ["git", *args], cwd=REPO_ROOT
    ).decode("utf-8")
    return [entry for entry in output.split("\0") if entry]


def tracked_files() -> list[str]:
    return _git("ls-files", "-z")


def is_instruction_bearing(path: str) -> bool:
    if any(path.startswith(prefix) for prefix in IGNORED_PREFIXES):
        return False
    if path.startswith(ARCHIVED_PREFIXES):
        return False
    name = path.rsplit("/", 1)[-1]
    if path in ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "README.md", "MISTAKES.md"):
        return True
    if path == "tidaldl-py/README.md":
        return True
    if name.startswith("GLOSSARY") and name.endswith(".md"):
        return True
    if path.startswith("docs/") and path.endswith((".md", ".json")):
        return True
    if path.startswith("tidaldl-py/docs/") and path.endswith(".md"):
        return True
    if path.startswith(".github/ISSUE_TEMPLATE/"):
        return True
    return False


def doc_files(tracked: list[str]) -> list[str]:
    return sorted(path for path in tracked if is_instruction_bearing(path))


def pointer_tokens(agents_text: str) -> set[str]:
    """Backticked path-like tokens in AGENTS.md, the only pointer source.

    File-like tokens (contain a dot) are direct links. Directory tokens are only
    treated as doc pointers when they name a documentation directory
    (``docs/adr/``, ``docs/agents/``); ``tidaldl-py/`` is a working-directory
    instruction, not a pointer to every doc beneath it.
    """
    tokens: set[str] = set()
    for span in re.findall(r"`([^`]+)`", agents_text):
        token = span.strip().rstrip(".,;:")
        if " " in token:
            continue
        if token.endswith("/"):
            if "docs" in token:
                tokens.add(token)
        elif "." in token:
            tokens.add(token)
    return tokens


def load_status(path: str, pointers: set[str]) -> str:
    if path in ALWAYS_FILES:
        return "ALWAYS"
    for token in pointers:
        if path == token or path.startswith(token.rstrip("/") + "/"):
            return "POINTERED"
    return "ON-DEMAND"


def token_estimate(text: str) -> int:
    return round(len(text.split()) * TOKEN_FACTOR)


def _citation_patterns(path: str) -> list[re.Pattern[str]]:
    """Regexes that find a citation of ``path`` in a test file.

    Each pattern captures an optional line anchor in groups 1-3:
    ``:NNN`` (group 1), ``:NNN-MMM`` range end (group 2), or `` LNNN`` (group 3).
    """
    name = path.rsplit("/", 1)[-1]
    stem = name[:-3] if name.endswith(".md") else name
    patterns: list[re.Pattern[str]] = []
    anchor = r"(?::(\d+)(?:-(\d+))?|\s+L(\d+))?"

    # Full path and basename: bare mention counts, but not inside a URL query
    # (``?template=bug-report.yml``) or another identifier.
    boundary = r"(?<![\w=&?%.-])"
    for candidate in {path, name}:
        patterns.append(re.compile(boundary + re.escape(candidate) + anchor))
    # Bare stem only with an explicit line anchor, to avoid generic-word hits.
    patterns.append(
        re.compile(
            boundary + re.escape(stem) + r"(?:\.md)?(?::(\d+)(?:-(\d+))?|\s+L(\d+))"
        )
    )
    # ADR shorthand: docs/adr/0003 and "ADR 0003" / "ADR-0003".
    adr = re.match(r"docs/adr/(\d{4})-", path)
    if adr:
        number = adr.group(1)
        patterns.append(re.compile(boundary + r"docs/adr/" + number + r"(?::(\d+))?"))
        patterns.append(re.compile(r"(?<![\w-])ADR[ -]?" + number + r"(?::(\d+))?"))
    return patterns


def extract_citations(path: str, text: str) -> tuple[bool, set[int]]:
    """Return (cited, line_numbers) for a doc path in a test file's text."""
    cited = False
    lines: set[int] = set()
    for pattern in _citation_patterns(path):
        for match in pattern.finditer(text):
            cited = True
            for group in match.groups():
                if group:
                    lines.add(int(group))
    return cited, lines


# The audit's own self-check cites doc paths on purpose; counting it as an
# enforcing test would be circular.
SELF_CHECK_TEST = "tests/test_audit_agent_text.py"


def test_files() -> list[str]:
    """Test files on disk under the scanned test roots.

    Uses the filesystem rather than ``git ls-files`` so newly added (not yet
    committed) tests count too.
    """
    selected: set[str] = set()
    roots = (
        ("tests", (".py",)),
        ("tidaldl-py/tests", (".py", ".js")),
        ("tidaldl-py/src-tauri/src", (".rs",)),
    )
    for root, suffixes in roots:
        base = REPO_ROOT / root
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            relative = path.relative_to(REPO_ROOT).as_posix()
            if relative == SELF_CHECK_TEST:
                continue
            if any(relative.startswith(prefix) for prefix in IGNORED_PREFIXES):
                continue
            selected.add(relative)
    return sorted(selected)


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8", errors="replace")


def scan_enforcement(
    docs: list[str], tests: list[str]
) -> dict[str, dict[str, dict[str, object]]]:
    """doc -> test_file -> {lines, provenance, source}.

    Lower bound: a citation is a textual mention of the doc path or file:line,
    which may be a fixture reference rather than an asserted rule.
    """
    test_texts = {test: _read(test) for test in tests}
    has_mutation = {
        test: bool(MUTATION_INDICATOR.search(text)) for test, text in test_texts.items()
    }
    result: dict[str, dict[str, dict[str, object]]] = {doc: {} for doc in docs}
    for doc in docs:
        for test, text in test_texts.items():
            cited, lines = extract_citations(doc, text)
            if cited:
                # A scan hit is a citation, not proof of a mutation harness:
                # MUTATION-PROVEN is only granted through the verified table
                # below, where the test-to-rule mapping is known.
                result[doc][test] = {
                    "lines": lines,
                    "provenance": "ENFORCED",
                    "source": "scan",
                }
    # Merge the verified conversion table. Only keep PROVEN-BY-MUTATION when the
    # test file really contains a mutation harness.
    for test, doc, lines, declared in VERIFIED_MAPPINGS:
        if doc not in result or test not in test_texts:
            continue
        entry = result[doc].setdefault(
            test,
            {"lines": set(), "provenance": "ENFORCED", "source": "table"},
        )
        entry["lines"] = set(entry["lines"]) | set(lines)
        if declared == "MUTATION-PROVEN" and has_mutation[test]:
            entry["provenance"] = "MUTATION-PROVEN"
        elif entry["source"] == "table":
            entry["provenance"] = declared
        entry["source"] = "both" if entry["source"] != "table" else "table"
    return result


def verdict(status: str, citing_tests: int, tokens: int) -> str:
    if status in ("ALWAYS", "POINTERED") and citing_tests > 0:
        return "earns (pointer)"
    if status == "ALWAYS":
        return "earns (entrypoint)"
    if status == "POINTERED":
        return "earns (pointer)"
    if citing_tests > 0:
        return "reference; rules enforced by tests"
    if tokens > 1000:
        return "candidate to trim/archive"
    return "reference; no enforcement"


def collect() -> dict[str, object]:
    tracked = tracked_files()
    docs = doc_files(tracked)
    tests = test_files()
    agents_text = _read("AGENTS.md") if "AGENTS.md" in tracked else ""
    pointers = pointer_tokens(agents_text)
    enforcement = scan_enforcement(docs, tests)

    rows: list[dict[str, object]] = []
    for path in docs:
        text = _read(path)
        tokens = token_estimate(text)
        status = load_status(path, pointers)
        citing = enforcement.get(path, {})
        cited_lines: set[int] = set()
        anchor_provenance: dict[int | None, str] = {}
        for entry in citing.values():
            cited_lines |= set(entry["lines"])
            anchors: set[int | None] = set(entry["lines"]) or {None}
            for anchor in anchors:
                if anchor_provenance.get(anchor) != "MUTATION-PROVEN":
                    anchor_provenance[anchor] = entry["provenance"]
        mutation_anchors = [
            anchor for anchor, prov in anchor_provenance.items()
            if prov == "MUTATION-PROVEN"
        ]
        mutation_lines = sorted(
            anchor for anchor in mutation_anchors if anchor is not None
        )
        behavioral_anchors = [
            anchor for anchor, prov in anchor_provenance.items()
            if prov != "MUTATION-PROVEN"
        ]
        behavioral_lines = sorted(
            anchor for anchor in behavioral_anchors if anchor is not None
        )
        file_level_mentions = int(
            any(anchor is None for anchor in anchor_provenance)
        )
        if mutation_anchors:
            provenance = "MUTATION-PROVEN"
        elif behavioral_anchors:
            provenance = "ENFORCED"
        else:
            provenance = "NONE"
        rows.append(
            {
                "file": path,
                "lines": len(text.splitlines()),
                "tokens": tokens,
                "status": status,
                "citing_tests": len(citing),
                "citing_files": sorted(citing),
                "cited_lines": sorted(cited_lines),
                "provenance": provenance,
                "mutation_lines": mutation_lines,
                "mutation_anchors": len(mutation_lines),
                "behavioral_anchors": len(behavioral_lines),
                "file_level_mentions": file_level_mentions,
                "verdict": verdict(status, len(citing), tokens),
            }
        )

    excluded = [
        {"file": path, "reason": reason}
        for path, reason in sorted(EXCLUDED_FILES.items())
        if path in tracked
    ]
    return {
        "rows": rows,
        "excluded": excluded,
        "tests_scanned": tests,
    }


def summarize(result: dict[str, object]) -> dict[str, object]:
    rows = result["rows"]
    totals = {"ALWAYS": 0, "POINTERED": 0, "ON-DEMAND": 0}
    files_by_status = {"ALWAYS": 0, "POINTERED": 0, "ON-DEMAND": 0}
    enforced_docs = 0
    anchors = 0
    mutation_anchors = 0
    behavioral_anchors = 0
    file_level_mentions = 0
    for row in rows:
        totals[row["status"]] += row["tokens"]
        files_by_status[row["status"]] += 1
        if row["citing_tests"] > 0:
            enforced_docs += 1
        mutation_anchors += row["mutation_anchors"]
        behavioral_anchors += row["behavioral_anchors"]
        file_level_mentions += row["file_level_mentions"]
        anchors += row["mutation_anchors"] + row["behavioral_anchors"]
    candidates = [
        row
        for row in rows
        if row["verdict"] == "candidate to trim/archive"
    ]
    candidates.sort(key=lambda row: (-row["tokens"], row["file"]))
    return {
        "tokens_by_status": totals,
        "files_by_status": files_by_status,
        "total_tokens": sum(totals.values()),
        "total_files": len(rows),
        "enforced_docs": enforced_docs,
        "enforcement_anchors": anchors,
        "mutation_anchors": mutation_anchors,
        "behavioral_anchors": behavioral_anchors,
        "file_level_mentions": file_level_mentions,
        "candidates": candidates,
    }


def render_markdown(result: dict[str, object], summary: dict[str, object]) -> str:
    rows = result["rows"]
    out: list[str] = []
    out.append("# Agent-text audit")
    out.append("")
    out.append(
        "Deterministic audit of tracked instruction-bearing files: context cost "
        "(`words * 1.3`, rounded) against test enforcement."
    )
    out.append("")
    out.append(
        "**Method caveat — enforcement is a lower bound.** A doc counts as "
        "enforced when a scanned test file (`tests/*.py`, `tidaldl-py/tests/*.py`, "
        "`tidaldl-py/tests/*.js`, `tidaldl-py/src-tauri/src/*.rs`, including "
        "uncommitted ones, excluding this audit's own self-check) mentions its path "
        "or a `file:line` / `L<n>` anchor. A mention can be a fixture path rather "
        "than an asserted rule, and a rule can be enforced without the test naming "
        "the doc. `MUTATION-PROVEN` means the citing test file carries a mutation "
        "harness (a pure checker fed a synthetic violation); `ENFORCED` means a "
        "behavioral test cites the rule; `NONE` means no citation was found. "
        "Line-level anchors (`file:line`, `L<n>`) and file-level mentions (the "
        "doc path with no line number) are counted separately; the summary "
        "reports line-level rule anchors only."
    )
    out.append("")
    out.append(
        "**Load status.** `ALWAYS`: AGENTS.md and CLAUDE.md load every session "
        "(CLAUDE.md imports AGENTS.md). `POINTERED`: referenced by a path mention "
        "inside AGENTS.md. `ON-DEMAND`: costs context only if an agent opens it."
    )
    out.append("")
    out.append("## Table")
    out.append("")
    out.append(
        "| file | lines | ~tokens | load-status | tests citing | verdict |"
    )
    out.append("|---|---:|---:|---|---:|---|")
    for row in rows:
        out.append(
            f"| `{row['file']}` | {row['lines']} | {row['tokens']} | "
            f"{row['status']} | {row['citing_tests']} | {row['verdict']} |"
        )
    out.append("")
    out.append("## Enforcement detail")
    out.append("")
    out.append("| file | provenance | citing tests | cited lines |")
    out.append("|---|---|---|---|")
    for row in rows:
        if not row["citing_tests"]:
            continue
        mutation_lines = set(row["mutation_lines"])
        cited = ", ".join(
            f"L{line}*" if line in mutation_lines else f"L{line}"
            for line in row["cited_lines"]
        ) or "file-level"
        tests = ", ".join(f"`{test}`" for test in row["citing_files"])
        out.append(
            f"| `{row['file']}` | {row['provenance']} | {tests} | {cited} |"
        )
    out.append("")
    out.append("`*` marks a line anchor backed by a mutation-proven checker.")
    out.append("")
    out.append("## Summary")
    out.append("")
    tokens = summary["tokens_by_status"]
    files = summary["files_by_status"]
    out.append(
        f"- Files audited: {summary['total_files']} "
        f"({files['ALWAYS']} ALWAYS, {files['POINTERED']} POINTERED, "
        f"{files['ON-DEMAND']} ON-DEMAND)"
    )
    out.append(f"- Total ~tokens: {summary['total_tokens']}")
    out.append(
        f"  - ALWAYS: {tokens['ALWAYS']} (~tokens, {files['ALWAYS']} files)"
    )
    out.append(
        f"  - POINTERED: {tokens['POINTERED']} (~tokens, {files['POINTERED']} files)"
    )
    out.append(
        f"  - ON-DEMAND: {tokens['ON-DEMAND']} (~tokens, {files['ON-DEMAND']} files)"
    )
    out.append(f"- Docs with at least one citing test: {summary['enforced_docs']}")
    out.append(
        f"- Line-level rule anchors: {summary['enforcement_anchors']} "
        f"({summary['mutation_anchors']} mutation-proven, "
        f"{summary['behavioral_anchors']} behavioral)"
    )
    out.append(
        f"- File-level doc mentions (no line anchor): "
        f"{summary['file_level_mentions']}"
    )
    out.append(
        f"- Test files scanned: {len(result['tests_scanned'])}"
    )
    if result["excluded"]:
        out.append(
            "- Excluded: "
            + ", ".join(
                f"`{item['file']}` ({item['reason']})" for item in result["excluded"]
            )
        )
    out.append("")
    out.append("## Candidates to trim/archive")
    out.append("")
    out.append(
        "ON-DEMAND, zero citing tests, and >1000 ~tokens (largest first)."
    )
    out.append("")
    if summary["candidates"]:
        out.append("| file | lines | ~tokens |")
        out.append("|---|---:|---:|")
        for row in summary["candidates"]:
            out.append(f"| `{row['file']}` | {row['lines']} | {row['tokens']} |")
    else:
        out.append("None.")
    out.append("")
    return "\n".join(out)


def main() -> int:
    result = collect()
    summary = summarize(result)
    report = render_markdown(result, summary)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(report, encoding="utf-8")
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
