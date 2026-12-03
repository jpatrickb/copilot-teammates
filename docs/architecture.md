# Architecture

```
            ┌──────────── one host ────────────────────────────────────────────┐
            │                                                                  │
 lead pane  │  copilot ──stdio── copilot-team-mcp ──┐      ┌── watcher thread  │
            │     │ hooks                           │      │  (lead's server)  │
            │     └── copilot-team-hook ──────────┐ │      │                   │
            │                                     ▼ ▼      ▼                   │
            │                     ~/.copilot/teams/state.db (SQLite, WAL)      │
            │                                     ▲ ▲                          │
 teammate   │     ┌── copilot-team-hook ──────────┘ │                          │
 panes      │  copilot ──stdio── copilot-team-mcp ──┘                          │
            │     ▲                                                            │
            │     └── adapter.send_prompt (wake-up only) ◀── herdr | tmux      │
            └──────────────────────────────────────────────────────────────────┘
```

Every Copilot session runs its own MCP server process, and its own hook process for each hook
event. They coordinate only through the shared SQLite database. There's no daemon.

## Modules (`src/copilot_teammates/`)

| Module | Responsibility |
|---|---|
| `config.py` | `~/.copilot/teammates.json` plus env overrides, paths, identifiers |
| `store.py` | SQLite schema and every transaction that matters for queue semantics |
| `adapters/` | `Adapter` interface (`spawn_pane`, `send_prompt`, `get_state`, `pane_exists`, `pane_cwd`, `close_pane`), with `herdr.py` and `tmux.py` implementations and backend detection |
| `worktree.py` | Git worktree create, reuse and remove |
| `completion.py` | `report_done` completion checks (built-in `commits`, custom shell command) and transcript reading for idle notices |
| `team.py` | Orchestration: identity, spawn, messaging, wake-ups, listing, teardown, plus the lead brief and the teammate bootstrap prompt |
| `hooks.py` | Copilot hook entry point (state machine and inbox delivery) |
| `mcp_server.py` | Dependency-free stdio MCP server (JSON-RPC 2.0, newline-delimited) and the watcher |
| `cli.py` | `copilot-team`, including the agent commands of CLI mode (`interface: "cli"`), which call the same handlers as the MCP server. In CLI mode `copilot-team lead` runs the watcher. |

## Identity

Each process needs to know which team member it belongs to. It works this out in order:

1. **`TEAMMATE_TEAM_ID` / `TEAMMATE_ROLE`.** The teammate's generated `launch.sh` exports these, and so does `copilot-team lead`. Copilot passes them on to its MCP server and hook processes.
2. **Pane registry.** `HERDR_PANE_ID` / `TMUX_PANE` is looked up among active members. This covers a lead started with plain `copilot`.
3. **Worktree (MCP server and CLI only).** An active teammate whose worktree contains the working directory.
4. **Fallback (MCP server and CLI only).** The team is named after the repository, with role `lead`.

Hooks never take steps 3 or 4. A session that isn't part of a team returns immediately.

## Spawning

`spawn_teammate(role, task, branch?, base?, agent?, model?, resume?, done_check?)` (the member row records `base` and `done_check` for `report_done`):

1. Creates or reuses a worktree at `<repo root>/.worktrees/<team>/<role>` (fixed; `worktree.py` refuses any path outside `.worktrees/`, and adds `/.worktrees/` to `.git/info/exclude`) on `branch`, which defaults to `teammates/<team>/<role>` and is branched from `base`, the caller's current branch.
2. Writes `bootstrap.md` (role, team, worktree, task, protocol) and `launch.sh` to `~/.copilot/teams/<team>/members/<role>/`.
3. Opens a pane, through `herdr pane split … --no-focus` or `tmux split-window -d`, and runs `sh launch.sh`. The script exports the identity variables and runs `exec copilot <copilot_args> <roles[role].copilot_args> [--agent A] [--model M] -i "$(cat bootstrap.md)"`. Agent and model come from the spawn arguments, then `roles[role]`, then (model only) `default_model`, and are stored on the member row. The prompt goes through a file because Herdr refuses to send commands longer than the terminal's line-input limit (small on macOS).
4. Places the pane: the first teammate splits right of the lead, and later ones stack below the newest teammate.

**Resuming.** The `sessionStart` hook records each member's Copilot `session_id`. If a respawned
role has one, its pane is no longer owned, and its worktree is unchanged, `launch.sh` runs
`copilot … --resume <session_id> -i "$(cat resume.md)"`, where `resume.md` says the teammate was
restarted and gives the new task. `resume: false` (or no recorded session) starts fresh with
`bootstrap.md` and clears the stored `session_id`, so the new session's hook records its own.

