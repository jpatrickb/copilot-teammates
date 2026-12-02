"""Backend selection: explicit config/env > Herdr env > tmux env > available binary."""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping

from .base import Adapter, AdapterError, AgentState, PromptResult
from .herdr import HerdrAdapter
from .tmux import TmuxAdapter

__all__ = ["Adapter", "AdapterError", "AgentState", "PromptResult", "HerdrAdapter",
           "TmuxAdapter", "detect_backend", "get_adapter"]


def detect_backend(configured: str = "auto", env: Mapping[str, str] | None = None,
                   which=shutil.which) -> str:
    if env is None:
        env = os.environ
    if configured and configured != "auto":
        return configured
    if env.get("HERDR_ENV") == "1" or env.get("HERDR_PANE_ID"):
        return "herdr"
    if env.get("TMUX"):
        return "tmux"
    for name in ("herdr", "tmux"):
        if which(name):
            return name
    raise AdapterError("no multiplexer found: install herdr or tmux, or set TEAMMATE_BACKEND")


def get_adapter(name: str) -> Adapter:
    if name == "herdr":
        return HerdrAdapter()
    if name == "tmux":
        return TmuxAdapter()
    raise AdapterError(f"unknown backend {name!r}")
