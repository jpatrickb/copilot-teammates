"""Stdio MCP server exposing the teammate tools. Dependency-free (newline-delimited JSON-RPC 2.0).

Register it with Copilot CLI via ``copilot-team install`` (writes ~/.copilot/mcp-config.json).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from typing import Any, Callable

from . import __version__
from .config import LEAD_ROLE, Config
from .store import Store
from .team import Team, TeamError, resolve_identity

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "Teammate Mode for Copilot CLI. The lead spawns teammates (separate Copilot sessions in "
    "their own git worktrees and terminal panes) with spawn_teammate, then coordinates with "
    "send_message / broadcast_message. Messages are queued and never interrupt a teammate "
    "mid-turn: they are delivered at tool/turn boundaries, or idle teammates are woken. "
    "Use check_inbox to read your own queued messages and list_teammates for status. "
    "Teammates finish by calling report_done, which runs a completion check and only then "
    "sends the lead a verified report. "
    "Leads: don't poll or nag teammates; reports arrive automatically. A 'blocked' teammate is "
    "waiting on a prompt only the human can answer - never answer it or send keys to its pane."
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "spawn_teammate",
        "description": (
            "Start a new teammate: creates (or reuses) an isolated git worktree, opens a "
            "terminal pane next to you and launches a Copilot session there with its role "
            "and task. Respawning an exited teammate resumes its previous conversation by "
            "default. Returns the pane id, worktree path, branch and whether it resumed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "Short unique role name, e.g. 'backend', 'tests', 'reviewer'."},
                "task": {"type": "string", "description": "Complete, self-contained instructions for the teammate."},
                "branch": {"type": "string", "description": "Branch for the teammate's worktree (default teammates/<team>/<role>). Reused if it exists."},
                "base": {"type": "string", "description": "Ref to branch from when creating the branch (default: your current branch)."},
                "agent": {"type": "string", "description": "Copilot custom agent for this teammate (copilot --agent). Default: the role's configured agent, if any."},
                "model": {"type": "string", "description": "Model for this teammate (copilot --model), e.g. 'auto'. Default: the role's configured model, else default_model."},
                "resume": {"type": "boolean", "default": True, "description": "When respawning a role whose pane has exited, resume its previous Copilot conversation with the task as new instructions. false starts a fresh session."},
                "done_check": {"type": "string", "description": (
                    "Shell command that must exit 0 (run with sh -c in the teammate's worktree) "
                    "before the teammate's report_done is accepted, e.g. 'pytest -q tests/test_x.py'. "
                    "Replaces the default check (clean worktree + at least one new commit).")},
            },
            "required": ["role", "task"],
        },
    },
    {
        "name": "report_done",
        "description": (
            "Teammates only: declare your task finished. Runs your completion check in your "
            "worktree (the lead's done_check, or by default: everything committed and at least "
            "one new commit). If it passes, your summary goes to the lead as a verified report "
            "and you should end your turn. If it fails, you get the check output: fix the "
            "problem and call report_done again."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "What you changed, how you verified it, and any open questions."},
            },
            "required": ["summary"],
        },
    },
    {
        "name": "send_message",
        "description": (
            "Queue a message for one teammate. Never interrupts: a busy teammate gets it at "
            "its next tool call or turn end; an idle teammate is woken with a prompt."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to_role": {"type": "string", "description": "Recipient role (use 'lead' for the team lead)."},
                "message": {"type": "string"},
            },
            "required": ["to_role", "message"],
        },
    },
    {
        "name": "broadcast_message",
        "description": "Queue the same message for every other active teammate.",
        "inputSchema": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        },
    },
    {
        "name": "check_inbox",
        "description": "Return your unread teammate messages and mark them read.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_teammates",
        "description": "List team members with role, status (busy/idle/blocked/starting/exited), unread count, pane, branch and worktree.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "shutdown_teammate",
        "description": "Close a teammate's pane and remove it from the team. The worktree and branch are kept unless remove_worktree is true. Leads: only do this when the human asks; idle teammates should stay available for follow-up work.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string"},
                "remove_worktree": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False, "description": "Remove the worktree even with uncommitted changes."},
            },
            "required": ["role"],
        },
    },
    {
        "name": "cleanup_team",
        "description": "Shut down every teammate (lead only, and only when the human asks). Optionally remove their worktrees.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "remove_worktrees": {"type": "boolean"},
                "force": {"type": "boolean", "default": False},
            },
        },
    },
]


def _log(msg: str) -> None:
    print(f"[copilot-teammates] {msg}", file=sys.stderr, flush=True)


class Server:
    def __init__(self, cwd: str | None = None):
        self.cwd = cwd or os.getcwd()
        self.cfg = Config.load()
        self._stop = threading.Event()

    def _team(self, store: Store) -> Team:
        me = resolve_identity(store, self.cwd)
        assert me is not None
        return Team(store, self.cfg, me)

    def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        store = Store()
        try:
            team = self._team(store)
            if name != "spawn_teammate":
                team.ensure_self(self.cwd)
            handlers: dict[str, Callable[[], Any]] = {
                "spawn_teammate": lambda: team.spawn_teammate(
                    args["role"], args["task"], args.get("branch"), args.get("base"), cwd=self.cwd,
                    agent=args.get("agent") or None, model=args.get("model") or None,
                    resume=args.get("resume", True) is not False,
                    done_check=args.get("done_check") or None),
                "report_done": lambda: team.report_done(args["summary"]),
                "send_message": lambda: team.send_message(args["to_role"], args["message"]),
                "broadcast_message": lambda: team.broadcast(args["message"]),
                "check_inbox": team.check_inbox,
                "list_teammates": team.list_teammates,
                "shutdown_teammate": lambda: team.shutdown_teammate(
                    args["role"], bool(args.get("remove_worktree")), bool(args.get("force"))),
                "cleanup_team": lambda: self._cleanup(team, args),
            }
            if name not in handlers:
                raise TeamError(f"unknown tool {name!r}")
            return handlers[name]()
        finally:
            store.close()

    @staticmethod
    def _cleanup(team: Team, args: dict[str, Any]) -> Any:
        if team.me.role != LEAD_ROLE:
            raise TeamError("only the team lead can clean up the team")
        return team.cleanup_team(args.get("remove_worktrees"), bool(args.get("force")))

    # ---- JSON-RPC ----------------------------------------------------------------------

    def handle(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
        if rid is None:  # notification
            return None
        try:
            if method == "initialize":
                requested = params.get("protocolVersion")
                version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
                result: Any = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "copilot-teammates", "version": __version__},
                    "instructions": INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._tool_result(params.get("name", ""), params.get("arguments") or {})
            else:
                return {"jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32601, "message": f"method not found: {method}"}}
        except Exception as e:  # protocol-level failure
            _log(traceback.format_exc())
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(e)}}
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def _tool_result(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            value = self.call_tool(name, args)
            return {"content": [{"type": "text", "text": json.dumps(value, indent=2)}],
                    "structuredContent": value if isinstance(value, dict) else {"result": value}}
        except KeyError as e:
            msg = f"missing required argument {e}"
        except Exception as e:
            msg = str(e) or e.__class__.__name__
            if not isinstance(e, TeamError):
                _log(traceback.format_exc())
        return {"content": [{"type": "text", "text": f"Error: {msg}"}], "isError": True}

    # ---- watcher -----------------------------------------------------------------------

    def start_watcher(self) -> None:
        def loop() -> None:
            while not self._stop.wait(self.cfg.watcher_interval_sec):
                store = Store()
                try:
                    me = resolve_identity(store, self.cwd)
                    if me is None or me.role != LEAD_ROLE or not store.get_team(me.team_id):
                        continue
                    for role, _ in Team(store, self.cfg, me).watch_once():
                        _log(f"woke idle teammate {role}")
                except Exception:
                    _log("watcher error:\n" + traceback.format_exc())
                finally:
                    store.close()

        threading.Thread(target=loop, name="teammate-watcher", daemon=True).start()

    def serve(self, stdin=sys.stdin, stdout=sys.stdout) -> None:
        if self.cfg.watcher:
            self.start_watcher()
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                resp: Any = {"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "parse error"}}
            else:
                if isinstance(req, list):
                    resp = [r for r in (self.handle(x) for x in req) if r] or None
                else:
                    resp = self.handle(req)
            if resp:
                stdout.write(json.dumps(resp) + "\n")
                stdout.flush()
        self._stop.set()


def main() -> int:
    Server().serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
