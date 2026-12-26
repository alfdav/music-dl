#!/usr/bin/env python3
"""Block private tool artifacts and personal details from entering repository history."""

import argparse
import json
import os
import re
import subprocess
import sys
from typing import NamedTuple, TextIO

FORBIDDEN_SEGMENTS = frozenset(
    {
        ".agents",
        ".checkpoint",
        ".claude",
        ".codex",
        ".docs",
        ".firecrawl",
        ".history",
        ".playwright",
        ".playwright-cli",
        ".superpowers",
        "context",
        "openspec",
    }
)

# Generic shapes only. This file is public, so it must never list a real value.
HOME_DIRECTORY = re.compile(
    r"(?<![\w.~$}-])(?:[A-Za-z]:)?(?:[\\/]+Users[\\/]+(?P<mac>[A-Za-z0-9._-]+)"
    r"|/home/(?P<linux>[A-Za-z0-9._-]+)/)"
)
PRIVATE_ADDRESS = re.compile(
    r"(?<![\w.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?![\w.]*\d)"
)
EMAIL_ADDRESS = re.compile(
    r"(?<![\w.+-])(?P<user>[A-Za-z0-9][\w.+-]*)@"
    r"(?P<domain>(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})(?![\w-])"
)
PLACEHOLDER_ACCOUNTS = frozenset(
    {
        "app",
        "box",
        "demo",
        "example",
        "musicdl",
        "name",
        "private",
        "runner",
        "shared",
        "tester",
        "user",
        "username",
        "you",
    }
)
PLACEHOLDER_ADDRESSES = frozenset({"192.168.1.10", "192.168.1.100"})
PUBLIC_EMAILS = frozenset({"git@github.com", "hello@typesafe.ai"})
PUBLIC_EMAIL_DOMAINS = ("example", "example.com", "example.net", "example.org", "invalid", "test", "noreply.github.com")
FILE_SUFFIXES = (".png", ".jpg", ".svg", ".webp", ".js", ".mjs", ".css")


class Finding(NamedTuple):
    path: str
    line: int
    reason: str


class PrivacyCheckError(RuntimeError):
    """A privacy check could not complete safely."""


def is_forbidden(path: str) -> bool:
    parts = tuple(part for part in path.split("/") if part not in {"", "."})
    if not parts:
        return False
    if any(part in FORBIDDEN_SEGMENTS for part in parts):
        return True
    if parts[-1] == ".mcp.json":
        return True
    return any(
        parts[index : index + 2] == ("docs", "superpowers")
        for index in range(len(parts) - 1)
    )


def personal_details(text: str) -> list[str]:
    """Name each kind of personal detail in a line, never the value itself."""
    reasons: list[str] = []
    for match in HOME_DIRECTORY.finditer(text):
        account = match["mac"] or match["linux"]
        if account.strip(".").lower() not in PLACEHOLDER_ACCOUNTS | {""}:
            reasons.append("home folder of a named account")
            break
    if any(value not in PLACEHOLDER_ADDRESSES for value in PRIVATE_ADDRESS.findall(text)):
        reasons.append("private network address")
    for match in EMAIL_ADDRESS.finditer(text):
        domain = match["domain"].lower()
        if (
            match[0].lower() in PUBLIC_EMAILS
            or match["user"].lower() == "noreply"
            or domain.endswith(FILE_SUFFIXES)
            or any(domain == name or domain.endswith(f".{name}") for name in PUBLIC_EMAIL_DOMAINS)
        ):
            continue
        reasons.append("email address")
        break
    return reasons