**Schema migrations.** `store.MEMBER_COLUMNS` lists columns added to `members` after the original
schema. `Store()` adds any that are missing with `ALTER TABLE`, so existing `state.db` files keep working.

**Pane ownership.** Multiplexers reuse pane ids. A recorded pane counts as the teammate's only if
it still exists and its working directory is inside the teammate's worktree. Otherwise it's never
typed into or closed, and the teammate shows as `exited`, ready to be respawned.

## State machine (hooks)

| Hook | Effect |
|---|---|
| `sessionStart` | `busy` if launched with an initial prompt, else `idle`. Refreshes the pane id. Injects the lead brief (lead) or a short reminder (teammates) as `additionalContext`. An env-identified lead is registered here. |
| `userPromptSubmitted` | `busy`, clears any pending wake, and records `turn_started_at` (also set at `sessionStart`) |
| `postToolUse` | `busy`. Queued messages are taken and returned as `additionalContext`, up to `inline_budget_bytes`. The remainder is noted. |
| `notification` | `permission_prompt` / `elicitation_dialog` → `blocked`; `agent_idle` → `idle` (only if the inbox is empty) |
| `agentStop` | **One transaction:** take unread messages and return `{"decision":"block","reason":…}`, or set `idle`. On the idle path, a teammate (never the lead) that has sent the lead no message since `turn_started_at` triggers an `idle_notice` to the lead (see below). |
| `sessionEnd` | `exited` |

Under Herdr, `herdr pane get` (`agent_status`: working, idle, done, blocked) takes precedence for
status and wake decisions. The hooks also mirror their state with `herdr pane report-agent`.

## Accountable completion

Teammates finish through `report_done(summary)` (`team.py`, checks in `completion.py`):

1. The check is the member's `done_check` (set per task by `spawn_teammate`), else the config `done_check` (default `"commits"`).
2. `"commits"` passes when `git status --porcelain` is empty and `git rev-list --count <base>..HEAD` ≥ 1, where `base` is the ref recorded at spawn. With no resolvable base it only requires a clean tree. Any other value is run as `sh -c <cmd>` in the worktree with stdin closed, combined output captured (last ~3000 chars) and the process group killed after `done_check_timeout_sec`. A custom command replaces the commits check.
3. Failure: an MCP error result with check name, exit code and output tail. Nothing is sent to the lead.
4. Success: a `report` message to the lead (summary, branch, short HEAD, "Completion check passed: …"), `reported_at` set, then `maybe_wake("lead")`.

Each attempt is logged to `events.jsonl` as `report_done` with `passed`.

**Idle notice.** When `agentStop` takes the idle path for a teammate and the store has no message
from it to the lead since `turn_started_at`, the hook sends the lead an `idle_notice` with the
last non-empty `assistant.message` from the transcript at `transcriptPath` (truncated to ~1500
chars, or "(no transcript available)"), then tries to wake the lead. Any error is logged to
`hooks.log` and swallowed. `check_inbox` and hook output label these kinds as
"(verified report)" and "(idle notice)".

## Delivery guarantees

- **Never typed into a busy terminal.** Keystrokes are only sent as a wake prompt, and only when the recipient is `idle`.
- **No stranded messages.** `send_message` (insert, then read state) and `agentStop` (take, or set idle) both run under `BEGIN IMMEDIATE`. If the hook runs first, the sender sees `idle` and wakes the recipient. If the send runs first, the hook sees the message.
- **One wake per idle period.** `claim_wake` sets `wake_pending_at` in the same transaction that checks state and unread count. It's cleared by `userPromptSubmitted`, after `wake_cooldown_sec`, or when the prompt fails (for example `agent_blocked`), so the watcher can retry.
- **Approval dialogs are respected.** A `blocked` teammate is never prompted. Herdr's `agent prompt` also refuses blocked agents on its own.
- **At least once.** A message is marked read when it's handed to a hook response or `check_inbox`. If Copilot drops that response (it caps forced continuations at 8 in a row), the message counts as delivered but may go unseen.

## Why no MCP SDK

Hooks run on every tool call. A cold Python start plus SQLite takes about 50 ms, while importing
an SDK would cost more and add an install step. The MCP surface needed here (initialize,
tools/list, tools/call, ping) fits in about 100 lines.
