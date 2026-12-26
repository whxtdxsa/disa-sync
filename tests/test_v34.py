import unittest
from pathlib import Path
from types import SimpleNamespace
from tests import test_v32
from disa_sync.pending import change, key, protected, describe
from disa_sync.journal import JournalState
from disa_sync.recovery import recover_unfinished_jobs
from disa_sync.planner import build_plan
from disa_sync.approval import create_approved_plan
from disa_sync.executor import execute_approved_plan


class Pending(unittest.TestCase):
    setUp = test_v32.LocalLogs.setUp
    tearDown = test_v32.LocalLogs.tearDown
    interrupt = test_v32.LocalLogs.interrupt
    _approve = test_v32.LocalLogs._approve

    def test_copy(self):
        self.dst_file.write_bytes(b"old")
        row = self.interrupt("after_install_intent")
        self.dst_file.write_bytes(b"unexpected")
        self.assertEqual(change(self.reg,self.j,{key(row)},"copy",str(self.src)), [])
        self.assertEqual(self.dst_file.read_bytes(),b"new-data")
        self.assertEqual(Path(row.archive_path).read_bytes(),b"old")
        self.assertEqual(Path(row.temp_path).read_bytes(),b"new-data")
        self.assertEqual(self.marker.read_bytes(),self.before)
        self.assertFalse(self.j.get_unfinished_items(self.reg.target_id))
        fresh = next(j for j in self.j.list_jobs() if j.job_id != row.job_id)
        self.assertEqual(Path(self.j.get_job_items(fresh.job_id)[0].archive_path).read_bytes(), b"unexpected")

    def test_missing(self):
        row = self.interrupt("after_install_intent")
        (self.src/"a").unlink()
        self.assertTrue(change(self.reg,self.j,{key(row)},"copy",str(self.src)))
        self.assertFalse(self.dst_file.exists())
        self.assertTrue(self.j.get_unfinished_items(self.reg.target_id))

    def test_nine(self):
        from dataclasses import replace
        row = self.interrupt("after_install_intent")
        for i in range(1,9):
            self.j.put_item(replace(row,item_index=i,rel_path=f"pending{i}",state="INSTALL_INTENT" if i==8 else row.state))
        rows = self.j.get_unfinished_items(self.reg.target_id)
        self.assertEqual(len(rows),9)
        change(self.reg,self.j,{key(row)},"hold")
        self.j.close()
        self.j.open()
        self.assertIn(key(row),self.j.holds())
        (self.src/"other").write_bytes(b"ok")
        plan = build_plan(str(self.src),str(self.dst),cache_path=self.cache_db,unfinished=rows)
        self.assertNotIn("a",[i.rel_path for i in plan.items])
        ap = create_approved_plan(plan,self.reg,approved=True)
        execute_approved_plan(ap,self.reg,self.j)
        self.assertEqual((self.dst/"other").read_bytes(),b"ok")
        self.assertFalse(self.dst_file.exists())
        change(self.reg,self.j,{key(row)},"clear")
        self.assertEqual(len(self.j.get_unfinished_items(self.reg.target_id)),8)
        self.assertEqual(Path(row.temp_path).read_bytes(),b"new-data")

    def test_move(self):
        block = protected([SimpleNamespace(rel_path="A/x",target_old_rel_path="old")])
        for p in ["a","a/X","a/x/z","old/sub"]:
            self.assertTrue(block(SimpleNamespace(rel_path="safe",target_old_rel_path=p)))
        self.assertFalse(block(SimpleNamespace(rel_path="a/y",target_old_rel_path=None)))

    def test_reason(self):
        row = self.interrupt("after_install_intent")
        self.j.update_item_state(row,JournalState.FAILED)
        d = recover_unfinished_jobs(self.reg,self.j,apply=True,records_only=True).decisions[0]
        self.assertIs(d.applied,True)
        self.assertIsInstance(d.reason,str)
        self.assertEqual(describe(self.reg,self.j,row,d)[0][:3],["있음","없음","일치"])

    def test_ui(self):
        import time
        import tkinter as tk
        from unittest.mock import patch
        from disa_sync.gui import DisaSyncApp
        from disa_sync.profiles import ProfileStore
        from disa_sync.targets import TargetCatalog
        self.interrupt("after_install_intent")
        (self.src/"other").write_bytes(b"ok")
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        app = DisaSyncApp(root,cache_path=self.cache_db,journal_path=self.journal_db,
            profile_store=ProfileStore(str(self.tmp/"p.json")),target_catalog=TargetCatalog(str(self.tmp/"t.json")))
        app.var_source.set(str(self.src))
        app.var_target.set(str(self.dst))
        app.var_mgmt_root.set(str(self.mgmt))
        app.var_target_id.set(self.reg.target_id)
        boxes = self.enterContext(patch("disa_sync.gui.messagebox"))
        def wait():
            end = time.monotonic()+5
            while app._worker_running and time.monotonic()<end:
                root.update()
                time.sleep(.01)
            root.update()
            self.assertFalse(app._worker_running)
            self.assertFalse(boxes.showerror.called,boxes.mock_calls)
        app._start_scan()
        wait()
        self.assertEqual(len(app.recovery_rows),1)
        self.assertEqual([i.rel_path for i in app._current_plan.items],["other"])
        app.notebook.select(app.tab_recovery)
        app._run_recovery("inspect")
        wait()
        app.tree_recovery.selection_set(app.tree_recovery.get_children()[0])
        app._detail()
        self.assertIn("일치",app.detail.get("1.0","end"))
        app._run_recovery("hold")
        wait()
        self.assertTrue(self.j.holds())

    def test_failed_verification(self):
        from unittest.mock import patch
        row = self.interrupt("after_install_intent")
        self.dst_file.write_bytes(b"preserve")
        with patch("disa_sync.executor._copy_stream_and_verify",side_effect=OSError("verify")):
            self.assertTrue(change(self.reg,self.j,{key(row)},"copy",str(self.src)))
        self.assertEqual(self.dst_file.read_bytes(),b"preserve")
        self.assertEqual(self.j.get_item(*key(row)).state,"RECOVERY_REQUIRED")
        self.assertEqual((self.src/"a").read_bytes(),b"new-data")
