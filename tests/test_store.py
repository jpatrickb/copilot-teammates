from copilot_teammates.store import Store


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
