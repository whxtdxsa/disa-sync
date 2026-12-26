import json
import posixpath
import sqlite3
import threading
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

from disa_sync import collect_media
from disa_sync.gui_logic import parse_exclusions
from disa_sync.models import EntryKind
from tests import test_v33


class Phone:
    serial_number = "test-device"
    base = "/sdcard/DCIM"

    def __init__(self):
        self.visits = []

    def _shell(self, command):
        return ""

    def _full(self, rel):
        return posixpath.join(self.base, rel)

    def list(self, rel):
        self.visits.append(rel)
        entries = {"": ["Camera", "Screenshots", "임시", "TOP.JPG", "skip.PNG", "skip.mov"],
                   "Camera": ["ok.mp4", "cache", "img.jpeg", "tmp.png"],
                   "Screenshots": ["private.jpg"], "임시": ["hidden.jpg"],
                   "Camera/cache": ["cached.jpg"]}
        for name in entries[rel]:
            kind = EntryKind.FILE if "." in name else EntryKind.DIR
            yield name, SimpleNamespace(kind=kind, rel_path=posixpath.join(rel,name), size=5)


class PhoneFilters(unittest.TestCase):
    def test_nested_overlap_and_extensions(self):
        device = Phone()
        folders = [device.base, device.base+"/Camera/cache", device.base+"/Screenshots"]
        rules = parse_exclusions(r"screenshots, DCIM\임시; Camera/cache", ".PNG, *.Mov; jpeg")
        with patch("disa_sync.adb.AdbBackend",return_value=device) as factory:
            rows = collect_media.inventory(folders,("사진","동영상"),threading.Event(),lambda _:None,rules)
        self.assertEqual(factory.call_count,1)
        self.assertEqual(device.visits,["","Camera"])
        self.assertEqual(set(rows),{device._full("TOP.JPG"),device._full("Camera/ok.mp4")})

    def test_absolute_path_and_repeated_folder_name(self):
        rules = parse_exclusions("/sdcard/DCIM/Screenshots, cache","")
        skip = collect_media._folder_filter(["/sdcard"],rules)
        self.assertTrue(skip("/sdcard/DCIM/Screenshots/a"))
        self.assertTrue(skip("/sdcard/Other/CACHE/sub"))
        self.assertFalse(skip("/sdcard/Other/Screenshots"))
        self.assertFalse(skip("/sdcard/Other/Cache2"))

    def test_empty_rules(self):
        with patch("disa_sync.adb.AdbBackend",return_value=Phone()):
            rows = collect_media.inventory([Phone.base],("사진",),threading.Event(),lambda _:None)
        self.assertEqual(len(rows),7)

    def test_all_excluded(self):
        with patch("disa_sync.adb.AdbBackend") as factory:
            self.assertFalse(collect_media.inventory([Phone.base],("GIF",),threading.Event(),
                                                    lambda _:None,parse_exclusions("","gif")))
            factory.assert_not_called()


class MediaUI(unittest.TestCase):
    setUp = test_v33.ScanUI.setUp

    def test_profile_round_trip_and_legacy(self):
        a = self.app
        a.folders.insert("end",Phone.base)
        a.media_dest.set(str(self.dst))
        a.media_profile.set("새 설정")
        a.media_excl_dirs.set("임시, Camera/cache")
        a.media_excl_exts.set("MOV, png")
        a._media_profile("save")
        a.media_excl_dirs.set("")
        a.media_excl_exts.set("")
        a._media_profile("load")
        self.assertEqual(a.media_excl_dirs.get(),"임시, Camera/cache")
        self.assertEqual(a.media_excl_exts.get(),"MOV, png")
        legacy = json.dumps([[Phone.base],["사진"],str(self.dst),1,True])
        path = str(a.profile_store.path)+".media.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO profiles VALUES(?,?)",("기존",legacy))
        a.media_profile.set("기존")
        a._media_profile("load")
        self.assertTrue(a.media_move.get())
        self.assertEqual((a.media_excl_dirs.get(),a.media_excl_exts.get()),("",""))
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT settings FROM profiles WHERE name='기존'").fetchone()[0],legacy)

    def test_preview_and_stale_move(self):
        a = self.app
        a.folders.insert("end",Phone.base)
        a.media_dest.set(str(self.dst))
        a.media_move.set(True)
        a.media_excl_dirs.set("Screenshots, 임시, cache")
        a.media_excl_exts.set("png, mov")
        with patch("disa_sync.adb.AdbBackend",return_value=Phone()), patch("disa_sync.gui_media.messagebox") as boxes:
            a._media(False)
            end = time.monotonic()+4
            while a._worker_running and time.monotonic()<end:
                self.root.update()
                time.sleep(.01)
            self.assertEqual(len(a.media_rows),3)
            a.media_excl_exts.set("png, mov, jpg")
            with patch("disa_sync.collect_media.collect") as transfer:
                a._media(True)
                boxes.showwarning.assert_called_once()
                transfer.assert_not_called()
