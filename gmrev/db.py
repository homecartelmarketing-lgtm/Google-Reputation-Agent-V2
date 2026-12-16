"""SQLite store: accounts, targets, jobs, bodies. One file, no ORM."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    label         TEXT    NOT NULL UNIQUE,
    profile_dir   TEXT    NOT NULL,
    email         TEXT,
    status        TEXT    NOT NULL DEFAULT 'active',   -- active | dead
    reviews_posted INTEGER NOT NULL DEFAULT 0,
    last_used_at  TEXT,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS targets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    place_url   TEXT    NOT NULL,
    place_name  TEXT,
    rating      INTEGER NOT NULL DEFAULT 5,
    comment     TEXT    NOT NULL DEFAULT '',           -- template / fallback; may be empty
    status      TEXT    NOT NULL DEFAULT 'pending',    -- pending | done | dead
    created_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER NOT NULL REFERENCES accounts(id),
    target_id   INTEGER NOT NULL REFERENCES targets(id),
    status      TEXT    NOT NULL,                      -- posted | failed | unknown | skipped
    detail      TEXT,
    created_at  TEXT    NOT NULL,
    UNIQUE (account_id, target_id)
);

CREATE TABLE IF NOT EXISTS bodies (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id   INTEGER NOT NULL REFERENCES targets(id),
    account_id  INTEGER REFERENCES accounts(id),
    source      TEXT    NOT NULL DEFAULT 'llm',        -- llm | template
    body        TEXT    NOT NULL,
    created_at  TEXT    NOT NULL
);

-- One row per planned review, with the wall-clock moment it may fire.
-- run_at is local naive time, which is what the operator reads and what the
-- due check compares against datetime.now().
CREATE TABLE IF NOT EXISTS schedule (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER NOT NULL REFERENCES accounts(id),
    target_id   INTEGER NOT NULL REFERENCES targets(id),
    run_at      TEXT    NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'pending',    -- pending | posted | unknown | failed | skipped | cancelled
    detail      TEXT,
    created_at  TEXT    NOT NULL,
    UNIQUE (account_id, target_id)
);

CREATE INDEX IF NOT EXISTS idx_jobs_account  ON jobs(account_id);
CREATE INDEX IF NOT EXISTS idx_jobs_target   ON jobs(target_id);
CREATE INDEX IF NOT EXISTS idx_bodies_target ON bodies(target_id);
CREATE INDEX IF NOT EXISTS idx_schedule_due  ON schedule(status, run_at);
"""


@dataclass
class Account:
    id: int
    label: str
    profile_dir: str
    email: str | None
    status: str
    reviews_posted: int
    last_used_at: str | None
    created_at: str


@dataclass
class Target:
    id: int
    place_url: str
    place_name: str | None
    rating: int
    comment: str
    status: str
    created_at: str


