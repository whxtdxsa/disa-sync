"""V2.0 tests: multi-target catalog, job history management, packaging check, and 5-tab GUI smoke."""

from __future__ import annotations

import os
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

from disa_sync.approval import create_approved_plan
from disa_sync.executor import execute_approved_plan
from disa_sync.gui import DisaSyncApp
from disa_sync.history import export_history_json, get_job_detail, list_job_history
from disa_sync.journal import DurableJournal
from disa_sync.models import CompareMode, DeviceIdentity
from disa_sync.path_safety import PathSafetyError
from disa_sync.planner import build_plan
from disa_sync.profiles import ProfileStore
from disa_sync.registry import register_target
from disa_sync.targets import TargetCatalog, probe_target_status
import launcher


def _write(path: Path, data: bytes, mtime_ns: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))


class TestV20MultiTargetAndHistory(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="disa_sync_v20_")
        self.tmp = Path(self._tmp.name)
        self.src = self.tmp / "source"
        self.dst1 = self.tmp / "target1"
        self.dst2 = self.tmp / "target2"
        self.mgmt = self.tmp / ".DisaSync"
        self.catalog_path = str(self.tmp / "appdata" / "targets.json")
        self.profiles_path = str(self.tmp / "appdata" / "profiles.json")
        self.journal_db = str(self.tmp / "appdata" / "journal.sqlite3")
        self.cache_db = str(self.tmp / "appdata" / "cache.sqlite3")
        self.src.mkdir()
        self.dst1.mkdir()
        self.dst2.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multi_target_catalog_crud_and_probe_statuses(self) -> None:
        reg1 = register_target(str(self.dst1), approved=True, mgmt_root=str(self.mgmt), target_id="tgt-01")
        reg2 = register_target(str(self.dst2), approved=True, mgmt_root=str(self.mgmt), target_id="tgt-02")

        catalog = TargetCatalog(self.catalog_path)
        e1 = catalog.upsert_from_registration(reg1, label="외장SSD-1")
        e2 = catalog.upsert_from_registration(reg2, label="외장SSD-2")
        self.assertEqual([e.target_id for e in catalog.list_targets()], ["tgt-01", "tgt-02"])

        # Online & matching identity
        probe_ok = probe_target_status(e1)
        self.assertEqual(probe_ok.status, "ONLINE_OK")

        # Swapped device at same path
        swapped = DeviceIdentity(
            root_path=str(self.dst1),
            device_id="win:OTHER-VOL|12345678",
            volume_guid="\\\\?\\Volume{other}\\",
            volume_serial="12345678",
            volume_mount=reg1.volume_mount,
            fs_type="NTFS",
            identity_certain=True,
        )
        probe_swap = probe_target_status(e1, current_identity=swapped)
        self.assertEqual(probe_swap.status, "DEVICE_MISMATCH")

        # Offline target
        e_offline = catalog.get_target("tgt-02")
        assert e_offline is not None
        self.dst2.rmdir()
        probe_off = probe_target_status(e_offline)
        self.assertEqual(probe_off.status, "OFFLINE")

        # Safety: catalog cannot reside inside a target
        bad_catalog = TargetCatalog(str(self.dst1 / "targets.json"))
        with self.assertRaises(PathSafetyError):
            bad_catalog.upsert_from_registration(reg1)

        # Remove from catalog must NOT delete registration or target files
        self.assertTrue(catalog.remove_target("tgt-01"))
        self.assertIsNone(catalog.get_target("tgt-01"))
        self.assertTrue(os.path.isfile(reg1.registration_file))
        self.assertEqual(e2.target_id, "tgt-02")

    def test_multi_target_job_history_and_export_safety(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write(self.src / "file1.txt", b"hello-v2", ts)
        reg1 = register_target(str(self.dst1), approved=True, mgmt_root=str(self.mgmt), target_id="tgt-h1")
        reg2 = register_target(str(self.dst2), approved=True, mgmt_root=str(self.mgmt), target_id="tgt-h2")

        p1 = build_plan(str(self.src), str(self.dst1), mode=CompareMode.FAST, cache_path=self.cache_db)
        ap1 = create_approved_plan(p1, reg1, approved=True)
        p2 = build_plan(str(self.src), str(self.dst2), mode=CompareMode.FAST, cache_path=self.cache_db)
        ap2 = create_approved_plan(p2, reg2, approved=True)

        with DurableJournal(self.journal_db) as j:
            execute_approved_plan(ap1, reg1, j, space_safety_margin_bytes=0)
            execute_approved_plan(ap2, reg2, j, space_safety_margin_bytes=0)

            all_hist = list_job_history(j)
            self.assertEqual(len(all_hist), 2)
            filtered = list_job_history(j, target_id="tgt-h1")
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0].state_counts.get("DONE"), 1)

            job, items = get_job_detail(j, ap1.job_id)
            self.assertIsNotNone(job)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].rel_path, "file1.txt")

            # Export inside protected source/target must fail
            with self.assertRaises(PathSafetyError):
                export_history_json(all_hist, str(self.src / "history.json"), protected_roots=[str(self.src)])

            out_json = export_history_json(all_hist, str(self.tmp / "history.json"), protected_roots=[str(self.src), str(self.dst1)])
            self.assertTrue(os.path.isfile(out_json))

    def test_launcher_and_packaging_files_exist(self) -> None:
        root = Path(__file__).resolve().parent.parent
        self.assertTrue((root / "launcher.py").is_file())
        self.assertTrue((root / "disa_sync.spec").is_file())
        self.assertTrue((root / "scripts" / "build_exe.py").is_file())
        self.assertEqual(launcher.main(["scan", str(self.src)]), 0)

    def test_gui_v30_three_tabs_smoke(self) -> None:
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"GUI 디스플레이를 사용할 수 없습니다: {exc}")

        root.withdraw()
        try:
            reg = register_target(str(self.dst1), approved=True, mgmt_root=str(self.mgmt), target_id="tgt-gui-v2")
            catalog = TargetCatalog(self.catalog_path)
            catalog.upsert_from_registration(reg, label="테스트 외장")
            store = ProfileStore(self.profiles_path)

            app = DisaSyncApp(
                root,
                profile_store=store,
                target_catalog=catalog,
                journal_path=self.journal_db,
                cache_path=self.cache_db,
            )
            self.assertEqual(len(app.notebook.tabs()), 3)
            self.assertFalse(hasattr(app, "tab_targets"))
            self.assertEqual(len(app.target_catalog.list_targets()), 1)
            app._refresh_history_list()
            self.assertEqual(len(app.tree_jobs.get_children()), 0)
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
