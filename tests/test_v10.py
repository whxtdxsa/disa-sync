"""V1.0 unit and Windows integration tests (profiles, GUI logic, tkinter smoke, end-to-end flow)."""

from __future__ import annotations

import os
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

from disa_sync.approval import create_approved_plan
from disa_sync.executor import ExecutionProgress, execute_approved_plan, restore_archive_file
from disa_sync.gui import DisaSyncApp
from disa_sync.gui_logic import (
    PlanSelectionState,
    format_eta,
    format_speed,
    list_archive_files,
    parse_csv_patterns,
)
from disa_sync.journal import DurableJournal
from disa_sync.models import ActionStatus, CompareMode
from disa_sync.path_safety import PathSafetyError
from disa_sync.planner import build_plan
from disa_sync.profiles import ProfileStore, SyncProfile
from disa_sync.recovery import recover_unfinished_jobs
from disa_sync.registry import register_target


def _write(path: Path, data: bytes, mtime_ns: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))


class TestV10ProfilesAndGui(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="disa_sync_v10_")
        self.tmp = Path(self._tmp.name)
        self.src = self.tmp / "source"
        self.dst = self.tmp / "target"
        self.mgmt = self.tmp / ".DisaSync"
        self.profiles_path = str(self.tmp / "appdata" / "profiles.json")
        self.journal_db = str(self.tmp / "appdata" / "journal.sqlite3")
        self.cache_db = str(self.tmp / "appdata" / "cache.sqlite3")
        self.src.mkdir()
        self.dst.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_profile_store_crud_and_safety(self) -> None:
        store = ProfileStore(self.profiles_path)
        self.assertEqual(store.list_profiles(), [])

        prof = SyncProfile(
            name="테스트 프로필",
            source_root=str(self.src),
            target_root=str(self.dst),
            mgmt_root=str(self.mgmt),
            compare_mode=CompareMode.ACCURATE.value,
            excluded_dirs=[".DisaSync", "node_modules"],
            excluded_extensions=[".tmp", ".bak"],
            use_cache=False,
            mass_change_threshold=0.4,
        )
        store.save_profile(prof)
        loaded = store.get_profile("테스트 프로필")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.compare_mode, "accurate")
        self.assertEqual(loaded.excluded_extensions, [".tmp", ".bak"])
        self.assertAlmostEqual(loaded.mass_change_threshold, 0.4)

        self.assertTrue(store.delete_profile("테스트 프로필"))
        self.assertIsNone(store.get_profile("테스트 프로필"))

        # Profile file inside source or target must be rejected
        bad_store = ProfileStore(str(self.src / "profiles.json"))
        with self.assertRaises(PathSafetyError):
            bad_store.save_profile(prof)

    def test_gui_logic_selection_and_formatters(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "same.txt", b"same", ts1)
        _write(self.dst / "same.txt", b"same", ts1)
        _write(self.src / "copy.txt", b"12345", ts2)
        _write(self.dst / "arch.txt", b"999", ts1)

        plan = build_plan(str(self.src), str(self.dst), cache_path=self.cache_db)
        sel = PlanSelectionState(plan)

        # Default: COPY selected, ARCHIVE unselected, SAME not selectable
        same_item = next(i for i in plan.items if i.status == ActionStatus.SAME)
        copy_item = next(i for i in plan.items if i.status == ActionStatus.COPY)
        arch_item = next(i for i in plan.items if i.status == ActionStatus.ARCHIVE)

        self.assertFalse(sel.is_selectable(same_item))
        self.assertFalse(sel.toggle("same.txt"))
        self.assertTrue(sel.is_selected(copy_item))
        self.assertFalse(sel.is_selected(arch_item))
        self.assertEqual(sel.selected_transfer_bytes(), 5)
        self.assertEqual(sel.selected_archive_bytes(), 0)

        # Toggle ARCHIVE on and COPY off
        self.assertTrue(sel.toggle("arch.txt"))
        self.assertFalse(sel.toggle("copy.txt"))
        select_set, deselect_set = sel.approval_overrides()
        self.assertEqual(select_set, {"arch.txt"})
        self.assertEqual(deselect_set, {"copy.txt"})
        self.assertEqual(sel.selected_transfer_bytes(), 0)
        self.assertEqual(sel.selected_archive_bytes(), 3)

        self.assertIn("추정치", format_eta(125))
        self.assertIn("계산 중", format_eta(None))
        self.assertIn("/s", format_speed(2048))
        self.assertEqual(parse_csv_patterns(".tmp; .bak, .log"), [".tmp", ".bak", ".log"])

    def test_windows_integration_profile_execute_progress_and_restore(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write(self.src / "keep.txt", b"keep-data", ts1)
        _write(self.dst / "keep.txt", b"keep-data", ts1)
        _write(self.src / "doc.txt", b"new-doc-version-2", ts2)
        _write(self.dst / "doc.txt", b"old-doc-version-1", ts1)

        reg = register_target(
            str(self.dst),
            approved=True,
            mgmt_root=str(self.mgmt),
            target_id="tgt-win-int",
            source_root=str(self.src),
        )
        store = ProfileStore(self.profiles_path)
        store.save_profile(
            SyncProfile(
                name="WinIntegration",
                source_root=str(self.src),
                target_root=str(self.dst),
                mgmt_root=str(self.mgmt),
                target_id=reg.target_id,
                compare_mode=CompareMode.ACCURATE.value,
            )
        )

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.ACCURATE, cache_path=self.cache_db)
        ap = create_approved_plan(plan, reg, approved=True)

        progress_events: list[ExecutionProgress] = []
        with DurableJournal(self.journal_db) as j:
            exec_rep = execute_approved_plan(
                ap,
                reg,
                j,
                progress_callback=progress_events.append,
                space_safety_margin_bytes=0,
            )
            rec_rep = recover_unfinished_jobs(reg, j, apply=False)

        self.assertEqual(len(exec_rep.succeeded), 1)
        self.assertGreaterEqual(len(progress_events), 1)
        self.assertEqual(progress_events[-1].completed_files, 1)
        self.assertEqual(rec_rep.decisions, [])
        self.assertEqual((self.dst / "doc.txt").read_bytes(), b"new-doc-version-2")

        archives = list_archive_files(reg)
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0].rel_path, "doc.txt")

        restored = restore_archive_file(reg, archives[0].full_path, "restored_doc.txt", approved=True)
        self.assertEqual(Path(restored).read_bytes(), b"old-doc-version-1")

    def test_tkinter_gui_widget_smoke_and_render(self) -> None:
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"GUI 디스플레이를 사용할 수 없습니다: {exc}")

        root.withdraw()
        try:
            store = ProfileStore(self.profiles_path)
            app = DisaSyncApp(
                root,
                profile_store=store,
                journal_path=self.journal_db,
                cache_path=self.cache_db,
            )
            ts = 1_700_000_000_000_000_000
            _write(self.src / "alpha.txt", b"alpha", ts)
            reg = register_target(str(self.dst), approved=True, mgmt_root=str(self.mgmt), target_id="tgt-gui")
            app.var_source.set(str(self.src))
            app.var_target.set(str(self.dst))
            app.var_mgmt_root.set(str(self.mgmt))
            app.var_target_id.set(reg.target_id)

            plan = build_plan(str(self.src), str(self.dst), cache_path=self.cache_db)
            app._render_plan(plan)
            self.assertEqual(len(app.tree_plan.get_children()), 1)
            self.assertIn("Dry Run 완료", app.var_status.get())

            # Archive list refresh smoke
            app._refresh_archive_list()
            self.assertEqual(len(app.tree_archive.get_children()), 0)

            # AI summary copy smoke
            app._copy_ai_summary()
            self.assertIn("Disa Sync 요약", root.clipboard_get())
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
