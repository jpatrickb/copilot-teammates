# Changelog

## Unreleased

### Added
- **CLI mode** (`"interface": "cli"`, or `copilot-team install --cli`) for organizations that limit Copilot to approved MCP servers. Agents run the team tools as `copilot-team` commands through their shell tool: `spawn`, `report-done`, `send`, `broadcast`, `check-inbox`, `teammates`, `shutdown` and `cleanup`.
  - The lead brief, teammate bootstrap and resume prompts, and wake prompts include the command reference.
  - `copilot-team lead` runs the idle-wake watcher, which in MCP mode lives in the MCP server.
  - Text arguments of `-` read stdin, so agents can pass long text through a quoted heredoc.
- `copilot-team send` run from inside a team session sends as that member, not as "human".
- A `copilot-team` command run inside a teammate's worktree identifies that teammate even when the team environment variables are missing.

### Changed
- **Teammate worktrees always live in `<repo root>/.worktrees/<team>/<role>`.** The `worktree_root` setting is gone (an old value is ignored), and the code refuses to create a worktree anywhere else. `.worktrees/` is added to the repository's `.git/info/exclude`, so it stays out of `git status` and commits.
  - A teammate whose worktree is in the old location (`<parent of repo>/.worktrees/…`) has it moved, with any uncommitted work, the next time it's spawned on the same branch.
  - Respawning a teammate on a different branch starts a fresh conversation instead of resuming the old one.
- The lead brief no longer uses "first mate" / "captain" wording.
- `wake_prompt` defaults to `null`, which picks the built-in prompt for the current interface. A custom prompt still uses `{count}` and `{role}`.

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
