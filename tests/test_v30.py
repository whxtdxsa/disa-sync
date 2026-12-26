import hashlib
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from tests import test_remote_speed as base
from disa_sync.approval import create_approved_plan
from disa_sync.executor import execute_approved_plan
from disa_sync.registry import register_target, find_target_registration
from disa_sync.journal import DurableJournal
from disa_sync.gui_logic import list_archive_files
from disa_sync import archive_tools, collect_media
from disa_sync.models import FileMetadata, EntryKind

write, TS = base._write, base.TS


class V3(unittest.TestCase):
    setUp = base.RemoteSpeedTest.setUp
    tearDown = base.RemoteSpeedTest.tearDown
    plan = base.RemoteSpeedTest.plan
    execute = base.RemoteSpeedTest.execute

    def remote(self):
        return self.plan(remote_mode=True, operation="changes")

    def test_first_and_subsequent_are_metadata_only(self):
        write(self.src/"a", b"abc")
        write(self.dst/"a", b"abc", TS + 10**13)
        for _ in range(2):
            plan = self.remote()
            self.assertEqual(plan.timing.files_hashed, 0)
            self.assertEqual(plan.items[0].status.value, "SAME")
        write(self.src/"a", b"xyz", TS + 10**13)
        self.assertTrue(self.remote().items[0].selected)
        write(self.dst/"a", b"external", TS + 10**14)
        item = self.remote().items[0]
        self.assertEqual(item.comparison_basis, "target_changed")
        self.assertFalse(item.selected)

    def test_copy_time_drive(self):
        write(self.src/"a", b"abc")
        reg = register_target(str(self.dst), approved=True)
        approved = create_approved_plan(self.remote(), reg, approved=True)
        with DurableJournal(str(self.tmp/"j.db")) as journal, patch("disa_sync.executor._preserve_mtime"), \
                patch("disa_sync.executor._hash_file_direct", side_effect=AssertionError):
            report = execute_approved_plan(approved, reg, journal, record_path=self.db, network_fast=True)
        self.assertEqual(report.records_saved, 1)
        self.assertNotEqual((self.dst/"a").stat().st_mtime_ns, TS)
        self.assertEqual(self.remote().timing.record_hits, 1)
        os.utime(self.src/"a", ns=(TS+10**10,)*2)
        self.assertEqual(self.remote().items[0].status.value, "SAME")
        write(self.src/"a", b"xyz", TS+10**11)
        self.assertTrue(self.remote().items[0].selected)

    def test_overwrite_archive(self):
        write(self.src/"a", b"new")
        write(self.dst/"a", b"old")
        write(self.dst/"extra", b"keep")
        p = self.plan(operation="overwrite")
        self.assertEqual(p.timing.files_hashed, 0)
        self.assertEqual(len(self.execute(p).succeeded), 1)
        self.assertEqual((self.dst/"extra").read_bytes(), b"keep")
        reg = find_target_registration(str(self.dst))
        entries = list_archive_files(reg)
        self.assertEqual(len(entries), 1)
        with DurableJournal(str(self.tmp/"absent.db")) as j:
            with self.assertRaises(ValueError):
                archive_tools.purge(reg, j, entries)
        with DurableJournal(str(self.tmp/"journal.db")) as j:
            archive_tools.purge(reg, j, entries)
        self.assertEqual(list_archive_files(reg), [])
        self.assertEqual((self.dst/"a").read_bytes(), b"new")

    def test_archive_source_returns(self):
        write(self.src/"keep", b"1")
        write(self.dst/"extra", b"2")
        p = self.plan(operation="mirror", move_detection="off")
        write(self.src/"extra", b"3")
        self.assertEqual(len(self.execute(p).failed), 1)
        self.assertEqual((self.dst/"extra").read_bytes(), b"2")

    def test_collect(self):
        write(self.dst/"a.jpg", b"existing")
        backend = Mock(serial_number="test", serial="test")
        backend._shell.return_value = ""
        rows = {}
        for name in ("a.jpg","b.png"):
            m = FileMetadata(rel_path=name, kind=EntryKind.FILE, size=3, mtime_ns=TS, ctime_ns=TS)
            rows["/sdcard/"+name] = (backend, m)
        backend.hash.side_effect = lambda name: (hashlib.sha256(b"abc").hexdigest(), rows["/sdcard/"+name][1])
        def pull(*args, **kw):
            Path(args[-1]).write_bytes(b"abc")
        with patch("disa_sync.adb.select_device", return_value=("test","test")), patch("disa_sync.adb.run_adb", side_effect=pull) as transfer:
            for _ in range(2):
                result = collect_media.collect(rows, str(self.dst), 0, self.db, threading.Event(), lambda _:None)
                self.assertIn("실패 0", result)
            self.assertEqual(transfer.call_count, 1)
        self.assertEqual((self.dst/"a (1).jpg").read_bytes(), b"abc")
        self.assertEqual((self.dst/"a.jpg").read_bytes(), b"existing")


    def test_recovery(self):
        from disa_sync.phone_recovery import begin, inspect_pending, repair
        backend = Mock(serial_number="demo", base="/sdcard/Backup")
        marker = begin(self.tmp, backend, "v01-123456789abc", 0, "a", True, "a"*64)
        phone = Mock(backend=backend)
        phone.exists.side_effect = lambda name: "/archive/" in name or "/temp/" in name
        repair(phone, list(inspect_pending(self.tmp, backend)))
        self.assertFalse(marker.exists())
        phone.move.assert_called_once_with("/sdcard/.DisaSync/v01-123456789abc/archive/a", "/sdcard/Backup/a")
        phone.sh.assert_called_once()

    def test_desktop_flow(self):
        import tkinter as tk
        import time
        from disa_sync.gui import DisaSyncApp
        from disa_sync.profiles import ProfileStore
        from disa_sync.targets import TargetCatalog
        write(self.src/"a.bin", b"123")
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        app = DisaSyncApp(root, cache_path=self.db, journal_path=str(self.tmp/"j.db"),
            profile_store=ProfileStore(str(self.tmp/"p.json")), target_catalog=TargetCatalog(str(self.tmp/"t.json")))
        app.var_target.set("Z:/backup")
        self.assertEqual(app.var_method.get(), "remote")
        app.var_source.set(str(self.src))
        app.var_target.set(str(self.dst))
        def wait():
            end = time.monotonic()+10
            while app._worker_running and time.monotonic()<end:
                root.update()
                time.sleep(.02)
            self.assertFalse(app._worker_running)
        with patch("disa_sync.gui.messagebox") as boxes:
            boxes.askyesno.side_effect = lambda title,*a,**kw: title != "실행 완료"
            app._start_scan()
            wait()
            self.assertEqual(app._selection.selected_count(),1)
            app._approve_and_execute()
            wait()
            self.assertFalse(boxes.showerror.called, boxes.mock_calls)
            self.assertEqual((self.dst/"a.bin").read_bytes(), b"123")
            app._start_scan()
            wait()
            self.assertEqual(app._selection.selected_count(),0)
