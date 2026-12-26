import unittest
from tests import test_v33 as base
from disa_sync.path_safety import is_excluded_dir


class SimpleOptions(unittest.TestCase):
    setUp = base.ScanUI.setUp

    def test_methods(self):
        a = self.app
        for mode, keyword in [("remote","NAS"), ("fast","외장하드"), ("accurate","내용")]:
            a.var_method.set(mode)
            a._apply_method()
            self.assertEqual(a._move_key, "smart" if mode == "fast" else "off")
            self.assertIn(keyword,a.var_method_hint.get())
            self.assertEqual(a.skip_verify.instate(["disabled"]),mode!="remote")
        a.var_method.set("fast")
        a._apply_method()
        a.cmb_move.current(1)
        a._on_move_selected()
        self.assertEqual(a._move_key,"full")
        self.assertIn("모두",a.move_description.cget("text"))
        self.assertIsNone(a._parse_tolerance_ns())
        self.assertFalse(a.fast_transfer.get())
        self.assertEqual(a.rate.get(),"0")
        self.assertFalse(hasattr(a,"poweroff"))

    def test_exclusions(self):
        self.app.var_excl_dirs.set(r"Temp, 사진\임시; 다운로드")
        config = self.app._exclusions()
        for path in ("Temp","하위/Temp","사진/임시","다운로드",".DisaSync"):
            self.assertTrue(is_excluded_dir(path.split("/")[-1],path,config))
        self.assertFalse(is_excluded_dir("임시","기타/임시",config))

    def test_profile_selection(self):
        a = self.app
        a.media_profile.set("카메라")
        a.folders.insert("end","/sdcard/DCIM")
        a.media_dest.set(str(self.dst))
        a._media_profile("save")
        a.media_dest.set("")
        a.media_profile.current(0)
        a.media_profile.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(a.media_dest.get(),str(self.dst))
