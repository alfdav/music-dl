#!/usr/bin/env python3
"""Print what actually failed in a CI run, without dumping the whole log.

    python3 scripts/ci_failures.py              # latest failed run on this branch
    python3 scripts/ci_failures.py 49963298173  # a specific run
    python3 scripts/ci_failures.py --pr 243     # the PR's latest failed run

`gh run view --log` is tens of thousands of lines. This reduces it to the failing
steps and the pytest IDs, which is what triage needs first.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys

# ``FAILED path/to/test.py::test_name`` / ``ERROR path/to/test.py::test_name``
PYTEST_ID = re.compile(r"\b(FAILED|ERROR) (\S+\.py(?:::\S+)?)")


def gh(*args: str) -> str:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        sys.exit(f"gh {' '.join(args)} failed:\n{result.stderr.strip()}")
    return result.stdout


def current_branch() -> str:
    result = subprocess.run(
        ["git", "branch", "--show-current"], capture_output=True, text=True, check=False
    )
    branch = result.stdout.strip()
    if not branch:
        sys.exit("detached HEAD: pass a run id or --pr")
    return branch


def browser_repo() -> str:
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"], capture_output=True, text=True, check=False
    )
    return result.stdout.strip()


def resolve_run(run_id: str | None, pr: int | None) -> str:
    if run_id:
        return run_id
    branch = current_branch() if pr is None else gh(
        "pr", "view", str(pr), "--json", "headRefName", "--jq", ".headRefName"
    ).strip()
    runs = json.loads(
        gh("run", "list", "--branch", branch, "--status", "failure", "--limit", "1", "--json", "databaseId")
    )
    if not runs:
        sys.exit(f"no failed runs on {branch}")
    return str(runs[0]["databaseId"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    lookup = parser.add_mutually_exclusive_group()
    lookup.add_argument("run_id", nargs="?", help="workflow run id (default: latest failure on this branch)")
    lookup.add_argument("--pr", type=int, help="use the latest failure for this pull request")
    args = parser.parse_args()

    run_id = resolve_run(args.run_id, args.pr)
    meta = json.loads(
        gh("run", "view", run_id, "--json", "conclusion,createdAt,displayTitle,headSha,url,jobs")
    )
    print(f"run {run_id}  {meta['conclusion']}  {meta.get('createdAt', '')[:16]}  {meta.get('headSha', '')[:8]}")
    print(meta.get("displayTitle", ""))
    print(meta["url"])

    failing_steps = []
    for job in meta.get("jobs", []):
        if job.get("conclusion") in (None, "success", "skipped", "neutral"):
            continue
        for step in job.get("steps", []):
            if step.get("conclusion") == "failure":
                failing_steps.append((job["name"], step["name"]))
    if failing_steps:
        print("\nfailing steps:")
        for job_name, step_name in failing_steps:
            print(f"  {job_name}: {step_name}")

    log = gh("run", "view", run_id, "--log")
    tests = sorted({f"{kind} {node_id}" for kind, node_id in PYTEST_ID.findall(log)})
    totals = sorted({line for line in log.splitlines() if "failed" in line and " passed" in line})

    if tests:
        print(f"\nfailing tests ({len(tests)}):")
        for line in tests:
            print(f"  {line}")
    if totals:
        print("\npytest totals:")
        for line in totals[-3:]:
            print(f"  {line.split('Z ')[-1].strip()}")
    if not failing_steps and not tests:
        print("\nno failing steps or tests in the log")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
