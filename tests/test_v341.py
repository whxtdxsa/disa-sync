import hashlib
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from tests import test_v30 as base
from disa_sync import collect_media
from disa_sync.models import FileMetadata, EntryKind


class Media(unittest.TestCase):
    tearDown = base.V3.tearDown

    def setUp(self):
        base.V3.setUp(self)
        self.cancel = threading.Event()
        b = self.b = Mock(serial_number="test",serial="test")
        self.calls = []
        def shell(cmd):
            if "&& rm " in cmd:
                self.calls.append(cmd)
                return "moved"
            return ""
        b._shell.side_effect = shell
        m = FileMetadata(rel_path="a.jpg",kind=EntryKind.FILE,size=3,mtime_ns=base.TS,ctime_ns=base.TS)
        b.stat.return_value = m
        b._full.return_value = "/sdcard/DCIM/a.jpg"
        b.hash.return_value = hashlib.sha256(b"abc").hexdigest(),m
        self.rows = {b._full.return_value:(b,m)}
        self.enterContext(patch("disa_sync.adb.select_device",return_value=("test","test")))
        self.pull = self.enterContext(patch("disa_sync.adb.run_adb",
            side_effect=lambda *args,**kw: Path(args[-1]).write_bytes(b"abc")))

    def collect(self,move=True):
        return collect_media.collect(self.rows,str(self.dst),0,self.db,self.cancel,lambda _:None,move=move)

    def test_move(self):
        self.assertIn("이동 1개",self.collect())
        self.assertEqual((self.dst/"a.jpg").read_bytes(),b"abc")
        self.assertIn("rm /sdcard/DCIM/a.jpg",self.calls[0])
        self.assertIn(self.b.hash.return_value[0],self.calls[0])
        self.assertIn("이동 0개",self.collect())
        self.assertEqual(len(self.calls),1)

    def test_copy_and_duplicate(self):
        self.collect(False)
        self.collect()
        self.assertFalse(self.calls)

    def test_changed(self):
        self.b.stat.return_value = None
        self.assertIn("실패 1",self.collect())
        self.assertFalse(self.calls)

    def test_corrupt(self):
        self.pull.side_effect = lambda *args,**kw:Path(args[-1]).write_bytes(b"bad")
        self.assertIn("실패 1",self.collect())
        self.assertFalse(self.calls)

    def test_cancel(self):
        def pull(*args,**kw):
            Path(args[-1]).write_bytes(b"abc")
            self.cancel.set()
        self.pull.side_effect = pull
        self.assertIn("중단",self.collect())
        self.assertFalse(self.calls)

    def test_profile(self):
        import tkinter as tk
        from disa_sync.gui import DisaSyncApp
        from disa_sync.profiles import ProfileStore
        from disa_sync.targets import TargetCatalog
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        app = DisaSyncApp(root,cache_path=self.db,journal_path=str(self.tmp/"j.db"),
            profile_store=ProfileStore(str(self.tmp/"p.json")),target_catalog=TargetCatalog(str(self.tmp/"t.json")))
        boxes = self.enterContext(patch("disa_sync.gui_media.messagebox"))
        app.media_profile.set("카메라")
        app.folders.insert("end","/sdcard/DCIM")
        app.media_dest.set(str(self.dst))
        app.layout.current(2)
        app.media_move.set(True)
        app._media_profile("save")
        app.folders.delete(0,"end")
        app.media_dest.set("")
        app.media_move.set(False)
        app.layout.current(0)
        app.media_rows = self.rows
        app._media_profile("load")
        self.assertFalse(boxes.showerror.called,boxes.mock_calls)
        self.assertEqual(app.folders.get(0),"/sdcard/DCIM")
        self.assertEqual(app.layout.current(),2)
        self.assertTrue(app.media_move.get())
        self.assertEqual(app.media_dest.get(),str(self.dst))
        self.assertFalse(app.media_rows)
        app._media_profile("delete")
        self.assertFalse(app.media_profile.get())
