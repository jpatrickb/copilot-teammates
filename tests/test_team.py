import os
import subprocess
from pathlib import Path

import pytest

from copilot_teammates.config import Config
from copilot_teammates.store import Store
from copilot_teammates.team import Identity, Team, TeamError, resolve_identity


def lead_team(store, cfg=None):
    return Team(store, cfg or Config(), Identity("myrepo", "lead", "%lead", False))


def test_resolve_identity_prefers_env_then_pane_then_repo(repo, monkeypatch):
    s = Store()
    me = resolve_identity(s, str(repo))
    assert (me.team_id, me.role) == ("myrepo", "lead")
    s.upsert_member("other", "qa", pane_id="w1:p9")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p9")
    me = resolve_identity(s, str(repo))
    assert (me.team_id, me.role) == ("other", "qa")
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "alpha")
    monkeypatch.setenv("TEAMMATE_ROLE", "dev")
    me = resolve_identity(s, str(repo))
    assert (me.team_id, me.role, me.from_env) == ("alpha", "dev", True)
    monkeypatch.delenv("TEAMMATE_TEAM_ID")
    monkeypatch.delenv("HERDR_PANE_ID")
    assert resolve_identity(s, "/", derive=False) is None


def test_spawn_creates_worktree_and_launcher(repo, fake_adapter, tmp_path):
    s = Store()
    t = lead_team(s)
    res = t.spawn_teammate("Backend API", "Build the API", cwd=str(repo))
    assert res["role"] == "backend-api"
    assert res["branch"] == "teammates/myrepo/backend-api"
    wt = Path(res["worktree"])
    assert wt == (repo.parent / ".worktrees" / "myrepo" / "myrepo" / "backend-api").resolve()
    assert (wt / "README.md").exists()
    branch = subprocess.run(["git", "branch", "--show-current"], cwd=wt, capture_output=True,
                            text=True).stdout.strip()
    assert branch == "teammates/myrepo/backend-api"

    pane = fake_adapter.panes[res["pane_id"]]
    assert pane["target"] == "%lead" and pane["direction"] == "right"
    launch = Path(pane["cmd"].split(" ", 1)[1].strip("'"))
    script = launch.read_text()
    assert "export TEAMMATE_TEAM_ID=myrepo" in script
    assert "export TEAMMATE_ROLE=backend-api" in script
    assert 'exec copilot -i "$(cat ' in script
    boot = (launch.parent / "bootstrap.md").read_text()
    assert "Build the API" in boot and str(wt) in boot

    m = s.get_member("myrepo", "backend-api")
    assert m.state == "starting" and m.pane_id == res["pane_id"]
    assert s.get_member("myrepo", "lead").pane_id == "%lead"

    # second teammate stacks under the first
    res2 = t.spawn_teammate("tests", "Write tests", cwd=str(repo))
    p2 = fake_adapter.panes[res2["pane_id"]]
    assert p2["target"] == res["pane_id"] and p2["direction"] == "down"

    with pytest.raises(TeamError, match="already running"):
        t.spawn_teammate("tests", "again", cwd=str(repo))
    with pytest.raises(TeamError, match="reserved"):
        t.spawn_teammate("lead", "x", cwd=str(repo))


def test_respawn_reuses_worktree_after_pane_dies(repo, fake_adapter):
    s = Store()
    t = lead_team(s)
    r1 = t.spawn_teammate("dev", "task", cwd=str(repo))
    fake_adapter.panes.clear()
    r2 = t.spawn_teammate("dev", "task", cwd=str(repo))
    assert r2["worktree"] == r1["worktree"] and r2["worktree_created"] is False


def test_send_message_queues_when_busy_and_wakes_when_idle(repo, fake_adapter):
    s = Store()
    t = lead_team(s)
    r = t.spawn_teammate("dev", "task", cwd=str(repo))
    pane = r["pane_id"]
    s.set_state("myrepo", "dev", "busy")

    out = t.send_message("dev", "please also add docs")
    assert out["delivery"].startswith("queued")
    assert fake_adapter.prompts == []

    s.set_state("myrepo", "dev", "idle")
    out = t.send_message("dev", "and a changelog")
    assert out["delivery"].startswith("teammate was idle")
    assert len(fake_adapter.prompts) == 1 and fake_adapter.prompts[0][0] == pane
    assert "2 new teammate message" in fake_adapter.prompts[0][1]

    # cooldown: a third message doesn't re-prompt
    t.send_message("dev", "one more")
    assert len(fake_adapter.prompts) == 1


