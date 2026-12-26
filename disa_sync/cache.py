"""External SQLite hash cache (never stored inside source or target)."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from .models import DeviceIdentity, FileMetadata

DEFAULT_BATCH_SIZE = 100


def default_cache_path() -> str:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return os.path.join(local_app_data, "DisaSync", "cache.sqlite3")
    return os.path.join(os.path.expanduser("~"), ".disa_sync", "cache.sqlite3")


def _device_root_key(device: DeviceIdentity) -> str:
    """Build a volume-relative root key so two folders on one volume never collide,
    while drive-letter changes on the same volume preserve cache keys."""
    root_norm = os.path.normcase(os.path.normpath(device.root_path))
    if device.volume_mount:
        mount_norm = os.path.normcase(os.path.normpath(device.volume_mount))
        try:
            rel = os.path.relpath(root_norm, mount_norm)
            return rel
        except ValueError:
            pass
    return root_norm


class HashCache:
    """Device-separated SQLite SHA-256 cache with conservative invalidation."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        self.db_path = os.path.abspath(db_path or default_cache_path())
        self.batch_size = max(1, batch_size)
        self._conn: Optional[sqlite3.Connection] = None
        self._pending_writes = 0
        self.wal_enabled = False
        self.hits = 0
        self.misses = 0
        self.invalidations = 0
        self.record_hits = 0

    def open(self) -> None:
        if self._conn is not None:
            return
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            self.wal_enabled = bool(row and str(row[0]).upper() == "WAL")
        except sqlite3.Error:
            self.wal_enabled = False
        try:
            conn.execute("PRAGMA synchronous=NORMAL;")
        except sqlite3.Error:
            pass
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS hash_cache (
                device_id TEXT NOT NULL,
                root_key TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                file_id INTEGER,
                ctime_ns INTEGER,
                fs_type TEXT NOT NULL,
                mtime_tolerance_ns INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                verified_at TEXT NOT NULL,
                PRIMARY KEY (device_id, root_key, rel_path)
            )
            """
        )
        # 동기화 기록: 내용이 같다고 확인된 원본/대상 쌍의 크기와 수정일.
        # 대상이 원본 수정일을 보존하지 못해도 양쪽이 기록과 같으면 다시 읽지 않는다.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_record (
                pair_key TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                src_size INTEGER NOT NULL,
                src_mtime_ns INTEGER NOT NULL,
                dst_size INTEGER NOT NULL,
                dst_mtime_ns INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                assumed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (pair_key, rel_path)
            )
            """
        )
        # 이전 버전이 만든 표에는 assumed 열이 없다.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(sync_record)")}
        if "assumed" not in columns:
            conn.execute("ALTER TABLE sync_record ADD COLUMN assumed INTEGER NOT NULL DEFAULT 0")
        conn.commit()
        self._conn = conn

    def close(self) -> None:
        if self._conn is None:
            return
        try:
            self.flush()
        finally:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "HashCache":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def get(
        self,
        device: DeviceIdentity,
        meta: FileMetadata,
        mtime_tolerance_ns: int,
    ) -> Optional[str]:
        if self._conn is None:
            raise RuntimeError("HashCache is not open")
        if not device.identity_certain or not device.device_id:
            self.invalidations += 1
            return None

        root_key = _device_root_key(device)
        row = self._conn.execute(
            """
            SELECT size, mtime_ns, file_id, ctime_ns, fs_type, mtime_tolerance_ns, sha256
            FROM hash_cache
            WHERE device_id = ? AND root_key = ? AND rel_path = ?
            """,
            (device.device_id, root_key, meta.rel_path),
        ).fetchone()

        if row is None:
            self.misses += 1
            return None

        fs_type = device.fs_type or ""
        # On Windows, os.scandir() returns st_ino=0 (file_id=None) while os.lstat()
        # returns the NTFS file index. Enforce exact file_id equality whenever the
        # caller supplies file_id; otherwise rely on strict size/mtime_ns/ctime_ns/fs_type.
        if meta.file_id is not None:
            file_id_ok = row["file_id"] == meta.file_id
        else:
            file_id_ok = row["ctime_ns"] is not None

        valid = (
            row["size"] == meta.size
            and row["mtime_ns"] == meta.mtime_ns
            and row["ctime_ns"] == meta.ctime_ns
            and file_id_ok
            and row["fs_type"] == fs_type
            and row["mtime_tolerance_ns"] == mtime_tolerance_ns
        )
        if not valid:
            self.invalidations += 1
            return None

        self.hits += 1
        return str(row["sha256"])

    def put(
        self,
        device: DeviceIdentity,
        meta: FileMetadata,
        mtime_tolerance_ns: int,
        sha256_hex: str,
    ) -> None:
        if self._conn is None:
            raise RuntimeError("HashCache is not open")
        if not device.identity_certain or not device.device_id:
            return

        root_key = _device_root_key(device)
        verified_at = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT INTO hash_cache (
                device_id, root_key, rel_path, size, mtime_ns, file_id, ctime_ns,
                fs_type, mtime_tolerance_ns, sha256, verified_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(device_id, root_key, rel_path) DO UPDATE SET
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                file_id = excluded.file_id,
                ctime_ns = excluded.ctime_ns,
                fs_type = excluded.fs_type,
                mtime_tolerance_ns = excluded.mtime_tolerance_ns,
                sha256 = excluded.sha256,
                verified_at = excluded.verified_at
            """,
            (
                device.device_id,
                root_key,
                meta.rel_path,
                meta.size,
                meta.mtime_ns,
                meta.file_id,
                meta.ctime_ns,
                device.fs_type or "",
                mtime_tolerance_ns,
                sha256_hex,
                verified_at,
            ),
        )
        self._pending_writes += 1
        if self._pending_writes >= self.batch_size:
            self.flush()

    # -- 동기화 기록 ------------------------------------------------------

    @staticmethod
    def _pair_key(source: DeviceIdentity, target: DeviceIdentity) -> Optional[str]:
        for device in (source, target):
            if not device.identity_certain or not device.device_id:
                return None
        return "|".join(
            (source.device_id, _device_root_key(source), target.device_id, _device_root_key(target))
        )

    def records_for_pair(self, source, target):
        key = self._pair_key(source, target)
        if key is None or self._conn is None:
            return {}
        rows = self._conn.execute("SELECT * FROM sync_record WHERE pair_key=?", (key,))
        return {row["rel_path"]: row for row in rows}

    def get_record(
        self, source: DeviceIdentity, target: DeviceIdentity, rel_path: str
    ) -> Optional[sqlite3.Row]:
        key = self._pair_key(source, target)
        if self._conn is None or key is None:
            return None
        return self._conn.execute(
            "SELECT * FROM sync_record WHERE pair_key = ? AND rel_path = ?", (key, rel_path)
        ).fetchone()

    def put_record(
        self,
        source: DeviceIdentity,
        target: DeviceIdentity,
        src: FileMetadata,
        dst: FileMetadata,
        sha256_hex: str,
        *,
        assumed: bool = False,
    ) -> bool:
        """assumed=True 는 대상 내용을 읽지 않고 크기로만 같다고 본 기록이다."""
        key = self._pair_key(source, target)
        if self._conn is None or key is None:
            return False
        self._write_record(
            key, src.rel_path, src.size, src.mtime_ns, dst.size, dst.mtime_ns, sha256_hex, assumed
        )
        return True

    def mark_different(self, source: DeviceIdentity, target: DeviceIdentity, rel_path: str) -> None:
        """내용이 다르거나 반영이 끝나지 않은 경로. 크기가 같아도 같다고 보지 않는다."""
        key = self._pair_key(source, target)
        if self._conn is not None and key is not None:
            self._write_record(key, rel_path, -1, -1, -1, -1, "", False)

    def invalidate_target(self, target: DeviceIdentity) -> None:
        """Discard only this mount's cached hashes and previous comparisons."""
        root = _device_root_key(target)
        suffix = "|" + target.device_id + "|" + root
        with self._conn:
            self._conn.execute("DELETE FROM hash_cache WHERE device_id=? AND root_key=?",
                               (target.device_id, root))
            self._conn.execute("DELETE FROM sync_record WHERE substr(pair_key, ?)=?",
                               (-len(suffix), suffix))

    def mark_target_different(self, target: DeviceIdentity, rel_path: str) -> None:
        """원본과 무관하게 대상 파일이 바뀐 경우 (아카이브 복원)."""
        if self._conn is None:
            return
        suffix = "|" + "|".join((target.device_id, _device_root_key(target)))
        self._conn.execute(
            "UPDATE sync_record SET sha256 = '', assumed = 0 WHERE rel_path = ? AND substr(pair_key, ?) = ?",
            (rel_path, -len(suffix), suffix),
        )
        self._conn.commit()
        self._pending_writes = 0

    def _write_record(self, key, rel_path, src_size, src_mtime, dst_size, dst_mtime, sha256_hex, assumed):
        self._conn.execute(
            "INSERT OR REPLACE INTO sync_record (pair_key, rel_path, src_size, src_mtime_ns,"
            " dst_size, dst_mtime_ns, sha256, recorded_at, assumed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, rel_path, src_size, src_mtime, dst_size, dst_mtime, sha256_hex,
             datetime.now(timezone.utc).isoformat(), int(assumed)),
        )
        self._pending_writes += 1
        if self._pending_writes >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        if self._conn is not None and self._pending_writes > 0:
            self._conn.commit()
            self._pending_writes = 0