def run_git(*args: str) -> bytes:
    try:
        result = subprocess.run(
            ("git", *args),
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        detail = ""
        if isinstance(error, subprocess.CalledProcessError):
            detail = os.fsdecode(error.stderr).strip()
        suffix = f": {detail}" if detail else ""
        raise PrivacyCheckError(f"git {' '.join(args)} failed{suffix}") from error
    return result.stdout


def nul_paths(output: bytes) -> list[str]:
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def tracked_paths() -> list[str]:
    return nul_paths(run_git("ls-files", "-z"))


def staged_paths() -> list[str]:
    return nul_paths(
        run_git(
            "diff",
            "--cached",
            "--name-only",
            "--diff-filter=ACMR",
            "-z",
        )
    )


def tree_paths(revision: str) -> list[str]:
    return nul_paths(run_git("ls-tree", "-r", "-z", "--name-only", revision))


def outgoing_commits(revision: str, remote: str) -> list[str]:
    output = run_git("rev-list", revision, "--not", f"--remotes={remote}")
    return [os.fsdecode(line) for line in output.splitlines() if line]


DIFF_OPTIONS = (
    "--unified=0",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-renames",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)
HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def added_details(diff: bytes) -> list[Finding]:
    """Findings in the lines a diff adds. Lines already in the repository are not repeated."""
    findings: list[Finding] = []
    path = ""
    number = removed = added = 0
    for raw_line in diff.split(b"\n"):
        line = raw_line.decode("utf-8", errors="replace")
        if removed and line.startswith("-"):
            removed -= 1
        elif added and line.startswith("+"):
            findings.extend(Finding(path, number, reason) for reason in personal_details(line[1:]))
            number += 1
            added -= 1
        elif line.startswith("+++ "):
            path = line[4:].rstrip("\t").removeprefix("b/")
        elif hunk := HUNK.match(line):
            removed = int(hunk[1] or 1)
            number = int(hunk[2])
            added = int(hunk[3] or 1)
    return findings


def tracked_details() -> list[Finding]:
    empty_tree = os.fsdecode(run_git("hash-object", "-t", "tree", os.devnull)).strip()
    return added_details(run_git("diff", "--cached", *DIFF_OPTIONS, empty_tree))


def staged_details() -> list[Finding]:
    return added_details(run_git("diff", "--cached", *DIFF_OPTIONS))


def commit_details(revision: str) -> list[Finding]:
    return added_details(
        run_git("diff-tree", "--root", "--no-commit-id", "-r", "-p", *DIFF_OPTIONS, revision)
    )


def is_deletion(sha: str) -> bool:
    return len(sha) in (40, 64) and set(sha) == {"0"}


def pushed_content(remote: str, stream: TextIO) -> tuple[list[str], list[Finding]]:
    if not remote:
        raise PrivacyCheckError("pre-push remote name is missing")

    paths: list[str] = []
    revisions: list[str] = []
    seen: set[str] = set()
    for number, raw_line in enumerate(stream, start=1):
        line = raw_line.rstrip("\n")
        fields = line.split()
        if len(fields) != 4:
            raise PrivacyCheckError(f"malformed pre-push input on line {number}")
        _, local_sha, _, _ = fields
        if is_deletion(local_sha):
            continue
        paths.extend(tree_paths(local_sha))
        seen.add(local_sha)
        revisions.extend(outgoing_commits(local_sha, remote))

    details: list[Finding] = []
    for revision in dict.fromkeys(revisions):
        details.extend(commit_details(revision))
        if revision in seen:
            continue
        seen.add(revision)
        paths.extend(tree_paths(revision))
    return paths, details


def report(paths: list[str], details: list[Finding]) -> int:
    forbidden = sorted({path for path in paths if is_forbidden(path)})
    if forbidden:
        print("Repository privacy gate blocked forbidden paths:", file=sys.stderr)
        for path in forbidden:
            print(f"  - {json.dumps(path, ensure_ascii=True)}", file=sys.stderr)
        print(
            "Move private files outside the repository, or remove tracked copies with "
            "git rm --cached <path>.",
            file=sys.stderr,
        )
    if details:
        print("Repository privacy gate blocked personal details:", file=sys.stderr)
        for path, line, reason in sorted(set(details)):
            print(f"  - {json.dumps(path, ensure_ascii=True)} line {line}: {reason}", file=sys.stderr)
        print("Use a made-up value, such as /Users/example or name@example.com.", file=sys.stderr)
    return 1 if forbidden or details else 0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--tracked", action="store_true")
    modes.add_argument("--staged", action="store_true")
    modes.add_argument("--push", metavar="REMOTE")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, stream: TextIO = sys.stdin) -> int:
    args = parse_args(argv)
    try:
        if args.tracked:
            paths, details = tracked_paths(), tracked_details()
        elif args.staged:
            paths, details = staged_paths(), staged_details()
        else:
            paths, details = pushed_content(args.push, stream)
        return report(paths, details)
    except PrivacyCheckError as error:
        print(f"Repository privacy check failed closed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
