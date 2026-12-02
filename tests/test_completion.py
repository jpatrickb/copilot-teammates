"""Accountable completion: report_done checks and the agentStop idle notice."""

import json
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from copilot_teammates.completion import NO_TRANSCRIPT, last_assistant_message
from copilot_teammates.config import Config
from copilot_teammates.hooks import handle
from copilot_teammates.mcp_server import Server
from copilot_teammates.store import Store
from copilot_teammates.team import Identity, Team, TeamError


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def setup_team(repo, cfg=None, **spawn_kw):
    s = Store()
    cfg = cfg or Config(mirror_herdr_state=False)
    lead = Team(s, cfg, Identity("myrepo", "lead", "%lead", False))
    r = lead.spawn_teammate("dev", "do the thing", cwd=str(repo), **spawn_kw)
    dev = Team(s, cfg, Identity("myrepo", "dev", None, True))
    return s, lead, dev, Path(r["worktree"])


def commit_file(wt, name="work.txt", text="done\n"):
    (wt / name).write_text(text)
    git(wt, "add", name)
    git(wt, "commit", "-qm", f"add {name}")


def lead_msgs(s):
    return s.peek_unread("myrepo", "lead")


def events(s, name):
    path = s.team_dir("myrepo") / "events.jsonl"
    return [e for e in map(json.loads, path.read_text().splitlines()) if e["event"] == name]


# ---- report_done: commits check ---------------------------------------------------------

def test_commits_check_fails_on_no_commits_then_dirty_then_passes(repo, fake_adapter):
    s, lead, dev, wt = setup_team(repo)
    assert s.get_member("myrepo", "dev").base == "main"

    with pytest.raises(TeamError) as e:          # clean but nothing committed
        dev.report_done("all done")
    assert "commits" in str(e.value) and "no commits since main" in str(e.value)
    assert "Fix this and call report_done again." in str(e.value)

    (wt / "work.txt").write_text("wip\n")         # untracked file -> dirty
    with pytest.raises(TeamError, match="Uncommitted changes") as e:
        dev.report_done("all done")
    assert "work.txt" in str(e.value) and "exit code 1" in str(e.value)
    assert lead_msgs(s) == []                     # failures never reach the lead
    assert [ev["passed"] for ev in events(s, "report_done")] == [False, False]

    git(wt, "add", "work.txt")
    git(wt, "commit", "-qm", "work")
    out = dev.report_done("Added work.txt; verified by cat.")
    assert out["status"] == "reported" and "End your turn" in out["next"]
    head = git(wt, "rev-parse", "--short", "HEAD")
    [msg] = lead_msgs(s)
    assert msg.kind == "report" and msg.from_role == "dev"
    assert "Added work.txt; verified by cat." in msg.body
    assert "teammates/myrepo/dev" in msg.body and head in msg.body
    assert "Completion check passed: commits" in msg.body
    assert "(verified report)" in msg.render()
    assert s.get_member("myrepo", "dev").reported_at is not None
    assert events(s, "report_done")[-1]["passed"] is True


def test_commits_check_without_base_requires_clean_tree_only(repo, fake_adapter):
    s, lead, dev, wt = setup_team(repo)
    s.set_member_fields("myrepo", "dev", base=None)
    assert dev.report_done("nothing to change")["status"] == "reported"


def test_report_wakes_idle_lead(repo, fake_adapter):
    s, lead, dev, wt = setup_team(repo)
    commit_file(wt)
    s.set_state("myrepo", "lead", "idle")
    out = dev.report_done("done")
    assert out["lead_delivery"].startswith("teammate was idle")
    assert fake_adapter.prompts[-1][0] == "%lead"


# ---- report_done: custom check ----------------------------------------------------------

def test_custom_done_check_pass_and_fail(repo, fake_adapter):
    s, lead, dev, wt = setup_team(repo, done_check="bash compliment.sh | grep -q .")
    assert s.get_member("myrepo", "dev").done_check == "bash compliment.sh | grep -q ."
    boot = (s.member_dir("myrepo", "dev") / "bootstrap.md").read_text()
    assert "report_done(summary)" in boot and "bash compliment.sh | grep -q ." in boot

    (wt / "compliment.sh").write_text("echo checking >&2\n")   # prints nothing on stdout
    with pytest.raises(TeamError) as e:
        dev.report_done("done")
    assert "bash compliment.sh | grep -q ." in str(e.value) and "exit code 1" in str(e.value)
    assert "checking" in str(e.value)             # stderr captured
    assert lead_msgs(s) == []

    # custom check replaces the commits check: uncommitted work is fine if it passes
    (wt / "compliment.sh").write_text("echo you are great\n")
    out = dev.report_done("compliment works")
    assert out["check"] == "bash compliment.sh | grep -q ."
    [msg] = lead_msgs(s)
    assert msg.kind == "report"
    assert "Completion check passed: bash compliment.sh | grep -q ." in msg.body


