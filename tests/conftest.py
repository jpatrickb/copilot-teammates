import subprocess
from pathlib import Path

import pytest

from copilot_teammates import team as team_mod
from copilot_teammates.adapters.base import Adapter, PromptResult


class FakeAdapter(Adapter):
    name = "fake"

    def __init__(self):
        self.panes: dict[str, dict] = {}
        self.prompts: list[tuple[str, str]] = []
        self.live_state: dict[str, str | None] = {}
        self.prompt_status = "sent"
        self.caller = "%lead"
        self._n = 0

    def current_pane_id(self):
        return self.caller

    def spawn_pane(self, cwd, cmd, label, *, target_pane=None, direction="right", env=None):
        self._n += 1
        pid = f"%{self._n}"
        self.panes[pid] = dict(cwd=cwd, cmd=cmd, label=label, target=target_pane, direction=direction)
        return pid

    def send_prompt(self, pane_id, text):
        self.prompts.append((pane_id, text))
        return PromptResult(self.prompt_status)

    def get_state(self, pane_id):
        return self.live_state.get(pane_id)

    def pane_cwd(self, pane_id):
        return self.panes.get(pane_id, {}).get("cwd")

    def pane_exists(self, pane_id):
        return pane_id in self.panes or pane_id == self.caller

    def close_pane(self, pane_id):
        self.panes.pop(pane_id, None)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    for var in ("HERDR_ENV", "HERDR_PANE_ID", "TMUX", "TMUX_PANE", "TEAMMATE_TEAM_ID",
                "TEAMMATE_ROLE", "TEAMMATE_BACKEND"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))
    monkeypatch.setenv("TEAMMATE_HOME", str(tmp_path / "teams"))
    (tmp_path / "copilot-home").mkdir()
    return tmp_path


@pytest.fixture
def fake_adapter(monkeypatch):
    fake = FakeAdapter()
    monkeypatch.setattr(team_mod, "get_adapter", lambda name: fake)
    monkeypatch.setattr(team_mod, "detect_backend", lambda configured="auto": "fake")
    return fake


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "myrepo"
    root.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "Test")
    (root / "README.md").write_text("hi\n")
    run("add", ".")
    run("commit", "-qm", "init")
    return root
