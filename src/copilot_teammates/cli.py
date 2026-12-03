"""``copilot-team``: inspect teams, tail messages, run the watcher, install hooks/MCP, clean up."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .adapters import AdapterError, detect_backend
from .config import ENV_ROLE, ENV_TEAM, LEAD_ROLE, Config, copilot_home, slugify
from .hooks import EVENTS
from .store import KIND_LABELS, Store
from .team import Identity, Team, TeamError, find_member_by_worktree, resolve_identity

HOOK_FILE_NAME = "copilot-teammates.json"
MCP_SERVER_NAME = "teammates"


def _team(store: Store, cfg: Config, team_id: str | None, role: str = "human") -> Team:
    if team_id:
        tid = slugify(team_id)
    else:
        me = resolve_identity(store, os.getcwd())
        assert me is not None
        tid = me.team_id
    if not store.get_team(tid):
        known = ", ".join(t["team_id"] for t in store.list_teams()) or "none"
        raise TeamError(f"unknown team {tid!r} (known: {known}); pass --team")
    return Team(store, cfg, Identity(tid, role, None, False))


def _ago(ts: float | None) -> str:
    if not ts:
        return "-"
    s = int(time.time() - ts)
    return f"{s}s" if s < 90 else f"{s // 60}m" if s < 5400 else f"{s // 3600}h"


def cmd_status(store: Store, cfg: Config, a) -> int:
    if a.watch is None:
        return _status_once(store, cfg, a)
    try:
        while True:
            sys.stdout.write("\033[H\033[2J")  # macOS has no `watch`; redraw in place
            print(time.strftime("%H:%M:%S"), "(Ctrl-C to stop)\n")
            _status_once(store, cfg, a)
            sys.stdout.flush()
            time.sleep(a.watch)
    except KeyboardInterrupt:
        return 0


def _status_once(store: Store, cfg: Config, a) -> int:
    teams = [store.get_team(slugify(a.team))] if a.team else store.list_teams()
    teams = [t for t in teams if t]
    if not teams:
        if a.team:
            print(f"Team {slugify(a.team)!r} doesn't exist yet; it appears when the lead first "
                  "uses a teammates tool.")
        else:
            print("No teams yet. Start one by asking a Copilot session to call spawn_teammate.")
        return 0
    for t in teams:
        team = Team(store, cfg, Identity(t["team_id"], "human", None, False), backend=t["backend"])
        data = team.list_teammates()
        if a.json:
            print(json.dumps(data, indent=2))
            continue
        print(f"team {t['team_id']}  backend={t['backend']}  repo={t['repo_root']}")
        if not data["teammates"]:
            print("  (no active members)")
        for r in data["teammates"]:
            m = store.get_member(t["team_id"], r["role"])
            print(f"  {r['role']:<14} {r['status']:<9} unread={r['unread']:<3} "
                  f"pane={r.get('pane_id') or '-':<8} {_ago(m.state_at if m else None):>4}  "
                  f"{r.get('branch') or ''}  {r.get('worktree') or ''}"
                  + "".join(f"  {k}={r[k]}" for k in ("agent", "model") if r.get(k)))
            if r.get("note"):
                print(f"  {'':<14} ^ {r['note']}")
        print()
    return 0


def _print_msg(m) -> None:
    ts = time.strftime("%H:%M:%S", time.localtime(m.created_at))
    status = f"read via {m.delivered_via}" if m.delivered_at else "UNREAD"
    tag = "*" if m.kind == "broadcast" else (f" ({KIND_LABELS[m.kind]})" if m.kind in KIND_LABELS else "")
    print(f"#{m.id} {ts} {m.from_role} -> {m.to_role}{tag} [{status}]")
    for line in m.body.splitlines() or [""]:
        print(f"    {line}")


def cmd_log(store: Store, cfg: Config, a) -> int:
    if a.follow and a.team and not store.get_team(slugify(a.team)):
        # Following a team that doesn't exist yet is the normal "open the log pane first" flow.
        tid = slugify(a.team)
        print(f"waiting for team {tid!r} (it appears when the lead first uses a teammates tool)...")
    else:
        tid = _team(store, cfg, a.team).me.team_id
    msgs = store.recent_messages(tid, a.n)
    for m in msgs:
        _print_msg(m)
    if not a.follow:
        return 0
    last = msgs[-1].id if msgs else 0
    try:
        while True:
            time.sleep(1)
            for m in store.messages_after(tid, last):
                _print_msg(m)
                last = m.id
    except KeyboardInterrupt:
        return 0


def _text(words: list[str], what: str) -> str:
    """Text from the command line, or from stdin when it's "-" or missing (heredocs)."""
    if words and words != ["-"]:
        return " ".join(words)
    if sys.stdin is None or sys.stdin.isatty():
        raise TeamError(f"no {what} given: pass it as arguments, or pass - and pipe it on stdin")
    return sys.stdin.read()


