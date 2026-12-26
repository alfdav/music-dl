# Agent instructions

Repo-wide guidance for coding agents working in this repository. The configuration the engineering skills expect lives under `docs/agents/`.

## Where things are

- Python package `tidaldl-py/tidal_dl/`, tests `tidaldl-py/tests/`, desktop shell `tidaldl-py/src-tauri/`.
- Verify from `tidaldl-py/` with `PYTHONNOUSERSITE=1 uv run --extra test pytest`. CI pins Python 3.12 (`qa.yml`) while `uv run` takes the newest interpreter the project allows, so reproduce a CI-only failure with `uv run --python 3.12 …`. Canonical commands and the fast smoke subset are in `CONTRIBUTING.md` → *Running Tests*.
- Test failures that predate your change: `docs/agents/known-failures.md`.
- A red CI run: `python3 scripts/ci_failures.py` prints its failing steps and test IDs.

## Pre-merge review

The `pre-push` hook runs `scripts/pre_merge_review.py` after the privacy check. It
reviews the branch diff against `master` with three reviewers in parallel: Claude
applying the ponytail over-engineering lens, Grok, and Neon (`agy`, model
`gemini-4-neon-high`). Any finding blocks the push. The loop is capped at 5 rounds
per branch; after that the hook skips the reviewers and allows the push. A clean
pass resets the count.

- Run it manually: `python3 scripts/pre_merge_review.py` (`--base <ref>`, `--reviewers claude,grok,neon`).
- Reviewers get the diff inline and run read-only with no shell or write tools.
- Bypass once: `SKIP_PRE_MERGE_REVIEW=1 git push`.
- Grok needs `grok login` first. An unavailable reviewer is skipped, and if none can run the push is allowed.

## Agent skills

### Issue tracker

Issues live in GitHub Issues for `alfdav/music-dl`, driven with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical triage roles, using the default label names (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

`GLOSSARY.md`, `GLOSSARY-MAP.md`, and `docs/adr/` at the repo root, plus per-context glossaries beside their code. See `docs/agents/domain.md`.
