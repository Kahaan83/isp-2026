# FraudLens: rules for every session

Two-person ISP project (Kahaan Shah, Hitaksh Thaker). The plan is
`docs/superpowers/plans/2026-12-11-fraudlens-implementation.md`, and the spec it implements is
`docs/superpowers/specs/2026-12-11-fraudlens-design.md`.

## Keep the plan's progress current
- Before starting, pull and read the plan's **Progress** section to see what is done and what is next.
- When you finish a task, in the same commit as the task (or right after it):
  - tick its steps (`- [x]`) in the plan;
  - update the Progress table, the "Last updated" line and the open items;
  - append its rulings, verification notes and deferred review findings to `docs/superpowers/decisions.md`.
- Leave a step unticked if it isn't really done (for example, a blocked live check), and say why next to it.

## No AI attribution
- Never add Claude (or any AI) as an author or co-author.
  - No `Co-Authored-By: Claude ...` trailers and no "Generated with Claude Code" lines in commits, PR bodies or issues.
  - `.claude/settings.json` turns attribution off, and CI fails on such a trailer.
- Commit as the human doing the work (their own git user).

## Working conventions
- One branch per phase (`build/p<N>-<name>`), merged to `master` when the phase's tests pass. Commit after every task.
- Don't push, merge to `master` or rewrite history without asking the person you are working for.
- Tests and lint: `python -m pytest -q` and `ruff check`. DB tests need Docker running (testcontainers).
- Paths come from `fraudlens.config.Settings` (`FRAUDLENS_*` env vars, `.env`). Never commit data, `.env` or secrets.
