"""반복 검사를 줄인 뒤에도 링크를 막는지 (Windows 분기는 핸들만 흉내)."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from disa_sync import safe_fs


class _Win32Sys:
    platform = "win32"


class SafeFsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.root, self.outside = self.tmp / "root", self.tmp / "outside"
        (self.root / "a" / "b").mkdir(parents=True)
        self.outside.mkdir()
        (self.outside / "f").write_bytes(b"x")
        self.held: list[str] = []
        patches = [
            mock.patch.object(safe_fs, "sys", _Win32Sys()),
            mock.patch.object(safe_fs, "_hold_directory",
                              lambda p: self.held.append(p) or (lambda: self.held.remove(p))),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def guard(self, *parts):
        return safe_fs.guard((str(self.root), str(self.root.joinpath(*parts))))

    def test_each_level_is_checked_once(self) -> None:
        with mock.patch.object(safe_fs.os, "lstat", wraps=os.lstat) as lstat:
            with self.guard("a", "b", "file"):
                self.assertEqual(len(self.held), 3)
        self.assertEqual(lstat.call_count, 4)
        self.assertEqual(self.held, [])

    def create_dir_link(self):
        try:
            os.symlink(self.outside, self.root / "a" / "dirlink", target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows 심볼릭 링크 생성 권한 필요")
            raise

    def test_links_are_blocked_at_every_position(self) -> None:
        self.create_dir_link()
        os.symlink(self.outside / "f", self.root / "a" / "b" / "leaf")
        os.symlink(self.tmp / "nowhere", self.root / "a" / "broken")
        for parts in (("a", "dirlink", "f"), ("a", "b", "leaf"), ("a", "broken", "f")):
            with self.subTest(parts=parts), self.assertRaises(safe_fs.UnsafePathError):
                with self.guard(*parts):
                    pass
            self.assertEqual(self.held, [])

    def test_makedirs_never_passes_through_a_link(self) -> None:
        self.create_dir_link()
        with self.assertRaises(safe_fs.UnsafePathError):
            safe_fs.safe_makedirs(str(self.root), str(self.root / "a" / "dirlink" / "new"))
        self.assertFalse((self.outside / "new").exists())


if __name__ == "__main__":
    unittest.main()