def _agent_call(tool: str, args: dict) -> int:
    """Run a team tool exactly as the MCP server would, as the calling Copilot session."""
    from .mcp_server import Server
    print(json.dumps(Server().call_tool(tool, args), indent=2))
    return 0


def _in_team_session(store: Store) -> bool:
    cwd = os.getcwd()
    return (resolve_identity(store, cwd, derive=False) is not None
            or find_member_by_worktree(store, cwd) is not None)


def cmd_spawn(store: Store, cfg: Config, a) -> int:
    return _agent_call("spawn_teammate", {
        "role": a.role, "task": _text(a.task, "task"), "branch": a.branch, "base": a.base,
        "agent": a.agent, "model": a.model, "resume": not a.fresh, "done_check": a.done_check})


def cmd_report_done(store: Store, cfg: Config, a) -> int:
    return _agent_call("report_done", {"summary": _text(a.summary, "summary")})


def cmd_broadcast(store: Store, cfg: Config, a) -> int:
    return _agent_call("broadcast_message", {"message": _text(a.message, "message")})


def cmd_check_inbox(store: Store, cfg: Config, a) -> int:
    return _agent_call("check_inbox", {})


def cmd_teammates(store: Store, cfg: Config, a) -> int:
    return _agent_call("list_teammates", {})


def cmd_send(store: Store, cfg: Config, a) -> int:
    text = _text(a.message, "message")
    if a.sender is None and a.team is None and _in_team_session(store):
        # Run from a teammate's or the lead's shell: send as that member.
        return _agent_call("send_message", {"to_role": a.to, "message": text})
    team = _team(store, cfg, a.team, role=a.sender or "human")
    print(json.dumps(team.send_message(a.to, text), indent=2))
    return 0


def cmd_inbox(store: Store, cfg: Config, a) -> int:
    team = _team(store, cfg, a.team)
    msgs = store.peek_unread(team.me.team_id, a.role)
    if not msgs:
        print(f"{a.role}: no unread messages")
    for m in msgs:
        _print_msg(m)
    return 0


def cmd_watch(store: Store, cfg: Config, a) -> int:
    print(f"watching all teams every {a.interval}s (Ctrl-C to stop)")
    try:
        while True:
            for t in store.list_teams():
                team = Team(store, cfg, Identity(t["team_id"], "watcher", None, False),
                            backend=t["backend"])
                try:
                    for role, _ in team.watch_once():
                        print(f"{time.strftime('%T')} woke {t['team_id']}/{role}")
                except (AdapterError, TeamError) as e:
                    print(f"{t['team_id']}: {e}", file=sys.stderr)
            time.sleep(a.interval)
    except KeyboardInterrupt:
        return 0


def cmd_shutdown(store: Store, cfg: Config, a) -> int:
    team = _team(store, cfg, a.team, role=LEAD_ROLE)
    print(json.dumps(team.shutdown_teammate(a.role, a.remove_worktree, a.force), indent=2))
    return 0


