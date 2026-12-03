# copilot-teammates

**Teammate Mode for GitHub Copilot CLI.** A lead Copilot session spawns teammate Copilot
sessions, each in its own **git worktree** and **terminal pane** ([Herdr](https://herdr.dev) or
tmux). They coordinate through a message queue that **never interrupts anyone mid-turn**.

```
┌ lead (copilot) ────────────┬ backend (copilot) ───────────┐
│ > Add an /orders endpoint  │ worktree .worktrees/orders/… │
│   with tests. Use a team.  │ branch   teammates/…/backend │
│                            ├ tests (copilot) ─────────────┤
│ spawn_teammate backend …   │ send_message backend         │
│ spawn_teammate tests …     │   "response shape for        │
│ ◀ backend: done, abc123    │    GET /orders?"             │
└────────────────────────────┴──────────────────────────────┘
```

- **Isolated work.** Each teammate gets its own worktree and branch, so teammates never edit the same checkout. The lead reviews and merges.
- **Messages without interruption.** Messages are queued in SQLite and delivered at Copilot hook boundaries (after a tool call, or before the agent ends its turn). If the recipient is idle, it's woken with a single prompt. If it's sitting at an approval dialog, messages wait.
- **A real lead.** The lead works for you. It splits work into tasks, keeps teammates busy, owns architecture and merging, and reports to you. It doesn't poll, nag, or answer other panes' permission prompts. Finished teammates stay idle until you say otherwise.
- **No dependencies.** Python 3.10+ standard library only. Runs from a plain `git clone` if you can't use pip.

## Requirements

- [GitHub Copilot CLI](https://docs.github.com/en/copilot/how-tos/copilot-cli) (`copilot`), signed in
- `git`
- **Python 3.10+.** The macOS built-in `/usr/bin/python3` is 3.9, which is too old. Use Homebrew (`brew install python@3.12`), python.org, or your distribution's package.
- [Herdr](https://herdr.dev) **or** tmux
- macOS or Linux

## Install

Choose one of the options below, then [wire it into Copilot](#wire-it-into-copilot).

### Option A: uv or pipx

```sh
git clone https://github.com/jpatrickb/copilot-teammates.git
uv tool install ./copilot-teammates        # or: pipx install ./copilot-teammates
```

### Option B: no uv, no pip, no network

This works on locked-down work machines. All it needs is `git` (or a ZIP download) and Python 3.10+.

```sh
git clone https://github.com/jpatrickb/copilot-teammates.git ~/.local/share/copilot-teammates
mkdir -p ~/.local/bin
ln -s ~/.local/share/copilot-teammates/bin/copilot-team ~/.local/bin/copilot-team
copilot-team --help        # ~/.local/bin must be on your PATH
```

No git access? Download the repository ZIP and unpack it to `~/.local/share/copilot-teammates`.

`bin/copilot-team` runs the package straight from `src/`. It picks the newest
`python3.1x` on your PATH that is 3.10 or later; override it with
`COPILOT_TEAM_PYTHON=/path/to/python3`. `copilot-team install` sees that it's running from source
and adds `PYTHONPATH` to the hook and MCP commands it writes. To update, run `git pull`. If you
move the folder or change Python, run `copilot-team install` again.

### Option C: pip in a virtualenv

```sh
python3.12 -m venv ~/.local/share/copilot-teammates-venv
~/.local/share/copilot-teammates-venv/bin/pip install ./copilot-teammates
ln -s ~/.local/share/copilot-teammates-venv/bin/copilot-team ~/.local/bin/
```

Building the package downloads `hatchling` from PyPI. If PyPI is blocked, use option B.

### Wire it into Copilot

```sh
copilot-team install --dry-run   # preview
copilot-team install
```

This writes two things, backing up any file it changes to `*.bak`:

- `~/.copilot/hooks/copilot-teammates.json`: Copilot CLI hooks. They exit immediately in sessions that aren't part of a team.
- a `teammates` entry in `~/.copilot/mcp-config.json`: the MCP server.

To install per repository instead, use `copilot-team install --project <repo>`. This writes
`.github/hooks/` and `.mcp.json`, which Copilot only loads in trusted folders.
`copilot-team uninstall` removes everything. Restart any running Copilot sessions afterwards.

### If your organization blocks custom MCP servers: CLI mode

Copilot Business and Enterprise organizations can limit Copilot to approved MCP servers. Then
`teammates` never shows up in `/mcp`, even though `~/.copilot/mcp-config.json` lists it and the
server starts fine by hand. CLI mode works without it: agents run the same team tools as
`copilot-team` commands through their shell tool.

```sh
copilot-team install --cli
```

This installs the hooks, sets `"interface": "cli"` in `~/.copilot/teammates.json`, and removes
the `teammates` MCP entry. The lead brief, teammate bootstrap prompts and wake prompts then tell
agents to use the commands below. Everything else behaves the same: worktrees, panes, queued
messages, completion checks, idle notices. `copilot-team lead` also runs the idle-wake watcher,
which in MCP mode lives in the MCP server.

- `copilot-team` must be on the `PATH` that Copilot's shell sees.
- Allow it without prompts with `--allow-tool='shell(copilot-team:*)'`, or `--allow-all-tools`.
- CLI mode relies on Copilot hooks to deliver messages and track state. Check that your
  organization allows hooks: after a team session starts, `copilot-team status` should show it
  as `busy` or `idle`, and `~/.copilot/teams/hooks.log` should hold no errors.

| MCP tool | CLI command |
|---|---|
| `spawn_teammate` | `copilot-team spawn ROLE [--done-check CMD] [--branch B] [--base REF] [--agent A] [--model M] [--fresh] TASK…` |
| `report_done` | `copilot-team report-done SUMMARY…` |
| `send_message` | `copilot-team send TO_ROLE MESSAGE…` |
| `broadcast_message` | `copilot-team broadcast MESSAGE…` |
| `check_inbox` | `copilot-team check-inbox` |
| `list_teammates` | `copilot-team teammates` |
| `shutdown_teammate` / `cleanup_team` | `copilot-team shutdown ROLE …` / `copilot-team cleanup …` |

Pass `-` as the text to read it from stdin. Agents use a quoted heredoc for long text, so the
shell leaves quotes and `$` alone:

```sh
copilot-team spawn backend --done-check 'pytest -q tests/test_orders.py' - <<'EOF'
Add GET /orders with pagination. Response shape: {"items": [...], "next": "<cursor>"}.
EOF
```

The commands work out who is calling from the team variables that `copilot-team lead` and
teammate panes set. If those are missing, they fall back to the pane id, then to the teammate
worktree the command runs in.

### Recommended one-time setup

**Permissions.** Without these, every teammate asks you about every tool. In
`~/.copilot/teammates.json`, a "few prompts" setup looks like this:

```json
{
  "copilot_args": ["--allow-all-tools", "--deny-tool=shell(git push)", "--deny-tool=shell(sudo)"],
  "lead_copilot_args": ["--allow-all-tools", "--deny-tool=shell(git push)",
                        "--deny-tool=shell(git reset)", "--deny-tool=shell(git clean)",
                        "--deny-tool=shell(sudo)"]
}
```

- `--allow-all-tools` skips the approval prompt for shell commands, file edits and MCP tools.
- `--allow-all` is that plus `--allow-all-paths` (files outside the working directory) and `--allow-all-urls`.
- `--deny-tool` rules always win, even over `--allow-all`.
- For a cautious setup, list what's allowed instead: `--allow-tool=teammates`, `--allow-tool=write`, `--allow-tool=shell(git:*)`, `--allow-tool=shell(npm:*)`, …
- Answering a prompt with "Yes, and don't ask again" saves the approval for the repository, and teammates' approvals count too because they share the main repo.
- Prompts that still appear in allow-all mode: organization policy `ask` rules, and commands that need to leave Copilot's `--sandbox`.

> **Keep teammates inside their worktree.** Copilot's path check applies to shell commands as
> well as file tools. With `--allow-all-tools` but without `--allow-all-paths` (or `--allow-all`),
> a teammate that reaches outside its worktree stops at a "Path permission needed" prompt. That's
> rare, and it's the prompt worth keeping. Use `--allow-all` only if you accept teammates
> touching anything your user account can. For tighter control still, replace
> `--allow-all-tools` with narrower `--allow-tool` rules (`write`, `shell(git:*)`,
> `shell(npm:*)`, …).

**Trust the repository folder once,** so new teammates don't each stop at Copilot's
"trust this folder?" prompt. Teammate worktrees always live inside the repository, at
`<repo root>/.worktrees/<team>/<role>`. Start `copilot` in the repository and choose "Yes, and
remember this folder". If teammates still get the prompt, run `copilot` once in
`<repo root>/.worktrees` and trust that too.

`.worktrees/` is added to the repository's local exclude file (`.git/info/exclude`), so it never
shows in `git status` and isn't committed. Nothing tracked changes.

## Use

Start the lead from your repository, inside a Herdr pane or a tmux session:

```sh
cd ~/code/myproject
copilot-team lead --team orders          # extra copilot args go after --
```

Then talk to it as you would a tech lead:

> Add a GET /orders endpoint with pagination and tests. Use a team: a `backend` teammate for
> the endpoint and a `tests` teammate for coverage. Agree on the response shape up front.

Plain `copilot` works as well. The team is named after the repository, but the lead only gets
its brief after its first teammate tool call. `copilot-team lead` gives it the brief from the start.

Optional observer panes. Both can be opened before the team exists:

```sh
copilot-team status --team orders -w     # live status, refreshes every 2s
copilot-team log --team orders -f        # message stream
```

When you're done, ask the lead to wrap up, or run
`copilot-team cleanup --team orders [--remove-worktrees]`. Branches are never deleted.

### MCP tools (available in every session)

| Tool | Description |
|---|---|
| `spawn_teammate(role, task, branch?, base?, agent?, model?, resume?, done_check?)` | Creates or reuses a worktree on `teammates/<team>/<role>` (branched from `base`, default the caller's branch), opens a pane, and starts `copilot -i <bootstrap prompt>`. `agent` / `model` become `--agent` / `--model` (defaults from `roles` / `default_model`). Respawning an exited teammate resumes its previous conversation (`--resume <session>`) with the task as new instructions, unless `resume` is `false`. `done_check` sets this task's completion check (see below). |
| `report_done(summary)` | Teammates only. Runs the completion check in the teammate's worktree; if it passes, sends the lead a verified report, otherwise returns the failure output |
| `send_message(to_role, message)` | Queues a message; wakes the recipient if it's idle |
| `broadcast_message(message)` | Sends to every other active member |
| `check_inbox()` | Returns your unread messages and marks them read |
| `list_teammates()` | Role, status (`starting` / `busy` / `idle` / `blocked` / `exited`, with a hint), unread count, pane, branch, worktree |
| `shutdown_teammate(role, remove_worktree?, force?)` | Closes the pane. Leads only do this when you ask. |
| `cleanup_team(remove_worktrees?, force?)` | Lead only, when you ask |

### CLI

```
copilot-team lead [--team T] [-- copilot args]   start the lead session for a team
copilot-team status [--team T] [-w [SEC]] [--json]
copilot-team log [--team T] [-f] [-n 30]
copilot-team send <role> <text…> [--team T]      message a teammate: as yourself in a team
                                                 session, otherwise as "human"
copilot-team spawn | report-done | broadcast | check-inbox | teammates
                                                 agent commands for CLI mode (see above)
copilot-team inbox <role> [--team T]             peek at unread messages (doesn't mark read)
copilot-team watch                               standalone idle-wake watcher (all teams)
copilot-team shutdown <role> [--remove-worktree] [--force]
copilot-team cleanup [--team T] [--remove-worktrees] [--force]
copilot-team backend                             print the detected backend
copilot-team install | uninstall [--project DIR] [--dry-run] [--cli]
```

## Configuration

Settings live in `~/.copilot/teammates.json`, and every key is optional.

| Key | Default | |
|---|---|---|
| `interface` | `"mcp"` | `mcp` \| `cli`: how agents reach the team tools ([CLI mode](#if-your-organization-blocks-custom-mcp-servers-cli-mode)). The env var `TEAMMATE_INTERFACE` overrides it. |
| `backend` | `"auto"` | `auto` \| `herdr` \| `tmux`. The env var `TEAMMATE_BACKEND` overrides it. |
| `copilot_args` | `[]` | Extra args for teammate sessions (permissions, `--model`, …) |
| `lead_copilot_args` | `[]` | Extra args for `copilot-team lead` |
| `roles` | `{}` | Per-role teammate settings, e.g. `{"reviewer": {"agent": "code-review", "model": "auto", "copilot_args": ["--deny-tool=write"]}}`. `agent` / `model` apply unless `spawn_teammate` passes its own; `copilot_args` are appended after `copilot_args`. |
| `default_model` | `null` | `--model` for teammates when neither `spawn_teammate` nor `roles` sets one |
| `teammate_instructions` | `null` | Appended to every teammate's bootstrap prompt (house rules, test command, …) |
| `lead_instructions` | `null` | Replaces the built-in lead brief (`{team_id}` is substituted) |
| `branch_template` | `"teammates/{team}/{role}"` | |
| `split_direction` | `"right"` | Direction of the first split. Later teammates stack below. |
| `mirror_herdr_state` | `true` | Mirror hook state to `herdr pane report-agent` |
| `watcher` / `watcher_interval_sec` | `true` / `3` | Idle-wake watcher thread in the lead's MCP server |
| `wake_cooldown_sec` | `45` | Minimum time between two wake prompts to the same teammate |
| `inline_budget_bytes` | `8000` | Maximum message bytes added to one hook response |
| `remove_worktrees_on_cleanup` | `false` | |
| `done_check` | `"commits"` | Default completion check for `report_done`: `"commits"` (built in) or a shell command |
| `done_check_timeout_sec` | `600` | Time limit for a custom completion check |
| `copilot_command` | `"copilot"` | |

Backend auto-detection order: `TEAMMATE_BACKEND` / config → `HERDR_ENV=1` or `HERDR_PANE_ID` →
`TMUX` → whichever binary is installed (`herdr`, then `tmux`). If you run tmux inside a Herdr pane,
set `TEAMMATE_BACKEND=tmux`.

State lives in `~/.copilot/teams/` (relocate it with `TEAMMATE_HOME`):

- `state.db`: SQLite in WAL mode
- `<team>/events.jsonl`: per-team event log
- launch and bootstrap files for each teammate
- `hooks.log`: hook errors. Hooks never fail a Copilot turn, so check here when something seems off.

## How it works

`send_message` always writes to the recipient's inbox, never to its terminal. A busy recipient
gets the message through its own hooks. `postToolUse` adds it to the model's context, and
`agentStop` returns `decision: block` so the agent takes one more turn to handle it. An idle
recipient gets one wake prompt. Message delivery and the turn-end check run in serialized SQLite
transactions, so a message can't slip through the gap between them.

### Accountable completion

A teammate declares its task finished only through `report_done(summary)`, which first runs a
completion check in the teammate's worktree:

- **`done_check` from `spawn_teammate`**, if the lead set one for this task: a shell command run with `sh -c` in the worktree (exit 0 = done), for example `pytest -q tests/test_orders.py` or `bash compliment.sh | grep -q .`. It replaces the built-in check rather than adding to it.
- Otherwise the **config `done_check`**, by default `"commits"`: the worktree must be clean (`git status --porcelain` empty) and the branch must have at least one commit beyond the base it was created from.

If the check fails, the teammate gets the exit code and the last ~3000 characters of output and
is told to fix the problem and try again. The lead hears nothing. If it passes, the lead gets a
**verified report** (summary, branch, commit, check output) and is woken if idle.

If a teammate ends a turn without sending the lead anything (no report, no question), the
`agentStop` hook sends the lead an **idle notice** quoting the teammate's last message from its
Copilot transcript, so a stalled teammate never goes unnoticed. Every `report_done` attempt is
logged to `events.jsonl`.

- [docs/architecture.md](docs/architecture.md): full design, state machine, delivery guarantees
- [docs/manual-testing.md](docs/manual-testing.md): a 3-minute end-to-end test

## Caveats

- Copilot caps forced continuations from `agentStop` at 8 in a row. Anything beyond that is delivered by the next wake prompt.
- If you also run `herdr integration install copilot`, Herdr and these hooks both report state for each pane. Set `"mirror_herdr_state": false` to leave reporting to Herdr.
- Teammates only see each other's work after the lead merges it. The lead's brief and the teammate bootstrap both tell the agents to agree on interfaces up front.
- Windows isn't supported, because the panes, the launcher scripts and the hooks all assume a Unix shell.

## Development

```sh
uv run --group dev pytest -q
# without uv: python3.12 -m pip install pytest && PYTHONPATH=src python3.12 -m pytest -q
```

The tests use a fake multiplexer and temporary git repos, so they need neither tmux, Herdr nor Copilot.

## License

[MIT](LICENSE)
