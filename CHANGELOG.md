# Changelog

## 0.2.0 (2026-12-02)

### Added
- **Accountable completion.** Teammates finish with `report_done(summary)`, which runs a completion check in their worktree before anything reaches the lead.
  - Default check (`done_check: "commits"`): the worktree is clean and the branch has at least one new commit.
  - The lead can set a per-task check with `spawn_teammate(..., done_check="pytest -q")`.
  - Failures go back to the teammate with the check's output. Successes reach the lead as a **verified report** with branch and commit.
- **Idle notices.** A teammate that stops without reporting, and without messaging the lead that turn, triggers an "idle notice" to the lead quoting its last message.
- **Per-teammate agent and model.** `spawn_teammate(..., agent=, model=)` passes `--agent` / `--model` to Copilot. Defaults can be set per role in `roles` or globally in `default_model`.
- **Resume on respawn.** Respawning a teammate whose pane is gone resumes its previous Copilot conversation (`--resume <session>`). `resume=false` starts fresh.
- Automatic migration of existing `state.db` files.
- Message kinds are labelled ("verified report", "idle notice", "broadcast") in hook context, `check_inbox` and `copilot-team log`.

### Fixed
- A `postToolUse` from a parallel tool call no longer clears a fresh `blocked` state.
- Idle notices wait for Copilot to finish writing the stopping turn to the transcript before quoting it.

### Docs
- Low-prompt permission presets. With `--allow-all-tools` (but not `--allow-all`), Copilot still asks before a teammate goes outside its worktree.

## 0.1.0 (2026-12-01)

First release.
- Spawn teammate Copilot sessions in their own git worktrees and Herdr or tmux panes.
- Queued, non-interrupting messages: delivered at `postToolUse` and `agentStop`, with a single wake prompt for idle teammates.
- Hook-driven state tracking (`busy` / `idle` / `blocked`).
- A first-mate lead brief, and the `copilot-team` CLI.
- Runs from a source checkout with no pip or uv.