def test_config_default_done_check_and_output_tail(repo, fake_adapter):
    cfg = Config(mirror_herdr_state=False,
                 done_check="python3 -c \"print('x' * 5000 + 'END'); raise SystemExit(3)\"")
    s, lead, dev, wt = setup_team(repo, cfg=cfg)
    assert s.get_member("myrepo", "dev").done_check is None
    with pytest.raises(TeamError) as e:
        dev.report_done("done")
    msg = str(e.value)
    assert "exit code 3" in msg and "END" in msg and "x" * 5000 not in msg


def test_custom_done_check_timeout(repo, fake_adapter):
    cfg = Config(mirror_herdr_state=False, done_check_timeout_sec=0.5)
    s, lead, dev, wt = setup_team(repo, cfg=cfg, done_check="echo started; sleep 30")
    t0 = time.time()
    with pytest.raises(TeamError) as e:
        dev.report_done("done")
    assert time.time() - t0 < 10
    assert "timed out" in str(e.value) and "started" in str(e.value)
    assert lead_msgs(s) == []


def test_lead_cannot_report_done(repo, fake_adapter):
    s, lead, dev, wt = setup_team(repo)
    with pytest.raises(TeamError, match="for teammates"):
        lead.report_done("done")


def test_respawn_without_done_check_clears_it(repo, fake_adapter):
    s, lead, dev, wt = setup_team(repo, done_check="false")
    fake_adapter.panes.clear()
    lead.spawn_teammate("dev", "next task", cwd=str(repo))
    assert s.get_member("myrepo", "dev").done_check is None


def test_report_done_via_mcp_is_error_result_on_failure(repo, fake_adapter, monkeypatch):
    s, lead, dev, wt = setup_team(repo)
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "myrepo")
    monkeypatch.setenv("TEAMMATE_ROLE", "dev")
    srv = Server(cwd=str(wt))
    srv.cfg = Config(mirror_herdr_state=False)
    res = srv._tool_result("report_done", {"summary": "done"})
    assert res["isError"] is True
    assert "Fix this and call report_done again." in res["content"][0]["text"]
    commit_file(wt)
    res = srv._tool_result("report_done", {"summary": "done"})
    assert "isError" not in res and res["structuredContent"]["status"] == "reported"


# ---- store migration --------------------------------------------------------------------

def test_old_database_gets_new_member_columns(tmp_path):
    root = tmp_path / "old"
    root.mkdir()
    conn = sqlite3.connect(root / "state.db")
    conn.execute("CREATE TABLE members (team_id TEXT NOT NULL, role TEXT NOT NULL, pane_id TEXT,"
                 " backend TEXT, worktree TEXT, branch TEXT, task TEXT,"
                 " state TEXT NOT NULL DEFAULT 'starting', state_at REAL, session_id TEXT,"
                 " wake_pending_at REAL, active INTEGER NOT NULL DEFAULT 1,"
                 " created_at REAL NOT NULL, PRIMARY KEY (team_id, role))")
    conn.execute("INSERT INTO members(team_id, role, created_at) VALUES ('t', 'dev', 1)")
    conn.commit()
    conn.close()
    s = Store(root)
    cols = {r["name"] for r in s.conn.execute("PRAGMA table_info(members)")}
    assert {"done_check", "base", "reported_at", "turn_started_at"} <= cols
    assert s.get_member("t", "dev").done_check is None
    Store(root).close()  # idempotent


# ---- agentStop idle notice --------------------------------------------------------------

def write_transcript(path, *contents):
    lines = [json.dumps({"type": "session.start", "data": {}})]
    for i, c in enumerate(contents):
        lines.append(json.dumps({"type": "assistant.message",
                                 "data": {"content": c, "toolRequests": [], "turnId": str(i)},
                                 "timestamp": "2026-01-01T00:00:00Z"}))
        lines.append(json.dumps({"type": "tool.execution_complete", "data": {"x": "assistant.message"}}))
    lines.append("{not json assistant.message")
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def as_dev(monkeypatch):
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "myrepo")
    monkeypatch.setenv("TEAMMATE_ROLE", "dev")


def test_idle_notice_when_teammate_stops_without_reporting(repo, fake_adapter, monkeypatch, tmp_path):
    s, lead, dev, wt = setup_team(repo)
    cfg = Config(mirror_herdr_state=False)
    as_dev(monkeypatch)
    dev.send_message("lead", "question from an earlier turn")
    s.take_unread("myrepo", "lead", via="test")
    time.sleep(0.01)
    handle("userPromptSubmitted", {"prompt": "go", "cwd": str(wt)}, s, cfg)
    s.set_state("myrepo", "lead", "idle")
    tr = write_transcript(tmp_path / "events.jsonl", "Working on it", "Should I use YAML or JSON?", "")
    assert handle("agentStop", {"stopReason": "end_turn", "transcriptPath": tr, "cwd": str(wt)},
                  s, cfg) is None
    assert s.get_member("myrepo", "dev").state == "idle"
    [msg] = lead_msgs(s)
    assert msg.kind == "idle_notice" and msg.from_role == "dev"
    assert msg.body == "dev went idle without reporting to you. Its last message was:\n" \
                       "Should I use YAML or JSON?"
    assert "(idle notice)" in msg.render()
    assert fake_adapter.prompts and fake_adapter.prompts[-1][0] == "%lead"   # lead woken
    inbox = lead.check_inbox()
    assert inbox["messages"][0]["label"] == "idle notice"


