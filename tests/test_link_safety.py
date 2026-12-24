"""Regression tests: links/junctions that appear AFTER approval must never be followed."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from disa_sync.approval import create_approved_plan
from disa_sync.executor import _move_no_overwrite, execute_approved_plan, restore_archive_file
from disa_sync.journal import DurableJournal, JournalState
from disa_sync.models import CompareMode, DeviceIdentity
from disa_sync.planner import build_plan
from disa_sync.recovery import recover_unfinished_jobs
from disa_sync.registry import register_target


class Crash(BaseException):
    pass


def _link(to: Path, at: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(to), str(at))
    else:
        os.symlink(to, at, target_is_directory=True)


def _unlink(at: Path) -> None:
    if os.path.islink(at) or (sys.platform == "win32" and os.path.isjunction(at)):
        os.rmdir(at) if sys.platform == "win32" else os.unlink(at)


class TestLinkSafety(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="disa_link_")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.src, self.dst, self.out = self.tmp / "src", self.tmp / "dst", self.tmp / "outside"
        for d in (self.src, self.dst, self.out):
            d.mkdir()
        self.reg = register_target(str(self.dst), approved=True, mgmt_root=str(self.tmp / ".DisaSync"), target_id="tgt-l")
        self.db = str(self.tmp / "j.db")

    def _w(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def _plan(self, **kw):
        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.ACCURATE, use_cache=False)
        return create_approved_plan(plan, self.reg, approved=True, confirm_mass_change=True, **kw)

    def _swap(self, directory: Path, to: Path) -> None:
        """Replace a real directory with a link, keeping its content in `to`."""
        if directory.exists():
            shutil.copytree(directory, to, dirs_exist_ok=True)
            shutil.rmtree(directory)
        _link(to, directory)
        self.addCleanup(_unlink, directory)

    def _outside(self) -> dict:
        return {str(p.relative_to(self.out)): p.read_bytes() for p in self.out.rglob("*") if p.is_file()}

    def _run(self, ap, **kw):
        with DurableJournal(self.db) as j:
            return execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0, **kw)

    def _assert_blocked(self, ap, **kw):
        report = self._run(ap, **kw)
        self.assertEqual(report.succeeded, [])
        self.assertTrue(report.failed or report.recovery_required)

    def test_copy(self):
        self._w(self.src / "sub" / "a", b"new")
        (self.dst / "sub").mkdir()
        ap = self._plan()
        self._swap(self.dst / "sub", self.out)
        self._assert_blocked(ap)
        self.assertEqual(self._outside(), {})

    def test_update_move_archive(self):
        cases = {"update": (b"new-content", b"old"), "move": None, "archive": None}
        for name in cases:
            with self.subTest(name):
                self.setUp()
                select = {}
                if name == "update":
                    self._w(self.src / "sub" / "a", b"new-content")
                    self._w(self.dst / "sub" / "a", b"old")
                elif name == "move":
                    self._w(self.src / "new" / "a", b"same")
                    self._w(self.dst / "sub" / "a", b"same")
                else:
                    self._w(self.src / "keep", b"k")
                    self._w(self.dst / "keep", b"k")
                    self._w(self.dst / "sub" / "a", b"old")
                    select = {"select_rel_paths": {"sub/a"}}
                ap = self._plan(**select)
                self._swap(self.dst / "sub", self.out)
                before = self._outside()
                self._assert_blocked(ap)
                self.assertEqual(self._outside(), before)

    def test_create_dir(self):
        (self.src / "sub" / "empty").mkdir(parents=True)
        (self.dst / "sub").mkdir()
        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.ACCURATE, use_cache=False)
        rels = {i.rel_path for i in plan.items if i.status.value == "CREATE_DIR"}
        self.assertTrue(rels)
        ap = create_approved_plan(plan, self.reg, approved=True, confirm_mass_change=True, select_rel_paths=rels)
        self._swap(self.dst / "sub", self.out)
        self._assert_blocked(ap)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_link_created_between_verify_and_install(self):
        self._w(self.src / "sub" / "a", b"new")
        (self.dst / "sub").mkdir()
        ap = self._plan()
        self._run(ap, fault_hook=lambda s, i: self._swap(self.dst / "sub", self.out) if s == "after_install_intent" else None)
        self.assertEqual(self._outside(), {})

    def test_archive_area_link(self):
        self._w(self.src / "a", b"new-content")
        self._w(self.dst / "a", b"old")
        ap = self._plan()
        self._swap(Path(self.reg.archive_root), self.out)
        with self.assertRaises(Exception):
            self._run(ap)
        self.assertEqual((self.dst / "a").read_bytes(), b"old")
        self.assertEqual(self._outside(), {})

    def test_source_subdir_link(self):
        self._w(self.src / "sub" / "a", b"new")
        ap = self._plan()
        self._swap(self.src / "sub", self.out)
        self._assert_blocked(ap)
        self.assertFalse((self.dst / "sub" / "a").exists())

    def test_recovery(self):
        self._w(self.src / "sub" / "a", b"new")
        (self.dst / "sub").mkdir()
        ap = self._plan()

        def crash(stage, _item):
            if stage == "after_install_intent":
                raise Crash

        with self.assertRaises(Crash):
            self._run(ap, fault_hook=crash)
        self._swap(self.dst / "sub", self.out)
        with DurableJournal(self.db) as j:
            rec = recover_unfinished_jobs(self.reg, j, apply=True)
            self.assertEqual(rec.decisions[0].proposed_action, "RECOVERY_REQUIRED")
            self.assertEqual(self._outside(), {})
            # Journal state is kept, so recovery works once the link is removed.
            _unlink(self.dst / "sub")
            (self.dst / "sub").mkdir()
            recover_unfinished_jobs(self.reg, j, apply=True)
        record = Path(self.reg.logs_root) / f"job-{ap.job_id}" / "item-000000.json"
        self.assertEqual(json.loads(record.read_text("utf-8"))["state"], JournalState.DONE.value)
        self.assertEqual((self.dst / "sub" / "a").read_bytes(), b"new")

    def test_restore(self):
        arch = Path(self.reg.archive_root) / "job" / "a"
        self._w(arch, b"old")
        _link(self.out, self.dst / "sub")
        self.addCleanup(_unlink, self.dst / "sub")
        with self.assertRaises(Exception):
            restore_archive_file(self.reg, str(arch), "sub/a", approved=True)
        self.assertEqual(self._outside(), {})
        self.assertEqual(arch.read_bytes(), b"old")

    def test_source_device_mismatch(self):
        self._w(self.src / "a", b"new")
        ap = self._plan()
        other = DeviceIdentity(root_path=str(self.src), device_id="other", identity_certain=True)
        with mock.patch("disa_sync.executor.detect_source_identity", return_value=other):
            with self.assertRaises(Exception):
                self._run(ap)
        self.assertFalse((self.dst / "a").exists())

    def test_move_never_overwrites_even_if_precheck_misses(self):
        self._w(self.dst / "a", b"A")
        self._w(self.dst / "b", b"B")
        with mock.patch("os.path.lexists", return_value=False):
            with self.assertRaises(OSError):
                _move_no_overwrite(str(self.dst / "a"), str(self.dst / "b"), src_root=str(self.dst), dst_root=str(self.dst))
        self.assertEqual((self.dst / "b").read_bytes(), b"B")

    def test_replaced_file_after_install_is_detected(self):
        self._w(self.src / "a", b"new")
        ap = self._plan()

        def replace_same_size(stage, _item):
            if stage == "after_installed":
                self._w(self.tmp / "evil", b"bad")
                os.replace(self.tmp / "evil", self.dst / "a")

        report = self._run(ap, fault_hook=replace_same_size)
        self.assertEqual(report.succeeded, [])
        self.assertEqual(len(report.recovery_required), 1)

    def test_item_record_is_current_before_crash(self):
        self._w(self.src / "a", b"new-content")
        self._w(self.dst / "a", b"old")
        ap = self._plan()

        def crash(stage, _item):
            if stage == "after_archived":
                raise Crash

        with self.assertRaises(Crash):
            self._run(ap, fault_hook=crash)
        record = json.loads((Path(self.reg.logs_root) / f"job-{ap.job_id}" / "item-000000.json").read_text("utf-8"))
        self.assertEqual(record["state"], JournalState.ARCHIVE_INTENT.value)
        self.assertTrue(record["archive_path"])


if __name__ == "__main__":
    unittest.main()
