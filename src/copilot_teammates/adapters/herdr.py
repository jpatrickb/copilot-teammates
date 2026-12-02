"""Herdr backend: uses Herdr's agent detection for state and `agent prompt` for safe submits."""

from __future__ import annotations

import json
import os

from .base import Adapter, AgentState, AdapterError, PromptResult, run

_STATE_MAP: dict[str, AgentState] = {
    "working": "busy",
    "idle": "idle",
    "done": "idle",
    "blocked": "blocked",
}


def _parse(proc) -> dict:
    out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    try:
        return json.loads(out) if out else {}
    except json.JSONDecodeError:
        return {"error": {"code": "unparseable", "message": out}}


class HerdrAdapter(Adapter):
    name = "herdr"

    def current_pane_id(self) -> str | None:
        return os.environ.get("HERDR_PANE_ID") or None

    def _call(self, *args: str, check: bool = True) -> dict:
        proc = run(["herdr", *args], check=False)
        data = _parse(proc)
        if check and (proc.returncode != 0 or "error" in data):
            err = data.get("error", {})
            raise AdapterError(f"herdr {' '.join(args[:2])}: {err.get('code')}: {err.get('message')}")
        return data

    def spawn_pane(self, cwd, cmd, label, *, target_pane=None, direction="right", env=None):
        args = ["pane", "split"]
        target = target_pane or self.current_pane_id()
        if target:
            args.append(target)
        args += ["--direction", direction, "--cwd", cwd, "--no-focus"]
        for k, v in (env or {}).items():
            args += ["--env", f"{k}={v}"]
        data = self._call(*args)
        pane_id = data["result"]["pane"]["pane_id"]
        self._call("pane", "rename", pane_id, label, check=False)
        # `pane run` rejects commands longer than the tty's canonical line limit on macOS,
        # so callers pass a short launcher invocation rather than the full prompt.
        self._call("pane", "run", pane_id, cmd)
        return pane_id

    def send_prompt(self, pane_id: str, text: str) -> PromptResult:
        proc = run(["herdr", "agent", "prompt", pane_id, text], check=False)
        data = _parse(proc)
        if proc.returncode == 0 and "error" not in data:
            return PromptResult("sent")
        code = data.get("error", {}).get("code", "")
        msg = data.get("error", {}).get("message", "")
        if code == "agent_blocked":
            return PromptResult("blocked", msg)
        if code in ("agent_not_found", "not_an_agent", "agent_not_detected"):
            # Herdr hasn't recognised the agent (yet): fall back to raw pane input.
            try:
                self._call("pane", "send-text", pane_id, text)
                self._call("pane", "send-keys", pane_id, "enter")
                return PromptResult("sent", "raw pane input (agent not detected)")
            except AdapterError as e:
                return PromptResult("error", str(e))
        return PromptResult("error", f"{code}: {msg}")

    def get_state(self, pane_id: str) -> AgentState | None:
        data = self._call("pane", "get", pane_id, check=False)
        pane = data.get("result", {}).get("pane")
        if not pane or not pane.get("agent"):
            return None
        return _STATE_MAP.get(pane.get("agent_status", ""))

    def pane_cwd(self, pane_id: str) -> str | None:
        pane = self._call("pane", "get", pane_id, check=False).get("result", {}).get("pane") or {}
        return pane.get("foreground_cwd") or pane.get("cwd")

    def pane_exists(self, pane_id: str) -> bool:
        data = self._call("pane", "get", pane_id, check=False)
        return bool(data.get("result", {}).get("pane"))

    def close_pane(self, pane_id: str) -> None:
        if self.pane_exists(pane_id):
            self._call("pane", "close", pane_id)

    @staticmethod
    def report_state(pane_id: str, state: str, message: str | None = None) -> None:
        """Mirror our hook-tracked state into Herdr's sidebar (best effort)."""
        herdr_state = {"busy": "working", "idle": "idle", "blocked": "blocked"}.get(state, "unknown")
        args = ["herdr", "pane", "report-agent", pane_id, "--source", "copilot-teammates",
                "--agent", "copilot", "--state", herdr_state]
        if message:
            args += ["--message", message]
        run(args, check=False, timeout=5)
