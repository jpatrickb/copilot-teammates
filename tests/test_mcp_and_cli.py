import io
import json

import pytest

from copilot_teammates import cli
from copilot_teammates.adapters import AdapterError, detect_backend
from copilot_teammates.mcp_server import Server


def rpc(server, *reqs):
    inp = io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n")
    out = io.StringIO()
    server.serve(inp, out)
    return [json.loads(l) for l in out.getvalue().splitlines()]


def test_detect_backend_precedence():
    none = lambda name: None
    assert detect_backend("tmux", {"HERDR_ENV": "1"}, none) == "tmux"
    assert detect_backend("auto", {"HERDR_ENV": "1", "TMUX": "x"}, none) == "herdr"
    assert detect_backend("auto", {"HERDR_PANE_ID": "w1:p1"}, none) == "herdr"
    assert detect_backend("auto", {"TMUX": "x"}, none) == "tmux"
    assert detect_backend("auto", {}, lambda n: "/bin/tmux" if n == "tmux" else None) == "tmux"
    assert detect_backend("auto", {}, lambda n: "/bin/x") == "herdr"
    with pytest.raises(AdapterError):
        detect_backend("auto", {}, none)


def test_mcp_protocol_round_trip(repo, fake_adapter, monkeypatch):
    monkeypatch.setenv("TMUX", "x")
    monkeypatch.setenv("TMUX_PANE", "%lead")
    server = Server(cwd=str(repo))
    server.cfg.watcher = False
    out = rpc(
        server,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "spawn_teammate", "arguments": {"role": "dev", "task": "do it"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "send_message", "arguments": {"to_role": "dev", "message": "hi"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
         "params": {"name": "list_teammates", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
         "params": {"name": "send_message", "arguments": {"to_role": "ghost", "message": "x"}}},
        {"jsonrpc": "2.0", "id": 7, "method": "nope"},
    )
    by_id = {r["id"]: r for r in out}
    assert len(out) == 7  # notification gets no response
    assert by_id[1]["result"]["protocolVersion"] == "2025-06-18"
    names = {t["name"] for t in by_id[2]["result"]["tools"]}
    assert {"spawn_teammate", "send_message", "broadcast_message", "check_inbox",
            "list_teammates", "shutdown_teammate"} <= names
    assert by_id[3]["result"]["structuredContent"]["role"] == "dev"
    assert by_id[4]["result"]["structuredContent"]["delivery"].startswith("queued")
    roles = [t["role"] for t in by_id[5]["result"]["structuredContent"]["teammates"]]
    assert roles == ["lead", "dev"]
    spawn = next(t for t in by_id[2]["result"]["tools"] if t["name"] == "spawn_teammate")
    assert {"agent", "model", "resume"} <= set(spawn["inputSchema"]["properties"])
    assert by_id[3]["result"]["structuredContent"]["resumed"] is False
    assert by_id[6]["result"]["isError"] is True
    assert by_id[7]["error"]["code"] == -32601


def test_mcp_spawn_passes_agent_model_resume(repo, fake_adapter, monkeypatch):
    monkeypatch.setenv("TMUX", "x")
    monkeypatch.setenv("TMUX_PANE", "%lead")
    server = Server(cwd=str(repo))
    seen = {}
    monkeypatch.setattr("copilot_teammates.team.Team.spawn_teammate",
                        lambda self, *a, **kw: seen.update(args=a, kw=kw) or {"ok": True})
    server.call_tool("spawn_teammate", {"role": "dev", "task": "t", "agent": "rev",
                                        "model": "auto", "resume": False})
    assert seen["kw"]["agent"] == "rev" and seen["kw"]["model"] == "auto"
    assert seen["kw"]["resume"] is False
    server.call_tool("spawn_teammate", {"role": "dev", "task": "t"})
    assert seen["kw"]["agent"] is None and seen["kw"]["resume"] is True


def test_install_writes_hooks_and_merges_mcp_config(isolated_env, capsys):
    home = isolated_env / "copilot-home"
    (home / "mcp-config.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}))
    assert cli.main(["install"]) == 0
    hooks = json.loads((home / "hooks" / "copilot-teammates.json").read_text())
    assert hooks["version"] == 1
    assert set(hooks["hooks"]) == {"sessionStart", "userPromptSubmitted", "postToolUse",
                                   "agentStop", "notification", "sessionEnd"}
    assert "copilot_teammates.hooks agentStop" in hooks["hooks"]["agentStop"][0]["bash"]
    mcp = json.loads((home / "mcp-config.json").read_text())
    assert set(mcp["mcpServers"]) == {"other", "teammates"}
    assert (home / "mcp-config.json.bak").exists()
    assert cli.main(["uninstall"]) == 0
    assert not (home / "hooks" / "copilot-teammates.json").exists()
    assert set(json.loads((home / "mcp-config.json").read_text())["mcpServers"]) == {"other"}


def test_cli_status_send_log(repo, fake_adapter, monkeypatch, capsys):
    from copilot_teammates.config import Config
    from copilot_teammates.store import Store
    from copilot_teammates.team import Identity, Team

    s = Store()
    Team(s, Config(), Identity("myrepo", "lead", "%lead", False)).spawn_teammate(
        "dev", "task", cwd=str(repo))
    assert cli.main(["send", "dev", "hello", "there", "--team", "myrepo"]) == 0
    assert cli.main(["log", "--team", "myrepo"]) == 0
    out = capsys.readouterr().out
    assert "human -> dev [UNREAD]" in out and "hello there" in out
    assert cli.main(["inbox", "dev", "--team", "myrepo"]) == 0
    assert cli.main(["send", "dev", "x", "--team", "nope"]) == 1


def test_cli_status_handles_lead_without_branch(repo, fake_adapter, capsys):
    from copilot_teammates.config import Config
    from copilot_teammates.store import Store
    from copilot_teammates.team import Identity, Team

    s = Store()
    Team(s, Config(), Identity("myrepo", "lead", "%lead", False)).spawn_teammate(
        "dev", "task", cwd=str(repo))
    assert cli.main(["status", "--team", "myrepo"]) == 0
    out = capsys.readouterr().out
    assert "lead" in out and "teammates/myrepo/dev" in out and "Copilot is still launching" in out


def test_install_from_source_checkout_sets_pythonpath(isolated_env, monkeypatch):
    monkeypatch.setattr(cli, "_source_path", lambda: "/opt/ct/src")
    assert cli.main(["install"]) == 0
    home = isolated_env / "copilot-home"
    hooks = json.loads((home / "hooks" / "copilot-teammates.json").read_text())
    assert hooks["hooks"]["sessionStart"][0]["bash"].startswith("PYTHONPATH=/opt/ct/src ")
    mcp = json.loads((home / "mcp-config.json").read_text())
    assert mcp["mcpServers"]["teammates"]["env"] == {"PYTHONPATH": "/opt/ct/src"}