def test_no_idle_notice_when_teammate_messaged_lead_this_turn(repo, fake_adapter, monkeypatch):
    s, lead, dev, wt = setup_team(repo)
    cfg = Config(mirror_herdr_state=False)
    as_dev(monkeypatch)
    handle("userPromptSubmitted", {"prompt": "go", "cwd": str(wt)}, s, cfg)
    dev.send_message("lead", "Which DB should I use?")
    handle("agentStop", {"stopReason": "end_turn", "cwd": str(wt)}, s, cfg)
    assert [m.kind for m in lead_msgs(s)] == ["direct"]


def test_no_idle_notice_after_verified_report(repo, fake_adapter, monkeypatch):
    s, lead, dev, wt = setup_team(repo)
    cfg = Config(mirror_herdr_state=False)
    as_dev(monkeypatch)
    handle("userPromptSubmitted", {"prompt": "go", "cwd": str(wt)}, s, cfg)
    commit_file(wt)
    dev.report_done("done")
    handle("agentStop", {"stopReason": "end_turn", "cwd": str(wt)}, s, cfg)
    assert [m.kind for m in lead_msgs(s)] == ["report"]


def test_no_idle_notice_when_messages_are_delivered_instead(repo, fake_adapter, monkeypatch):
    s, lead, dev, wt = setup_team(repo)
    cfg = Config(mirror_herdr_state=False)
    as_dev(monkeypatch)
    handle("userPromptSubmitted", {"prompt": "go", "cwd": str(wt)}, s, cfg)
    lead.send_message("dev", "also do Y")
    out = handle("agentStop", {"stopReason": "end_turn", "cwd": str(wt)}, s, cfg)
    assert out["decision"] == "block"
    assert lead_msgs(s) == []


def test_no_idle_notice_for_the_lead(repo, fake_adapter, monkeypatch):
    s, lead, dev, wt = setup_team(repo)
    cfg = Config(mirror_herdr_state=False)
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "myrepo")
    monkeypatch.setenv("TEAMMATE_ROLE", "lead")
    handle("userPromptSubmitted", {"prompt": "go", "cwd": str(repo)}, s, cfg)
    handle("agentStop", {"stopReason": "end_turn", "cwd": str(repo)}, s, cfg)
    assert s.peek_unread("myrepo", "dev") == [] and lead_msgs(s) == []


def test_idle_notice_with_missing_transcript(repo, fake_adapter, monkeypatch, tmp_path):
    s, lead, dev, wt = setup_team(repo)
    cfg = Config(mirror_herdr_state=False)
    as_dev(monkeypatch)
    handle("userPromptSubmitted", {"prompt": "go", "cwd": str(wt)}, s, cfg)
    handle("agentStop", {"transcriptPath": str(tmp_path / "nope.jsonl"), "cwd": str(wt)}, s, cfg)
    [msg] = lead_msgs(s)
    assert msg.body.endswith(NO_TRANSCRIPT)


def test_last_assistant_message_parsing(tmp_path):
    assert last_assistant_message(None) == NO_TRANSCRIPT
    assert last_assistant_message(str(tmp_path / "missing.jsonl")) == NO_TRANSCRIPT
    (tmp_path / "garbage.jsonl").write_text("not json\n{\"type\": 3}\n")
    assert last_assistant_message(str(tmp_path / "garbage.jsonl")) == NO_TRANSCRIPT
    tr = write_transcript(tmp_path / "t.jsonl", "first", "  second  ", "   ")
    assert last_assistant_message(tr) == "second"
    long = write_transcript(tmp_path / "long.jsonl", "a" * 3000 + "TAIL")
    out = last_assistant_message(long)
    assert out.endswith("TAIL") and len(out) <= 1510


def test_last_assistant_message_waits_for_the_stopping_turn(tmp_path):
    """Copilot writes the final message ~3ms after starting the agentStop hook."""
    import json as _json
    import threading
    import time as _time

    tr = tmp_path / "events.jsonl"

    def rec(kind, ts, content=None):
        data = {"content": content} if content is not None else {}
        return _json.dumps({"type": kind, "timestamp": ts, "data": data}) + "\n"

    tr.write_text(rec("assistant.message", "2026-12-02T05:11:29.376Z", "earlier turn")
                  + rec("assistant.turn_end", "2026-12-02T05:11:29.549Z"))
    stop_ms = 1796188292229  # 2026-12-02T05:11:32.229Z

    def late_write():
        _time.sleep(0.3)
        with open(tr, "a") as f:
            f.write(rec("assistant.message", "2026-12-02T05:11:32.226Z", "final answer")
                    + rec("assistant.turn_end", "2026-12-02T05:11:32.227Z"))

    t = threading.Thread(target=late_write)
    t.start()
    assert last_assistant_message(str(tr), stop_ms=stop_ms) == "final answer"
    t.join()
    # never-arriving turn: give up after wait_sec and return what is there
    assert last_assistant_message(str(tr), stop_ms=stop_ms + 60_000, wait_sec=0.2) == "final answer"
