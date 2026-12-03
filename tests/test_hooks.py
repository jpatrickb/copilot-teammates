import json
import os
import subprocess
import sys

from copilot_teammates.config import Config
from copilot_teammates.hooks import handle
from copilot_teammates.store import Store


def setup(monkeypatch):
    s = Store()
    s.ensure_team("t", "/r", "tmux")
    s.upsert_member("t", "lead", pane_id="%0", state="busy")
    s.upsert_member("t", "dev", pane_id="%1", state="starting")
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "t")
    monkeypatch.setenv("TEAMMATE_ROLE", "dev")
    return s


def test_lifecycle_and_delivery(monkeypatch, fake_adapter):
    s = setup(monkeypatch)
    cfg = Config(mirror_herdr_state=False)

    out = handle("sessionStart", {"source": "new", "initialPrompt": "go"}, s, cfg)
    assert "dev" in out["additionalContext"]
    assert s.get_member("t", "dev").state == "busy"

    assert handle("postToolUse", {"toolName": "bash"}, s, cfg) is None
    s.send_message("t", "lead", "dev", "switch to plan B")
    out = handle("postToolUse", {"toolName": "bash"}, s, cfg)
    assert "switch to plan B" in out["additionalContext"]
    assert s.unread_count("t", "dev") == 0

    s.send_message("t", "lead", "dev", "also update README")
    out = handle("agentStop", {"stopReason": "end_turn"}, s, cfg)
    assert out["decision"] == "block" and "also update README" in out["reason"]
    assert s.get_member("t", "dev").state == "busy"

    assert handle("agentStop", {"stopReason": "end_turn", "stop_hook_active": True}, s, cfg) is None
    assert s.get_member("t", "dev").state == "idle"

    handle("userPromptSubmitted", {"prompt": "x"}, s, cfg)
    assert s.get_member("t", "dev").state == "busy"
    handle("notification", {"notification_type": "permission_prompt"}, s, cfg)
    assert s.get_member("t", "dev").state == "blocked"
    monkeypatch.setattr("copilot_teammates.hooks.BLOCKED_GRACE_SEC", 0.0)  # human answered
    handle("postToolUse", {"toolName": "edit"}, s, cfg)
    assert s.get_member("t", "dev").state == "busy"
    handle("sessionEnd", {"reason": "user_exit"}, s, cfg)
    assert s.get_member("t", "dev").state == "exited"


def test_non_team_session_is_ignored():
    s = Store()
    assert handle("postToolUse", {"toolName": "bash", "cwd": "/"}, s, Config()) is None
    assert handle("agentStop", {"cwd": "/"}, s, Config()) is None


def test_lead_identified_by_pane(monkeypatch):
    s = setup(monkeypatch)
    monkeypatch.delenv("TEAMMATE_TEAM_ID")
    monkeypatch.delenv("TEAMMATE_ROLE")
    monkeypatch.setenv("TMUX", "/tmp/x")
    monkeypatch.setenv("TMUX_PANE", "%0")
    s.send_message("t", "dev", "lead", "done!")
    out = handle("agentStop", {}, s, Config(mirror_herdr_state=False))
    assert "done!" in out["reason"]


def test_hook_subprocess_outputs_json_and_never_fails(monkeypatch):
    setup(monkeypatch)
    s = Store()
    s.send_message("t", "lead", "dev", "ping")
    env = dict(os.environ, PYTHONPATH=os.path.join(os.path.dirname(__file__), "..", "src"))
    proc = subprocess.run([sys.executable, "-m", "copilot_teammates.hooks", "agentStop"],
                          input=json.dumps({"stopReason": "end_turn"}), env=env,
                          capture_output=True, text=True)
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["decision"] == "block"
    proc = subprocess.run([sys.executable, "-m", "copilot_teammates.hooks", "postToolUse"],
                          input="{not json", env=env, capture_output=True, text=True)
    assert proc.returncode == 0 and proc.stdout == ""


def test_env_lead_is_registered_and_briefed_at_session_start(monkeypatch, repo, fake_adapter):
    s = Store()
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "crew")
    monkeypatch.setenv("TEAMMATE_ROLE", "lead")
    out = handle("sessionStart", {"source": "new", "cwd": str(repo)}, s, Config(mirror_herdr_state=False))
    assert 'You are the lead of Copilot team "crew"' in out["additionalContext"]
    assert "first mate" not in out["additionalContext"].lower()
    assert "captain" not in out["additionalContext"].lower()
    assert "never answer prompts" in out["additionalContext"].lower() or \
        "Never answer prompts" in out["additionalContext"]
    m = s.get_member("crew", "lead")
    assert m.active and m.state == "idle"
    custom = Config(mirror_herdr_state=False, lead_instructions="Custom brief for {team_id} {x}")
    out = handle("sessionStart", {"source": "resume", "cwd": str(repo)}, s, custom)
    assert out["additionalContext"] == "Custom brief for crew {x}"


def test_teammate_env_without_registration_stays_silent(monkeypatch):
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "crew")
    monkeypatch.setenv("TEAMMATE_ROLE", "dev")
    assert handle("sessionStart", {"source": "new", "cwd": "/"}, Store(), Config()) is None


def test_parallel_post_tool_use_does_not_clear_fresh_blocked(monkeypatch, fake_adapter):
    import copilot_teammates.hooks as hooks_mod

    s = setup(monkeypatch)
    cfg = Config(mirror_herdr_state=False)
    handle("notification", {"notificationType": "permission_prompt"}, s, cfg)
    handle("postToolUse", {"toolName": "teammates-list_teammates"}, s, cfg)  # sibling call
    assert s.get_member("t", "dev").state == "blocked"
    monkeypatch.setattr(hooks_mod, "BLOCKED_GRACE_SEC", 0.0)  # the human answered later
    handle("postToolUse", {"toolName": "bash"}, s, cfg)
    assert s.get_member("t", "dev").state == "busy"