def cmd_cleanup(store: Store, cfg: Config, a) -> int:
    team = _team(store, cfg, a.team, role=LEAD_ROLE)
    res = team.cleanup_team(a.remove_worktrees, a.force)
    print(json.dumps(res, indent=2))
    return 1 if res["errors"] else 0


def cmd_backend(store: Store, cfg: Config, a) -> int:
    print(detect_backend(cfg.backend))
    return 0


def cmd_lead(store: Store, cfg: Config, a) -> int:
    """Start the lead Copilot session with an explicit team id."""
    me = resolve_identity(store, os.getcwd())
    assert me is not None
    team_id = slugify(a.team) if a.team else me.team_id
    env = dict(os.environ, **{ENV_TEAM: team_id, ENV_ROLE: LEAD_ROLE})
    args = [cfg.copilot_command, *cfg.lead_copilot_args, *a.copilot_args]
    exe = shutil.which(cfg.copilot_command)
    if not exe:
        print(f"{cfg.copilot_command!r} not found on PATH", file=sys.stderr)
        return 127
    print(f"team {team_id}: launching {' '.join(map(shlex.quote, args))}", file=sys.stderr)
    if not (cfg.cli and cfg.watcher):
        os.execvpe(exe, args, env)
        return 0  # unreachable
    # Without the MCP server there's no watcher thread in the lead, so run it here.
    stop = threading.Event()
    threading.Thread(target=_watch_team, args=(cfg, team_id, stop), daemon=True).start()
    proc = subprocess.Popen([exe, *args[1:]], env=env)
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C belongs to Copilot
    try:
        return proc.wait()
    finally:
        signal.signal(signal.SIGINT, previous)
        stop.set()


def _watch_team(cfg: Config, team_id: str, stop: threading.Event) -> None:
    while not stop.wait(cfg.watcher_interval_sec):
        store = Store()
        try:
            t = store.get_team(team_id)
            if t:
                Team(store, cfg, Identity(team_id, "watcher", None, False),
                     backend=t["backend"]).watch_once()
        except Exception:
            pass  # never disturb the lead's terminal; the next tick retries
        finally:
            store.close()


def _source_path() -> str | None:
    """Directory to put on PYTHONPATH when running from a source checkout (not pip-installed)."""
    import copilot_teammates
    parent = Path(copilot_teammates.__file__).resolve().parent.parent
    return None if parent.name in ("site-packages", "dist-packages") else str(parent)


def hook_config() -> dict:
    py = shlex.quote(sys.executable)
    src = _source_path()
    prefix = f"PYTHONPATH={shlex.quote(src)} " if src else ""
    entries = {}
    for ev in EVENTS:
        entry = {"type": "command", "bash": f"{prefix}{py} -m copilot_teammates.hooks {ev}",
                 "timeoutSec": 15}
        if ev == "notification":
            entry["matcher"] = "permission_prompt|elicitation_dialog|agent_idle"
        entries[ev] = [entry]
    return {"version": 1, "hooks": entries}


def mcp_entry() -> dict:
    src = _source_path()
    return {"type": "local", "command": sys.executable,
            "args": ["-m", "copilot_teammates.mcp_server"],
            "env": {"PYTHONPATH": src} if src else {}, "tools": ["*"]}


