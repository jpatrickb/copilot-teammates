"""``copilot-team``: inspect teams, tail messages, run the watcher, install hooks/MCP, clean up."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
import time
from pathlib import Path

from .adapters import AdapterError, detect_backend
from .config import ENV_ROLE, ENV_TEAM, LEAD_ROLE, Config, copilot_home, slugify
from .hooks import EVENTS
from .store import KIND_LABELS, Store
from .team import Identity, Team, TeamError, resolve_identity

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


def cmd_send(store: Store, cfg: Config, a) -> int:
    team = _team(store, cfg, a.team, role=a.sender)
    print(json.dumps(team.send_message(a.to, " ".join(a.message)), indent=2))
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
    os.execvpe(exe, args, env)
    return 0  # unreachable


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

    s = sub.add_parser("send", help="send a message to a teammate as a human")
    s.add_argument("to")
    s.add_argument("message", nargs="+")
    s.add_argument("--team")
    s.add_argument("--from", dest="sender", default="human")
    s.set_defaults(fn=cmd_send)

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
        s.set_defaults(fn=fn)
    return p


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 10):
        print("copilot-team requires Python 3.10+", file=sys.stderr)
        return 1
    a = build_parser().parse_args(argv)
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
