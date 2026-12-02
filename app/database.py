"""SQLite persistence for cues, costume changes and schedule jobs.

A single file database is used. Write transactions are serialized process-wide
with a lock; reads open short-lived connections. WAL mode allows readers and the
background worker to coexist.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

_WRITE_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS cues (
    id               INTEGER PRIMARY KEY,
    scheduled_second INTEGER NOT NULL CHECK (scheduled_second >= 0),
    extra_cap        INTEGER NOT NULL CHECK (extra_cap >= 0 AND extra_cap <= 20)
);
CREATE TABLE IF NOT EXISTS changes (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    actor            TEXT    NOT NULL,
    exit_cue         INTEGER NOT NULL,
    return_cue       INTEGER NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds > 0),
    created_seq      INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule_jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    status           TEXT    NOT NULL,
    total_extra      INTEGER,
    extras_json      TEXT,
    timeline_json    TEXT,
    assignments_json TEXT,
    permutation_json TEXT,
    reasons_json     TEXT,
    input_version    INTEGER NOT NULL,
    snapshot_json    TEXT,
    error            TEXT,
    created_at       TEXT    NOT NULL,
    finished_at      TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- 实测轮次：挂在一份有解排程（schedule_jobs）之下，轮号在同一排程内从 1 递增。
CREATE TABLE IF NOT EXISTS measure_rounds (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id      INTEGER NOT NULL REFERENCES schedule_jobs(id) ON DELETE CASCADE,
    round_no         INTEGER NOT NULL,
    source_round_id  INTEGER REFERENCES measure_rounds(id) ON DELETE SET NULL,
    start_cue        INTEGER NOT NULL,
    created_at       TEXT    NOT NULL,
    UNIQUE(schedule_id, round_no)
);
-- 每个轮次对排程快照中的每次换装都有一条测量项：
--   responsible=1 且 owner_item_id IS NULL：本轮负责实测，measured_seconds 填在本行；
--   responsible=0：沿用项，owner_item_id 指向根测量项（跨轮引用，原轮补报后自动可见）。
CREATE TABLE IF NOT EXISTS measure_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id         INTEGER NOT NULL REFERENCES measure_rounds(id) ON DELETE CASCADE,
    schedule_id      INTEGER NOT NULL REFERENCES schedule_jobs(id) ON DELETE CASCADE,
    change_no        INTEGER NOT NULL,
    actor            TEXT    NOT NULL,
    exit_cue         INTEGER NOT NULL,
    return_cue       INTEGER NOT NULL,
    responsible      INTEGER NOT NULL CHECK (responsible IN (0, 1)),
    owner_item_id    INTEGER REFERENCES measure_items(id) ON DELETE CASCADE,
    measured_seconds INTEGER CHECK (measured_seconds IS NULL OR measured_seconds >= 0),
    reported_at      TEXT,
    UNIQUE(round_id, change_no)
);
CREATE INDEX IF NOT EXISTS idx_measure_rounds_schedule
    ON measure_rounds(schedule_id, round_no);
CREATE INDEX IF NOT EXISTS idx_measure_items_round ON measure_items(round_id);
CREATE INDEX IF NOT EXISTS idx_measure_items_owner ON measure_items(owner_item_id);
"""


def db_path() -> str:
    return os.environ.get("REHEARSAL_DB", "/data/rehearsal.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    with _WRITE_LOCK, connect() as conn:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('data_version', '0')"
        )
        conn.commit()


def write_lock() -> threading.RLock:
    return _WRITE_LOCK


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# versioning
# --------------------------------------------------------------------------- #
def get_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'data_version'"
    ).fetchone()
    return int(row["value"])


def bump_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE meta SET value = CAST(value AS INTEGER) + 1 "
        "WHERE key = 'data_version'"
    )
    return get_version(conn)


# --------------------------------------------------------------------------- #
# cues
# --------------------------------------------------------------------------- #
def list_cues(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, scheduled_second, extra_cap FROM cues ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def replace_cues(conn: sqlite3.Connection, cues: list[dict[str, int]]) -> list[dict[str, Any]]:
    """Replace the whole cue set; ids are reassigned 1..n in given order."""
    conn.execute("DELETE FROM cues")
    for idx, cue in enumerate(cues, start=1):
        conn.execute(
            "INSERT INTO cues(id, scheduled_second, extra_cap) VALUES (?, ?, ?)",
            (idx, cue["scheduled_second"], cue["extra_cap"]),
        )
    bump_version(conn)
    return list_cues(conn)


# --------------------------------------------------------------------------- #
# changes
# --------------------------------------------------------------------------- #
def list_changes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, actor, exit_cue, return_cue, duration_seconds, created_seq "
        "FROM changes ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def count_changes(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM changes").fetchone()["n"]


def get_change(conn: sqlite3.Connection, change_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, actor, exit_cue, return_cue, duration_seconds, created_seq "
        "FROM changes WHERE id = ?",
        (change_id,),
    ).fetchone()
    return dict(row) if row else None


def insert_change(conn: sqlite3.Connection, change: dict[str, Any]) -> dict[str, Any]:
        next_seq = conn.execute(
            "SELECT COALESCE(MAX(created_seq), 0) + 1 AS s FROM changes"
        ).fetchone()["s"]
        cur = conn.execute(
            "INSERT INTO changes(actor, exit_cue, return_cue, duration_seconds, created_seq) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                change["actor"],
                change["exit_cue"],
                change["return_cue"],
                change["duration_seconds"],
                next_seq,
            ),
        )
        bump_version(conn)
        row = get_change(conn, cur.lastrowid)
        assert row is not None
        return row


