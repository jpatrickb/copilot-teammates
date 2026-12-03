"""Copilot CLI hook entry point: ``copilot-team-hook <event>`` with the event JSON on stdin.

State machine (per teammate, stored in SQLite):

    sessionStart         -> idle (or busy if launched with an initial prompt)
    userPromptSubmitted  -> busy
    postToolUse          -> busy; inline queued messages as additionalContext
    notification         -> blocked on permission/elicitation dialogs, idle on agent_idle
    agentStop            -> atomically: deliver queued messages via decision=block, else idle;
                            a teammate going idle without messaging the lead this turn
                            triggers an "idle_notice" to the lead
    sessionEnd           -> exited

Hooks must never break the agent: every failure is logged and swallowed (exit 0, no output).
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback

from .completion import last_assistant_message
from .config import Config, state_home
from .store import Member, Message, Store
from .config import LEAD_ROLE
from .team import CLI_GUIDE, Identity, Team, lead_brief, resolve_identity

# How long a fresh "blocked" state survives postToolUse events from parallel tool calls.
BLOCKED_GRACE_SEC = 2.0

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


def _log_error(what: str) -> None:
    try:
        with open(state_home() / "hooks.log", "a") as f:
            f.write(f"{time.strftime('%F %T')} {what}\n{traceback.format_exc()}\n")
    except Exception:
        pass


def _idle_notice(store: Store, cfg: Config, me: Identity, member: Member, payload: dict) -> bool:
    """A teammate is going idle. If it sent the lead nothing this turn (no verified report, no
    question), tell the lead, quoting its last transcript message. Returns True if sent."""
    team, role = me.team_id, me.role
    lead = store.get_member(team, LEAD_ROLE)
    if lead is None or not lead.active:
        return False
    since = member.turn_started_at or member.created_at
    if store.has_sent_since(team, role, LEAD_ROLE, since):
        return False
    stop_ms = payload.get("timestamp")
    last = last_assistant_message(payload.get("transcriptPath") or payload.get("transcript_path"),
                                  stop_ms=stop_ms if isinstance(stop_ms, (int, float)) else None)
    store.send_message(team, role, LEAD_ROLE,
                       f"{role} went idle without reporting to you. Its last message was:\n{last}",
                       kind="idle_notice")
    store.log_event(team, "idle_notice", role=role)
    try:
        Team(store, cfg, me).maybe_wake(LEAD_ROLE)
    except Exception:
        _log_error("agentStop wake lead")
    return True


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
        # A launch with an initial prompt may not fire userPromptSubmitted; start the turn here.
        store.set_member_fields(team, role, turn_started_at=time.time())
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
            return {"additionalContext": lead_brief(cfg, team)}
        where = "team tools" if cfg.cli else "teammates MCP tools"
        context = (
            f'You are "{role}" on Copilot team "{team}". Use the {where} '
            "(send_message, broadcast_message, check_inbox, list_teammates) to coordinate. "
            "Queued teammate messages are delivered at tool and turn boundaries. "
            "When your task is finished, call report_done(summary); it must pass a completion "
            "check before the lead hears that you are done."
        )
        return {"additionalContext": f"{context}\n\n{CLI_GUIDE}" if cfg.cli else context}

    if event == "userPromptSubmitted":
        store.set_state(team, role, "busy", session_id=session_id)
        store.set_member_fields(team, role, turn_started_at=time.time())
        _mirror(cfg, "busy")
        return None

    if event == "postToolUse":
        # Tool calls run in parallel: a sibling call that finishes right after a permission
        # prompt opens must not clear "blocked". A human answering the prompt takes longer.
        recently_blocked = member.state == "blocked" and member.state_at is not None \
            and time.time() - member.state_at < BLOCKED_GRACE_SEC
        if member.state != "busy" and not recently_blocked:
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
            if role != LEAD_ROLE:
                try:
                    _idle_notice(store, cfg, me, member, payload)
                except Exception:
                    _log_error("agentStop idle notice")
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
        _log_error(event)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
