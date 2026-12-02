"""SQLite (WAL) state store shared by the MCP servers, hooks and CLI of every teammate.

Concurrency model: every read-modify-write that matters for queue semantics runs inside
``BEGIN IMMEDIATE`` so that SQLite serialises it against other writers. In particular

* ``send_message`` inserts the message *and* reads the target's state in one transaction;
* the ``agentStop`` hook calls ``drain_or_idle`` which, in one transaction, either takes the
  unread messages or flips the member to ``idle``.

Because those two transactions are serialised, a message can never be stranded: either the
hook sees it (and delivers it before the turn ends), or the sender sees ``idle`` (and wakes
the teammate).
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Generator

from .config import state_home

STATES = ("starting", "busy", "idle", "blocked", "exited")

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    team_id     TEXT PRIMARY KEY,
    repo_root   TEXT,
    backend     TEXT,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    team_id         TEXT NOT NULL,
    role            TEXT NOT NULL,
    pane_id         TEXT,
    backend         TEXT,
    worktree        TEXT,
    branch          TEXT,
    task            TEXT,
    state           TEXT NOT NULL DEFAULT 'starting',
    state_at        REAL,
    session_id      TEXT,
    wake_pending_at REAL,
    active          INTEGER NOT NULL DEFAULT 1,
    created_at      REAL NOT NULL,
    PRIMARY KEY (team_id, role)
);
CREATE INDEX IF NOT EXISTS members_pane ON members(pane_id) WHERE active = 1;
CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id       TEXT NOT NULL,
    from_role     TEXT NOT NULL,
    to_role       TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'direct',
    body          TEXT NOT NULL,
    created_at    REAL NOT NULL,
    delivered_at  REAL,
    delivered_via TEXT
);
CREATE INDEX IF NOT EXISTS messages_unread ON messages(team_id, to_role) WHERE delivered_at IS NULL;
"""

# Columns added to ``members`` after the original schema. Store.__init__ adds whichever are
# missing (fresh and pre-existing databases alike), so new columns go here, not in SCHEMA.
# Each needs a matching field (default None) on ``Member``.
MEMBER_COLUMNS: list[tuple[str, str]] = [
    ("agent", "TEXT"),            # Copilot custom agent (--agent)
    ("model", "TEXT"),            # Copilot model (--model)
    ("done_check", "TEXT"),       # completion check for report_done (None = config default)
    ("base", "TEXT"),             # ref the teammate's branch was created from
    ("reported_at", "REAL"),      # last verified report_done
    ("turn_started_at", "REAL"),  # start of the current turn (idle-notice suppression)
]

# How check_inbox, hooks and the CLI label message kinds ("direct" has no label).
KIND_LABELS = {
    "broadcast": "broadcast",
    "report": "verified report",
    "idle_notice": "idle notice",
}


@dataclass
class Member:
    team_id: str
    role: str
    pane_id: str | None
    backend: str | None
    worktree: str | None
    branch: str | None
    task: str | None
    state: str
    state_at: float | None
    session_id: str | None
    wake_pending_at: float | None
    active: bool
    created_at: float
    agent: str | None = None
    model: str | None = None
    done_check: str | None = None
    base: str | None = None
    reported_at: float | None = None
    turn_started_at: float | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Member":
        d = {k: v for k, v in dict(row).items() if k in cls.__dataclass_fields__}
        d["active"] = bool(d["active"])
        known = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Message:
    id: int
    team_id: str
    from_role: str
    to_role: str
    kind: str
    body: str
    created_at: float
    delivered_at: float | None
    delivered_via: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Message":
        return cls(**dict(row))

    def render(self) -> str:
        ts = time.strftime("%H:%M:%S", time.localtime(self.created_at))
        label = KIND_LABELS.get(self.kind)
        tag = f" ({label})" if label else ""
        return f"[#{self.id} {ts} from {self.from_role}{tag}]\n{self.body}"


@dataclass
class SendResult:
    message_id: int
    target_state: str | None
    target_active: bool


