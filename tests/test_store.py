import sqlite3

import pytest

from copilot_teammates.store import MEMBER_COLUMNS, Store


def make():
    s = Store()
    s.ensure_team("t", "/repo", "fake")
    s.upsert_member("t", "lead", pane_id="%0", state="busy")
    s.upsert_member("t", "dev", pane_id="%1", state="busy")
    return s


def test_queue_while_busy_then_drained_at_turn_end():
    s = make()
    res = s.send_message("t", "lead", "dev", "hello")
    assert res.target_state == "busy"
    assert s.unread_count("t", "dev") == 1
    msgs, remaining = s.drain_or_idle("t", "dev")
    assert [m.body for m in msgs] == ["hello"] and remaining == 0
    assert s.get_member("t", "dev").state == "busy"  # still busy: the hook forces another turn
    msgs, _ = s.drain_or_idle("t", "dev")
    assert msgs == []
    assert s.get_member("t", "dev").state == "idle"


def test_claim_wake_once_with_cooldown_and_reset_on_busy():
    s = make()
    s.set_state("t", "dev", "idle")
    assert s.claim_wake("t", "dev", 60) == 0  # nothing unread
    s.send_message("t", "lead", "dev", "a")
    s.send_message("t", "lead", "dev", "b")
    assert s.claim_wake("t", "dev", 60) == 2
    assert s.claim_wake("t", "dev", 60) == 0  # cooldown
    s.set_state("t", "dev", "busy")  # userPromptSubmitted clears the pending wake
    s.set_state("t", "dev", "idle")
    assert s.claim_wake("t", "dev", 60) == 2


def test_claim_wake_respects_state_override():
    s = make()
    s.send_message("t", "lead", "dev", "x")
    assert s.claim_wake("t", "dev", 60) == 0  # store says busy
    assert s.claim_wake("t", "dev", 60, state_override="idle") == 1


def test_take_unread_budget_keeps_remainder():
    s = make()
    for i in range(5):
        s.send_message("t", "lead", "dev", "x" * 300 + str(i))
    msgs, remaining = s.take_unread("t", "dev", via="test", budget_bytes=800)
    assert len(msgs) == 2 and remaining == 3
    msgs, remaining = s.take_unread("t", "dev", via="test")
    assert len(msgs) == 3 and remaining == 0


def test_first_message_always_delivered_even_if_over_budget():
    s = make()
    s.send_message("t", "lead", "dev", "y" * 5000)
    msgs, remaining = s.take_unread("t", "dev", via="t", budget_bytes=10)
    assert len(msgs) == 1 and remaining == 0


def test_find_member_by_pane_and_deactivate():
    s = make()
    assert s.find_member_by_pane("%1").role == "dev"
    s.deactivate_member("t", "dev")
    assert s.find_member_by_pane("%1") is None
    assert [m.role for m in s.list_members("t")] == ["lead"]


OLD_MEMBERS = """
CREATE TABLE members (
    team_id TEXT NOT NULL, role TEXT NOT NULL, pane_id TEXT, backend TEXT, worktree TEXT,
    branch TEXT, task TEXT, state TEXT NOT NULL DEFAULT 'starting', state_at REAL,
    session_id TEXT, wake_pending_at REAL, active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL, PRIMARY KEY (team_id, role)
);
INSERT INTO members(team_id, role, pane_id, session_id, created_at)
    VALUES ('t', 'dev', '%1', 'sess-1', 0);
"""


def test_migration_adds_missing_member_columns(tmp_path):
    root = tmp_path / "old"
    root.mkdir()
    conn = sqlite3.connect(root / "state.db")
    conn.executescript(OLD_MEMBERS)
    conn.close()

    s = Store(root)
    cols = [r["name"] for r in s.conn.execute("PRAGMA table_info(members)")]
    for name, _ in MEMBER_COLUMNS:
        assert cols.count(name) == 1
    assert {"agent", "model"} <= set(cols) and cols.count("session_id") == 1
    m = s.get_member("t", "dev")
    assert (m.session_id, m.agent, m.model) == ("sess-1", None, None)
    s.set_member_fields("t", "dev", agent="a", model="m")
    assert s.get_member("t", "dev").agent == "a"
    s.close()
    Store(root).close()  # idempotent on an already-migrated database


def test_set_member_fields_clears_and_rejects_unknown():
    s = make()
    s.set_state("t", "dev", "busy", session_id="x")
    s.set_member_fields("t", "dev", session_id=None)
    assert s.get_member("t", "dev").session_id is None
    with pytest.raises(ValueError):
        s.set_member_fields("t", "dev", state="idle")
