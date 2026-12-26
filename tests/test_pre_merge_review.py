import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pre_merge_review.py"
HOOK = ROOT / ".githooks" / "pre-push"


def run(*args: str, cwd: Path, env=None):
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True, env=env, check=False)


def git(repo: Path, *args: str):
    result = run("git", *args, cwd=repo)
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result


def init_repo(repo: Path):
    git(repo, "init", "-q", "-b", "master")
    git(repo, "config", "user.name", "Review Test")
    git(repo, "config", "user.email", "review@example.invalid")


def write(repo: Path, path: str, content: str = "test\n"):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def commit(repo: Path, path: str, content: str):
    write(repo, path, content)
    git(repo, "add", path)
    git(repo, "commit", "-qm", "change")


def make_topic_repo(repo: Path, change: bool = True):
    init_repo(repo)
    write(repo, "README.md", "base\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "base")
    git(repo, "checkout", "-qb", "topic")
    if change:
        commit(repo, "app.py", "print('hi')\n")


def write_state(repo: Path, branch: str, rounds: int):
    state = {"branch": branch, "rounds": rounds, "head": "x"}
    (repo / ".git" / "pre-merge-review.json").write_text(json.dumps(state), encoding="utf-8")


def read_state(repo: Path) -> dict:
    return json.loads((repo / ".git" / "pre-merge-review.json").read_text(encoding="utf-8"))


class PreMergeReviewTests(unittest.TestCase):
    def review(self, repo: Path, claude: str, grok: str, neon: str, marker: Path, extra=(), env_extra=None):
        env = dict(os.environ)
        env.pop("SKIP_PRE_MERGE_REVIEW", None)
        env.update(
            {
                "PRE_MERGE_CLAUDE_CMD": f'echo claude >> "{marker}"; {claude}',
                "PRE_MERGE_GROK_CMD": f'echo grok >> "{marker}"; {grok}',
                "PRE_MERGE_NEON_CMD": f'echo neon >> "{marker}"; {neon}',
            }
        )
        if env_extra:
            env.update(env_extra)
        return run(sys.executable, str(SCRIPT), *extra, cwd=repo, env=env)

    def test_empty_diff_exits_zero_without_reviewers(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            make_topic_repo(repo, change=False)
            marker = repo / "marker"
            result = self.review(repo, "echo PASS", "echo PASS", "echo PASS", marker)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(marker.exists())

    def test_round_cap_skips_reviewers_on_sixth_round(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            make_topic_repo(repo)
            write_state(repo, "topic", 5)
            marker = repo / "marker"
            result = self.review(repo, "echo PASS", "echo PASS", "echo PASS", marker)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("round cap reached", result.stdout)
            self.assertFalse(marker.exists())
            self.assertEqual(read_state(repo)["rounds"], 6)

    def test_pass_resets_round_count(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            make_topic_repo(repo)
            write_state(repo, "topic", 2)
            marker = repo / "marker"
            result = self.review(repo, "echo PASS", "echo pass", "echo ' PASS '", marker)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(read_state(repo)["rounds"], 0)
            self.assertIn("PASS", result.stdout)

    def test_findings_block_push(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            make_topic_repo(repo)
            marker = repo / "marker"
            finding = "app.py:1: minor: print is noise. drop it."
            result = self.review(repo, f"echo '{finding}'", "echo PASS", "echo PASS", marker)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(finding, result.stdout)
            self.assertEqual(read_state(repo)["rounds"], 1)

    def test_unavailable_reviewer_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            make_topic_repo(repo)
            marker = repo / "marker"
            grok = "echo 'Error: Not signed in.' >&2; exit 1"
            result = self.review(repo, "echo PASS", grok, "echo PASS", marker)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("grok: unavailable (Error: Not signed in.)", result.stdout)
            self.assertEqual(read_state(repo)["rounds"], 0)

    def test_all_unavailable_fails_open(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            make_topic_repo(repo)
            marker = repo / "marker"
            down = "echo offline >&2; exit 127"
            result = self.review(repo, down, down, down, marker)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("no reviewer ran", result.stdout)
            self.assertEqual(read_state(repo)["rounds"], 1)

    def test_branch_change_resets_rounds(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            make_topic_repo(repo)
            write_state(repo, "other-branch", 5)
            marker = repo / "marker"
            result = self.review(repo, "echo PASS", "echo PASS", "echo PASS", marker)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(marker.exists())

    def test_skip_environment_variable_bypasses(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            make_topic_repo(repo)
            marker = repo / "marker"
            result = self.review(
                repo,
                "echo PASS",
                "echo PASS",
                "echo PASS",
                marker,
                env_extra={"SKIP_PRE_MERGE_REVIEW": "1"},
            )
            self.assertEqual(result.returncode, 0)
            self.assertFalse(marker.exists())

    def test_pre_push_hook_syntax_and_review_call(self):
        self.assertEqual(run("sh", "-n", str(HOOK), cwd=ROOT).returncode, 0)
        hook = HOOK.read_text(encoding="utf-8")
        self.assertIn("check_repository_privacy.py", hook)
        self.assertIn("pre_merge_review.py", hook)


if __name__ == "__main__":
    unittest.main()
