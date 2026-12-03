# Manual end-to-end test

The project is deliberately tiny: a random-compliment script. `writer` creates
`compliments.txt` and `coder` writes `compliment.sh`. `coder` has to ask `writer` for the file
format, which forces the two teammates to message each other. A full run takes about 3 minutes.

## Setup

```sh
copilot-team install
mkdir ~/code/compliment && cd ~/code/compliment
git init -b main && echo "# compliment" > README.md && git add . && git commit -m init
copilot   # trust + remember this folder (teammate worktrees go in .worktrees/ inside it), /exit
```

Use the permissions from the README's *Recommended one-time setup*.

## Run (Herdr or tmux)

| Pane | Command |
|---|---|
| A | `copilot-team lead --team demo` |
| B | `copilot-team status --team demo -w` |
| C | `copilot-team log --team demo -f` |

For tmux, start `tmux` in an ordinary terminal (not inside Herdr), or export
`TEAMMATE_BACKEND=tmux` first.

Prompt for the lead:

> Use a team for this even though it's tiny. Spawn a `writer` teammate to create
> compliments.txt with 5 compliments, and a `coder` teammate to write compliment.sh that
> prints a random line from it. Coder should ask writer for the filename and format via
> send_message rather than guessing. Before writing anything, writer should ask me (the human)
> which tone the compliments should have, using ask_user. Both report to you when done; then
> merge their branches.

## Checklist

| # | Check | Expected |
|---|---|---|
| 1 | Spawn | Two panes (right of the lead, then stacked); `git worktree list` shows both on `teammates/demo/*` |
| 2 | Bootstrap | Teammates start working with no input from you and no trust prompt |
| 3 | Approvals | None for teammates, given the recommended `copilot_args` |
| 4 | States | Pane B shows `starting → busy → idle` |
| 5 | Queued delivery | Pane C shows `UNREAD`, then `read via postToolUse`, `agentStop` or `check_inbox`. No teammate is interrupted mid-turn. |
| 6 | Wake | A message to an idle teammate produces exactly one typed prompt (`wake` in `events.jsonl`) |
| 7 | Lead behavior | The lead waits for reports, doesn't nag, tells you once about `blocked` panes, and keeps finished teammates idle |
| 8 | Human message | `copilot-team send writer "add one about cats" --team demo` gets delivered |
| 9 | Debounce | Three quick `copilot-team send` messages to an idle teammate produce one wake prompt, and all three messages arrive |
| 10 | Blocked (hook-only on tmux) | While writer's `ask_user` question is open, pane B shows `writer blocked`. `copilot-team send writer hi --team demo` reports "waiting on an approval dialog", and the message arrives after you answer. |
| 11 | Teardown | `copilot-team cleanup --team demo --remove-worktrees` closes the panes and removes the worktrees. Branches remain. |

## Troubleshooting

- `~/.copilot/teams/hooks.log`: hook exceptions
- `~/.copilot/teams/<team>/events.jsonl`: spawn, message, deliver, wake, idle and shutdown events
- States never change: check `~/.copilot/hooks/copilot-teammates.json`, restart Copilot, and look for `disabledHooks` in `~/.copilot/settings.json`
- Reset: `copilot-team cleanup --team demo --remove-worktrees --force`
