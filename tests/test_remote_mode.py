"""원격 모드: 대상을 읽지 않으면서, 올려야 할 파일을 놓치지 않는지."""

import os
import sqlite3
import unittest
from unittest import mock

from disa_sync.approval import create_approved_plan
from disa_sync.executor import execute_approved_plan, restore_archive_file
from disa_sync.gui_logic import method_of, move_labels
from disa_sync.journal import DurableJournal
from disa_sync.models import ActionStatus, CompareMode
from disa_sync.registry import find_target_registration, register_target
from disa_sync.storage import LocalBackend
from tests.test_remote_speed import TS, RemoteSpeedTest, _write

LATER = TS + 10**13  # 대상의 수정일이 업로드 시각으로 바뀐 상황


class RemoteModeTest(RemoteSpeedTest):
    def remote(self, **kw):
        """대상 파일을 읽으면 실패하는 상태로 원격 모드 비교."""
        original = LocalBackend.hash

        def guarded(backend, rel):
            if backend.root_path == str(self.dst):
                raise AssertionError(f"대상 파일을 읽었습니다: {rel}")
            return original(backend, rel)

        with mock.patch.object(LocalBackend, "hash", guarded):
            return self.plan(remote_mode=True, **kw)

    def run_plan(self, plan):
        try:
            find_target_registration(str(self.dst))
        except Exception:
            register_target(str(self.dst), approved=True)
        reg = find_target_registration(str(self.dst))
        approved = create_approved_plan(plan, reg, approved=True, confirm_mass_change=True)
        with DurableJournal(str(self.tmp / "journal.db")) as journal:
            return execute_approved_plan(approved, reg, journal, record_path=self.db)

    def one(self, plan, rel="a.bin"):
        return self.statuses(plan)[rel]

    def test_first_compare_assumes_same_size_without_reading_target(self) -> None:
        _write(self.src / "a.bin", b"a" * 100)
        _write(self.dst / "a.bin", b"a" * 100, LATER)
        plan = self.remote()
        self.assertEqual(self.one(plan), ActionStatus.SAME)
        self.assertTrue(any("원격 모드" in w for w in plan.warnings))
        self.assertEqual(self.one(self.remote()), ActionStatus.SAME)

    def test_same_size_edit_after_first_compare_is_uploaded(self) -> None:
        for mtime in (LATER, TS):  # 수정일이 다른 파일과 같은 파일 모두
            with self.subTest(mtime=mtime):
                _write(self.src / "a.bin", b"a" * 100)
                _write(self.dst / "a.bin", b"a" * 100, mtime)
                if os.path.exists(self.db):
                    os.remove(self.db)
                self.remote()
                _write(self.src / "a.bin", b"b" * 100, TS + 500_000_000)  # 대상보다 과거여도 잡아야 함
                self.assertEqual(self.one(self.remote()), ActionStatus.UPDATE)

    def test_touched_but_unchanged_source_is_not_uploaded(self) -> None:
        _write(self.src / "a.bin", b"a" * 100)
        _write(self.dst / "a.bin", b"a" * 100, LATER)
        self.remote()
        os.utime(self.src / "a.bin", ns=(TS + 10**12,) * 2)
        self.assertEqual(self.one(self.remote()), ActionStatus.SAME)

    def test_source_newer_than_target_without_record_is_uploaded(self) -> None:
        _write(self.src / "a.bin", b"b" * 100, LATER)
        _write(self.dst / "a.bin", b"a" * 100, TS)
        self.assertEqual(self.one(self.remote()), ActionStatus.UPDATE)

    def test_failed_upload_is_proposed_again(self) -> None:
        _write(self.src / "a.bin", b"a" * 100)
        _write(self.dst / "a.bin", b"a" * 100, LATER)
        self.remote()
        _write(self.src / "a.bin", b"b" * 100, TS + 500_000_000)
        plan = self.remote()
        with mock.patch("disa_sync.executor._copy_stream_and_verify", side_effect=OSError("연결 끊김")):
            self.assertEqual(len(self.run_plan(plan).failed), 1)
        self.assertEqual(self.one(self.remote()), ActionStatus.UPDATE)
        self.assertEqual(len(self.run_plan(self.remote()).succeeded), 1)
        self.assertEqual((self.dst / "a.bin").read_bytes(), b"b" * 100)
        self.assertEqual(self.one(self.remote()), ActionStatus.SAME)

    def test_resume_keeps_records_of_already_done_items(self) -> None:
        _write(self.src / "a.bin", b"a" * 100)
        register_target(str(self.dst), approved=True)
        reg = find_target_registration(str(self.dst))
        approved = create_approved_plan(self.remote(), reg, approved=True)
        for _ in range(2):  # 같은 승인 계획을 다시 실행
            with DurableJournal(str(self.tmp / "journal.db")) as journal:
                execute_approved_plan(approved, reg, journal, record_path=self.db)
        self.assertEqual(self.one(self.remote()), ActionStatus.SAME)
        os.utime(self.dst / "a.bin", ns=(LATER,) * 2)
        item = self.remote().items[0]
        self.assertEqual(item.comparison_basis, "target_changed")
        self.assertFalse(item.selected)

    def test_difference_found_by_normal_compare_is_not_assumed_same(self) -> None:
        _write(self.src / "a.bin", b"b" * 100, TS)
        _write(self.dst / "a.bin", b"a" * 100, LATER)
        self.assertEqual(self.one(self.plan()), ActionStatus.UPDATE)  # 실행하지 않음
        self.assertEqual(self.one(self.remote()), ActionStatus.UPDATE)

    def test_accurate_compare_corrects_a_wrong_assumption(self) -> None:
        _write(self.src / "a.bin", b"b" * 100, TS)
        _write(self.dst / "a.bin", b"a" * 100, LATER)
        self.assertEqual(self.one(self.remote()), ActionStatus.SAME)  # 알려진 한계
        self.assertEqual(self.one(self.plan(mode=CompareMode.ACCURATE)), ActionStatus.UPDATE)
        self.assertEqual(self.one(self.remote()), ActionStatus.UPDATE)

    def test_normal_mode_does_not_trust_assumed_record(self) -> None:
        _write(self.src / "a.bin", b"b" * 100, TS)
        _write(self.dst / "a.bin", b"a" * 100, LATER)
        self.remote()
        self.assertEqual(self.one(self.plan()), ActionStatus.UPDATE)

    def test_restored_old_version_is_uploaded_again(self) -> None:
        _write(self.src / "a.bin", b"b" * 100, LATER)
        _write(self.dst / "a.bin", b"a" * 100, TS)
        report = self.run_plan(self.remote())
        archived = report.succeeded[0].archive_path
        os.remove(self.dst / "a.bin")
        restore_archive_file(find_target_registration(str(self.dst)), archived, "a.bin",
                             approved=True, record_path=self.db)
        self.assertEqual(self.one(self.remote()), ActionStatus.UPDATE)

    def test_folder_move_after_mtime_loss_does_not_read_target(self) -> None:
        _write(self.src / "old" / "a.bin", b"a" * 100)
        _write(self.dst / "old" / "a.bin", b"a" * 100, LATER)
        self.remote()
        os.makedirs(self.src / "new")
        os.rename(self.src / "old" / "a.bin", self.src / "new" / "a.bin")
        plan = self.remote()
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 1)
        self.assertEqual(len(self.run_plan(plan).succeeded), 1)

    def test_full_move_detection_behaves_like_smart_in_remote_mode(self) -> None:
        _write(self.src / "new" / "a.bin", b"a" * 100)
        _write(self.dst / "old" / "a.bin", b"a" * 100)
        plan = self.remote(move_detection="full")
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 1)

    def test_method_options_match_what_each_method_can_do(self) -> None:
        self.assertEqual(list(move_labels("fast")), ["smart", "full", "off"])
        self.assertEqual(list(move_labels("remote")), ["off", "smart"])
        self.assertEqual(list(move_labels("accurate")), ["off", "smart", "full"])
        self.assertEqual(method_of("accurate", True), "accurate")
        self.assertEqual(method_of("fast", True), "remote")
        self.assertEqual(method_of("fast", False), "fast")

    def test_table_from_previous_version_is_upgraded(self) -> None:
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE sync_record (pair_key TEXT NOT NULL, rel_path TEXT NOT NULL,"
                     " src_size INTEGER NOT NULL, src_mtime_ns INTEGER NOT NULL, dst_size INTEGER NOT NULL,"
                     " dst_mtime_ns INTEGER NOT NULL, sha256 TEXT NOT NULL, recorded_at TEXT NOT NULL,"
                     " PRIMARY KEY (pair_key, rel_path))")
        conn.commit()
        conn.close()
        _write(self.src / "a.bin", b"a" * 100)
        _write(self.dst / "a.bin", b"a" * 100, LATER)
        self.assertEqual(self.one(self.remote()), ActionStatus.SAME)


# 상속받은 속도 시험이 두 번 돌지 않게 제외
for _name in [n for n in dir(RemoteSpeedTest) if n.startswith("test_")]:
    setattr(RemoteModeTest, _name, None)
del RemoteSpeedTest

if __name__ == "__main__":
    unittest.main()