def update_duration(conn: sqlite3.Connection, change_id: int, duration: int) -> dict[str, Any]:
    conn.execute(
        "UPDATE changes SET duration_seconds = ? WHERE id = ?",
        (duration, change_id),
    )
    bump_version(conn)
    row = get_change(conn, change_id)
    assert row is not None
    return row


def delete_change(conn: sqlite3.Connection, change_id: int) -> None:
    conn.execute("DELETE FROM changes WHERE id = ?", (change_id,))
    bump_version(conn)


# --------------------------------------------------------------------------- #
# schedule jobs
# --------------------------------------------------------------------------- #
def create_job(conn: sqlite3.Connection, input_version: int, snapshot: str) -> int:
    cur = conn.execute(
        "INSERT INTO schedule_jobs(status, input_version, snapshot_json, created_at) "
        "VALUES ('pending', ?, ?, ?)",
        (input_version, snapshot, now_iso()),
    )
    return cur.lastrowid


def mark_running(conn: sqlite3.Connection, job_id: int) -> None:
    conn.execute("UPDATE schedule_jobs SET status = 'running' WHERE id = ?", (job_id,))


def save_job_result(conn: sqlite3.Connection, job_id: int, result: dict[str, Any]) -> None:
    conn.execute(
        "UPDATE schedule_jobs SET status=?, total_extra=?, extras_json=?, "
        "timeline_json=?, assignments_json=?, permutation_json=?, reasons_json=?, "
        "input_version=?, snapshot_json=?, error=?, finished_at=? WHERE id=?",
        (
            result["status"],
            result.get("total_extra"),
            result.get("extras_json"),
            result.get("timeline_json"),
            result.get("assignments_json"),
            result.get("permutation_json"),
            result.get("reasons_json"),
            result["input_version"],
            result.get("snapshot_json"),
            result.get("error"),
            now_iso(),
            job_id,
        ),
    )


def get_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM schedule_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return dict(row) if row else None


def list_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, status, total_extra, input_version, created_at, finished_at "
        "FROM schedule_jobs ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# measurement rounds（实测轮次）
# --------------------------------------------------------------------------- #
def insert_round(
    conn: sqlite3.Connection,
    schedule_id: int,
    round_no: int,
    source_round_id: int | None,
    start_cue: int,
) -> int:
    cur = conn.execute(
        "INSERT INTO measure_rounds(schedule_id, round_no, source_round_id, start_cue, "
        "created_at) VALUES (?, ?, ?, ?, ?)",
        (schedule_id, round_no, source_round_id, start_cue, now_iso()),
    )
    return int(cur.lastrowid)


def get_round(conn: sqlite3.Connection, round_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM measure_rounds WHERE id = ?", (round_id,)
    ).fetchone()
    return dict(row) if row else None


def get_round_by_no(
    conn: sqlite3.Connection, schedule_id: int, round_no: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM measure_rounds WHERE schedule_id = ? AND round_no = ?",
        (schedule_id, round_no),
    ).fetchone()
    return dict(row) if row else None


def list_rounds(conn: sqlite3.Connection, schedule_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM measure_rounds WHERE schedule_id = ? ORDER BY round_no",
        (schedule_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_all_rounds(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM measure_rounds ORDER BY schedule_id, round_no"
    ).fetchall()
    return [dict(r) for r in rows]


def insert_item(
    conn: sqlite3.Connection,
    *,
    round_id: int,
    schedule_id: int,
    change_no: int,
    actor: str,
    exit_cue: int,
    return_cue: int,
    responsible: bool,
    owner_item_id: int | None,
) -> int:
    cur = conn.execute(
        "INSERT INTO measure_items(round_id, schedule_id, change_no, actor, exit_cue, "
        "return_cue, responsible, owner_item_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            round_id,
            schedule_id,
            change_no,
            actor,
            exit_cue,
            return_cue,
            1 if responsible else 0,
            owner_item_id,
        ),
    )
    return int(cur.lastrowid)


def get_item(
    conn: sqlite3.Connection, round_id: int, change_no: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM measure_items WHERE round_id = ? AND change_no = ?",
        (round_id, change_no),
    ).fetchone()
    return dict(row) if row else None


def get_item_by_id(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM measure_items WHERE id = ?", (item_id,)
    ).fetchone()
    return dict(row) if row else None


def list_items_for_round(conn: sqlite3.Connection, round_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM measure_items WHERE round_id = ? ORDER BY id", (round_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def set_item_measurement(
    conn: sqlite3.Connection, item_id: int, seconds: int, reported_at: str
) -> None:
    conn.execute(
        "UPDATE measure_items SET measured_seconds = ?, reported_at = ? WHERE id = ?",
        (seconds, reported_at, item_id),
    )


def round_item_stats(conn: sqlite3.Connection, round_id: int) -> dict[str, int]:
    row = conn.execute(
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(responsible), 0) AS responsible_count, "
        "COALESCE(SUM(CASE WHEN responsible = 1 AND measured_seconds IS NOT NULL "
        "THEN 1 ELSE 0 END), 0) AS reported_count "
        "FROM measure_items WHERE round_id = ?",
        (round_id,),
    ).fetchone()
    stats = dict(row)
    stats["pending_count"] = int(stats["responsible_count"]) - int(stats["reported_count"])
    return stats
