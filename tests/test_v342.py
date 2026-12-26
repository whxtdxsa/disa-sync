import unittest
from unittest.mock import patch
from tests import test_v33 as base
from disa_sync.path_safety import is_excluded_dir


class SimpleOptions(unittest.TestCase):
    setUp = base.ScanUI.setUp

    def test_advanced_management_path(self):
        a = self.app
        def fields(parent):
            for widget in parent.winfo_children():
                if "textvariable" in widget.keys() and str(widget["textvariable"]) == str(a.var_mgmt_root):
                    yield widget
                yield from fields(widget)
        self.assertFalse(list(fields(a.tab_sync)))
        entry, = fields(a.advanced_options)
        with patch("disa_sync.gui_options.simpledialog.askstring", return_value="backup"):
            a._save_current_profile()
            self.assertIsNone(a.profile_store.get_profile("backup").mgmt_root)
            custom = str(self.tmp / "management")
            entry.insert(0, custom)
            a._save_current_profile(edit=True)
            entry.delete(0, "end")
            a._load_selected_profile()
            self.assertEqual(entry.get(), custom)

    def test_edit_profile(self):
        a = self.app
        with patch("disa_sync.gui_options.simpledialog.askstring") as ask:
            ask.return_value = "사진"
            a._save_current_profile()
            a.var_workers.set("2")
            a._save_current_profile(edit=True)
            self.assertEqual(a.profile_store.get_profile("사진").workers, 2)
            ask.return_value = "사진 백업"
            a._save_current_profile(edit=True)
            self.assertIsNone(a.profile_store.get_profile("사진"))
            self.assertEqual(a.var_profile.get(), "사진 백업")
            ask.return_value = "다른 작업"
            a._save_current_profile()
            saved = a.profile_store.list_profiles()
            ask.return_value = "사진 백업"
            with patch("disa_sync.gui_options.messagebox.showerror") as error:
                a._save_current_profile(edit=True)
                error.assert_called_once()
            ask.return_value = None
            a._save_current_profile(edit=True)
            self.assertEqual(a.profile_store.list_profiles(), saved)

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

    def test_edit_collection(self):
        a = self.app
        a.folders.insert("end", "/sdcard/DCIM")
        a.media_dest.set(str(self.dst))
        with patch("disa_sync.gui_media.simpledialog.askstring") as ask:
            ask.return_value = "사진"
            a._media_profile("new")
            a.media_excl_exts.set("png")
            a._media_profile("edit")
            a.media_excl_exts.set("")
            a._media_profile("load")
            self.assertEqual(a.media_excl_exts.get(), "png")
            ask.return_value = "카메라"
            a._media_profile("edit")
            self.assertEqual(tuple(a.media_profile["values"]), ("카메라",))
            ask.return_value = "영상"
            a._media_profile("new")
            ask.return_value = "카메라"
            with patch("disa_sync.gui_media.messagebox.showerror") as error:
                a._media_profile("edit")
                error.assert_called_once()
            ask.return_value = None
            a._media_profile("edit")
            self.assertEqual(a.media_profile.get(), "영상")
            self.assertEqual(set(a.media_profile["values"]), {"영상", "카메라"})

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
