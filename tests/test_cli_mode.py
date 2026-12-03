"""interface = "cli": agents drive the team through `copilot-team` commands, no MCP server."""

import io
import json
from pathlib import Path
from types import SimpleNamespace

from copilot_teammates import cli
from copilot_teammates.config import Config
from copilot_teammates.hooks import handle
from copilot_teammates.store import Store
from copilot_teammates.team import CLI_GUIDE, lead_brief, resolve_identity


def as_lead(monkeypatch, repo):
    monkeypatch.setenv("TEAMMATE_INTERFACE", "cli")
    monkeypatch.setenv("TMUX", "x")
    monkeypatch.setenv("TMUX_PANE", "%lead")
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "myrepo")
    monkeypatch.setenv("TEAMMATE_ROLE", "lead")
    monkeypatch.chdir(repo)


def as_teammate(monkeypatch, role, worktree):
    monkeypatch.setenv("TEAMMATE_ROLE", role)
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.chdir(worktree)


def stdin(monkeypatch, text):
    monkeypatch.setattr("sys.stdin", io.StringIO(text))


def last_json(capsys):
    out = capsys.readouterr().out
    return json.loads(out[out.index("{"):])


def test_full_round_trip_through_cli(repo, fake_adapter, monkeypatch, capsys):
    as_lead(monkeypatch, repo)
    stdin(monkeypatch, "Write hello.txt.\nIt's got 'quotes' and $dollars.\n")
    assert cli.main(["spawn", "dev", "--done-check", "test -f hello.txt", "-"]) == 0
    spawned = last_json(capsys)
    wt = Path(spawned["worktree"])
    assert spawned["done_check"] == "test -f hello.txt"

    store = Store()
    dev = store.get_member("myrepo", "dev")
    assert dev.task.startswith("Write hello.txt.\nIt's got 'quotes' and $dollars.")
    bootstrap = (store.member_dir("myrepo", "dev") / "bootstrap.md").read_text()
    assert CLI_GUIDE in bootstrap and 'MCP server "teammates"' not in bootstrap

    as_teammate(monkeypatch, "dev", wt)
    assert cli.main(["send", "lead", "what", "format?"]) == 0
    assert cli.main(["report-done", "made it"]) == 1  # check fails: no hello.txt
    assert "Completion check failed" in capsys.readouterr().err
    (wt / "hello.txt").write_text("hi\n")
    assert cli.main(["report-done", "made", "hello.txt"]) == 0
    assert last_json(capsys)["status"] == "reported"

    as_lead(monkeypatch, repo)
    assert cli.main(["check-inbox"]) == 0
    inbox = last_json(capsys)
    assert [(m["from"], m["kind"]) for m in inbox["messages"]] == [("dev", "direct"), ("dev", "report")]
    assert cli.main(["teammates"]) == 0
    assert [t["role"] for t in last_json(capsys)["teammates"]] == ["lead", "dev"]


def test_send_outside_a_team_session_is_from_human(repo, fake_adapter, monkeypatch, capsys):
    as_lead(monkeypatch, repo)
    assert cli.main(["spawn", "dev", "task"]) == 0
    for var in ("TEAMMATE_TEAM_ID", "TEAMMATE_ROLE", "TMUX", "TMUX_PANE"):
        monkeypatch.delenv(var)
    assert cli.main(["send", "dev", "hello", "--team", "myrepo"]) == 0
    assert Store().peek_unread("myrepo", "dev")[0].from_role == "human"


def test_teammate_identified_by_worktree_without_env(repo, fake_adapter, monkeypatch, capsys):
    as_lead(monkeypatch, repo)
    assert cli.main(["spawn", "dev", "task"]) == 0
    wt = Path(last_json(capsys)["worktree"])
    for var in ("TEAMMATE_TEAM_ID", "TEAMMATE_ROLE", "TMUX", "TMUX_PANE"):
        monkeypatch.delenv(var)
    (wt / "sub").mkdir()
    me = resolve_identity(Store(), str(wt / "sub"))
    assert (me.team_id, me.role) == ("myrepo", "dev")
    assert resolve_identity(Store(), str(wt), derive=False) is None  # hooks stay env/pane-only
    monkeypatch.chdir(wt / "sub")
    assert cli.main(["send", "lead", "from", "my", "worktree"]) == 0
    assert Store().peek_unread("myrepo", "lead")[-1].from_role == "dev"