@dataclass
class ScheduledJob:
    id: int
    account_id: int
    target_id: int
    run_at: str          # local naive ISO, e.g. 2026-12-18T20:41:00
    status: str
    detail: str | None
    created_at: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: Path | str):
        self.path = str(db_path)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---------------- accounts ----------------

    def add_account(self, label: str, profile_dir: str, email: str | None = None) -> Account:
        self.conn.execute(
            "INSERT INTO accounts (label, profile_dir, email, created_at) VALUES (?, ?, ?, ?)",
            (label, profile_dir, email, _now()),
        )
        self.conn.commit()
        return self.get_account_by_label(label)  # type: ignore[return-value]

    def get_account(self, account_id: int) -> Account | None:
        row = self.conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return Account(**dict(row)) if row else None

    def get_account_by_label(self, label: str) -> Account | None:
        row = self.conn.execute("SELECT * FROM accounts WHERE label = ?", (label,)).fetchone()
        return Account(**dict(row)) if row else None

    def list_accounts(self, only_active: bool = True) -> list[Account]:
        sql = "SELECT * FROM accounts"
        if only_active:
            sql += " WHERE status = 'active'"
        sql += " ORDER BY id"
        return [Account(**dict(r)) for r in self.conn.execute(sql).fetchall()]

    def set_account_status(self, account_id: int, status: str) -> None:
        self.conn.execute("UPDATE accounts SET status = ? WHERE id = ?", (status, account_id))
        self.conn.commit()

    def mark_account_used(self, account_id: int, posted_delta: int = 0) -> None:
        self.conn.execute(
            "UPDATE accounts SET last_used_at = ?, reviews_posted = reviews_posted + ? WHERE id = ?",
            (_now(), posted_delta, account_id),
        )
        self.conn.commit()

    def account_cooling_down(self, account: Account, cooldown_hours: int) -> bool:
        if not account.last_used_at or cooldown_hours <= 0:
            return False
        last = datetime.fromisoformat(account.last_used_at)
        return datetime.now(timezone.utc) < last + timedelta(hours=cooldown_hours)

    # ---------------- targets ----------------

    def add_target(self, place_url: str, comment: str = "", rating: int = 5,
                   place_name: str | None = None) -> Target:
        self.conn.execute(
            "INSERT INTO targets (place_url, place_name, rating, comment, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (place_url, place_name, rating, comment, _now()),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM targets ORDER BY id DESC LIMIT 1").fetchone()
        return Target(**dict(row))

    def list_targets(self, only_pending: bool = True) -> list[Target]:
        sql = "SELECT * FROM targets"
        if only_pending:
            sql += " WHERE status = 'pending'"
        sql += " ORDER BY id"
        return [Target(**dict(r)) for r in self.conn.execute(sql).fetchall()]

    def set_target_status(self, target_id: int, status: str) -> None:
        self.conn.execute("UPDATE targets SET status = ? WHERE id = ?", (status, target_id))
        self.conn.commit()

    # ---------------- jobs ----------------

    def record_job(self, account_id: int, target_id: int, status: str,
                   detail: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO jobs (account_id, target_id, status, detail, created_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(account_id, target_id) DO UPDATE SET"
            "   status = excluded.status,"
            "   detail = excluded.detail,"
            "   created_at = excluded.created_at",
            (account_id, target_id, status, detail, _now()),
        )
        self.conn.commit()

    def job_exists(self, account_id: int, target_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM jobs WHERE account_id = ? AND target_id = ?"
            " AND status IN ('posted', 'unknown')",
            (account_id, target_id),
        ).fetchone()
        return row is not None

    def posted_count_for_target(self, target_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE target_id = ?"
            " AND status IN ('posted', 'unknown')",
            (target_id,),
        ).fetchone()
        return int(row["c"])

    def account_ids_for_target(self, target_id: int) -> set[int]:
        rows = self.conn.execute(
            "SELECT account_id FROM jobs WHERE target_id = ?"
            " AND status IN ('posted', 'unknown')",
            (target_id,),
        ).fetchall()
        return {int(r["account_id"]) for r in rows}

    def clear_failed_jobs(self) -> int:
        cur = self.conn.execute("DELETE FROM jobs WHERE status = 'failed'")
        self.conn.commit()
        return cur.rowcount

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.conn.execute("SELECT status, COUNT(*) c FROM jobs GROUP BY status").fetchall():
            out[r["status"]] = int(r["c"])
        return out

    # ---------------- bodies ----------------

    def add_body(self, target_id: int, body: str, account_id: int | None = None,
                 source: str = "llm") -> None:
        self.conn.execute(
            "INSERT INTO bodies (target_id, account_id, source, body, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (target_id, account_id, source, body, _now()),
        )
        self.conn.commit()

    def recent_bodies(self, target_id: int, limit: int = 40) -> list[str]:
        rows = self.conn.execute(
            "SELECT body FROM bodies WHERE target_id = ? ORDER BY id DESC LIMIT ?",
            (target_id, limit),
        ).fetchall()
        return [r["body"] for r in rows]

    # ---------------- schedule ----------------

    def add_schedule(self, account_id: int, target_id: int, run_at: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO schedule (account_id, target_id, run_at, created_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(account_id, target_id) DO UPDATE SET"
            "   run_at = excluded.run_at,"
            "   status = 'pending',"
            "   detail = NULL",
            (account_id, target_id, run_at, _now()),
        )
        self.conn.commit()
        if cur.lastrowid:
            return int(cur.lastrowid)
        row = self.conn.execute(
            "SELECT id FROM schedule WHERE account_id = ? AND target_id = ?",
            (account_id, target_id),
        ).fetchone()
        return int(row["id"]) if row else 0

    def list_schedule(self, only_pending: bool = True) -> list[ScheduledJob]:
        sql = "SELECT * FROM schedule"
        if only_pending:
            sql += " WHERE status = 'pending'"
        sql += " ORDER BY run_at, id"
        return [ScheduledJob(**dict(r)) for r in self.conn.execute(sql).fetchall()]

    def due_schedule(self, now: str | None = None) -> list[ScheduledJob]:
        stamp = now or datetime.now().isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT * FROM schedule WHERE status = 'pending' AND run_at <= ?"
            " ORDER BY run_at, id",
            (stamp,),
        ).fetchall()
        return [ScheduledJob(**dict(r)) for r in rows]

    def next_schedule_at(self) -> str | None:
        row = self.conn.execute(
            "SELECT run_at FROM schedule WHERE status = 'pending'"
            " ORDER BY run_at LIMIT 1"
        ).fetchone()
        return str(row["run_at"]) if row else None

    def set_schedule_status(self, job_id: int, status: str,
                            detail: str | None = None) -> None:
        self.conn.execute(
            "UPDATE schedule SET status = ?, detail = ? WHERE id = ?",
            (status, detail, job_id),
        )
        self.conn.commit()

    def clear_schedule(self, pending_only: bool = True) -> int:
        sql = "DELETE FROM schedule"
        if pending_only:
            sql += " WHERE status = 'pending'"
        cur = self.conn.execute(sql)
        self.conn.commit()
        return cur.rowcount
