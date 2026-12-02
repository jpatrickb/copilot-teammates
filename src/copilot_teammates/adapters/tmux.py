"""tmux backend. State is hook-driven (tmux has no notion of agent state)."""

from __future__ import annotations

import os
import time

from .base import Adapter, AgentState, PromptResult, AdapterError, run

DETACHED_SESSION = "copilot-teams"


class TmuxAdapter(Adapter):
    name = "tmux"

    def __init__(self, submit_delay_sec: float = 0.15):
        self.submit_delay_sec = submit_delay_sec

    def current_pane_id(self) -> str | None:
        return os.environ.get("TMUX_PANE") if os.environ.get("TMUX") else None

    def _session_exists(self, name: str) -> bool:
        return run(["tmux", "has-session", "-t", name], check=False).returncode == 0

    def spawn_pane(self, cwd, cmd, label, *, target_pane=None, direction="right", env=None):
        env_args: list[str] = []
        for k, v in (env or {}).items():
            env_args += ["-e", f"{k}={v}"]
        fmt = ["-P", "-F", "#{pane_id}"]
        target = target_pane or self.current_pane_id()
        if target:
            flag = "-h" if direction == "right" else "-v"
            args = ["tmux", "split-window", flag, "-d", "-t", target, "-c", cwd, *env_args, *fmt]
        elif self._session_exists(DETACHED_SESSION):
            # Not inside tmux: collect teammates as windows of a detached session.
            args = ["tmux", "new-window", "-d", "-t", DETACHED_SESSION, "-n", label,
                    "-c", cwd, *env_args, *fmt]
        else:
            args = ["tmux", "new-session", "-d", "-s", DETACHED_SESSION, "-n", label,
                    "-c", cwd, *env_args, *fmt]
        pane_id = run(args).stdout.strip()
        if not pane_id.startswith("%"):
            raise AdapterError(f"unexpected tmux pane id {pane_id!r}")
        run(["tmux", "select-pane", "-t", pane_id, "-T", label], check=False)
        self._type(pane_id, cmd)
        return pane_id

    def _type(self, pane_id: str, text: str) -> None:
        # -l sends the text literally (no key-name lookup); Enter goes separately so the
        # TUI sees a distinct submit after the paste.
        run(["tmux", "send-keys", "-t", pane_id, "-l", text])
        time.sleep(self.submit_delay_sec)
        run(["tmux", "send-keys", "-t", pane_id, "Enter"])

    def send_prompt(self, pane_id: str, text: str) -> PromptResult:
        if not self.pane_exists(pane_id):
            return PromptResult("error", f"tmux pane {pane_id} not found")
        try:
            self._type(pane_id, text.replace("\n", " "))
        except AdapterError as e:
            return PromptResult("error", str(e))
        return PromptResult("sent")

    def get_state(self, pane_id: str) -> AgentState | None:
        return None

    def pane_cwd(self, pane_id: str) -> str | None:
        proc = run(["tmux", "display-message", "-p", "-t", pane_id, "#{pane_current_path}"],
                   check=False)
        return proc.stdout.strip() or None if proc.returncode == 0 else None

    def pane_exists(self, pane_id: str) -> bool:
        proc = run(["tmux", "display-message", "-p", "-t", pane_id, "#{pane_id}"], check=False)
        return proc.returncode == 0 and proc.stdout.strip() == pane_id

    def close_pane(self, pane_id: str) -> None:
        if self.pane_exists(pane_id):
            run(["tmux", "kill-pane", "-t", pane_id])
