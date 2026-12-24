"""Comprehensive V0.2 unit & fault-injection tests using temporary directories only."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from disa_sync.approval import (
    PlanApprovalError,
    create_approved_plan,
    load_approved_plan,
    save_approved_plan,
    verify_approved_plan,
)
from disa_sync.executor import (
    InsufficientSpaceError,
    execute_approved_plan,
    restore_archive_file,
)
from disa_sync.journal import DurableJournal, JournalState
from disa_sync.models import CompareMode, DeviceIdentity
from disa_sync.planner import build_plan
from disa_sync.recovery import recover_unfinished_jobs
from disa_sync.registry import (
    TargetLockedError,
    TargetLock,
    TargetVerificationError,
    register_target,
    unique_archive_path,
)


def _write(path: Path, data: bytes, mtime_ns: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    snap: dict[str, tuple[int, int, bytes]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.lstat()
            snap[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns, p.read_bytes())
    return snap


class SimulatedCrashError(BaseException):
    """Simulates abrupt process termination at a journal/FS boundary."""


class TestV02ExecutionAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="disa_sync_v02_")
        self.tmp = Path(self._tmp.name)
        self.src = self.tmp / "source"
        self.dst = self.tmp / "target"
        self.mgmt = self.tmp / ".DisaSync"
        self.journal_db = str(self.tmp / "appdata" / "journal.sqlite3")
        self.cache_db = str(self.tmp / "appdata" / "cache.sqlite3")
        self.src.mkdir()
        self.dst.mkdir()
        self.reg = register_target(
            str(self.dst),
            approved=True,
            mgmt_root=str(self.mgmt),
            target_id="tgt-test01",
            source_root=str(self.src),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _approve(self, *, mode=CompareMode.FAST, confirm_mass=True, select=None, deselect=None):
        plan = build_plan(
            str(self.src),
            str(self.dst),
            mode=mode,
            cache_path=self.cache_db,
        )
        return create_approved_plan(
            plan,
            self.reg,
            approved=True,
            confirm_mass_change=confirm_mass,
            select_rel_paths=select,
            deselect_rel_paths=deselect,
        )

    def test_registration_requires_approval_and_blocks_swapped_device(self) -> None:
        other_dst = self.tmp / "other_target"
        other_dst.mkdir()
        with self.assertRaises(TargetVerificationError):
            register_target(str(other_dst), approved=False, mgmt_root=str(self.mgmt))

        _write(self.src / "a.txt", b"hello")
        ap = self._approve()
        wrong_device = DeviceIdentity(
            root_path=str(self.dst),
            device_id="win:DIFFERENT-VOLUME-GUID|DEADBEEF",
            volume_guid="\\\\?\\Volume{different}\\",
            volume_serial="DEADBEEF",
            volume_mount=self.reg.volume_mount,
            fs_type="NTFS",
            identity_certain=True,
        )
        with DurableJournal(self.journal_db) as j:
            with self.assertRaises(TargetVerificationError):
                execute_approved_plan(ap, self.reg, j, current_target_identity=wrong_device)
        self.assertFalse((self.dst / "a.txt").exists())

    def test_unapproved_and_tampered_plan_blocked(self) -> None:
        _write(self.src / "a.txt", b"hello")
        plan = build_plan(str(self.src), str(self.dst), cache_path=self.cache_db)
        with self.assertRaises(PlanApprovalError):
            create_approved_plan(plan, self.reg, approved=False)

        ap = create_approved_plan(plan, self.reg, approved=True)
        tampered = dataclasses.replace(ap, job_id="tampered-job")
        with self.assertRaises(PlanApprovalError):
            verify_approved_plan(tampered)

        plan_file = str(self.tmp / "approved_plan.json")
        save_approved_plan(ap, plan_file)
        loaded = load_approved_plan(plan_file)
        self.assertEqual(loaded.plan_digest, ap.plan_digest)

    def test_copy_update_move_archive_source_untouched_and_resume_skips_done(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "new.txt", b"brand-new-file", ts2)
        _write(self.src / "upd.txt", b"updated-content-v2", ts2)
        _write(self.dst / "upd.txt", b"old-content-v1", ts1)
        _write(self.src / "moved" / "m.bin", b"move-payload-unique", ts1)
        _write(self.dst / "orig" / "m.bin", b"move-payload-unique", ts1)
        _write(self.dst / "extra.txt", b"archive-me", ts1)

        src_before = _snapshot(self.src)
        ap = self._approve(mode=CompareMode.ACCURATE, confirm_mass=True, select={"extra.txt"})

        with DurableJournal(self.journal_db) as j:
            # Verify durable PRAGMA synchronous=FULL (2)
            j.open()
            self.assertEqual(j.synchronous_mode, 2)
            report = execute_approved_plan(ap, self.reg, j)

        self.assertFalse(report.aborted)
        self.assertEqual(len(report.failed), 0)
        self.assertEqual(len(report.succeeded), 4)
        self.assertEqual((self.dst / "new.txt").read_bytes(), b"brand-new-file")
        self.assertEqual((self.dst / "upd.txt").read_bytes(), b"updated-content-v2")
        self.assertEqual((self.dst / "moved" / "m.bin").read_bytes(), b"move-payload-unique")
        self.assertFalse((self.dst / "orig" / "m.bin").exists())
        self.assertFalse((self.dst / "extra.txt").exists())

        # Archived files exist under archive/<job-id>/
        arch_upd = Path(self.reg.archive_root) / ap.job_id / "upd.txt"
        arch_extra = Path(self.reg.archive_root) / ap.job_id / "extra.txt"
        self.assertEqual(arch_upd.read_bytes(), b"old-content-v1")
        self.assertEqual(arch_extra.read_bytes(), b"archive-me")

        # Recovery manifest exists inside logs/
        self.assertTrue(report.manifest_path and os.path.isfile(report.manifest_path))

        # Source folder strictly unmodified
        self.assertEqual(src_before, _snapshot(self.src))

        # Re-executing the same approved plan must skip already DONE files (no re-copy)
        with DurableJournal(self.journal_db) as j:
            report2 = execute_approved_plan(ap, self.reg, j)
        self.assertEqual(len(report2.succeeded), 0)
        self.assertEqual(len(report2.skipped_done), 4)
        self.assertEqual(report2.total_bytes_transferred, 0)

    def test_post_approval_source_change_detected_and_target_preserved(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "f.txt", b"approved-v2", ts2)
        _write(self.dst / "f.txt", b"original-v1", ts1)
        ap = self._approve(mode=CompareMode.ACCURATE)

        # Modify source AFTER approval
        _write(self.src / "f.txt", b"modified-after-approval!!!", ts2 + 5_000_000_000)

        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(ap, self.reg, j)
        self.assertEqual(len(report.failed), 1)
        self.assertEqual((self.dst / "f.txt").read_bytes(), b"original-v1")

    def test_insufficient_space_and_cancel_mid_copy_preserve_existing_target(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        big_data = b"X" * 65536
        _write(self.src / "big.bin", big_data, ts2)
        _write(self.dst / "big.bin", b"keep-old-safe", ts1)
        ap = self._approve(mode=CompareMode.ACCURATE)

        # Insufficient free space
        with DurableJournal(self.journal_db) as j:
            with self.assertRaises(InsufficientSpaceError):
                execute_approved_plan(ap, self.reg, j, free_space_provider=lambda _: 1024)
        self.assertEqual((self.dst / "big.bin").read_bytes(), b"keep-old-safe")

        # Cancel mid-copy
        cancel = threading.Event()
        cancel.set()
        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(
                ap,
                self.reg,
                j,
                chunk_size=1024,
                cancel_event=cancel,
                space_safety_margin_bytes=0,
            )
        self.assertTrue(report.aborted)
        self.assertEqual((self.dst / "big.bin").read_bytes(), b"keep-old-safe")

    def test_target_lock_blocks_concurrent_execution(self) -> None:
        lock = TargetLock(self.reg, "other-job")
        with lock:
            _write(self.src / "x.txt", b"data")
            ap = self._approve()
            with DurableJournal(self.journal_db) as j:
                with self.assertRaises(TargetLockedError):
                    execute_approved_plan(ap, self.reg, j)

    def test_fault_injection_recovery_at_every_update_stage(self) -> None:
        stages = [
            "after_copying_intent",
            "after_verified",
            "after_archive_intent",
            "after_archived",
            "after_install_intent",
            "after_installed",
        ]
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000

        for idx, stage in enumerate(stages):
            with self.subTest(stage=stage):
                sub_tmp = self.tmp / f"fi_{idx}"
                s = sub_tmp / "src"
                d = sub_tmp / "dst"
                m = sub_tmp / ".DisaSync"
                jdb = str(sub_tmp / "journal.sqlite3")
                s.mkdir(parents=True)
                d.mkdir(parents=True)
                _write(s / "item.bin", b"new-content-v2", ts2)
                _write(d / "item.bin", b"old-content-v1", ts1)

                reg = register_target(str(d), approved=True, mgmt_root=str(m), target_id=f"tgt-fi{idx}")
                plan = build_plan(str(s), str(d), mode=CompareMode.ACCURATE, use_cache=False)
                ap = create_approved_plan(plan, reg, approved=True)

                def _crash(cur_stage: str, _jitem) -> None:
                    if cur_stage == stage:
                        raise SimulatedCrashError(f"boom at {cur_stage}")

                with DurableJournal(jdb) as j:
                    with self.assertRaises(SimulatedCrashError):
                        execute_approved_plan(
                            ap,
                            reg,
                            j,
                            fault_hook=_crash,
                            space_safety_margin_bytes=0,
                        )

                # Inspect first (read-only), then apply recovery
                with DurableJournal(jdb) as j:
                    inspect_rep = recover_unfinished_jobs(reg, j, job_id=ap.job_id, apply=False)
                    self.assertEqual(len(inspect_rep.decisions), 1)
                    self.assertFalse(inspect_rep.needs_user_confirmation)

                    apply_rep = recover_unfinished_jobs(reg, j, job_id=ap.job_id, apply=True)
                    self.assertEqual(len(apply_rep.decisions), 1)
                    self.assertFalse(apply_rep.needs_user_confirmation)
                    self.assertEqual(j.get_unfinished_items(reg.target_id, job_id=ap.job_id), [])

                # Result must be EITHER intact old OR verified new — NEVER missing or corrupt!
                final_bytes = (d / "item.bin").read_bytes()
                self.assertIn(final_bytes, (b"old-content-v1", b"new-content-v2"))
                if stage in ("after_verified", "after_archived", "after_install_intent", "after_installed"):
                    self.assertEqual(final_bytes, b"new-content-v2")
                    arch_file = Path(reg.archive_root) / ap.job_id / "item.bin"
                    self.assertEqual(arch_file.read_bytes(), b"old-content-v1")

    def test_recovery_detects_unexpected_file_and_refuses_overwrite(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "item.bin", b"verified-new", ts2)
        _write(self.dst / "item.bin", b"original-old", ts1)
        ap = self._approve(mode=CompareMode.ACCURATE)

        def _crash_archived(stage: str, _jitem) -> None:
            if stage == "after_archived":
                raise SimulatedCrashError("crash after archived")

        with DurableJournal(self.journal_db) as j:
            with self.assertRaises(SimulatedCrashError):
                execute_approved_plan(ap, self.reg, j, fault_hook=_crash_archived, space_safety_margin_bytes=0)

        # Sneak an unexpected file into final path before recovery
        _write(self.dst / "item.bin", b"UNEXPECTED-USER-FILE", ts2 + 1)

        with DurableJournal(self.journal_db) as j:
            rec = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)
        self.assertTrue(rec.needs_user_confirmation)
        self.assertEqual(rec.decisions[0].proposed_action, "RECOVERY_REQUIRED")
        # Unexpected file is strictly preserved!
        self.assertEqual((self.dst / "item.bin").read_bytes(), b"UNEXPECTED-USER-FILE")

    def test_archive_version_collision_and_restore(self) -> None:
        arch_job = Path(self.reg.archive_root) / "job-col"
        p1 = Path(unique_archive_path(str(arch_job), "notes.txt"))
        _write(p1, b"version-1")
        p2 = Path(unique_archive_path(str(arch_job), "notes.txt"))
        _write(p2, b"version-2")
        p3 = Path(unique_archive_path(str(arch_job), "notes.txt"))
        self.assertNotEqual(p1, p2)
        self.assertNotEqual(p2, p3)
        self.assertEqual(p1.read_bytes(), b"version-1")
        self.assertEqual(p2.read_bytes(), b"version-2")

        # Restore requires explicit approval and must not overwrite existing file
        with self.assertRaises(PlanApprovalError):
            restore_archive_file(self.reg, str(p1), "restored.txt", approved=False)

        restored = restore_archive_file(self.reg, str(p1), "restored.txt", approved=True)
        self.assertEqual(Path(restored).read_bytes(), b"version-1")

        with self.assertRaises(FileExistsError):
            restore_archive_file(self.reg, str(p2), "restored.txt", approved=True)
        self.assertEqual((self.dst / "restored.txt").read_bytes(), b"version-1")

    def test_recovery_restores_archive_when_temp_missing(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "doc.bin", b"new-doc", ts2)
        _write(self.dst / "doc.bin", b"old-doc", ts1)
        ap = self._approve(mode=CompareMode.ACCURATE)

        def _crash_archived(stage: str, jitem) -> None:
            if stage == "after_archived":
                # Simulate lost temp file
                if jitem.temp_path and os.path.exists(jitem.temp_path):
                    os.unlink(jitem.temp_path)
                raise SimulatedCrashError("crash + missing temp")

        with DurableJournal(self.journal_db) as j:
            with self.assertRaises(SimulatedCrashError):
                execute_approved_plan(ap, self.reg, j, fault_hook=_crash_archived, space_safety_margin_bytes=0)

        with DurableJournal(self.journal_db) as j:
            rec = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)
        self.assertEqual(rec.decisions[0].proposed_action, "RESTORE_ARCHIVE")
        self.assertEqual((self.dst / "doc.bin").read_bytes(), b"old-doc")


if __name__ == "__main__":
    unittest.main()
