"""Configuration: ~/.copilot/teammates.json merged with environment overrides."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

VALID_BACKENDS = ("auto", "herdr", "tmux")
VALID_INTERFACES = ("mcp", "cli")

ENV_TEAM = "TEAMMATE_TEAM_ID"
ENV_ROLE = "TEAMMATE_ROLE"
ENV_BACKEND = "TEAMMATE_BACKEND"
ENV_HOME = "TEAMMATE_HOME"  # override state dir (tests, isolated setups)
ENV_INTERFACE = "TEAMMATE_INTERFACE"
LEAD_ROLE = "lead"

_NAME_RE = re.compile(r"[^a-z0-9_-]+")


def slugify(value: str, max_len: int = 32) -> str:
    """Lower-case identifier safe for branch names, paths and Herdr agent names."""
    s = _NAME_RE.sub("-", value.strip().lower()).strip("-_")
    if not s:
        raise ValueError(f"cannot derive an identifier from {value!r}")
    if not s[0].isalpha():
        s = "t-" + s
    return s[:max_len].rstrip("-_")


def copilot_home() -> Path:
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")


def state_home() -> Path:
    return Path(os.environ.get(ENV_HOME) or copilot_home() / "teams")


@dataclass
class Config:
    backend: str = "auto"
    # How agents reach the team tools: "mcp" (the teammates MCP server) or "cli" (shell
    # commands of `copilot-team`, for setups where policy blocks custom MCP servers).
    interface: str = "mcp"
    # Template for teammate worktrees. Placeholders: {repo_root} {repo_parent} {repo_name} {team} {role}
    worktree_root: str = "{repo_parent}/.worktrees/{repo_name}/{team}/{role}"
    # Branch created for each teammate when spawn_teammate gets no branch.
    branch_template: str = "teammates/{team}/{role}"
    copilot_command: str = "copilot"
    # Extra args for teammate sessions (e.g. permission rules) and for `copilot-team lead`.
    copilot_args: list[str] = field(default_factory=list)
    lead_copilot_args: list[str] = field(default_factory=list)
    # Per-role teammate settings: {"<role>": {"agent": ..., "model": ..., "copilot_args": [...]}}.
    # spawn_teammate's agent/model arguments win over these; copilot_args are appended.
    roles: dict[str, dict] = field(default_factory=dict)
    # --model for teammates when neither spawn_teammate nor roles[role] names one.
    default_model: str | None = None
    # Replaces the built-in lead brief injected at the lead's sessionStart (None = default).
    lead_instructions: str | None = None
    # Appended to every teammate's bootstrap prompt (house rules, test commands, ...).
    teammate_instructions: str | None = None
    split_direction: str = "right"
    # Mirror busy/idle/blocked into `herdr pane report-agent` from the hooks.
    mirror_herdr_state: bool = True
    # Run the idle-wake watcher thread inside the lead's MCP server.
    watcher: bool = True
    watcher_interval_sec: float = 3.0
    # Don't send a second wake prompt to the same idle teammate within this window.
    wake_cooldown_sec: float = 45.0
    # Prompt typed into an idle teammate's pane ({count}, {role}). None = built-in default.
    wake_prompt: str | None = None
    # Max bytes of messages inlined by postToolUse (Copilot caps additionalContext at 10 KB).
    inline_budget_bytes: int = 8000
    remove_worktrees_on_cleanup: bool = False
    # Completion check run by report_done when spawn_teammate set no per-teammate done_check.
    # "commits" = clean worktree plus at least one commit beyond the base; anything else is a
    # shell command run with `sh -c` in the teammate's worktree (exit 0 = pass).
    done_check: str = "commits"
    done_check_timeout_sec: float = 600.0

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        path = path or copilot_home() / "teammates.json"
        data: dict = {}
        if path.exists():
            try:
                data = json.loads(path.read_text() or "{}")
            except json.JSONDecodeError as e:
                raise ValueError(f"{path}: invalid JSON: {e}") from e
        known = {f for f in cls.__dataclass_fields__}
        cfg = cls(**{k: v for k, v in data.items() if k in known})
        env_backend = os.environ.get(ENV_BACKEND)
        if env_backend:
            cfg.backend = env_backend
        cfg.backend = cfg.backend.lower()
        if cfg.backend not in VALID_BACKENDS:
            raise ValueError(f"backend must be one of {VALID_BACKENDS}, got {cfg.backend!r}")
        env_interface = os.environ.get(ENV_INTERFACE)
        if env_interface:
            cfg.interface = env_interface
        cfg.interface = cfg.interface.lower()
        if cfg.interface not in VALID_INTERFACES:
            raise ValueError(f"interface must be one of {VALID_INTERFACES}, got {cfg.interface!r}")
        if not isinstance(cfg.roles, dict) or not all(
            isinstance(v, dict) and isinstance(v.get("copilot_args", []), list)
            for v in cfg.roles.values()
        ):
            raise ValueError(f"{path}: roles must map role names to objects "
                             '({"agent": ..., "model": ..., "copilot_args": [...]})')
        return cfg

    @property
    def cli(self) -> bool:
        return self.interface == "cli"

    def wake_text(self, count: int, role: str) -> str:
        if self.wake_prompt:
            return self.wake_prompt.format(count=count, role=role)
        how = ("Run `copilot-team check-inbox` in your shell" if self.cli
               else "Call the check_inbox tool")
        return (f"You have {count} new teammate message(s). {how}, act on the messages, "
                "then continue your task.")

    def role_config(self, role: str) -> dict:
        """Settings for ``role`` (an already-slugified name); keys are matched slugified."""
        for name, settings in self.roles.items():
            try:
                if slugify(name) == role:
                    return settings
            except ValueError:
                continue
        return {}
