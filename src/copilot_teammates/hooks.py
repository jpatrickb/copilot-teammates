"""Copilot CLI hook entry point: ``copilot-team-hook <event>`` with the event JSON on stdin.

State machine (per teammate, stored in SQLite):

    sessionStart         -> idle (or busy if launched with an initial prompt)
    userPromptSubmitted  -> busy
    postToolUse          -> busy; inline queued messages as additionalContext
    notification         -> blocked on permission/elicitation dialogs, idle on agent_idle
    agentStop            -> atomically: deliver queued messages via decision=block, else idle
    sessionEnd           -> exited

Hooks must never break the agent: every failure is logged and swallowed (exit 0, no output).
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback

from .config import Config, state_home
from .store import Message, Store
from .config import LEAD_ROLE
from .team import LEAD_BRIEF, Team, resolve_identity

EVENTS = ("sessionStart", "userPromptSubmitted", "postToolUse", "agentStop",
          "notification", "sessionEnd")


def _format(msgs: list[Message], remaining: int, header: str) -> str:
    parts = [header, ""] + [m.render() + "\n" for m in msgs]
    if remaining:
        parts.append(f"({remaining} more unread message(s) - call check_inbox to read them.)")
    return "\n".join(parts).rstrip()


_backend: str | None = None  # backend of the member this hook invocation serves


def _mirror(cfg: Config, state: str, message: str | None = None) -> None:
    pane = os.environ.get("HERDR_PANE_ID")
    if cfg.mirror_herdr_state and pane and _backend == "herdr":
        from .adapters.herdr import HerdrAdapter
        try:
            HerdrAdapter.report_state(pane, state, message)
        except Exception:
            pass


def handle(event: str, payload: dict, store: Store, cfg: Config) -> dict | None:
    me = resolve_identity(store, payload.get("cwd") or os.getcwd(), derive=False)
    if me is None:
        return None  # not part of a team: stay out of the way
    member = store.get_member(me.team_id, me.role)
    if (member is None or not member.active) and me.from_env and me.role == LEAD_ROLE \
            and event == "sessionStart":
        # `copilot-team lead` sets the team env: register the lead before its first tool call.
        member = Team(store, cfg, me).ensure_self(payload.get("cwd") or os.getcwd())
    if member is None or not member.active:
        return None
    global _backend
    _backend = member.backend
    team, role = me.team_id, me.role
    session_id = payload.get("sessionId") or payload.get("session_id")

    if event == "sessionStart":
        busy = bool(payload.get("initialPrompt") or payload.get("initial_prompt"))
        store.set_state(team, role, "busy" if busy else "idle", session_id=session_id)
        if member.backend:
            from .adapters import get_adapter
            try:
                pane = get_adapter(member.backend).current_pane_id()
            except Exception:
                pane = None
            if pane and member.pane_id != pane:
                store.upsert_member(team, role, pane_id=pane)
        store.log_event(team, "session_start", role=role, source=payload.get("source"))
        _mirror(cfg, "busy" if busy else "idle")
        if role == LEAD_ROLE:
            return {"additionalContext": (cfg.lead_instructions or LEAD_BRIEF).replace("{team_id}", team)}
        return {"additionalContext": (
            f'You are "{role}" on Copilot team "{team}". Use the teammates MCP tools '
            "(send_message, broadcast_message, check_inbox, list_teammates) to coordinate. "
            "Queued teammate messages are delivered at tool and turn boundaries."
        )}

    if event == "userPromptSubmitted":
        store.set_state(team, role, "busy", session_id=session_id)
        _mirror(cfg, "busy")
        return None

    if event == "postToolUse":
        if member.state != "busy":
            store.set_state(team, role, "busy")
            _mirror(cfg, "busy")
        msgs, remaining = store.take_unread(team, role, via="postToolUse",
                                            budget_bytes=cfg.inline_budget_bytes)
        if not msgs:
            return None
        store.log_event(team, "deliver", role=role, via="postToolUse", ids=[m.id for m in msgs])
        return {"additionalContext": _format(
            msgs, remaining,
            "Teammate messages arrived while you were working (already marked read). "
            "Take them into account; you do not need to stop your current step:",
        )}

    if event == "agentStop":
        msgs, remaining = store.drain_or_idle(team, role, budget_bytes=cfg.inline_budget_bytes)
        if not msgs:
            store.log_event(team, "idle", role=role)
            _mirror(cfg, "idle")
            return None
        store.log_event(team, "deliver", role=role, via="agentStop", ids=[m.id for m in msgs])
        return {"decision": "block", "reason": _format(
            msgs, remaining,
            "Before you stop: new teammate messages are queued for you. Act on them "
            "(reply with send_message if useful), then finish your turn:",
        )}

    if event == "notification":
        kind = payload.get("notification_type") or payload.get("notificationType")
        if kind in ("permission_prompt", "elicitation_dialog"):
            store.set_state(team, role, "blocked")
            _mirror(cfg, "blocked", payload.get("message"))
        elif kind == "agent_idle" and not store.unread_count(team, role):
            store.set_state(team, role, "idle")
        return None

    if event == "sessionEnd":
        store.set_state(team, role, "exited")
        store.log_event(team, "session_end", role=role, reason=payload.get("reason"))
        return None

    return None


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    event = argv[0] if argv else ""
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        payload = json.loads(raw) if raw.strip() else {}
        store = Store()
        try:
            out = handle(event, payload, store, Config.load())
        finally:
            store.close()
        if out:
            sys.stdout.write(json.dumps(out))
    except Exception:
        try:
            with open(state_home() / "hooks.log", "a") as f:
                f.write(f"{time.strftime('%F %T')} {event}\n{traceback.format_exc()}\n")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
