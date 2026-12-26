"""Durable SQLite execution journal (WAL + synchronous=FULL) and recovery manifest (V0.2)."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from .safe_fs import assert_safe
from .path_safety import PathSafetyError, _is_same_or_nested


class JournalState(str, Enum):
    PLANNED = "PLANNED"
    COPYING = "COPYING"
    VERIFIED = "VERIFIED"
    ARCHIVE_INTENT = "ARCHIVE_INTENT"
    ARCHIVED = "ARCHIVED"
    INSTALL_INTENT = "INSTALL_INTENT"
    INSTALLED = "INSTALLED"
    DONE = "DONE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


TERMINAL_STATES = frozenset({JournalState.DONE.value, JournalState.CANCELLED.value})


def default_journal_path() -> str:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return os.path.join(local_app_data, "DisaSync", "journal.sqlite3")
    return os.path.join(os.path.expanduser("~"), ".disa_sync", "journal.sqlite3")


@dataclass
class JournalJob:
    job_id: str
    target_id: str
    source_root: str
    target_root: str
    plan_digest: str
    status: str
    created_at: str
    updated_at: str


@dataclass
class JournalItem:
    job_id: str
    target_id: str
    item_index: int
    action: str
    rel_path: str
    target_old_rel_path: Optional[str]
    temp_path: Optional[str]
    archive_path: Optional[str]
    expected_size: Optional[int]
    expected_src_mtime_ns: Optional[int]
    expected_dst_mtime_ns: Optional[int]
    expected_dst_ctime_ns: Optional[int]
    expected_dst_file_id: Optional[int]
    expected_sha256: Optional[str]
    actual_sha256: Optional[str]
    state: str
    error_message: Optional[str]
    updated_at: str


class DurableJournal:
    """SQLite durable journal enforcing immediate commits for intent/result transitions."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = os.path.abspath(db_path or default_journal_path())
        self._conn: Optional[sqlite3.Connection] = None
        self.wal_enabled = False
        self.synchronous_mode: Optional[int] = None
        self.journal_mode: Optional[str] = None

    def ensure_outside(self, source_root: str, target_root: str) -> None:
        db_real = os.path.realpath(self.db_path)
        for label, root in (("원본", source_root), ("대상", target_root)):
            if _is_same_or_nested(self.db_path, root) or _is_same_or_nested(db_real, os.path.realpath(root)):
                raise PathSafetyError(f"저널 DB 경로가 {label} 폴더와 겹칠 수 없습니다: {self.db_path}")

    def open(self) -> None:
        if self._conn is not None:
            return
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row

        try:
            row = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            self.journal_mode = str(row[0]).upper() if row else None
            self.wal_enabled = self.journal_mode == "WAL"
        except sqlite3.Error:
            self.wal_enabled = False
            try:
                row = conn.execute("PRAGMA journal_mode=DELETE;").fetchone()
                self.journal_mode = str(row[0]).upper() if row else None
            except sqlite3.Error:
                self.journal_mode = None

        try:
            conn.execute("PRAGMA synchronous=FULL;")
            sync_row = conn.execute("PRAGMA synchronous;").fetchone()
            self.synchronous_mode = int(sync_row[0]) if sync_row else None
        except sqlite3.Error:
            self.synchronous_mode = None

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                target_id TEXT NOT NULL,
                source_root TEXT NOT NULL,
                target_root TEXT NOT NULL,
                plan_digest TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS journal_items (
                job_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                item_index INTEGER NOT NULL,
                action TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                target_old_rel_path TEXT,
                temp_path TEXT,
                archive_path TEXT,
                expected_size INTEGER,
                expected_src_mtime_ns INTEGER,
                expected_dst_mtime_ns INTEGER,
                expected_dst_ctime_ns INTEGER,
                expected_dst_file_id INTEGER,
                expected_sha256 TEXT,
                actual_sha256 TEXT,
                state TEXT NOT NULL,
                error_message TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (job_id, item_index)
            )
            """
        )
        conn.execute("""CREATE TABLE IF NOT EXISTS recovery_holds (
            job_id TEXT, item_index INTEGER, PRIMARY KEY(job_id,item_index))""")
        self._conn = conn

    def hold(self, row, enabled):
        sql = ("INSERT OR IGNORE INTO recovery_holds VALUES (?,?)" if enabled else
               "DELETE FROM recovery_holds WHERE job_id=? AND item_index=?")
        self._require_conn().execute(sql, (row.job_id, row.item_index))

    def holds(self):
        return set(map(tuple, self._require_conn().execute("SELECT job_id,item_index FROM recovery_holds")))

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "DurableJournal":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _now(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("DurableJournal is not open")
        return self._conn

    def upsert_job(
        self,
        *,
        job_id: str,
        target_id: str,
        source_root: str,
        target_root: str,
        plan_digest: str,
        status: str,
    ) -> None:
        conn = self._require_conn()
        now = self._now()
        conn.execute(
            """
            INSERT INTO jobs (job_id, target_id, source_root, target_root, plan_digest, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (job_id, target_id, source_root, target_root, plan_digest, status, now, now),
        )

    def set_job_status(self, job_id: str, status: str) -> None:
        conn = self._require_conn()
        conn.execute(
            "UPDATE jobs SET status = ?, updated_at = ? WHERE job_id = ?",
            (status, self._now(), job_id),
        )

    def put_item(self, item: JournalItem) -> None:
        conn = self._require_conn()
        item.updated_at = self._now()
        conn.execute(
            """
            INSERT INTO journal_items (
                job_id, target_id, item_index, action, rel_path, target_old_rel_path,
                temp_path, archive_path, expected_size, expected_src_mtime_ns,
                expected_dst_mtime_ns, expected_dst_ctime_ns, expected_dst_file_id,
                expected_sha256, actual_sha256, state, error_message, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, item_index) DO UPDATE SET
                temp_path = excluded.temp_path,
                archive_path = excluded.archive_path,
                expected_sha256 = excluded.expected_sha256,
                actual_sha256 = excluded.actual_sha256,
                state = excluded.state,
                error_message = excluded.error_message,
                updated_at = excluded.updated_at
            """,
            (
                item.job_id,
                item.target_id,
                item.item_index,
                item.action,
                item.rel_path,
                item.target_old_rel_path,
                item.temp_path,
                item.archive_path,
                item.expected_size,
                item.expected_src_mtime_ns,
                item.expected_dst_mtime_ns,
                item.expected_dst_ctime_ns,
                item.expected_dst_file_id,
                item.expected_sha256,
                item.actual_sha256,
                item.state,
                item.error_message,
                item.updated_at,
            ),
        )

    def update_item_state(
        self,
        item: JournalItem,
        state: JournalState,
        *,
        temp_path: Optional[str] = None,
        archive_path: Optional[str] = None,
        expected_sha256: Optional[str] = None,
        actual_sha256: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> JournalItem:
        if temp_path is not None:
            item.temp_path = temp_path
        if archive_path is not None:
            item.archive_path = archive_path
        if expected_sha256 is not None:
            item.expected_sha256 = expected_sha256
        if actual_sha256 is not None:
            item.actual_sha256 = actual_sha256
        if error_message is not None:
            item.error_message = error_message
        item.state = state.value
        self.put_item(item)
        return item

    def get_item(self, job_id: str, item_index: int) -> Optional[JournalItem]:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM journal_items WHERE job_id = ? AND item_index = ?",
            (job_id, item_index),
        ).fetchone()
        return _row_to_item(row) if row else None

    def get_job(self, job_id: str) -> Optional[JournalJob]:
        conn = self._require_conn()
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return JournalJob(**dict(row)) if row else None

    def get_unfinished_items(self, target_id: str, *, job_id: Optional[str] = None) -> list[JournalItem]:
        conn = self._require_conn()
        if job_id:
            rows = conn.execute(
                """
                SELECT * FROM journal_items
                WHERE target_id = ? AND job_id = ? AND state NOT IN (?, ?)
                ORDER BY job_id, item_index
                """,
                (target_id, job_id, JournalState.DONE.value, JournalState.CANCELLED.value),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM journal_items
                WHERE target_id = ? AND state NOT IN (?, ?)
                ORDER BY job_id, item_index
                """,
                (target_id, JournalState.DONE.value, JournalState.CANCELLED.value),
            ).fetchall()
        return [_row_to_item(r) for r in rows]

    def get_job_items(self, job_id: str) -> list[JournalItem]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT * FROM journal_items WHERE job_id = ? ORDER BY item_index",
            (job_id,),
        ).fetchall()
        return [_row_to_item(r) for r in rows]

    def list_jobs(self, *, target_id: Optional[str] = None, limit: int = 100) -> list[JournalJob]:
        conn = self._require_conn()
        capped = max(1, int(limit))
        if target_id:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE target_id = ? ORDER BY updated_at DESC LIMIT ?",
                (target_id, capped),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?",
                (capped,),
            ).fetchall()
        return [JournalJob(**dict(r)) for r in rows]

    def get_job_state_counts(self, job_id: str) -> dict[str, int]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT state, COUNT(*) AS cnt FROM journal_items WHERE job_id = ? GROUP BY state",
            (job_id,),
        ).fetchall()
        return {str(r["state"]): int(r["cnt"]) for r in rows}


def _row_to_item(row: sqlite3.Row) -> JournalItem:
    return JournalItem(**dict(row))


def write_recovery_manifest(
    logs_root: str,
    job_id: str,
    target_id: str,
    target_root: str,
    items: list[JournalItem],
) -> str:
    """Atomically write minimal recovery manifest in the PC logs directory."""
    if not job_id or any(ch in job_id for ch in "/\\:"):
        raise ValueError("잘못된 로그 작업 ID")
    assert_safe(logs_root, logs_root)
    os.makedirs(logs_root, exist_ok=True)
    manifest_path = os.path.join(logs_root, f"manifest-{job_id}.json")
    tmp_path = f"{manifest_path}.{uuid.uuid4().hex[:8]}.tmp"
    payload = {
        "job_id": job_id,
        "target_id": target_id,
        "target_root": target_root,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "items": [asdict(it) for it in items],
    }
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, manifest_path)
    return manifest_path
