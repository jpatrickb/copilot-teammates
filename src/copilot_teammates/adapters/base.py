"""Multiplexer adapter interface shared by the tmux and Herdr backends."""

from __future__ import annotations

import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

AgentState = Literal["busy", "idle", "blocked"]


class AdapterError(RuntimeError):
    pass


@dataclass
class PromptResult:
    status: Literal["sent", "blocked", "error"]
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "sent"


def run(args: list[str], check: bool = True, timeout: float = 30) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise AdapterError(f"{args[0]} not found on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise AdapterError(f"timed out: {' '.join(args)}") from e
    if check and proc.returncode != 0:
        raise AdapterError(
            f"`{' '.join(args)}` failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )
    return proc


class Adapter(ABC):
    name: str

    @abstractmethod
    def current_pane_id(self) -> str | None:
        """Pane hosting the calling process, if it can be determined."""

    @abstractmethod
    def spawn_pane(self, cwd: str, cmd: str, label: str, *, target_pane: str | None = None,
                   direction: str = "right", env: dict[str, str] | None = None) -> str:
        """Create a pane next to ``target_pane`` (default: the caller's), run ``cmd``, return its id."""

    @abstractmethod
    def send_prompt(self, pane_id: str, text: str) -> PromptResult:
        """Type ``text`` into the agent in ``pane_id`` and submit it."""

    @abstractmethod
    def get_state(self, pane_id: str) -> AgentState | None:
        """Authoritative agent state from the multiplexer, or None if it cannot tell
        (callers then fall back to the hook-maintained state in the store)."""

    @abstractmethod
    def pane_exists(self, pane_id: str) -> bool: ...

    def pane_cwd(self, pane_id: str) -> str | None:
        """Working directory of the pane's foreground process, if known."""
        return None

    @abstractmethod
    def close_pane(self, pane_id: str) -> None: ...
