import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from tests import test_remote_speed as base
from disa_sync.gui import DisaSyncApp
from disa_sync.profiles import ProfileStore
from disa_sync.targets import TargetCatalog
from disa_sync.registry import TargetVerificationError
from disa_sync.models import CompareMode


class ScanUI(unittest.TestCase):
    def setUp(self):
        base.RemoteSpeedTest.setUp(self)
        self.addCleanup(base.RemoteSpeedTest.tearDown, self)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.app = DisaSyncApp(self.root, cache_path=self.db, journal_path=str(self.tmp/"j.db"),
            profile_store=ProfileStore(str(self.tmp/"p.json")), target_catalog=TargetCatalog(str(self.tmp/"t.json")))
        self.app.var_source.set(str(self.src))
        self.app.var_target.set(str(self.dst))
        self.boxes = self.enterContext(patch("disa_sync.gui.messagebox"))
        base._write(self.src/"new.txt", b"abc")

    def pump(self, seconds):
        end = time.monotonic()+seconds
        while time.monotonic() < end:
            self.root.update()
            time.sleep(.01)

    def test_delay_cancel_and_restart(self):
        started, release = threading.Event(), threading.Event()
        def stalled(*a,**kw):
            started.set()
            release.wait(4)
            raise TargetVerificationError("old session")
        self.addCleanup(release.set)
        with patch("disa_sync.gui.find_target_registration",side_effect=stalled):
            t=time.monotonic()
            self.app._start_scan()
            self.assertLess(time.monotonic()-t,1)
            self.assertTrue(started.wait(1))
            self.assertIn("등록 확인",self.app.var_progress_text.get())
            self.assertTrue(self.app.btn_cancel.instate(["!disabled"]))
            self.app._session.last -= 4
            self.pump(.25)
            self.assertIn("응답 대기", self.app.var_status.get())
            self.app._request_cancel()
            self.assertFalse(self.app._worker_running)
            self.assertIsNone(self.app._current_plan)
        self.app._start_scan()
        release.set()
        self.pump(1)
        self.assertIsNotNone(self.app._current_plan)
        self.assertFalse(self.boxes.showerror.called, self.boxes.mock_calls)

    def test_warning_and_cancel(self):
        self.app.var_target.set("Z:/example")
        self.app.var_method.set("accurate")
        self.boxes.askyesnocancel.return_value=None
        self.app._start_scan()
        self.boxes.askyesnocancel.assert_called_once()
        self.assertFalse(self.app._worker_running)

    def test_counts(self):
        base._write(self.src/"folder"/"file",b"abc")
        events=[]
        base.RemoteSpeedTest.plan(self,mode=CompareMode.ACCURATE,progress_callback=events.append)
        self.assertTrue(any(e[0]=="원본 스캔" and e[2:4]==(2,1) for e in events))
