# Agent instructions

Repo-wide guidance for coding agents working in this repository. The configuration the engineering skills expect lives under `docs/agents/`.

## Where things are

- Python package `tidaldl-py/tidal_dl/`, tests `tidaldl-py/tests/`, desktop shell `tidaldl-py/src-tauri/`.
- Verify from `tidaldl-py/` with `PYTHONNOUSERSITE=1 uv run --extra test pytest`. CI pins Python 3.12 (`qa.yml`) while `uv run` takes the newest interpreter the project allows, so reproduce a CI-only failure with `uv run --python 3.12 …`. Canonical commands and the fast smoke subset are in `CONTRIBUTING.md` → *Running Tests*.
- Test failures that predate your change: `docs/agents/known-failures.md`.
- A red CI run: `python3 scripts/ci_failures.py` prints its failing steps and test IDs.

## Agent skills

### Issue tracker

Issues live in GitHub Issues for `alfdav/music-dl`, driven with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical triage roles, using the default label names (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

`GLOSSARY.md`, `GLOSSARY-MAP.md`, and `docs/adr/` at the repo root, plus per-context glossaries beside their code. See `docs/agents/domain.md`.
