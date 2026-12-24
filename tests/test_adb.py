"""ADB 백엔드: 흉내 adb(로컬 sh 로 명령 실행)로 확인. 실제 휴대폰 검증은 아니다."""

import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from disa_sync import adb
from disa_sync.models import ActionStatus
from disa_sync.planner import build_plan

FAKE = r'''#!/usr/bin/env python3
import os, subprocess, sys
a = sys.argv[1:]
root = os.environ["FAKE_ROOT"]
if a[0] == "devices":
    print("List of devices attached\n" + os.environ.get("FAKE_DEVICES", "R3CX\tdevice"))
elif a[0] == "connect":
    print("failed to connect to x" if "bad" in a[1] else "connected to " + a[1])
elif a[:1] == ["-s"] and a[2] == "push":
    data = open(a[3], "rb").read()
    if os.environ.get("FAKE_PUSH") == "corrupt":
        data = data[:-1] + b"?"
    if os.environ.get("FAKE_PUSH") == "fail":
        sys.stderr.write("device offline"); sys.exit(1)
    open(a[4].replace("/sdcard", root), "wb").write(data)
elif a[:1] == ["-s"]:
    cmd = a[3]
    if cmd == "getprop ro.serialno":
        print("SERIAL1")
    else:
        done = subprocess.run(["sh", "-c", cmd.replace("/sdcard", root)], capture_output=True)
        sys.stdout.buffer.write(done.stdout.replace(root.encode(), b"/sdcard"))
        sys.stderr.buffer.write(done.stderr)
        sys.exit(done.returncode)
'''
TS = 1_700_000_000_000_000_000


def _write(path: Path, data: bytes, mtime: int = TS) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(mtime, mtime))


@unittest.skipIf(sys.platform == "win32", "흉내 adb 는 sh 가 필요합니다")
class AdbTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.src, self.phone = self.tmp / "src", self.tmp / "phone"
        self.src.mkdir()
        self.phone.mkdir()
        fake = self.tmp / "adb"
        fake.write_text(FAKE, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = mock.patch.dict(os.environ, {"DISA_ADB": str(fake), "FAKE_ROOT": str(self.phone)})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def plan(self, **kw):
        return build_plan(str(self.src), "adb:/sdcard/", cache_path=str(self.tmp / "c.db"), **kw)

    def test_compare_handles_korean_spaces_quotes_and_writes_nothing(self) -> None:
        name = "사진 폴더/it's (1) $x.jpg"
        _write(self.src / name, b"a" * 50)
        _write(self.phone / name, b"a" * 50, TS + 10**13)  # 수정일만 다름
        _write(self.src / "new.txt", b"new")
        _write(self.phone / "only_phone.txt", b"zz")
        before = sorted((str(p), p.stat().st_mtime_ns) for p in self.phone.rglob("*"))
        plan = self.plan()
        got = {i.rel_path: i.status for i in plan.items}
        self.assertEqual(got[name], ActionStatus.SAME)
        self.assertEqual(got["new.txt"], ActionStatus.COPY)
        self.assertEqual(got["only_phone.txt"], ActionStatus.ARCHIVE)
        self.assertEqual(plan.timing.files_hashed, 2)
        self.assertFalse(plan.blocked)
        self.assertEqual(before, sorted((str(p), p.stat().st_mtime_ns) for p in self.phone.rglob("*")))
        self.assertEqual(self.plan().timing.files_hashed, 0)

    def test_changed_content_with_same_size(self) -> None:
        _write(self.src / "a", b"a" * 10)
        _write(self.phone / "a", b"b" * 10, TS + 10**13)
        self.assertEqual(self.plan().items[0].status, ActionStatus.UPDATE)

    def test_missing_folder_and_bad_paths_are_errors(self) -> None:
        with self.assertRaises(adb.AdbError):
            build_plan(str(self.src), "adb:/sdcard/none", use_cache=False)
        for bad in ("adb:/data", "adb:/sdcard/../data", "adb:DCIM"):
            with self.subTest(bad), self.assertRaises(adb.AdbError):
                adb.parse_adb_target(bad)

    def test_device_selection_and_wireless_connect(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_DEVICES": "192.168.0.5:4444\tdevice\nR3CX\tdevice"}):
            self.assertEqual(adb.select_device(), ("R3CX", "SERIAL1"))  # 같은 휴대폰이면 USB
        with mock.patch.dict(os.environ, {"FAKE_DEVICES": "R3CX\tunauthorized"}):
            with self.assertRaisesRegex(adb.AdbError, "허용"):
                adb.select_device()
        self.assertIn("connected", adb.connect("192.168.0.5:4444"))
        with self.assertRaises(adb.AdbError):
            adb.connect("bad:1")


if __name__ == "__main__":
    unittest.main()