def _write_json(path: Path, data: dict, dry: bool) -> None:
    text = json.dumps(data, indent=2) + "\n"
    if dry:
        print(f"--- {path}\n{text}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    path.write_text(text)
    print(f"wrote {path}")


def cmd_install(store: Store, cfg: Config, a) -> int:
    if a.cli:
        return _install_cli(a)
    if a.project:
        root = Path(a.project).resolve()
        hooks_path = root / ".github" / "hooks" / HOOK_FILE_NAME
        mcp_path = root / ".mcp.json"
    else:
        hooks_path = copilot_home() / "hooks" / HOOK_FILE_NAME
        mcp_path = copilot_home() / "mcp-config.json"
    _write_json(hooks_path, hook_config(), a.dry_run)
    mcp: dict = {}
    if mcp_path.exists():
        mcp = json.loads(mcp_path.read_text() or "{}")
    mcp.setdefault("mcpServers", {})[MCP_SERVER_NAME] = mcp_entry()
    _write_json(mcp_path, mcp, a.dry_run)
    cfg_path = copilot_home() / "teammates.json"
    if not cfg_path.exists() and not a.dry_run and not a.project:
        _write_json(cfg_path, {"backend": "auto", "copilot_args": []}, False)
    if not a.dry_run:
        print("\nRestart Copilot CLI sessions to pick up the hooks and MCP server.")
        if a.project:
            print("Project hooks and .mcp.json only load in trusted folders.")
    return 0


def _install_cli(a) -> int:
    """Hooks only, and agents use `copilot-team` commands instead of the MCP server."""
    if a.project:
        print("--cli writes your user config (~/.copilot); it can't be combined with --project",
              file=sys.stderr)
        return 2
    _write_json(copilot_home() / "hooks" / HOOK_FILE_NAME, hook_config(), a.dry_run)
    cfg_path = copilot_home() / "teammates.json"
    data: dict = {"backend": "auto", "copilot_args": []}
    if cfg_path.exists():
        data = json.loads(cfg_path.read_text() or "{}")
    data["interface"] = "cli"
    _write_json(cfg_path, data, a.dry_run)
    mcp_path = copilot_home() / "mcp-config.json"
    if mcp_path.exists():
        mcp = json.loads(mcp_path.read_text() or "{}")
        if mcp.get("mcpServers", {}).pop(MCP_SERVER_NAME, None) is not None:
            _write_json(mcp_path, mcp, a.dry_run)
    if not a.dry_run:
        print("\nCLI mode: agents run `copilot-team` through their shell tool, so it must be on the\n"
              "PATH Copilot sees. Allow it without prompts with --allow-tool='shell(copilot-team:*)'\n"
              "(or --allow-all-tools). Restart Copilot CLI sessions to pick up the hooks.")
        if not shutil.which("copilot-team"):
            print("warning: copilot-team is not on your PATH", file=sys.stderr)
    return 0


def cmd_uninstall(store: Store, cfg: Config, a) -> int:
    root = Path(a.project).resolve() if a.project else None
    hooks_path = (root / ".github" / "hooks" if root else copilot_home() / "hooks") / HOOK_FILE_NAME
    mcp_path = root / ".mcp.json" if root else copilot_home() / "mcp-config.json"
    if hooks_path.exists():
        hooks_path.unlink()
        print(f"removed {hooks_path}")
    if mcp_path.exists():
        mcp = json.loads(mcp_path.read_text() or "{}")
        if mcp.get("mcpServers", {}).pop(MCP_SERVER_NAME, None) is not None:
            _write_json(mcp_path, mcp, False)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="copilot-team", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("status", help="show teams and teammate status")
    s.add_argument("--team")
    s.add_argument("--json", action="store_true")
    s.add_argument("-w", "--watch", nargs="?", type=float, const=2.0, default=None, metavar="SEC",
                   help="refresh every SEC seconds (default 2)")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("log", help="show (and optionally follow) team messages")
    s.add_argument("--team")
    s.add_argument("-n", type=int, default=30)
    s.add_argument("-f", "--follow", action="store_true")
    s.set_defaults(fn=cmd_log)

    s = sub.add_parser("send", help="send a message to a teammate (as yourself inside a team "
                                    "session, otherwise as \"human\"); - reads stdin")
    s.add_argument("to")
    s.add_argument("message", nargs="*")
    s.add_argument("--team")
    s.add_argument("--from", dest="sender", default=None)
    s.set_defaults(fn=cmd_send, text_field="message")

    # Agent-facing equivalents of the MCP tools (interface "cli"). TEXT of "-" reads stdin.
    s = sub.add_parser("spawn", help="start a teammate (like spawn_teammate); task text or -")
    s.add_argument("role")
    s.add_argument("task", nargs="*")
    s.add_argument("--branch")
    s.add_argument("--base")
    s.add_argument("--agent")
    s.add_argument("--model")
    s.add_argument("--done-check", dest="done_check")
    s.add_argument("--fresh", action="store_true", help="don't resume the previous conversation")
    s.set_defaults(fn=cmd_spawn, text_field="task")

    s = sub.add_parser("report-done", help="teammates: run the completion check and report to the lead")
    s.add_argument("summary", nargs="*")
    s.set_defaults(fn=cmd_report_done, text_field="summary")

    s = sub.add_parser("broadcast", help="message every other teammate")
    s.add_argument("message", nargs="*")
    s.set_defaults(fn=cmd_broadcast, text_field="message")

    s = sub.add_parser("check-inbox", help="read your unread messages and mark them read")
    s.set_defaults(fn=cmd_check_inbox)

    s = sub.add_parser("teammates", help="list your team as JSON (like list_teammates)")
    s.set_defaults(fn=cmd_teammates)

    s = sub.add_parser("inbox", help="peek at a teammate's unread messages (does not mark read)")
    s.add_argument("role")
    s.add_argument("--team")
    s.set_defaults(fn=cmd_inbox)

    s = sub.add_parser("watch", help="wake idle teammates with unread mail (all teams)")
    s.add_argument("--interval", type=float, default=3.0)
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("shutdown", help="close a teammate's pane")
    s.add_argument("role")
    s.add_argument("--team")
    s.add_argument("--remove-worktree", action="store_true")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_shutdown)

    s = sub.add_parser("cleanup", help="shut down all teammates of a team")
    s.add_argument("--team")
    s.add_argument("--remove-worktrees", action="store_true", default=None)
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_cleanup)

    s = sub.add_parser("lead", help="launch the lead copilot session for a team")
    s.add_argument("--team")
    s.add_argument("copilot_args", nargs=argparse.REMAINDER)
    s.set_defaults(fn=cmd_lead)

    s = sub.add_parser("backend", help="print the detected multiplexer backend")
    s.set_defaults(fn=cmd_backend)

    for name, fn, helptext in (("install", cmd_install, "install Copilot hooks + MCP server config"),
                               ("uninstall", cmd_uninstall, "remove hooks + MCP server config")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("--project", metavar="DIR",
                       help="write .github/hooks + .mcp.json in DIR instead of ~/.copilot")
        if name == "install":
            s.add_argument("--dry-run", action="store_true")
            s.add_argument("--cli", action="store_true",
                           help="no MCP server: install hooks and set interface=cli")
        s.set_defaults(fn=fn)
    return p


def _parse(parser: argparse.ArgumentParser, argv: list[str] | None) -> argparse.Namespace:
    """parse_args, except that text after an option (`spawn dev --done-check X -`) joins the
    command's text argument. Python < 3.12 argparse leaves it unparsed."""
    a, extra = parser.parse_known_args(argv)
    field = getattr(a, "text_field", None)
    if extra and field and not any(x.startswith("-") and x != "-" for x in extra):
        getattr(a, field).extend(extra)
    elif extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    return a


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 10):
        print("copilot-team requires Python 3.10+", file=sys.stderr)
        return 1
    a = _parse(build_parser(), argv)
    if getattr(a, "copilot_args", None) and a.copilot_args[:1] == ["--"]:
        a.copilot_args = a.copilot_args[1:]
    store = Store()
    try:
        return a.fn(store, Config.load(), a)
    except (TeamError, AdapterError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