def test_text_after_options_and_unknown_options():
    a = cli._parse(cli.build_parser(), ["spawn", "dev", "--model", "auto", "do", "it"])
    assert (a.role, a.model, a.task) == ("dev", "auto", ["do", "it"])
    a = cli._parse(cli.build_parser(), ["send", "lead", "--from", "qa", "-"])
    assert (a.sender, a.message) == ("qa", ["-"])
    for argv in (["spawn", "dev", "--model", "m", "x", "--bogus"], ["status", "extra"]):
        try:
            cli._parse(cli.build_parser(), argv)
        except SystemExit as e:
            assert e.code == 2
        else:
            raise AssertionError(argv)


def test_missing_text_is_an_error(repo, fake_adapter, monkeypatch, capsys):
    as_lead(monkeypatch, repo)
    monkeypatch.setattr("sys.stdin", None)
    assert cli.main(["spawn", "dev"]) == 1
    assert "no task given" in capsys.readouterr().err


def test_cli_briefs_and_wake_prompt(monkeypatch):
    mcp, cli_cfg = Config(), Config(interface="cli")
    assert CLI_GUIDE not in lead_brief(mcp, "t")
    assert lead_brief(cli_cfg, "t").endswith(CLI_GUIDE)
    assert "check_inbox tool" in mcp.wake_text(2, "dev")
    assert "copilot-team check-inbox" in cli_cfg.wake_text(2, "dev")
    assert Config(wake_prompt="{count} for {role}").wake_text(2, "dev") == "2 for dev"

    s = Store()
    s.ensure_team("t", "/r", "tmux")
    s.upsert_member("t", "lead", pane_id="%0", state="busy")
    s.upsert_member("t", "dev", pane_id="%1", state="starting")
    monkeypatch.setenv("TEAMMATE_TEAM_ID", "t")
    monkeypatch.setenv("TEAMMATE_ROLE", "dev")
    out = handle("sessionStart", {"source": "new"}, s, Config(interface="cli", mirror_herdr_state=False))
    assert CLI_GUIDE in out["additionalContext"]
    assert "teammates MCP tools" not in out["additionalContext"]


def test_interface_from_env_and_validation(monkeypatch):
    monkeypatch.setenv("TEAMMATE_INTERFACE", "CLI")
    assert Config.load().cli
    monkeypatch.setenv("TEAMMATE_INTERFACE", "carrier-pigeon")
    try:
        Config.load()
    except ValueError as e:
        assert "interface" in str(e)
    else:
        raise AssertionError("expected ValueError")


def test_install_cli_skips_mcp_and_sets_interface(isolated_env):
    home = isolated_env / "copilot-home"
    (home / "teammates.json").write_text(json.dumps({"copilot_args": ["--allow-all-tools"]}))
    (home / "mcp-config.json").write_text(json.dumps(
        {"mcpServers": {"other": {"command": "x"}, "teammates": {"command": "y"}}}))
    assert cli.main(["install", "--cli"]) == 0
    assert (home / "hooks" / "copilot-teammates.json").exists()
    assert json.loads((home / "teammates.json").read_text()) == {
        "copilot_args": ["--allow-all-tools"], "interface": "cli"}
    assert set(json.loads((home / "mcp-config.json").read_text())["mcpServers"]) == {"other"}
    assert cli.main(["install", "--cli", "--project", str(isolated_env)]) == 2


def test_lead_runs_watcher_in_cli_mode(repo, monkeypatch):
    monkeypatch.setenv("TEAMMATE_INTERFACE", "cli")
    monkeypatch.chdir(repo)
    started = []
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/true")
    monkeypatch.setattr(cli, "_watch_team", lambda cfg, team, stop: started.append(team))
    monkeypatch.setattr(cli.os, "execvpe", lambda *a: (_ for _ in ()).throw(AssertionError("exec")))

    class Proc:
        def __init__(self, argv, env):
            self.env = env

        def wait(self):
            assert self.env["TEAMMATE_ROLE"] == "lead"
            return 3

    monkeypatch.setattr(cli, "subprocess", SimpleNamespace(Popen=Proc))
    assert cli.main(["lead", "--team", "orders"]) == 3
    assert started == ["orders"]
