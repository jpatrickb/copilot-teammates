"""Team orchestration: spawning, messaging, wake-ups and teardown."""

from __future__ import annotations

import os
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping

from . import worktree as wt
from .adapters import AdapterError, detect_backend, get_adapter
from .completion import COMMITS_CHECK, run_done_check, short_head
from .config import (ENV_BACKEND, ENV_HOME, ENV_INTERFACE, ENV_ROLE, ENV_TEAM, LEAD_ROLE, Config,
                     slugify)
from .store import KIND_LABELS, Member, Store


STATUS_NOTES = {
    "blocked": "Waiting on a permission/trust prompt in its pane that only the human can answer. "
               "Messages can't unblock it; tell the human once and carry on.",
    "starting": "Copilot is still launching (normal for ~30s).",
    "exited": "Pane is gone; respawn with spawn_teammate (the worktree is reused).",
}


class TeamError(RuntimeError):
    pass


@dataclass
class Identity:
    team_id: str
    role: str
    pane_id: str | None
    from_env: bool


def caller_pane_id(env: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    return env.get("HERDR_PANE_ID") or (env.get("TMUX_PANE") if env.get("TMUX") else None)


def resolve_identity(store: Store, cwd: str, env: Mapping[str, str] | None = None,
                     derive: bool = True) -> Identity | None:
    """Who is calling? Env vars (set on teammate panes) win, then the pane registry, then
    (for an un-registered lead session) the repository name."""
    env = os.environ if env is None else env
    pane = caller_pane_id(env)
    team, role = env.get(ENV_TEAM), env.get(ENV_ROLE)
    if team:
        return Identity(team, role or LEAD_ROLE, pane, True)
    # tmux inside Herdr (or vice versa) exposes both pane ids; either may be registered.
    for candidate in dict.fromkeys(p for p in (env.get("HERDR_PANE_ID"), env.get("TMUX_PANE")) if p):
        m = store.find_member_by_pane(candidate)
        if m:
            return Identity(m.team_id, m.role, candidate, False)
    if not derive:
        return None
    m = find_member_by_worktree(store, cwd)
    if m:
        return Identity(m.team_id, m.role, pane, False)
    try:
        name = wt.repo_root(cwd).name
    except wt.GitError:
        name = Path(cwd).name
    return Identity(slugify(name), LEAD_ROLE, pane, False)


def find_member_by_worktree(store: Store, cwd: str) -> Member | None:
    """The active teammate whose worktree contains ``cwd`` (a CLI call from a teammate's shell
    whose environment lost the team variables)."""
    try:
        here = Path(cwd).resolve()
    except OSError:
        return None
    for t in store.list_teams():
        for m in store.list_members(t["team_id"]):
            if m.role == LEAD_ROLE or not m.worktree:
                continue
            home = Path(m.worktree).resolve()
            if here == home or home in here.parents:
                return m
    return None


LEAD_BRIEF = """You are the lead of Copilot team "{team_id}". You work for the human, who sets the goals and has the final say.

Your job:
- Turn the human's goals into well-scoped, self-contained tasks and hand them to teammates with spawn_teammate. When a task has an objective finish line, pass it as done_check (a shell command run in the teammate's worktree, exit 0 = done, e.g. "pytest -q tests/test_orders.py"); otherwise the default check requires committed work. Keep every teammate supplied with work: when one reports done, review its branch, merge or send follow-ups, and give it the next task if there is one.
- Only treat a task as done when a verified report arrives (a message marked "(verified report)", kind "report"): the teammate called report_done and its completion check passed. A plain message saying "done" is not a verified result.
- An "(idle notice)" (kind "idle_notice") means a teammate ended its turn without a verified report or any message to you; it includes its last words. Follow up once: answer its question, unblock it, or re-scope the task. Don't ignore it, and don't treat it as done.
- Finished teammates stay alive and idle, ready for follow-up work (they cost nothing while idle). Only call shutdown_teammate or cleanup_team when the human asks you to, or when the human has confirmed the project is wrapped up.
- Own the high-level picture: architecture, interfaces between teammates, sequencing and merging. Bring the human decisions and trade-offs, not minutiae, and report progress concisely at milestones.
- Coordinate rather than implement. Do small glue work yourself only when delegating would be slower.

Team etiquette:
- Don't poll or nag. Teammate reports arrive in your context automatically. Avoid calling list_teammates in a loop or sending "status?" messages; that wastes their turns.
- Status "blocked" means the teammate's terminal is showing a permission or folder-trust prompt that only the human can answer. A message cannot unblock it. Never answer prompts or send keystrokes to other panes yourself. Tell the human once, briefly (role + pane), and carry on with other work.
- "starting" is normal for the first ~30s after spawning.
- Each teammate works on its own branch in its own worktree, so one teammate's files are invisible to another until you merge. When tasks depend on each other, define the shared contract (file names, formats, function signatures) in both task descriptions up front, or sequence them."""


CLI_GUIDE = """How to use the team tools in this session: they are commands of the `copilot-team` CLI, not MCP tools. Wherever these instructions name a team tool, run the matching command with your shell tool. Each prints JSON on success; a non-zero exit means it failed, and the error says why.
- spawn_teammate(role, task, ...):  copilot-team spawn ROLE [--done-check CMD] [--branch B] [--base REF] [--agent A] [--model M] [--fresh] - <<'EOF'
  <complete task text>
  EOF
- report_done(summary):  copilot-team report-done - <<'EOF'
  <summary>
  EOF
- send_message(to_role, message):  copilot-team send TO_ROLE - <<'EOF' ... EOF   (one-liners: copilot-team send lead "short question?")
- broadcast_message(message):  copilot-team broadcast - <<'EOF' ... EOF
- check_inbox():  copilot-team check-inbox
- list_teammates():  copilot-team teammates
- shutdown_teammate(role, ...):  copilot-team shutdown ROLE [--remove-worktree] [--force]
- cleanup_team(...):  copilot-team cleanup [--remove-worktrees] [--force]
Pass multi-line text, or text containing quotes, through a quoted heredoc (<<'EOF') with "-" as the text argument, so the shell leaves it untouched."""


def lead_brief(cfg: Config, team_id: str) -> str:
    brief = (cfg.lead_instructions or LEAD_BRIEF).replace("{team_id}", team_id)
    return f"{brief}\n\n{CLI_GUIDE}" if cfg.cli else brief


def describe_done_check(check: str | None) -> str:
    if not check or check.strip() == COMMITS_CHECK:
        return ("your worktree must be clean (everything committed) and your branch must have "
                "at least one new commit")
    return f"`{check.strip()}` must exit 0 when run in your worktree"


def render_bootstrap(*, team_id: str, role: str, lead: str, task: str, worktree: str,
                     branch: str, base: str, extra: str | None = None,
                     done_check: str | None = None, cli: bool = False) -> str:
    extra_block = f"\nAdditional instructions:\n{extra}\n" if extra else ""
    tools_heading = "Team tools:" if cli else 'Team tools (MCP server "teammates"):'
    cli_block = f"\n{CLI_GUIDE}\n" if cli else ""
    return f"""You are the "{role}" teammate on Copilot team "{team_id}". The team lead is "{lead}".

Workspace: you are working in an isolated git worktree at {worktree} on branch `{branch}` (created from `{base}`). Only modify files inside this worktree. Commit your work to `{branch}` as you go.

Your task:
{task}

{tools_heading}
- report_done(summary): declare your task finished. It runs your completion check ({describe_done_check(done_check)}) and, only if it passes, delivers your summary to "{lead}" as a verified report.
- send_message(to_role, message): message one teammate. Messages are queued and never interrupt anyone mid-turn.
- broadcast_message(message): message every teammate.
- check_inbox(): read and acknowledge your queued messages.
- list_teammates(): see roles, branches, worktrees and busy/idle/blocked status.
{cli_block}
Protocol:
- Teammate messages may also arrive automatically at tool boundaries or when you finish a turn. Treat them as input from your team and act on them.
- Escalate questions and decisions to "{lead}", not to the human. Ask teammates directly only for facts they own (interfaces, file formats).
- Other teammates' work lives on their own branches and is not visible in your worktree until the lead merges it. Don't wait for it; agree on the interface and use a stub or fixture if needed.
- Stay inside your worktree, and never push or touch other branches.
- When you finish, commit your work and call report_done(summary) with a concise summary (what changed, how you verified it, open questions). If the check fails, fix the problem and call report_done again; your task is not done until it passes. Once it passes, end your turn; you will be woken when new messages arrive.
- Use send_message to "{lead}" only for questions, decisions and coordination, never to announce that you are done. If you stop without a verified report, the lead is told you went idle without reporting.
{extra_block}
Start now."""


def render_resume(task: str, done_check: str | None = None, cli: bool = False) -> str:
    text = (f"You have been restarted by the lead. New instructions:\n{task}\n\n"
            f"When finished, call report_done(summary); it is accepted only if "
            f"{describe_done_check(done_check)}.")
    return f"{text}\n\n{CLI_GUIDE}" if cli else text


class Team:
    def __init__(self, store: Store, cfg: Config, me: Identity, backend: str | None = None):
        self.store = store
        self.cfg = cfg
        self.me = me
        team = store.get_team(me.team_id)
        self.backend = backend or (team or {}).get("backend") or detect_backend(cfg.backend)

    # ---- registration ------------------------------------------------------------------

    def ensure_self(self, cwd: str) -> Member:
        try:
            root = str(wt.repo_root(cwd))
        except wt.GitError:
            root = None
        self.store.ensure_team(self.me.team_id, root, self.backend)
        existing = self.store.get_member(self.me.team_id, self.me.role)
        try:
            pane = get_adapter(self.backend).current_pane_id() or self.me.pane_id
        except AdapterError:
            pane = self.me.pane_id
        fields: dict = {"pane_id": pane, "backend": self.backend}
        if existing is None or not existing.active:
            fields["state"] = "busy"  # it is calling us, so it is mid-turn
            if self.me.role == LEAD_ROLE:
                fields["worktree"] = cwd
        return self.store.upsert_member(self.me.team_id, self.me.role, **fields)

    def _member(self, role: str, active: bool = True) -> Member:
        m = self.store.get_member(self.me.team_id, role)
        if m is None or (active and not m.active):
            roles = ", ".join(x.role for x in self.store.list_members(self.me.team_id)) or "none"
            raise TeamError(f"no active teammate {role!r} in team {self.me.team_id} (active: {roles})")
        return m

    def _adapter_for(self, m: Member):
        return get_adapter(m.backend or self.backend)

    def owns_pane(self, m: Member) -> bool:
        """Is ``m.pane_id`` still this teammate's pane? Multiplexers reuse ids (Herdr after a
        restart, tmux across servers), so a live pane whose cwd is outside the teammate's
        worktree belongs to someone else and must never be prompted or closed."""
        if not m.pane_id:
            return False
        adapter = self._adapter_for(m)
        try:
            if not adapter.pane_exists(m.pane_id):
                return False
            cwd = adapter.pane_cwd(m.pane_id)
        except AdapterError:
            return False
        if m.role == LEAD_ROLE or not m.worktree or not cwd:
            return True
        here, home = Path(cwd).resolve(), Path(m.worktree).resolve()
        return here == home or home in here.parents

    # ---- spawn -------------------------------------------------------------------------

    def spawn_teammate(self, role: str, task: str, branch: str | None = None,
                       base: str | None = None, cwd: str | None = None,
                       agent: str | None = None, model: str | None = None,
                       resume: bool = True, done_check: str | None = None) -> dict:
        cwd = cwd or os.getcwd()
        done_check = (done_check or "").strip() or None
        role = slugify(role)
        if role == LEAD_ROLE:
            raise TeamError(f"{LEAD_ROLE!r} is reserved for the team lead")
        self.ensure_self(cwd)
        existing = self.store.get_member(self.me.team_id, role)
        if existing and existing.active and self.owns_pane(existing):
            raise TeamError(f"teammate {role!r} is already running in pane {existing.pane_id}")

        root = wt.repo_root(cwd)
        branch = branch or self.cfg.branch_template.format(team=self.me.team_id, role=role)
        base = base or wt.current_branch(cwd)
        path = wt.teammate_worktree_path(root, self.me.team_id, role)
        wt.exclude_worktrees_dir(root)
        moved = self._migrate_worktree(root, existing, branch, path)
        path, created = wt.ensure_worktree(root, path, branch, base)

        role_cfg = self.cfg.role_config(role)
        agent = agent or role_cfg.get("agent") or None
        model = model or role_cfg.get("model") or self.cfg.default_model or None
        extra_args = [str(x) for x in role_cfg.get("copilot_args") or []]

        # Resume the previous conversation only if it ran in this same worktree on the same
        # branch and its pane is gone (an owned, active pane has already been refused above).
        session_id = existing.session_id if existing else None
        resumed = bool(resume and existing and session_id and existing.branch == branch
                       and (moved or existing.worktree == str(path))
                       and not self.owns_pane(existing))

        mdir = self.store.member_dir(self.me.team_id, role)
        if resumed:
            prompt = mdir / "resume.md"
            prompt.write_text(render_resume(task, done_check=done_check or self.cfg.done_check,
                                            cli=self.cfg.cli))
        else:
            prompt = mdir / "bootstrap.md"
            prompt.write_text(render_bootstrap(
                team_id=self.me.team_id, role=role, lead=self.me.role, task=task,
                worktree=str(path), branch=branch, base=base,
                extra=self.cfg.teammate_instructions,
                done_check=done_check or self.cfg.done_check, cli=self.cfg.cli,
            ))
            if session_id:
                # Fresh start: forget the old conversation before the new pane's sessionStart
                # hook records the new id.
                self.store.set_member_fields(self.me.team_id, role, session_id=None)
        launch = mdir / "launch.sh"
        launch.write_text(self._launch_script(
            role, path, prompt, agent=agent, model=model, extra_args=extra_args,
            resume_id=session_id if resumed else None,
        ))
        launch.chmod(0o755)

        adapter = get_adapter(self.backend)
        target, direction = self._placement(adapter)
        label = f"{self.me.team_id}:{role}"
        try:
            pane_id = adapter.spawn_pane(str(path), f"sh {shlex.quote(str(launch))}", label,
                                         target_pane=target, direction=direction)
        except AdapterError as e:
            raise TeamError(f"failed to open a {self.backend} pane: {e}") from e

        self.store.upsert_member(
            self.me.team_id, role, pane_id=pane_id, backend=self.backend,
            worktree=str(path), branch=branch, task=task, state="starting",
        )
        # done_check is set per task, so a respawn without one falls back to the config default.
        self.store.set_member_fields(self.me.team_id, role, agent=agent, model=model,
                                     done_check=done_check, base=base,
                                     reported_at=None, turn_started_at=None)
        self.store.log_event(self.me.team_id, "spawn", role=role, pane_id=pane_id,
                             worktree=str(path), branch=branch, by=self.me.role,
                             agent=agent, model=model, resumed=resumed, done_check=done_check)
        out = {"role": role, "pane_id": pane_id, "backend": self.backend,
               "worktree": str(path), "worktree_created": created, "branch": branch,
               "base": base, "resumed": resumed, "done_check": done_check or self.cfg.done_check}
        if agent:
            out["agent"] = agent
        if model:
            out["model"] = model
        return out

    @staticmethod
    def _migrate_worktree(root: Path, existing: Member | None, branch: str, path: Path) -> bool:
        """Move a teammate's worktree from an older layout into .worktrees/ (same branch)."""
        if not existing or not existing.worktree or existing.branch != branch:
            return False
        old = Path(existing.worktree).resolve()
        if old == path.resolve() or not old.is_dir() or path.exists():
            return False
        if wt.list_worktrees(root).get(old) != branch:
            return False
        wt.move_worktree(root, old, path)
        return True

    def _placement(self, adapter) -> tuple[str | None, str]:
        """First teammate goes beside the lead; later ones stack under the newest teammate,
        which avoids repeatedly halving the same column."""
        for m in reversed(self.store.list_members(self.me.team_id)):
            if m.role != LEAD_ROLE and m.backend == adapter.name and self.owns_pane(m):
                return m.pane_id, "down"
        return adapter.current_pane_id(), self.cfg.split_direction

    def _launch_script(self, role: str, path: Path, prompt: Path, *, agent: str | None = None,
                       model: str | None = None, extra_args: list[str] | None = None,
                       resume_id: str | None = None) -> str:
        env = {ENV_TEAM: self.me.team_id, ENV_ROLE: role, ENV_BACKEND: self.backend}
        if os.environ.get(ENV_HOME):
            env[ENV_HOME] = os.environ[ENV_HOME]
        if os.environ.get(ENV_INTERFACE):
            env[ENV_INTERFACE] = os.environ[ENV_INTERFACE]
        if os.environ.get("COPILOT_HOME"):
            env["COPILOT_HOME"] = os.environ["COPILOT_HOME"]
        exports = "\n".join(f"export {k}={shlex.quote(v)}" for k, v in env.items())
        argv = [self.cfg.copilot_command, *self.cfg.copilot_args, *(extra_args or [])]
        if agent:
            argv += ["--agent", agent]
        if model:
            argv += ["--model", model]
        if resume_id:
            argv += ["--resume", resume_id]
        cmd = " ".join(shlex.quote(x) for x in argv)
        return (
            "#!/bin/sh\n# Generated by copilot-teammates\n"
            f"{exports}\ncd {shlex.quote(str(path))} || exit 1\n"
            f'exec {cmd} -i "$(cat {shlex.quote(str(prompt))})"\n'
        )

    # ---- messaging ---------------------------------------------------------------------

    def send_message(self, to_role: str, body: str) -> dict:
        if not body.strip():
            raise TeamError("message is empty")
        to_role = to_role.strip().lower()
        if to_role == self.me.role:
            raise TeamError("cannot send a message to yourself")
        self._member(to_role)
        res = self.store.send_message(self.me.team_id, self.me.role, to_role, body)
        woke = self.maybe_wake(to_role)
        return {"message_id": res.message_id, "to": to_role, "delivery": self._delivery(woke)}

    def broadcast(self, body: str) -> dict:
        if not body.strip():
            raise TeamError("message is empty")
        out = []
        for m in self.store.list_members(self.me.team_id):
            if m.role == self.me.role:
                continue
            res = self.store.send_message(self.me.team_id, self.me.role, m.role, body, kind="broadcast")
            out.append({"to": m.role, "message_id": res.message_id,
                        "delivery": self._delivery(self.maybe_wake(m.role))})
        if not out:
            raise TeamError("no other active teammates to broadcast to")
        return {"sent": out}

    def report_done(self, summary: str) -> dict:
        """Teammate-only: run the completion check in the caller's worktree and, only if it
        passes, deliver ``summary`` to the lead as a verified report (kind "report")."""
        if self.me.role == LEAD_ROLE:
            raise TeamError("report_done is for teammates; the lead has no one to report to")
        if not summary.strip():
            raise TeamError("summary is empty: describe what you changed and how you verified it")
        m = self._member(self.me.role)
        if not m.worktree or not Path(m.worktree).is_dir():
            raise TeamError(f"no worktree recorded for {m.role!r}; cannot run the completion check")
        check = m.done_check or self.cfg.done_check
        res = run_done_check(m.worktree, check, m.base, self.cfg.done_check_timeout_sec)
        head = short_head(m.worktree)
        self.store.log_event(self.me.team_id, "report_done", role=m.role, passed=res.passed,
                             check=res.name, exit_code=res.exit_code, commit=head,
                             output=res.tail(500))
        if not res.passed:
            code = "timed out" if res.exit_code is None else f"exit code {res.exit_code}"
            raise TeamError(
                f"Completion check failed: {res.name} ({code}). Your report was NOT sent.\n"
                f"Output (tail):\n{res.output or '(no output)'}\n\n"
                "Fix this and call report_done again."
            )
        body = (
            f"{summary.strip()}\n\n"
            f"Branch: {m.branch or '?'} @ {head or '?'}\n"
            f"Completion check passed: {res.name}"
        )
        if res.output:
            body += f"\n{res.tail(500)}"
        sent = self.store.send_message(self.me.team_id, m.role, LEAD_ROLE, body, kind="report")
        self.store.set_member_fields(self.me.team_id, m.role, reported_at=time.time())
        try:
            woke = self.maybe_wake(LEAD_ROLE)
        except (TeamError, AdapterError) as e:
            woke = f"error: {e}"
        return {
            "status": "reported", "check": res.name, "commit": head, "branch": m.branch,
            "message_id": sent.message_id, "lead_delivery": self._delivery(woke),
            "next": "Your verified report was delivered to the lead. End your turn now; "
                    "you will be woken if there is follow-up work.",
        }

    @staticmethod
    def _delivery(woke: str) -> str:
        return {
            "woken": "teammate was idle; sent a wake-up prompt",
            "queued": "queued; delivered at the teammate's next tool call or turn end",
            "blocked": "queued; teammate is waiting on an approval dialog",
        }.get(woke, f"queued ({woke})")

    def check_inbox(self) -> dict:
        msgs, _ = self.store.take_unread(self.me.team_id, self.me.role, via="check_inbox")
        return {"count": len(msgs), "messages": [
            {"id": m.id, "from": m.from_role, "kind": m.kind,
             **({"label": KIND_LABELS[m.kind]} if m.kind in KIND_LABELS else {}),
             "body": m.body,
             "sent_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m.created_at))}
            for m in msgs
        ]}

    def effective_state(self, m: Member) -> str:
        if m.active and m.pane_id:
            try:
                live = self._adapter_for(m).get_state(m.pane_id)
            except AdapterError:
                live = None
            if live:
                return live
        return m.state

    def maybe_wake(self, role: str) -> str:
        """Send one wake prompt if ``role`` is idle with unread mail. Returns
        'woken' | 'queued' | 'blocked' | 'error: ...'."""
        m = self._member(role)
        if not m.pane_id or not self.owns_pane(m):
            return "queued"
        adapter = self._adapter_for(m)
        try:
            live = adapter.get_state(m.pane_id)
        except AdapterError:
            live = None
        state = live or m.state
        if state == "blocked":
            return "blocked"
        count = self.store.claim_wake(self.me.team_id, role, self.cfg.wake_cooldown_sec,
                                      state_override=live)
        if not count:
            return "queued"
        result = adapter.send_prompt(m.pane_id, self.cfg.wake_text(count, role))
        self.store.log_event(self.me.team_id, "wake", role=role, status=result.status,
                             detail=result.detail)
        if not result.ok:
            self.store.release_wake(self.me.team_id, role)
            return "blocked" if result.status == "blocked" else f"error: {result.detail}"
        return "woken"

    def watch_once(self) -> list[tuple[str, str]]:
        woken = []
        for m in self.store.list_members(self.me.team_id):
            if self.store.unread_count(self.me.team_id, m.role):
                status = self.maybe_wake(m.role)
                if status == "woken":
                    woken.append((m.role, status))
        return woken

    # ---- inspection --------------------------------------------------------------------

    def list_teammates(self) -> dict:
        rows = []
        for m in self.store.list_members(self.me.team_id):
            alive = self.owns_pane(m) if m.pane_id else None
            status = self.effective_state(m) if alive is not False else "exited"
            rows.append({
                "role": m.role, "you": m.role == self.me.role,
                "status": status,
                "note": STATUS_NOTES.get(status),
                "unread": self.store.unread_count(self.me.team_id, m.role),
                "pane_id": m.pane_id, "backend": m.backend, "branch": m.branch,
                "worktree": m.worktree, "agent": m.agent, "model": m.model,
                "task": (m.task or "")[:200] or None,
            })
        return {"team_id": self.me.team_id, "you": self.me.role,
                "teammates": [{k: v for k, v in r.items() if v is not None} for r in rows]}

    # ---- teardown ----------------------------------------------------------------------

    def shutdown_teammate(self, role: str, remove_worktree: bool = False,
                          force: bool = False) -> dict:
        role = role.strip().lower()
        if role == LEAD_ROLE:
            raise TeamError("refusing to shut down the team lead; use cleanup_team")
        m = self._member(role)
        closed = False
        if m.pane_id and self.owns_pane(m):
            try:
                self._adapter_for(m).close_pane(m.pane_id)
                closed = True
            except AdapterError as e:
                raise TeamError(f"could not close pane {m.pane_id}: {e}") from e
        self.store.deactivate_member(self.me.team_id, role)
        removed = False
        if remove_worktree and m.worktree:
            team = self.store.get_team(self.me.team_id) or {}
            root = Path(team.get("repo_root") or m.worktree)
            try:
                wt.remove_worktree(root, Path(m.worktree), force=force)
                removed = True
            except wt.GitError as e:
                raise TeamError(f"pane closed, but worktree kept: {e} (retry with force)") from e
        self.store.log_event(self.me.team_id, "shutdown", role=role, by=self.me.role,
                             removed_worktree=removed)
        return {"role": role, "pane_closed": closed, "worktree_removed": removed,
                "worktree": m.worktree, "branch": m.branch}

    def cleanup_team(self, remove_worktrees: bool | None = None, force: bool = False) -> dict:
        if remove_worktrees is None:
            remove_worktrees = self.cfg.remove_worktrees_on_cleanup
        results, errors = [], []
        for m in self.store.list_members(self.me.team_id):
            if m.role == LEAD_ROLE:
                continue
            try:
                results.append(self.shutdown_teammate(m.role, remove_worktrees, force))
            except TeamError as e:
                errors.append({"role": m.role, "error": str(e)})
        if not errors:
            lead = self.store.get_member(self.me.team_id, LEAD_ROLE)
            if lead and lead.active:
                self.store.deactivate_member(self.me.team_id, LEAD_ROLE)
        return {"team_id": self.me.team_id, "shutdown": results, "errors": errors}
