"""Self-check for scripts/audit_agent_text.py.

Locks the audit's inputs and honesty rules: load-status classification, verdict
thresholds, determinism, and the verified conversion table (every cited anchor
must still exist in its test file, and PROVEN-BY-MUTATION requires a mutation
harness).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "audit_agent_text.py"


def _load_audit():
    spec = importlib.util.spec_from_file_location("audit_agent_text", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_load_status_and_token_estimates():
    audit = _load_audit()
    result = audit.collect()
    rows = {row["file"]: row for row in result["rows"]}

    assert rows["AGENTS.md"]["status"] == "ALWAYS"
    assert rows["CLAUDE.md"]["status"] == "ALWAYS"
    assert rows["CONTRIBUTING.md"]["status"] == "POINTERED"
    assert rows["docs/agents/domain.md"]["status"] == "POINTERED"
    assert rows["MISTAKES.md"]["status"] == "ON-DEMAND"
    assert rows["tidaldl-py/docs/design-system.md"]["status"] == "ON-DEMAND"
    assert "tidaldl-py/updatelog.md" not in rows
    for row in rows.values():
        assert row["lines"] > 0
        assert row["tokens"] > 0
        assert row["verdict"]


def test_verdict_rules():
    audit = _load_audit()
    assert audit.verdict("ALWAYS", 1, 10) == "earns (pointer)"
    assert audit.verdict("ALWAYS", 0, 10) == "earns (entrypoint)"
    assert audit.verdict("POINTERED", 1, 10) == "earns (pointer)"
    assert audit.verdict("POINTERED", 0, 10) == "earns (pointer)"
    assert audit.verdict("ON-DEMAND", 1, 10) == "reference; rules enforced by tests"
    assert audit.verdict("ON-DEMAND", 0, 1000) == "reference; no enforcement"
    assert audit.verdict("ON-DEMAND", 0, 1001) == "candidate to trim/archive"


def test_verified_mappings_are_real_and_not_overclaimed():
    audit = _load_audit()
    for test_path, doc_path, lines, declared in audit.VERIFIED_MAPPINGS:
        test_file = REPO_ROOT / test_path
        assert test_file.is_file(), f"missing test file {test_path}"
        assert (REPO_ROOT / doc_path).is_file(), f"missing doc {doc_path}"
        text = test_file.read_text(encoding="utf-8")
        cited, found_lines = audit.extract_citations(doc_path, text)
        assert cited, f"{test_path} no longer cites {doc_path}"
        for line in lines:
            assert line in found_lines, (
                f"{test_path} no longer cites {doc_path}:{line}"
            )
        has_mutation = bool(audit.MUTATION_INDICATOR.search(text))
        if declared == "MUTATION-PROVEN":
            assert has_mutation, (
                f"{test_path} is marked MUTATION-PROVEN but has no mutation harness"
            )
        else:
            assert not has_mutation, (
                f"{test_path} is marked ENFORCED but now contains a mutation harness; "
                "update VERIFIED_MAPPINGS"
            )


def test_mutation_indicator_requires_executable_marker():
    audit = _load_audit()
    prose = '"""Mutation-proof note."""\n# Mutation-proof\nx = "Mutation-proof"\n'
    assert not audit.MUTATION_INDICATOR.search(prose)
    harness = 'assert hits, "checker failed to flag emoji icon"\n'
    assert audit.MUTATION_INDICATOR.search(harness)
    harness_class = "class TestCssContractCheckers:\n    pass\n"
    assert audit.MUTATION_INDICATOR.search(harness_class)


def test_audit_is_deterministic_and_report_is_honest():
    audit = _load_audit()
    # Determinism is checked on one snapshot: the working tree may be edited by
    # another process between collects, but the same inputs must render the same
    # report byte for byte.
    result = audit.collect()
    summary = audit.summarize(result)
    report = audit.render_markdown(result, summary)
    assert report == audit.render_markdown(result, audit.summarize(result))
    assert "lower bound" in report
    assert "| file | lines | ~tokens | load-status | tests citing | verdict |" in report
    assert summary["total_tokens"] == sum(summary["tokens_by_status"].values())
    assert audit.extract_citations("MISTAKES.md", "MISTAKES.md L99") == (True, {99})


def test_line_anchors_and_file_level_mentions_are_counted_separately():
    audit = _load_audit()
    result = audit.collect()
    summary = audit.summarize(result)
    rows = {row["file"]: row for row in result["rows"]}

    # A doc cited only by path (no line anchor) is a file-level mention, not a
    # line-level rule anchor.
    assert rows["AGENTS.md"]["file_level_mentions"] == 1
    assert rows["AGENTS.md"]["mutation_anchors"] == 0
    assert rows["AGENTS.md"]["behavioral_anchors"] == 0
    # A doc can be cited both ways: one test pins a line, another names the path.
    assert rows["CONTRIBUTING.md"]["file_level_mentions"] == 1
    assert rows["CONTRIBUTING.md"]["mutation_anchors"] == 1
    for row in result["rows"]:
        assert row["file_level_mentions"] in (0, 1)
        assert row["behavioral_anchors"] >= 0
    assert summary["enforcement_anchors"] == (
        summary["mutation_anchors"] + summary["behavioral_anchors"]
    )
    assert summary["file_level_mentions"] == sum(
        row["file_level_mentions"] for row in result["rows"]
    )
    assert summary["file_level_mentions"] > 0
    report = audit.render_markdown(result, summary)
    assert "Line-level rule anchors:" in report
    assert "File-level doc mentions (no line anchor):" in report
    assert "Rules-with-enforcement (distinct doc anchors)" not in report