def test_blocked_target_is_never_prompted(repo, fake_adapter):
    s = Store()
    t = lead_team(s)
    r = t.spawn_teammate("dev", "task", cwd=str(repo))
    fake_adapter.live_state[r["pane_id"]] = "blocked"
    out = t.send_message("dev", "hi")
    assert "approval" in out["delivery"]
    assert fake_adapter.prompts == []


def test_failed_wake_is_released_for_retry(repo, fake_adapter):
    s = Store()
    t = lead_team(s)
    t.spawn_teammate("dev", "task", cwd=str(repo))
    s.set_state("myrepo", "dev", "idle")
    fake_adapter.prompt_status = "blocked"
    t.send_message("dev", "hi")
    fake_adapter.prompt_status = "sent"
    assert t.watch_once() == [("dev", "woken")]


def test_check_inbox_and_broadcast(repo, fake_adapter):
    s = Store()
    t = lead_team(s)
    t.spawn_teammate("a", "x", cwd=str(repo))
    t.spawn_teammate("b", "y", cwd=str(repo))
    t.broadcast("standup in 5")
    a = Team(s, Config(), Identity("myrepo", "a", None, True))
    inbox = a.check_inbox()
    assert inbox["count"] == 1 and inbox["messages"][0]["from"] == "lead"
    assert a.check_inbox()["count"] == 0
    a.send_message("lead", "done with x")
    assert t.check_inbox()["messages"][0]["body"] == "done with x"
    with pytest.raises(TeamError):
        a.send_message("a", "self")
    with pytest.raises(TeamError, match="no active teammate"):
        a.send_message("nobody", "x")


def test_list_and_shutdown_and_cleanup(repo, fake_adapter):
    s = Store()
    t = lead_team(s)
    r = t.spawn_teammate("dev", "task", cwd=str(repo))
    t.spawn_teammate("qa", "task", cwd=str(repo))
    fake_adapter.live_state[r["pane_id"]] = "busy"
    rows = {x["role"]: x for x in t.list_teammates()["teammates"]}
    assert rows["dev"]["status"] == "busy" and rows["qa"]["status"] == "starting"
    assert rows["lead"]["you"] is True

    out = t.shutdown_teammate("dev", remove_worktree=True)
    assert out["pane_closed"] and out["worktree_removed"]
    assert not Path(r["worktree"]).exists()
    assert r["pane_id"] not in fake_adapter.panes

    res = t.cleanup_team()
    assert [x["role"] for x in res["shutdown"]] == ["qa"] and not res["errors"]
    assert s.list_members("myrepo") == []
    # worktree kept by default
    assert Path(s.get_member("myrepo", "qa").worktree).exists()


def test_blocked_status_note_and_teammate_instructions(repo, fake_adapter):
    s = Store()
    t = lead_team(s, Config(teammate_instructions="Run `make test` before reporting."))
    r = t.spawn_teammate("dev", "task", cwd=str(repo))
    fake_adapter.live_state[r["pane_id"]] = "blocked"
    row = next(x for x in t.list_teammates()["teammates"] if x["role"] == "dev")
    assert "only the human can answer" in row["note"]
    launch = Path(fake_adapter.panes[r["pane_id"]]["cmd"].split(" ", 1)[1].strip("'"))
    boot = (launch.parent / "bootstrap.md").read_text()
    assert "Run `make test` before reporting." in boot and "never push" in boot


def test_reused_pane_id_is_not_treated_as_the_teammate(repo, fake_adapter):
    s = Store()
    t = lead_team(s)
    r = t.spawn_teammate("writer", "task", cwd=str(repo))
    # the multiplexer later hands the same id to an unrelated shell in the main repo
    fake_adapter.panes[r["pane_id"]] = dict(cwd=str(repo), cmd="zsh", label="", target=None,
                                            direction="right")
    row = next(x for x in t.list_teammates()["teammates"] if x["role"] == "writer")
    assert row["status"] == "exited"
    s.set_state("myrepo", "writer", "idle")
    t.send_message("writer", "hi")
    assert fake_adapter.prompts == []            # never typed into someone else's pane
    out = t.shutdown_teammate("writer")
    assert out["pane_closed"] is False and r["pane_id"] in fake_adapter.panes  # not closed
    r2 = t.spawn_teammate("writer", "task", cwd=str(repo))  # respawn allowed, worktree reused
    assert r2["pane_id"] != r["pane_id"] and r2["worktree_created"] is False