class Store:
    def __init__(self, root: Path | None = None):
        self.root = Path(root or state_home())
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "state.db"
        self.conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=15000")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Add any ``MEMBER_COLUMNS`` missing from an existing database. The common case (nothing
        missing) is a read only, so hooks don't take the write lock on every start."""
        def missing(c: sqlite3.Connection) -> list[tuple[str, str]]:
            have = {r["name"] for r in c.execute("PRAGMA table_info(members)")}
            return [(n, d) for n, d in MEMBER_COLUMNS if n not in have]

        if not missing(self.conn):
            return
        with self.tx() as c:  # re-check under the lock: another process may have migrated
            for name, decl in missing(c):
                c.execute(f"ALTER TABLE members ADD COLUMN {name} {decl}")

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Generator[sqlite3.Connection, None, None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # ---- paths ---------------------------------------------------------------------------

    def team_dir(self, team_id: str) -> Path:
        d = self.root / team_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def member_dir(self, team_id: str, role: str) -> Path:
        d = self.team_dir(team_id) / "members" / role
        d.mkdir(parents=True, exist_ok=True)
        return d

    def log_event(self, team_id: str, event: str, **fields) -> None:
        rec = {"ts": time.time(), "event": event, **fields}
        with open(self.team_dir(team_id) / "events.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")

    # ---- teams & members -----------------------------------------------------------------

    def ensure_team(self, team_id: str, repo_root: str | None, backend: str | None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO teams(team_id, repo_root, backend, created_at) VALUES (?,?,?,?)"
                " ON CONFLICT(team_id) DO UPDATE SET"
                "  repo_root = COALESCE(teams.repo_root, excluded.repo_root),"
                "  backend = COALESCE(excluded.backend, teams.backend)",
                (team_id, repo_root, backend, time.time()),
            )

    def get_team(self, team_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM teams WHERE team_id=?", (team_id,)).fetchone()
        return dict(row) if row else None

    def list_teams(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM teams ORDER BY created_at")]

    def upsert_member(self, team_id: str, role: str, **fields) -> Member:
        now = time.time()
        cols = ["pane_id", "backend", "worktree", "branch", "task", "state", "session_id"]
        vals = {k: fields.get(k) for k in cols}
        state = vals["state"] or "starting"
        with self.tx() as c:
            c.execute(
                "INSERT INTO members(team_id, role, pane_id, backend, worktree, branch, task,"
                " state, state_at, session_id, active, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,1,?)"
                " ON CONFLICT(team_id, role) DO UPDATE SET"
                "  pane_id = COALESCE(excluded.pane_id, members.pane_id),"
                "  backend = COALESCE(excluded.backend, members.backend),"
                "  worktree = COALESCE(excluded.worktree, members.worktree),"
                "  branch = COALESCE(excluded.branch, members.branch),"
                "  task = COALESCE(excluded.task, members.task),"
                "  state = CASE WHEN ? THEN excluded.state ELSE members.state END,"
                "  state_at = CASE WHEN ? THEN excluded.state_at ELSE members.state_at END,"
                "  session_id = COALESCE(excluded.session_id, members.session_id),"
                "  active = 1",
                (
                    team_id, role, vals["pane_id"], vals["backend"], vals["worktree"],
                    vals["branch"], vals["task"], state, now, vals["session_id"], now,
                    fields.get("state") is not None, fields.get("state") is not None,
                ),
            )
        m = self.get_member(team_id, role)
        assert m is not None
        return m

    def set_member_fields(self, team_id: str, role: str, **fields) -> None:
        """Set columns verbatim (``None`` clears them, unlike ``upsert_member``)."""
        allowed = {"session_id"} | {name for name, _ in MEMBER_COLUMNS}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"cannot set member fields {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE members SET {assignments} WHERE team_id=? AND role=?",
                      (*fields.values(), team_id, role))

    def get_member(self, team_id: str, role: str) -> Member | None:
        row = self.conn.execute(
            "SELECT * FROM members WHERE team_id=? AND role=?", (team_id, role)
        ).fetchone()
        return Member.from_row(row) if row else None

    def list_members(self, team_id: str, include_inactive: bool = False) -> list[Member]:
        q = "SELECT * FROM members WHERE team_id=?"
        if not include_inactive:
            q += " AND active=1"
        q += " ORDER BY created_at"
        return [Member.from_row(r) for r in self.conn.execute(q, (team_id,))]

    def find_member_by_pane(self, pane_id: str) -> Member | None:
        row = self.conn.execute(
            "SELECT * FROM members WHERE pane_id=? AND active=1 ORDER BY created_at DESC LIMIT 1",
            (pane_id,),
        ).fetchone()
        return Member.from_row(row) if row else None

    def deactivate_member(self, team_id: str, role: str) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE members SET active=0, state='exited', state_at=? WHERE team_id=? AND role=?",
                (time.time(), team_id, role),
            )

    def set_state(self, team_id: str, role: str, state: str, session_id: str | None = None) -> None:
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}")
        with self.tx() as c:
            c.execute(
                "UPDATE members SET state=?, state_at=?, session_id=COALESCE(?, session_id),"
                " wake_pending_at = CASE WHEN ? = 'busy' THEN NULL ELSE wake_pending_at END"
                " WHERE team_id=? AND role=?",
                (state, time.time(), session_id, state, team_id, role),
            )

    # ---- messages ------------------------------------------------------------------------

    def send_message(
        self, team_id: str, from_role: str, to_role: str, body: str, kind: str = "direct"
    ) -> SendResult:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO messages(team_id, from_role, to_role, kind, body, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (team_id, from_role, to_role, kind, body, time.time()),
            )
            row = c.execute(
                "SELECT state, active FROM members WHERE team_id=? AND role=?", (team_id, to_role)
            ).fetchone()
        msg_id = int(cur.lastrowid or 0)
        self.log_event(team_id, "message", id=msg_id, frm=from_role, to=to_role, kind=kind, body=body)
        return SendResult(
            message_id=msg_id,
            target_state=row["state"] if row else None,
            target_active=bool(row["active"]) if row else False,
        )

    def unread_count(self, team_id: str, role: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE team_id=? AND to_role=? AND delivered_at IS NULL",
            (team_id, role),
        ).fetchone()[0]

    def peek_unread(self, team_id: str, role: str) -> list[Message]:
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE team_id=? AND to_role=? AND delivered_at IS NULL ORDER BY id",
            (team_id, role),
        )
        return [Message.from_row(r) for r in rows]

    def _take(self, c: sqlite3.Connection, team_id: str, role: str, via: str,
              budget_bytes: int | None) -> tuple[list[Message], int]:
        rows = c.execute(
            "SELECT * FROM messages WHERE team_id=? AND to_role=? AND delivered_at IS NULL ORDER BY id",
            (team_id, role),
        ).fetchall()
        taken: list[Message] = []
        used = 0
        for r in rows:
            m = Message.from_row(r)
            size = len(m.render().encode())
            if budget_bytes is not None and taken and used + size > budget_bytes:
                break
            taken.append(m)
            used += size
        if taken:
            now = time.time()
            c.executemany(
                "UPDATE messages SET delivered_at=?, delivered_via=? WHERE id=?",
                [(now, via, m.id) for m in taken],
            )
        return taken, len(rows) - len(taken)

    def take_unread(self, team_id: str, role: str, via: str,
                    budget_bytes: int | None = None) -> tuple[list[Message], int]:
        """Mark unread messages delivered and return (messages, remaining_unread)."""
        with self.tx() as c:
            return self._take(c, team_id, role, via, budget_bytes)

    def drain_or_idle(self, team_id: str, role: str, budget_bytes: int | None = None
                      ) -> tuple[list[Message], int]:
        """Turn-end boundary: atomically take unread messages, or mark the member idle."""
        with self.tx() as c:
            taken, remaining = self._take(c, team_id, role, "agentStop", budget_bytes)
            if not taken:
                c.execute(
                    "UPDATE members SET state='idle', state_at=? WHERE team_id=? AND role=?",
                    (time.time(), team_id, role),
                )
            return taken, remaining

    def claim_wake(self, team_id: str, role: str, cooldown_sec: float,
                   state_override: str | None = None) -> int:
        """If the member is idle with unread mail and no recent wake, claim the wake.

        Returns the unread count when this caller should send the wake prompt, else 0.
        ``state_override`` lets a backend with authoritative state (Herdr) supply it.
        """
        now = time.time()
        with self.tx() as c:
            row = c.execute(
                "SELECT state, active, wake_pending_at FROM members WHERE team_id=? AND role=?",
                (team_id, role),
            ).fetchone()
            if not row or not row["active"]:
                return 0
            state = state_override or row["state"]
            if state != "idle":
                return 0
            if row["wake_pending_at"] and now - row["wake_pending_at"] < cooldown_sec:
                return 0
            count = c.execute(
                "SELECT COUNT(*) FROM messages WHERE team_id=? AND to_role=? AND delivered_at IS NULL",
                (team_id, role),
            ).fetchone()[0]
            if count == 0:
                return 0
            c.execute(
                "UPDATE members SET wake_pending_at=? WHERE team_id=? AND role=?",
                (now, team_id, role),
            )
            return count

    def release_wake(self, team_id: str, role: str) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE members SET wake_pending_at=NULL WHERE team_id=? AND role=?", (team_id, role)
            )

    def has_sent_since(self, team_id: str, from_role: str, to_role: str, since: float) -> bool:
        """Did ``from_role`` send ``to_role`` any message (any kind) at or after ``since``?"""
        return self.conn.execute(
            "SELECT 1 FROM messages WHERE team_id=? AND from_role=? AND to_role=?"
            " AND created_at>=? LIMIT 1",
            (team_id, from_role, to_role, since),
        ).fetchone() is not None

    def recent_messages(self, team_id: str, limit: int = 50) -> list[Message]:
        rows = self.conn.execute(
            "SELECT * FROM (SELECT * FROM messages WHERE team_id=? ORDER BY id DESC LIMIT ?) ORDER BY id",
            (team_id, limit),
        )
        return [Message.from_row(r) for r in rows]

    def messages_after(self, team_id: str, after_id: int) -> list[Message]:
        rows = self.conn.execute(
            "SELECT * FROM messages WHERE team_id=? AND id>? ORDER BY id", (team_id, after_id)
        )
        return [Message.from_row(r) for r in rows]
