"""Additional verification tests for unexecuted safety, fault-injection, junction, and hard-kill scenarios."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from disa_sync.approval import create_approved_plan, save_approved_plan
from disa_sync.executor import (
    _move_no_overwrite as real_move_no_overwrite,
    execute_approved_plan,
)
from disa_sync.journal import DurableJournal, JournalItem, JournalState
from disa_sync.models import CompareMode
from disa_sync.path_safety import PathSafetyError, validate_root_pair
from disa_sync.planner import build_plan
from disa_sync.recovery import recover_unfinished_jobs
from disa_sync.registry import TargetLock, register_target


def _write(path: Path, data: bytes, mtime_ns: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))


class SimulatedCrashError(BaseException):
    """Simulates abrupt crash at a specific boundary."""


def _create_junction(target: Path, link: Path) -> None:
    if sys.platform != "win32":
        raise OSError("Windows 정션 테스트는 win32에서만 지원됩니다.")
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


class TestV20MissingScenarios(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="disa_sync_miss_")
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
            target_id="tgt-miss01",
            source_root=str(self.src),
        )
        self._junctions: list[Path] = []

    def tearDown(self) -> None:
        for jpath in reversed(self._junctions):
            try:
                if os.path.lexists(jpath):
                    os.rmdir(jpath)
            except OSError:
                pass
        self._tmp.cleanup()

    def _approve(self, *, mode=CompareMode.ACCURATE, confirm_mass=True, select=None, deselect=None):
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

    # 1. Junction (no admin required)
    def test_junction_excluded_in_source_and_target(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows 전용 정션 테스트")
        ts = 1_700_000_000_000_000_000
        outside = self.tmp / "outside_dir"
        _write(outside / "secret.txt", b"outside-data", ts)
        _write(self.src / "normal.txt", b"normal", ts)
        _write(self.dst / "normal.txt", b"normal", ts)

        src_j = self.src / "j_src"
        dst_j = self.dst / "j_dst"
        try:
            _create_junction(outside, src_j)
            _create_junction(outside, dst_j)
        except OSError as exc:
            self.skipTest(f"현재 환경에서 정션 생성 불가: {exc}")
        self._junctions.extend([src_j, dst_j])

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertEqual(plan.summary.reparse_source_count, 1)
        self.assertEqual(plan.summary.reparse_target_count, 1)
        self.assertEqual(plan.summary.counts_by_status["COPY"], 0)
        self.assertEqual(plan.summary.counts_by_status["ARCHIVE"], 0)

    def test_junction_root_overlap_blocked(self) -> None:
        if sys.platform != "win32":
            self.skipTest("Windows 전용 정션 테스트")
        nested = self.src / "sub"
        nested.mkdir()
        j_target = self.tmp / "j_target"
        try:
            _create_junction(nested, j_target)
        except OSError as exc:
            self.skipTest(f"현재 환경에서 정션 생성 불가: {exc}")
        self._junctions.append(j_target)

        with self.assertRaises(PathSafetyError):
            validate_root_pair(str(self.src), str(j_target))

    # 2. Post-approval target change & destination conflicts
    def test_post_approval_target_change_on_update_and_archive(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "upd.txt", b"new-v2", ts2)
        _write(self.dst / "upd.txt", b"old-v1", ts1)
        _write(self.dst / "arch.txt", b"arch-old", ts1)
        ap = self._approve(select={"arch.txt"})

        # Modify both target files AFTER approval
        _write(self.dst / "upd.txt", b"user-modified-upd", ts2 + 1_000_000_000)
        _write(self.dst / "arch.txt", b"user-modified-arch", ts2 + 1_000_000_000)

        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0)

        self.assertEqual(len(report.failed), 2)
        self.assertEqual((self.dst / "upd.txt").read_bytes(), b"user-modified-upd")
        self.assertEqual((self.dst / "arch.txt").read_bytes(), b"user-modified-arch")

    def test_post_approval_target_change_before_archive_recheck(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "upd.txt", b"new-v2", ts2)
        _write(self.dst / "upd.txt", b"old-v1", ts1)
        ap = self._approve()

        def _tamper_dst(stage: str, _jitem: JournalItem) -> None:
            if stage == "after_verified":
                _write(self.dst / "upd.txt", b"sneaky-user-edit", ts2 + 5_000_000_000)

        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(ap, self.reg, j, fault_hook=_tamper_dst, space_safety_margin_bytes=0)

        self.assertEqual(len(report.failed), 1)
        self.assertEqual((self.dst / "upd.txt").read_bytes(), b"sneaky-user-edit")

    def test_post_approval_destination_conflict_on_copy_and_move(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "new_copy.txt", b"copy-data", ts2)
        _write(self.src / "moved" / "m.bin", b"unique-move-data", ts1)
        _write(self.dst / "orig" / "m.bin", b"unique-move-data", ts1)
        ap = self._approve()

        # Appear AFTER approval before execution
        _write(self.dst / "new_copy.txt", b"colliding-copy", ts2)
        _write(self.dst / "moved" / "m.bin", b"colliding-move", ts2)

        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0)

        self.assertEqual(len(report.failed), 2)
        self.assertEqual((self.dst / "new_copy.txt").read_bytes(), b"colliding-copy")
        self.assertEqual((self.dst / "moved" / "m.bin").read_bytes(), b"colliding-move")
        self.assertEqual((self.dst / "orig" / "m.bin").read_bytes(), b"unique-move-data")

    def test_post_approval_copy_destination_conflict_right_before_install(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write(self.src / "c.txt", b"new-copy", ts)
        ap = self._approve()

        def _inject_collision(stage: str, _jitem: JournalItem) -> None:
            if stage == "after_verified":
                _write(self.dst / "c.txt", b"late-collision", ts + 1)

        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(ap, self.reg, j, fault_hook=_inject_collision, space_safety_margin_bytes=0)

        self.assertEqual(len(report.recovery_required), 1)
        self.assertEqual((self.dst / "c.txt").read_bytes(), b"late-collision")

    def test_post_approval_move_old_target_change_blocked(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write(self.src / "moved" / "m.bin", b"unique-move-data", ts)
        _write(self.dst / "orig" / "m.bin", b"unique-move-data", ts)
        ap = self._approve()

        _write(self.dst / "orig" / "m.bin", b"corrupted-target", ts + 1)

        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0)

        self.assertEqual(len(report.failed), 1)
        self.assertEqual((self.dst / "orig" / "m.bin").read_bytes(), b"corrupted-target")
        self.assertFalse((self.dst / "moved" / "m.bin").exists())

    # 3. Permission errors
    def test_permission_error_during_copy_fails_safely(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "p.txt", b"new-content", ts2)
        _write(self.dst / "p.txt", b"old-content", ts1)
        ap = self._approve()

        with mock.patch("disa_sync.executor._copy_stream_and_verify", side_effect=PermissionError("access denied")):
            with DurableJournal(self.journal_db) as j:
                report = execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0)

        self.assertEqual(len(report.failed), 1)
        self.assertEqual(report.failed[0].state, JournalState.FAILED.value)
        self.assertEqual((self.dst / "p.txt").read_bytes(), b"old-content")

    def test_permission_error_during_archive_marks_recovery_required(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "p.txt", b"new-content", ts2)
        _write(self.dst / "p.txt", b"old-content", ts1)
        ap = self._approve()

        with mock.patch("disa_sync.executor._move_no_overwrite", side_effect=PermissionError("archive denied")):
            with DurableJournal(self.journal_db) as j:
                report = execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0)

        self.assertEqual(len(report.recovery_required), 1)
        self.assertEqual(report.recovery_required[0].state, JournalState.RECOVERY_REQUIRED.value)
        self.assertEqual((self.dst / "p.txt").read_bytes(), b"old-content")

    # 4. Disconnection during execution
    def test_disconnect_mid_run_aborts_and_recovery_cleans_planned(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write(self.src / "a.txt", b"first", ts)
        _write(self.src / "b.txt", b"second", ts)
        ap = self._approve()
        disconnected_path = self.tmp / "target_disconnected"

        def _disconnect_after_first(prog) -> None:
            # Fires after a.txt is fully DONE, i.e. between two items.
            if prog.completed_files == 1 and prog.current_rel_path == "a.txt" and self.dst.exists():
                os.rename(self.dst, disconnected_path)

        try:
            with DurableJournal(self.journal_db) as j:
                report = execute_approved_plan(
                    ap,
                    self.reg,
                    j,
                    progress_callback=_disconnect_after_first,
                    space_safety_margin_bytes=0,
                )
            self.assertTrue(report.aborted)
            self.assertEqual(len(report.succeeded), 1)
            self.assertEqual(report.succeeded[0].rel_path, "a.txt")
        finally:
            if disconnected_path.exists() and not self.dst.exists():
                os.rename(disconnected_path, self.dst)

        with DurableJournal(self.journal_db) as j:
            rec = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)
        self.assertEqual(len(rec.decisions), 1)
        self.assertEqual(rec.decisions[0].rel_path, "b.txt")
        self.assertEqual(rec.decisions[0].proposed_action, "MARK_CANCELLED")
        self.assertEqual((self.dst / "a.txt").read_bytes(), b"first")
        self.assertFalse((self.dst / "b.txt").exists())

    def test_disconnect_mid_item_requires_recovery(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write(self.src / "a.txt", b"first", ts)
        ap = self._approve()
        away = self.tmp / "target_disconnected"

        def _disconnect(stage: str, _jitem: JournalItem) -> None:
            if stage == "after_installed":
                os.rename(self.dst, away)

        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(ap, self.reg, j, fault_hook=_disconnect, space_safety_margin_bytes=0)
        self.assertEqual(len(report.succeeded), 0)
        self.assertEqual(len(report.recovery_required), 1)

        os.rename(away, self.dst)
        self.assertEqual((self.dst / "a.txt").read_bytes(), b"first")

    def test_rerun_after_crash_keeps_journal_state_for_recovery(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "u.bin", b"new-content", ts2)
        _write(self.dst / "u.bin", b"old", ts1)
        ap = self._approve()

        def _crash(stage: str, _jitem: JournalItem) -> None:
            if stage == "after_archived":
                raise SimulatedCrashError(stage)

        with DurableJournal(self.journal_db) as j:
            with self.assertRaises(SimulatedCrashError):
                execute_approved_plan(ap, self.reg, j, fault_hook=_crash, space_safety_margin_bytes=0)
            for _ in range(2):
                report = execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0)
                self.assertEqual(len(report.recovery_required), 1)
                self.assertEqual(j.get_item(ap.job_id, 0).state, JournalState.ARCHIVED.value)
            recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)
        self.assertEqual((self.dst / "u.bin").read_bytes(), b"new-content")

    def test_fast_short_read_preserves_target(self):
        _write(self.src / "a", b"new content", 1700000100000000000)
        _write(self.dst / "a", b"old", 1700000000000000000)
        plan = self._approve()
        events = []

        def short_copy(src, temp, **kwargs):
            Path(temp).write_bytes(b"new")
            return "0" * 64, 3

        with DurableJournal(self.journal_db) as journal, mock.patch(
            "disa_sync.executor._copy_stream_and_verify", side_effect=short_copy
        ):
            report = execute_approved_plan(
                plan, self.reg, journal, network_fast=True,
                progress_callback=events.append, notify_item_start=True,
            )
        self.assertEqual(events[0].current_rel_path, "a")
        self.assertEqual(len(report.failed), 1)
        self.assertEqual((self.dst / "a").read_bytes(), b"old")

    # 5. Interruption during chunked copy
    def test_cancel_during_chunked_copy_writes_partial_temp_and_preserves_target(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        payload = b"A" * (16 * 1024)
        _write(self.src / "big.bin", payload, ts2)
        _write(self.dst / "big.bin", b"safe-original", ts1)
        ap = self._approve()

        cancel = threading.Event()
        seen_bytes: list[int] = []

        def _on_progress(prog) -> None:
            self.assertEqual(prog.current_rel_path, "big.bin")
            seen_bytes.append(prog.transferred_bytes)
            if prog.transferred_bytes >= 1024:
                cancel.set()

        with DurableJournal(self.journal_db) as j:
            report = execute_approved_plan(
                ap,
                self.reg,
                j,
                chunk_size=1024,
                cancel_event=cancel,
                progress_callback=_on_progress,
                space_safety_margin_bytes=0,
            )
            jitem = j.get_item(ap.job_id, 0)

        self.assertTrue(report.aborted)
        self.assertEqual(len(report.cancelled), 1)
        self.assertTrue(seen_bytes and seen_bytes[0] >= 1024)
        self.assertEqual((self.dst / "big.bin").read_bytes(), b"safe-original")
        assert jitem is not None and jitem.temp_path is not None
        self.assertTrue(os.path.isfile(jitem.temp_path))
        self.assertLess(os.path.getsize(jitem.temp_path), len(payload))

    # 6. Truncated temp file recovery
    def test_truncated_temp_file_recovery_across_states(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        cases = [
            ("after_verified", "MARK_CANCELLED", b"old-v1"),
            ("after_archived", "RESTORE_ARCHIVE", b"old-v1"),
            ("after_install_intent", "RESTORE_ARCHIVE", b"old-v1"),
        ]
        for idx, (stage, expected_action, expected_bytes) in enumerate(cases):
            with self.subTest(stage=stage):
                sub = self.tmp / f"trunc_{idx}"
                s = sub / "src"
                d = sub / "dst"
                m = sub / ".DisaSync"
                jdb = str(sub / "journal.sqlite3")
                s.mkdir(parents=True)
                d.mkdir(parents=True)
                _write(s / "f.bin", b"0123456789ABCDEF" * 4, ts2)
                _write(d / "f.bin", b"old-v1", ts1)

                reg = register_target(str(d), approved=True, mgmt_root=str(m), target_id=f"tgt-tr{idx}")
                plan = build_plan(str(s), str(d), mode=CompareMode.ACCURATE, use_cache=False)
                ap = create_approved_plan(plan, reg, approved=True)

                def _crash_and_truncate(cur_stage: str, jitem: JournalItem) -> None:
                    if cur_stage == stage:
                        assert jitem.temp_path and os.path.isfile(jitem.temp_path)
                        with open(jitem.temp_path, "r+b") as tf:
                            tf.truncate(10)
                        raise SimulatedCrashError(f"truncated at {cur_stage}")

                with DurableJournal(jdb) as j:
                    with self.assertRaises(SimulatedCrashError):
                        execute_approved_plan(ap, reg, j, fault_hook=_crash_and_truncate, space_safety_margin_bytes=0)

                with DurableJournal(jdb) as j:
                    rec = recover_unfinished_jobs(reg, j, job_id=ap.job_id, apply=True)

                self.assertEqual(rec.decisions[0].proposed_action, expected_action)
                self.assertEqual((d / "f.bin").read_bytes(), expected_bytes)

    # 7. Crash between file move and DB record
    def test_crash_between_file_move_and_db_record_update_archive(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "u.bin", b"verified-new-u", ts2)
        _write(self.dst / "u.bin", b"original-old-u", ts1)
        ap = self._approve()

        with DurableJournal(self.journal_db) as j:
            orig_update = j.update_item_state

            def _crash_before_archived(item, state, **kwargs):
                if state == JournalState.ARCHIVED:
                    raise SimulatedCrashError("crash after archive move, before DB ARCHIVED")
                return orig_update(item, state, **kwargs)

            with mock.patch.object(j, "update_item_state", side_effect=_crash_before_archived):
                with self.assertRaises(SimulatedCrashError):
                    execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0)

            rec = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)

        self.assertEqual(rec.decisions[0].proposed_action, "COMPLETE_INSTALL")
        self.assertEqual((self.dst / "u.bin").read_bytes(), b"verified-new-u")

    def test_crash_between_file_move_and_db_record_install(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "u.bin", b"verified-new-u2", ts2)
        _write(self.dst / "u.bin", b"original-old-u2", ts1)
        ap = self._approve()

        with DurableJournal(self.journal_db) as j:
            orig_update = j.update_item_state

            def _crash_before_installed(item, state, **kwargs):
                if state == JournalState.INSTALLED:
                    raise SimulatedCrashError("crash after install move, before DB INSTALLED")
                return orig_update(item, state, **kwargs)

            with mock.patch.object(j, "update_item_state", side_effect=_crash_before_installed):
                with self.assertRaises(SimulatedCrashError):
                    execute_approved_plan(ap, self.reg, j, space_safety_margin_bytes=0)

            rec = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)

        self.assertEqual(rec.decisions[0].proposed_action, "MARK_DONE")
        self.assertEqual((self.dst / "u.bin").read_bytes(), b"verified-new-u2")

    # 8. MOVE & ARCHIVE recovery
    def test_move_recovery_all_outcomes(self) -> None:
        ts = 1_700_000_000_000_000_000
        payload = b"unique-move-recovery-payload"

        # Case A: crash before move -> MARK_CANCELLED
        _write(self.src / "new" / "m.bin", payload, ts)
        _write(self.dst / "old" / "m.bin", payload, ts)
        ap = self._approve()

        def _crash_intent(stage: str, _jitem: JournalItem) -> None:
            if stage == "after_install_intent":
                raise SimulatedCrashError("crash before MOVE rename")

        with DurableJournal(self.journal_db) as j:
            with self.assertRaises(SimulatedCrashError):
                execute_approved_plan(ap, self.reg, j, fault_hook=_crash_intent, space_safety_margin_bytes=0)
            rec = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)
        self.assertEqual(rec.decisions[0].proposed_action, "MARK_CANCELLED")
        self.assertEqual((self.dst / "old" / "m.bin").read_bytes(), payload)
        self.assertFalse((self.dst / "new" / "m.bin").exists())

        # Case B: crash after move, before DB INSTALLED -> MARK_DONE
        ap2 = self._approve()
        with DurableJournal(self.journal_db) as j:
            orig_update = j.update_item_state

            def _crash_after_move(item, state, **kwargs):
                if state == JournalState.INSTALLED:
                    raise SimulatedCrashError("crash after MOVE rename")
                return orig_update(item, state, **kwargs)

            with mock.patch.object(j, "update_item_state", side_effect=_crash_after_move):
                with self.assertRaises(SimulatedCrashError):
                    execute_approved_plan(ap2, self.reg, j, space_safety_margin_bytes=0)
            rec2 = recover_unfinished_jobs(self.reg, j, job_id=ap2.job_id, apply=True)
        self.assertEqual(rec2.decisions[0].proposed_action, "MARK_DONE")
        self.assertEqual((self.dst / "new" / "m.bin").read_bytes(), payload)
        self.assertFalse((self.dst / "old" / "m.bin").exists())

    def test_archive_recovery_all_outcomes(self) -> None:
        ts = 1_700_000_000_000_000_000
        payload = b"archive-recovery-payload"
        _write(self.src / "keep.txt", b"keep", ts)
        _write(self.dst / "keep.txt", b"keep", ts)
        _write(self.dst / "arch.bin", payload, ts)
        ap = self._approve(select={"arch.bin"})

        def _crash_intent(stage: str, _jitem: JournalItem) -> None:
            if stage == "after_archive_intent":
                raise SimulatedCrashError("crash before ARCHIVE move")

        with DurableJournal(self.journal_db) as j:
            with self.assertRaises(SimulatedCrashError):
                execute_approved_plan(ap, self.reg, j, fault_hook=_crash_intent, space_safety_margin_bytes=0)
            rec = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)
        self.assertEqual(rec.decisions[0].proposed_action, "MARK_CANCELLED")
        self.assertEqual((self.dst / "arch.bin").read_bytes(), payload)

        # Case B: crash after archive move, before DB ARCHIVED -> MARK_DONE
        ap2 = self._approve(select={"arch.bin"})
        with DurableJournal(self.journal_db) as j:
            orig_update = j.update_item_state

            def _crash_after_arch_move(item, state, **kwargs):
                if state == JournalState.ARCHIVED:
                    raise SimulatedCrashError("crash after ARCHIVE move")
                return orig_update(item, state, **kwargs)

            with mock.patch.object(j, "update_item_state", side_effect=_crash_after_arch_move):
                with self.assertRaises(SimulatedCrashError):
                    execute_approved_plan(ap2, self.reg, j, space_safety_margin_bytes=0)
            rec2 = recover_unfinished_jobs(self.reg, j, job_id=ap2.job_id, apply=True)
        self.assertEqual(rec2.decisions[0].proposed_action, "MARK_DONE")
        self.assertFalse((self.dst / "arch.bin").exists())

    # 9. Real subprocess hard kill (TerminateProcess on Windows)
    def test_real_subprocess_hard_kill_and_recovery(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "kill_me.bin", b"new-verified-data", ts2)
        _write(self.dst / "kill_me.bin", b"old-intact-data", ts1)
        ap = self._approve()

        plan_file = str(self.tmp / "kill_plan.json")
        save_approved_plan(ap, plan_file)
        ready_file = str(self.tmp / "ready.flag")

        child_code = f"""
