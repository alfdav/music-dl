# Claude Code

Repo-wide agent guidance lives in [`AGENTS.md`](./AGENTS.md) — treat that file as the source of truth. The `## Agent skills` block is duplicated here (and kept in sync) only so that a harness which reads just this file still finds the configuration.

## Agent skills

### Issue tracker

Issues live in GitHub Issues for `alfdav/music-dl`, driven with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Five canonical triage roles, using the default label names (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
