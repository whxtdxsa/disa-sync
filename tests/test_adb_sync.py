"""휴대폰 동기화 실행 (흉내 adb). 실제 휴대폰 검증은 아니다."""

import os
import threading
import unittest
from unittest import mock

from disa_sync import adb_sync
from disa_sync.models import ActionStatus
from tests import test_adb
from tests.test_adb import TS, _write

OLD = TS - 10**13


class AdbSyncTest(test_adb.AdbTest):
    def run_plan(self, plan, selected=None, **kw):
        selected = selected if selected is not None else {i.rel_path for i in plan.items if i.selected}
        return adb_sync.execute_phone_plan(
            plan, selected, approved=True, confirm_mass_change=True,
            record_path=str(self.tmp / "c.db"), log_dir=str(self.tmp / "logs"), **kw)

    def phone_files(self):
        return {str(p.relative_to(self.phone)): p.read_bytes() for p in self.phone.rglob("*")
                if p.is_file() and ".DisaSync" not in p.parts}

    def archived(self):
        return sorted(p.read_bytes() for p in self.phone.rglob("archive/**/*") if p.is_file())

    def setup_files(self):
        _write(self.src / "새 폴더/it's 새 파일.txt", b"new")
        _write(self.src / "upd.txt", b"version2", TS)
        _write(self.phone / "upd.txt", b"old", OLD)
        _write(self.src / "moved/m.bin", b"move-me")
        _write(self.phone / "orig/m.bin", b"move-me")
        _write(self.phone / "extra.txt", b"extra")

    def test_full_sync_keeps_old_files_and_next_compare_is_clean(self) -> None:
        self.setup_files()
        plan = self.plan()
        report = self.run_plan(plan, {i.rel_path for i in plan.items})
        self.assertEqual((len(report.succeeded), report.failed), (4, []))
        self.assertEqual(self.phone_files(), {
            "새 폴더/it's 새 파일.txt": b"new", "upd.txt": b"version2", "moved/m.bin": b"move-me"})
        self.assertEqual(self.archived(), [b"extra", b"old"])
        for kwargs in ({}, {"remote_mode": True}):
            self.assertEqual({i.status for i in self.plan(**kwargs).items}, {ActionStatus.SAME})

    def test_unselected_items_are_untouched(self) -> None:
        self.setup_files()
        self.run_plan(self.plan())
        self.assertEqual(self.phone_files()["extra.txt"], b"extra")

    def test_corrupt_or_failed_transfer_keeps_old_file_and_is_retried(self) -> None:
        for mode in ("corrupt", "fail"):
            with self.subTest(mode=mode):
                _write(self.src / "upd.txt", b"version2", TS)
                _write(self.phone / "upd.txt", b"version1", OLD)
                with mock.patch.dict(os.environ, {"FAKE_PUSH": mode}):
                    report = self.run_plan(self.plan(remote_mode=True))
                self.assertEqual(len(report.failed), 1)
                self.assertEqual(self.phone_files()["upd.txt"], b"version1")
                again = self.plan(remote_mode=True)
                self.assertEqual(again.items[0].status, ActionStatus.UPDATE)

    def test_install_failure_restores_previous_file(self) -> None:
        _write(self.src / "upd.txt", b"version2", TS)
        _write(self.phone / "upd.txt", b"old", OLD)
        real = adb_sync._Phone.move

        def move(phone, src, dst):
            if src.endswith(".tmp"):
                raise adb_sync.AdbError("설치 실패")
            real(phone, src, dst)

        plan = self.plan()
        with mock.patch.object(adb_sync._Phone, "move", move):
            self.assertEqual(len(self.run_plan(plan).failed), 1)
        self.assertEqual(self.phone_files(), {"upd.txt": b"old"})

    def test_changes_after_compare_block_the_item(self) -> None:
        _write(self.src / "new.txt", b"new")
        plan = self.plan()
        _write(self.phone / "new.txt", b"someone else")
        self.assertEqual(len(self.run_plan(plan).failed), 1)
        self.assertEqual(self.phone_files()["new.txt"], b"someone else")

    def test_cancel_and_other_device(self) -> None:
        _write(self.src / "new.txt", b"new")
        plan = self.plan()
        stop = threading.Event()
        stop.set()
        report = self.run_plan(plan, cancel_event=stop)
        self.assertEqual((report.aborted, len(report.cancelled), self.phone_files()), (True, 1, {}))
        import dataclasses
        plan.target_device = dataclasses.replace(plan.target_device, device_id="adb:OTHER")
        with self.assertRaisesRegex(RuntimeError, "다른 기기"):
            self.run_plan(plan)


for _name in [n for n in dir(test_adb.AdbTest) if n.startswith("test_")]:
    setattr(AdbSyncTest, _name, None)

if __name__ == "__main__":
    unittest.main()
