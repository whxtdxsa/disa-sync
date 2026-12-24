"""사진·영상 크기 비교 옵션."""

import unittest
from unittest import mock

from disa_sync.models import ActionStatus, CompareMode
from tests.test_remote_speed import TS, RemoteSpeedTest, _write

LATER = TS + 10**13


class MediaOptionTest(RemoteSpeedTest):
    def pair(self, name):
        _write(self.src / name, b"b" * 100, LATER)
        _write(self.dst / name, b"a" * 100, TS)

    def test_only_media_skips_and_only_when_enabled(self) -> None:
        self.pair("사진.JPG")
        self.pair("memo.txt")
        for remote in (False, True):
            with self.subTest(remote=remote):
                got = self.statuses(self.plan(media_by_size=True, remote_mode=remote, use_cache=remote))
                self.assertEqual(got["사진.JPG"], ActionStatus.SAME)
                self.assertEqual(got["memo.txt"], ActionStatus.UPDATE)
        self.assertEqual(self.statuses(self.plan(use_cache=False))["사진.JPG"], ActionStatus.UPDATE)
        acc = self.plan(media_by_size=True, mode=CompareMode.ACCURATE)
        self.assertEqual(self.statuses(acc)["사진.JPG"], ActionStatus.UPDATE)
        # 정밀 비교에서 다르다고 확인한 뒤에는 옵션을 켜도 동일 처리하지 않는다
        self.assertEqual(self.statuses(self.plan(media_by_size=True))["사진.JPG"], ActionStatus.UPDATE)

    def test_failed_upload_is_not_hidden_by_the_option(self) -> None:
        self.pair("clip.mp4")
        plan = self.plan(remote_mode=True)
        with mock.patch("disa_sync.executor._copy_stream_and_verify", side_effect=OSError("끊김")):
            self.assertEqual(len(self.execute(plan).failed), 1)
        again = self.plan(remote_mode=True, media_by_size=True)
        self.assertEqual(self.statuses(again)["clip.mp4"], ActionStatus.UPDATE)


for _name in [n for n in dir(RemoteSpeedTest) if n.startswith("test_")]:
    setattr(MediaOptionTest, _name, None)
del RemoteSpeedTest

if __name__ == "__main__":
    unittest.main()