import time
from disa_sync.approval import load_approved_plan
from disa_sync.executor import execute_approved_plan
from disa_sync.journal import DurableJournal
from disa_sync.registry import load_registration_from_dir

reg = load_registration_from_dir({self.reg.mgmt_dir!r})
ap = load_approved_plan({plan_file!r})

def hook(stage, _jitem):
    if stage == "after_archived":
        with open({ready_file!r}, "w") as f:
            f.write("READY")
        time.sleep(60)

with DurableJournal({self.journal_db!r}) as j:
    execute_approved_plan(ap, reg, j, fault_hook=hook, space_safety_margin_bytes=0)
"""
        proc = subprocess.Popen([sys.executable, "-c", child_code])
        try:
            deadline = time.time() + 10.0
            while not os.path.exists(ready_file) and time.time() < deadline:
                if proc.poll() is not None:
                    self.fail(f"자식 프로세스가 예기치 않게 종료됨 (code={proc.returncode})")
                time.sleep(0.05)
            self.assertTrue(os.path.exists(ready_file), "ready 신호 파일을 받지 못했습니다.")
            proc.kill()
            proc.wait(timeout=5.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

        # OS must have released the exclusive TargetLock after hard kill
        with TargetLock(self.reg, "verify-lock-released"):
            pass

        with DurableJournal(self.journal_db) as j:
            inspect_rep = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=False)
            self.assertEqual(len(inspect_rep.decisions), 1)
            self.assertFalse(inspect_rep.needs_user_confirmation)

            apply_rep = recover_unfinished_jobs(self.reg, j, job_id=ap.job_id, apply=True)
            self.assertEqual(apply_rep.decisions[0].proposed_action, "COMPLETE_INSTALL")
            self.assertEqual(j.get_unfinished_items(self.reg.target_id, job_id=ap.job_id), [])

        self.assertEqual((self.dst / "kill_me.bin").read_bytes(), b"new-verified-data")


if __name__ == "__main__":
    unittest.main()
