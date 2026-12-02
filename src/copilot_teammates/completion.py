"""Accountable completion: the checks behind ``report_done`` and transcript reading for the
idle notice sent by the ``agentStop`` hook."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path

COMMITS_CHECK = "commits"
OUTPUT_TAIL_CHARS = 3000
TRANSCRIPT_TAIL_CHARS = 1500
NO_TRANSCRIPT = "(no transcript available)"


@dataclass
class CheckResult:
    name: str
    passed: bool
    exit_code: int | None  # None when the command timed out or couldn't start
    output: str            # tail of the combined stdout/stderr

    def tail(self, chars: int) -> str:
        return self.output[-chars:] if len(self.output) > chars else self.output


def _tail(text: str, chars: int = OUTPUT_TAIL_CHARS) -> str:
    text = text.strip()
    return ("..." + text[-chars:]) if len(text) > chars else text


def _git(worktree: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=worktree, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace")


def short_head(worktree: str) -> str | None:
    proc = _git(worktree, "rev-parse", "--short", "HEAD")
    return proc.stdout.strip() if proc.returncode == 0 else None


def commits_check(worktree: str, base: str | None) -> CheckResult:
    """Pass iff the worktree is clean and HEAD has at least one commit not in ``base``.
    Without a (resolvable) base only a clean tree is required."""
    status = _git(worktree, "status", "--porcelain")
    if status.returncode != 0:
        return CheckResult(COMMITS_CHECK, False, status.returncode,
                           _tail(status.stderr or status.stdout))
    if status.stdout.strip():
        return CheckResult(COMMITS_CHECK, False, 1, _tail(
            "Uncommitted changes in the worktree (commit them, or remove stray files):\n"
            + status.stdout))
    if not base:
        return CheckResult(COMMITS_CHECK, True, 0, "Working tree clean (base unknown; "
                                                   "commit count not checked).")
    count = _git(worktree, "rev-list", "--count", f"{base}..HEAD")
    if count.returncode != 0:
        return CheckResult(COMMITS_CHECK, True, 0, f"Working tree clean (base {base!r} not "
                                                   "found; commit count not checked).")
    n = int(count.stdout.strip() or 0)
    if n < 1:
        return CheckResult(COMMITS_CHECK, False, 1,
                           f"Working tree clean, but there are no commits since {base}. "
                           "Commit your work to your branch.")
    return CheckResult(COMMITS_CHECK, True, 0,
                       f"Working tree clean; {n} commit(s) since {base}.")


def command_check(worktree: str, command: str, timeout: float) -> CheckResult:
    """Run ``command`` with ``sh -c`` in ``worktree``. stdin is closed (the MCP server's stdin
    is the JSON-RPC stream) and the whole process group is killed on timeout."""
    try:
        proc = subprocess.Popen(["sh", "-c", command], cwd=worktree, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True)
    except OSError as e:
        return CheckResult(command, False, None, f"could not run the check: {e}")
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out, _ = proc.communicate()
        text = out.decode(errors="replace")
        return CheckResult(command, False, None,
                           _tail(f"{text}\n(timed out after {timeout:g}s)"))
    return CheckResult(command, proc.returncode == 0, proc.returncode,
                       _tail(out.decode(errors="replace")))


def run_done_check(worktree: str, check: str | None, base: str | None,
                   timeout: float) -> CheckResult:
    """A custom command replaces the built-in commits check (it does not add to it)."""
    check = (check or COMMITS_CHECK).strip() or COMMITS_CHECK
    if check == COMMITS_CHECK:
        return commits_check(worktree, base)
    return command_check(worktree, check, timeout)


def _iso_ms(value) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
    except ValueError:
        return None


def _scan_transcript(path: Path) -> tuple[str | None, float | None]:
    """(last non-empty assistant text, timestamp in ms of the last assistant.turn_end)."""
    last = None
    turn_end = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if "assistant." not in line:  # cheap pre-filter; most lines are skipped
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            kind = rec.get("type")
            if kind == "assistant.turn_end":
                turn_end = _iso_ms(rec.get("timestamp")) or turn_end
            elif kind == "assistant.message":
                data = rec.get("data")
                content = data.get("content") if isinstance(data, dict) else None
                if isinstance(content, str) and content.strip():
                    last = content.strip()
    return last, turn_end


def last_assistant_message(transcript_path: str | None,
                           limit: int = TRANSCRIPT_TAIL_CHARS,
                           stop_ms: float | None = None,
                           wait_sec: float = 2.0) -> str:
    """Text of the last non-empty ``assistant.message`` in a Copilot CLI transcript (JSONL).

    Copilot appends the turn's final message at the same moment it starts the agentStop
    hook (observed 3 ms apart), so with ``stop_ms`` (the hook payload's timestamp) we wait up
    to ``wait_sec`` for the ``assistant.turn_end`` of the stopping turn before reading.
    """
    if not transcript_path:
        return NO_TRANSCRIPT
    path = Path(transcript_path)
    deadline = time.monotonic() + (wait_sec if stop_ms else 0)
    while True:
        try:
            last, turn_end = _scan_transcript(path)
        except OSError:
            last, turn_end = None, None
        caught_up = stop_ms is None or (turn_end is not None and turn_end >= stop_ms - 1000)
        if caught_up or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    if last is None:
        return NO_TRANSCRIPT
    return last if len(last) <= limit else "..." + last[-limit:]
