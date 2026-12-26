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
        with patch("disa_sync.gui.ScanMethodDialog") as dialog:
            dialog.return_value.result = None
            self.app._start_scan()
            dialog.assert_called_once()
        self.assertFalse(self.app._worker_running)
        self.assertEqual(self.app.var_method.get(), "accurate")

    def test_scan_method_buttons(self):
        from disa_sync.gui import ScanMethodDialog
        def click(label):
            dialog = next(w for w in self.root.winfo_children() if isinstance(w, ScanMethodDialog))
            if label:
                next(w for w in dialog.first.master.winfo_children()
                     if isinstance(w, tk.ttk.Button) and w["text"] == label).invoke()
            else:
                dialog.cancel()

        for label, expected in (("정밀 비교 계속", "accurate"), ("원격 비교로 전환", "remote"),
                                ("취소", None), (None, None)):
            self.root.after(80, click, label)
            self.assertEqual(ScanMethodDialog(self.root, "정밀 비교 확인").result, expected)

    def test_registration_rescan(self):
        from disa_sync import ipdisk, registry
        from pathlib import Path
        root = str(self.dst)
        reg = registry.register_target(root, approved=True)
        self.enterContext(patch.object(ipdisk, "pin_path", return_value=self.tmp / "pin.json"))
        ipdisk.remember(reg, root, self.app.target_catalog, lambda *_: True)
        file = Path(reg.registration_file)
        file.unlink()
        self.app.var_method.set("remote")
        self.app._apply_method()
        self.app.cmb_move.current(1)
        self.app._on_move_selected()
        with patch("disa_sync.gui.RegistrationDialog") as dialog:
            for action in (None, "restore"):
                dialog.return_value.result = action
                self.app._start_scan()
                deadline = time.monotonic() + 5
                while self.app._worker_running and time.monotonic() < deadline:
                    self.pump(.05)
                self.assertFalse(self.app._worker_running)
                self.assertEqual(file.exists(), bool(action), self.boxes.mock_calls)
        self.assertEqual(self.app._move_key, "smart")
        self.assertEqual(self.app.var_method.get(), "remote")
        self.assertIsNotNone(self.app._current_plan, self.boxes.mock_calls)

    def test_counts(self):
        base._write(self.src/"folder"/"file",b"abc")
        events=[]
        base.RemoteSpeedTest.plan(self,mode=CompareMode.ACCURATE,progress_callback=events.append)
        self.assertTrue(any(e[0]=="원본 스캔" and e[2:4]==(2,1) for e in events))
