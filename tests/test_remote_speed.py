"""원격 드라이브 속도 개선: 다시 읽지 않아야 하는 경우와 반드시 잡아야 하는 경우."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from disa_sync.approval import create_approved_plan
from disa_sync.executor import execute_approved_plan
from disa_sync.journal import DurableJournal
from disa_sync.models import ActionStatus, CompareMode
from disa_sync.planner import build_plan
from disa_sync.registry import register_target

TS = 1_700_000_000_000_000_000


def _write(path: Path, data: bytes, mtime: int = TS) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(mtime, mtime))


class RemoteSpeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.src, self.dst = self.tmp / "src", self.tmp / "drive" / "dst"
        self.src.mkdir()
        self.dst.mkdir(parents=True)
        self.db = str(self.tmp / "cache.db")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def plan(self, **kw):
        return build_plan(str(self.src), str(self.dst), cache_path=self.db, **kw)

    def execute(self, plan):
        reg = register_target(str(self.dst), approved=True)
        approved = create_approved_plan(plan, reg, approved=True, confirm_mass_change=True)
        with DurableJournal(str(self.tmp / "journal.db")) as journal:
            return execute_approved_plan(approved, reg, journal, record_path=self.db)

    def statuses(self, plan):
        return {i.rel_path: i.status for i in plan.items}

    def test_no_reread_after_sync_on_drive_that_cannot_set_mtime(self) -> None:
        _write(self.src / "a.bin", b"a" * 1000)
        # 원격 드라이브가 수정일 변경을 지원하지 않는 상황
        with mock.patch("os.utime", side_effect=OSError("not supported")):
            report = self.execute(self.plan())
        self.assertEqual(report.records_saved, 1)
        self.assertNotEqual((self.dst / "a.bin").stat().st_mtime_ns, TS)
        again = self.plan()
        self.assertEqual(again.timing.files_hashed, 0)
        self.assertEqual(self.statuses(again)["a.bin"], ActionStatus.SAME)

    def test_record_is_used_when_hash_cache_is_invalid(self) -> None:
        _write(self.src / "a.bin", b"a" * 1000)
        _write(self.dst / "a.bin", b"a" * 1000, TS + 10**12)
        self.assertEqual(self.plan().timing.files_hashed, 2)
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM hash_cache")
        conn.commit()
        conn.close()
        again = self.plan()
        self.assertEqual(again.timing.files_hashed, 0)
        self.assertEqual(again.timing.record_hits, 1)
        self.assertEqual(self.statuses(again)["a.bin"], ActionStatus.SAME)

    def test_change_after_record_is_detected(self) -> None:
        for side in ("src", "dst"):
            _write(self.tmp / ("src" if side == "src" else "drive/dst") / "a.bin", b"a" * 1000,
                   TS if side == "src" else TS + 10**12)
        self.plan()
        _write(self.src / "a.bin", b"b" * 1000, TS + 5 * 10**12)
        self.assertEqual(self.statuses(self.plan())["a.bin"], ActionStatus.UPDATE)
        _write(self.src / "a.bin", b"a" * 1000)
        _write(self.dst / "a.bin", b"c" * 1000, TS + 7 * 10**12)
        self.assertEqual(self.statuses(self.plan())["a.bin"], ActionStatus.UPDATE)

    def test_accurate_refreshes_only_for_subsequent_fast_scan(self):
        _write(self.src / "new", b"abc")
        _write(self.dst / "old", b"abc")
        for _ in range(2):
            scan = self.plan(mode=CompareMode.ACCURATE, move_detection="full")
            self.assertEqual(scan.timing.files_hashed, 2)
            self.assertEqual(scan.timing.cache_hits, 0)
        fast = self.plan(mode=CompareMode.FAST, move_detection="full")
        self.assertEqual(fast.timing.cache_hits, 2)
        self.assertEqual(fast.timing.files_hashed, 0)
        self.assertEqual(fast.items[0].status, ActionStatus.MOVE)
        _write(self.src / "new", b"xyz", TS + 10**13)
        changed = self.plan(mode=CompareMode.FAST, move_detection="full")
        self.assertEqual(changed.timing.files_hashed, 1)
        self.assertNotIn(ActionStatus.MOVE, [item.status for item in changed.items])

    def test_accurate_parallel_reads_and_optional_moves(self):
        import threading
        from disa_sync.storage import LocalBackend
        for i in range(3):
            _write(self.src / f"new{i}", b"x" * (i+1))
            _write(self.dst / f"old{i}", b"x" * (i+1))
        _write(self.src / "same", b"abcd")
        _write(self.dst / "same", b"abcd")
        original = LocalBackend.hash
        barrier = threading.Barrier(2, timeout=5)
        def paired(backend, path):
            if path in ("same", "new0", "old0"):
                barrier.wait()
            return original(backend, path)
        with mock.patch.object(LocalBackend, "hash", paired):
            for mode, count in (("off", 2), ("full", 8)):
                plan = self.plan(mode=CompareMode.ACCURATE, workers=2, move_detection=mode)
                self.assertEqual(plan.timing.files_hashed, count)

    def test_accurate_mode_ignores_record(self) -> None:
        _write(self.src / "a.bin", b"a" * 1000)
        _write(self.dst / "a.bin", b"a" * 1000, TS + 10**12)
        self.plan()
        _write(self.dst / "a.bin", b"z" * 1000, TS + 10**12)  # 크기·수정일 그대로, 내용만 변경
        acc = self.plan(mode=CompareMode.ACCURATE)
        self.assertEqual(self.statuses(acc)["a.bin"], ActionStatus.UPDATE)

    def test_folder_move_needs_no_read_and_executes(self) -> None:
        for i in range(3):
            _write(self.src / "new" / f"{i}.bin", bytes([i]) * 100)
            _write(self.dst / "old" / f"{i}.bin", bytes([i]) * 100)
        plan = self.plan()
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 3)
        self.assertEqual(plan.timing.files_hashed, 0)
        report = self.execute(plan)
        self.assertEqual((len(report.succeeded), report.records_saved), (3, 3))

    def test_false_move_candidate_is_not_moved(self) -> None:
        _write(self.src / "new" / "a.bin", b"a" * 100)
        _write(self.dst / "old" / "a.bin", b"b" * 100)
        report = self.execute(self.plan())
        self.assertEqual(len(report.failed), 1)
        self.assertTrue((self.dst / "old" / "a.bin").exists())
        self.assertFalse((self.dst / "new" / "a.bin").exists())

    def test_rename_after_sync_uses_recorded_target_hash(self) -> None:
        _write(self.src / "a.bin", b"a" * 1000)
        _write(self.dst / "a.bin", b"a" * 1000, TS + 10**12)
        self.plan()
        os.rename(self.src / "a.bin", self.src / "renamed.bin")
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM hash_cache")
        conn.commit()
        conn.close()
        plan = self.plan()
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 1)
        self.assertEqual(plan.timing.files_hashed, 1)  # 원본만 읽음

    def test_move_off_reads_nothing(self) -> None:
        _write(self.src / "x.bin", b"a" * 100)
        _write(self.dst / "y.bin", b"a" * 100)
        plan = self.plan(move_detection="off")
        self.assertEqual(plan.timing.files_hashed, 0)
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 0)

    def test_parallel_and_serial_give_same_plan(self) -> None:
        for i in range(30):
            _write(self.src / f"d{i % 5}" / f"{i}.bin", bytes([i]) * 500)
            _write(self.dst / f"d{i % 5}" / f"{i}.bin", bytes([i if i % 3 else i + 1]) * 500, TS + 10**12)
        a = self.plan(workers=1, use_cache=False)
        b = self.plan(workers=8, use_cache=False)
        key = lambda p: sorted((i.rel_path, i.status.value) for i in p.items)
        self.assertEqual(key(a), key(b))
        self.assertEqual(b.summary.counts_by_status["UPDATE"], 10)


if __name__ == "__main__":
    unittest.main()
