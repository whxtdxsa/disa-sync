"""Comprehensive V0.1 unit tests using temporary directories only."""

from __future__ import annotations

import io
import os
import tempfile
import unicodedata
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from disa_sync.cache import HashCache
from disa_sync.cli import main as cli_main
from disa_sync.comparator import compare_scans
from disa_sync.fs_info import (
    TOLERANCE_EXFAT_NS,
    TOLERANCE_FAT32_NS,
    TOLERANCE_NTFS_NS,
    resolve_mtime_tolerance,
)
from disa_sync.models import (
    ActionStatus,
    CompareMode,
    DeviceIdentity,
    EntryKind,
    ExclusionConfig,
    FileMetadata,
    ScanResult,
)
from disa_sync.path_safety import (
    PathSafetyError,
    detect_unicode_and_case_conflicts,
    validate_entry_path,
    validate_root_pair,
)
from disa_sync.planner import build_plan
from disa_sync.report import format_ai_summary, format_text_report, write_json_report
from disa_sync.storage import FileChangedDuringReadError, LocalBackend, ReadOnlyBackendError


def _write_file(path: Path, data: bytes, mtime_ns: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, int, bytes | None]]:
    snap: dict[str, tuple[str, int, int, bytes | None]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for d in dirnames:
            p = base / d
            rel = p.relative_to(root).as_posix()
            st = p.lstat()
            snap[rel] = ("dir", 0, st.st_mtime_ns, None)
        for f in filenames:
            p = base / f
            rel = p.relative_to(root).as_posix()
            st = p.lstat()
            data = None if p.is_symlink() else p.read_bytes()
            snap[rel] = ("file", st.st_size, st.st_mtime_ns, data)
    return snap


def _items_by_key(plan) -> dict[tuple[str, str], object]:
    return {(item.status.value, item.rel_path): item for item in plan.items}


class TestV01Core(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="disa_sync_test_")
        self.tmp = Path(self._tmp.name)
        self.src = self.tmp / "source"
        self.dst = self.tmp / "target"
        self.cache_db = str(self.tmp / "cache" / "hash_cache.sqlite3")
        self.src.mkdir()
        self.dst.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_identical_folders_no_copy_or_update(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write_file(self.src / "a.txt", b"hello world", ts)
        _write_file(self.dst / "a.txt", b"hello world", ts)
        _write_file(self.src / "sub" / "b.bin", b"123456", ts)
        _write_file(self.dst / "sub" / "b.bin", b"123456", ts)

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertFalse(plan.blocked)
        self.assertEqual(plan.summary.counts_by_status["COPY"], 0)
        self.assertEqual(plan.summary.counts_by_status["UPDATE"], 0)
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 0)
        self.assertEqual(plan.summary.counts_by_status["ARCHIVE"], 0)
        self.assertEqual(plan.summary.counts_by_status["SAME"], 2)
        self.assertIn("동일 내용 보장이 아님", plan.compare_guarantee_note)

    def test_same_size_and_name_different_content_is_update_not_move(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write_file(self.src / "doc.txt", b"AAAA", ts)
        _write_file(self.dst / "doc.txt", b"BBBB", ts)

        # Fast mode with identical size & mtime treats metadata as SAME (not guaranteed)
        fast_plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertEqual(fast_plan.summary.counts_by_status["SAME"], 1)
        self.assertEqual(fast_plan.summary.counts_by_status["MOVE"], 0)

        # Accurate mode detects content change as UPDATE, never MOVE
        acc_plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.ACCURATE, cache_path=self.cache_db)
        self.assertEqual(acc_plan.summary.counts_by_status["UPDATE"], 1)
        self.assertEqual(acc_plan.summary.counts_by_status["MOVE"], 0)
        item = _items_by_key(acc_plan)[("UPDATE", "doc.txt")]
        self.assertTrue(item.selected)
        self.assertEqual(item.comparison_basis, "sha256")

    def test_fast_mode_same_size_mtime_mismatch_avoids_unnecessary_update(self) -> None:
        ts1 = 1_700_000_000_000_000_000
        ts2 = 1_700_000_010_000_000_000
        _write_file(self.src / "same.bin", b"identical-content", ts1)
        _write_file(self.dst / "same.bin", b"identical-content", ts2)

        plan = build_plan(
            str(self.src),
            str(self.dst),
            mode=CompareMode.FAST,
            mtime_tolerance_override_ns=0,
            cache_path=self.cache_db,
        )
        self.assertEqual(plan.summary.counts_by_status["SAME"], 1)
        self.assertEqual(plan.summary.counts_by_status["UPDATE"], 0)
        item = _items_by_key(plan)[("SAME", "same.bin")]
        self.assertTrue(item.metadata_differs)
        self.assertEqual(item.comparison_basis, "sha256")

    def test_rename_and_folder_change_proposes_unique_move(self) -> None:
        ts = 1_700_000_000_000_000_000
        payload = b"unique-large-enough-payload-for-move"
        _write_file(self.src / "new_dir" / "renamed.bin", payload, ts)
        _write_file(self.dst / "old_dir" / "original.bin", payload, ts)

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 1)
        self.assertEqual(plan.summary.counts_by_status["COPY"], 0)
        self.assertEqual(plan.summary.counts_by_status["ARCHIVE"], 0)
        item = _items_by_key(plan)[("MOVE", "new_dir/renamed.bin")]
        self.assertTrue(item.selected)
        self.assertEqual(item.target_old_rel_path, "old_dir/original.bin")
        self.assertTrue(any("제거(이동) 수반" in n for n in item.notes))

    def test_duplicate_hash_and_kept_original_prevent_wrong_move(self) -> None:
        ts = 1_700_000_000_000_000_000
        dup = b"duplicate-content-xyz"
        # Case A: original path still exists on both sides -> must NOT move away
        _write_file(self.src / "keep.bin", dup, ts)
        _write_file(self.dst / "keep.bin", dup, ts)
        # Case B: multiple target-only & source-only copies share same hash -> ambiguous, no MOVE
        _write_file(self.src / "copy1.bin", dup, ts)
        _write_file(self.src / "copy2.bin", dup, ts)
        _write_file(self.dst / "old1.bin", dup, ts)

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertEqual(plan.summary.counts_by_status["SAME"], 1)
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 0)
        self.assertEqual(plan.summary.counts_by_status["COPY"], 2)
        self.assertEqual(plan.summary.counts_by_status["ARCHIVE"], 1)
        for item in plan.items:
            if item.status in (ActionStatus.COPY, ActionStatus.ARCHIVE):
                self.assertFalse(item.selected)
                self.assertIn("ambiguous_move_group", item.notes)

    def test_exclusions_and_scan_errors_not_archived(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write_file(self.src / "ok.txt", b"ok", ts)
        _write_file(self.dst / "ok.txt", b"ok", ts)
        _write_file(self.dst / "junk.tmp", b"temp", ts)
        _write_file(self.dst / "ignored_dir" / "secret.bin", b"secret", ts)

        excl = ExclusionConfig(excluded_dirs=(".DisaSync", "ignored_dir"), excluded_extensions=(".tmp",))
        plan = build_plan(
            str(self.src),
            str(self.dst),
            mode=CompareMode.FAST,
            exclusions=excl,
            cache_path=self.cache_db,
        )
        self.assertEqual(plan.summary.counts_by_status["ARCHIVE"], 0)
        self.assertEqual(plan.summary.excluded_target_count, 2)
        self.assertFalse(plan.blocked)

        # Simulate scan error on source -> must block plan and not classify target files wrongly
        src_backend = LocalBackend(str(self.src), read_only=True)
        dst_backend = LocalBackend(str(self.dst), read_only=True)
        orig_list = src_backend.list

        def failing_list(rel_dir: str = ""):
            if rel_dir == "":
                raise PermissionError("simulated access denied")
            return orig_list(rel_dir)

        with mock.patch.object(src_backend, "list", side_effect=failing_list):
            from disa_sync.scanner import scan_backend

            s_scan = scan_backend(src_backend, side="source", exclusions=excl)
            d_scan = scan_backend(dst_backend, side="target", exclusions=excl)
            self.assertTrue(s_scan.incomplete)
            items, _ = compare_scans(
                src_backend,
                dst_backend,
                s_scan,
                d_scan,
                mode=CompareMode.FAST,
                mtime_tolerance_ns=0,
            )
            self.assertTrue(any(i.status == ActionStatus.ERROR for i in items))

    def test_root_overlap_and_path_validation(self) -> None:
        # Identical
        with self.assertRaises(PathSafetyError):
            validate_root_pair(str(self.src), str(self.src))

        # Nested
        nested = self.src / "inner"
        nested.mkdir()
        with self.assertRaises(PathSafetyError):
            validate_root_pair(str(self.src), str(nested))

        # Management dir collision
        mgmt = self.tmp / ".DisaSync"
        mgmt.mkdir()
        with self.assertRaises(PathSafetyError):
            validate_root_pair(str(self.src), str(mgmt))

        # Cache inside source or target
        with self.assertRaises(PathSafetyError):
            validate_root_pair(str(self.src), str(self.dst), cache_path=str(self.src / "cache.db"))
        with self.assertRaises(PathSafetyError):
            validate_root_pair(str(self.src), str(self.dst), cache_path=str(self.dst / "cache.db"))

        # Entry validation: reserved name, traversal, long path
        self.assertTrue(any(i.severity == "CONFLICT" for i in validate_entry_path(str(self.src), "CON.txt", is_windows=True)))
        self.assertTrue(any(i.severity == "ERROR" for i in validate_entry_path(str(self.src), "../escape.txt", is_windows=True)))
        long_rel = ("a" * 150) + "/" + ("b" * 150)
        self.assertTrue(any(i.severity == "CONFLICT" for i in validate_entry_path(str(self.src), long_rel, is_windows=True)))

    def test_file_dir_type_conflict(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write_file(self.src / "node" / "child.txt", b"child", ts)
        _write_file(self.dst / "node", b"file-not-dir", ts)

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        by_key = _items_by_key(plan)
        self.assertIn(("CONFLICT", "node"), by_key)
        self.assertIn(("CONFLICT", "node/child.txt"), by_key)
        self.assertEqual(plan.summary.counts_by_status["COPY"], 0)
        self.assertEqual(plan.summary.counts_by_status["ARCHIVE"], 0)
        self.assertEqual(plan.summary.counts_by_status["MOVE"], 0)

    def test_filesystem_mtime_tolerance_rules(self) -> None:
        self.assertEqual(resolve_mtime_tolerance("NTFS", "NTFS")[0], TOLERANCE_NTFS_NS)
        self.assertEqual(resolve_mtime_tolerance("NTFS", "exFAT")[0], TOLERANCE_EXFAT_NS)
        self.assertEqual(resolve_mtime_tolerance("exFAT", "FAT32")[0], TOLERANCE_FAT32_NS)
        self.assertEqual(resolve_mtime_tolerance("NTFS", None)[0], 0)
        self.assertEqual(resolve_mtime_tolerance(None, "FAT32")[0], 0)
        self.assertEqual(resolve_mtime_tolerance("NTFS", "FAT32", user_override_ns=500)[0], 500)

    def test_unicode_nfc_nfd_conflict_excluded_from_ops(self) -> None:
        nfc_name = unicodedata.normalize("NFC", "한글파일.txt")
        nfd_name = unicodedata.normalize("NFD", "한글파일.txt")
        self.assertNotEqual(nfc_name, nfd_name)

        nfc_conf, case_conf = detect_unicode_and_case_conflicts({nfc_name}, {nfd_name})
        self.assertIn(nfc_name, nfc_conf)
        self.assertIn(nfd_name, nfc_conf)
        self.assertEqual(case_conf, {})

        # Verify through comparator using synthetic ScanResults (works on any FS)
        src_dev = DeviceIdentity(str(self.src), "dev:src", fs_type="NTFS", identity_certain=True)
        dst_dev = DeviceIdentity(str(self.dst), "dev:dst", fs_type="NTFS", identity_certain=True)
        src_scan = ScanResult(
            side="source",
            root_path=str(self.src),
            device=src_dev,
            files={nfc_name: FileMetadata(nfc_name, EntryKind.FILE, 10, 1000, 1000, 1)},
        )
        dst_scan = ScanResult(
            side="target",
            root_path=str(self.dst),
            device=dst_dev,
            files={nfd_name: FileMetadata(nfd_name, EntryKind.FILE, 10, 1000, 1000, 2)},
        )
        items, _ = compare_scans(
            LocalBackend(str(self.src)),
            LocalBackend(str(self.dst)),
            src_scan,
            dst_scan,
            mode=CompareMode.FAST,
            mtime_tolerance_ns=0,
        )
        statuses = {(i.status, i.rel_path) for i in items}
        self.assertEqual(
            statuses,
            {(ActionStatus.CONFLICT, nfc_name), (ActionStatus.CONFLICT, nfd_name)},
        )

    def test_empty_source_block_and_mass_change_warning(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write_file(self.dst / "existing.txt", b"data", ts)
        empty_plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertTrue(empty_plan.blocked)
        self.assertTrue(any("원본에 파일이 없는데" in r for r in empty_plan.block_reasons))

        # Now add 1 matching file + 1 target-only file => 1/2 = 50% ARCHIVE -> warning
        _write_file(self.src / "keep.txt", b"keep", ts)
        _write_file(self.dst / "keep.txt", b"keep", ts)
        warn_plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertFalse(warn_plan.blocked)
        self.assertTrue(warn_plan.mass_change_warning)
        self.assertAlmostEqual(warn_plan.summary.archive_and_move_ratio, 0.5)

    def test_read_only_guarantee_no_writes_to_source_or_target(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write_file(self.src / "file1.txt", b"one", ts)
        _write_file(self.dst / "file2.txt", b"two", ts)

        before_src = _snapshot_tree(self.src)
        before_dst = _snapshot_tree(self.dst)

        backend = LocalBackend(str(self.dst), read_only=True)
        with self.assertRaises(ReadOnlyBackendError):
            backend.copy("file2.txt", "copy.txt")
        with self.assertRaises(ReadOnlyBackendError):
            backend.move("file2.txt", "moved.txt")

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.ACCURATE, cache_path=self.cache_db)

        with self.assertRaises(PathSafetyError):
            write_json_report(plan, str(self.src / "out.json"))
        with self.assertRaises(PathSafetyError):
            write_json_report(plan, str(self.dst / "out.json"))

        self.assertEqual(before_src, _snapshot_tree(self.src))
        self.assertEqual(before_dst, _snapshot_tree(self.dst))

    def test_cache_reuse_invalidation_device_separation_and_accurate_bypass(self) -> None:
        dev_a = DeviceIdentity("A:/", "dev:AAA", fs_type="NTFS", identity_certain=True)
        dev_b = DeviceIdentity("B:/", "dev:BBB", fs_type="NTFS", identity_certain=True)
        dev_uncertain = DeviceIdentity("C:/", "dev:CCC", fs_type="NTFS", identity_certain=False)
        meta = FileMetadata("a.bin", EntryKind.FILE, 5, 1000, 1000, 42)

        with HashCache(self.cache_db) as cache:
            cache.put(dev_a, meta, 0, "hash_a")
            self.assertEqual(cache.get(dev_a, meta, 0), "hash_a")
            # Device separation
            self.assertIsNone(cache.get(dev_b, meta, 0))
            # Uncertain identity invalidates reuse
            self.assertIsNone(cache.get(dev_uncertain, meta, 0))
            # Tolerance change invalidates reuse
            self.assertIsNone(cache.get(dev_a, meta, 10_000_000))
            # Metadata change invalidates reuse
            meta_changed = FileMetadata("a.bin", EntryKind.FILE, 5, 2000, 1000, 42)
            self.assertIsNone(cache.get(dev_a, meta_changed, 0))
            # file_id change invalidates reuse when file_id is known
            meta_new_id = FileMetadata("a.bin", EntryKind.FILE, 5, 1000, 1000, 99)
            self.assertIsNone(cache.get(dev_a, meta_new_id, 0))
            # fs_type change invalidates reuse
            dev_exfat = DeviceIdentity("A:/", "dev:AAA", fs_type="exFAT", identity_certain=True)
            self.assertIsNone(cache.get(dev_exfat, meta, 0))
            # Windows os.scandir style lookup (file_id=None) still works with strict ctime_ns
            meta_scandir = FileMetadata("a.bin", EntryKind.FILE, 5, 1000, 1000, None)
            self.assertEqual(cache.get(dev_a, meta_scandir, 0), "hash_a")
            # Drive-letter change on same volume keeps same volume-relative key;
            # distinct folders on same volume never collide
            dev_v1_z = DeviceIdentity("Z:/Disa", "win:vol1", volume_mount="Z:/", fs_type="NTFS", identity_certain=True)
            dev_v1_e = DeviceIdentity("E:/Disa", "win:vol1", volume_mount="E:/", fs_type="NTFS", identity_certain=True)
            dev_v1_other = DeviceIdentity("Z:/Other", "win:vol1", volume_mount="Z:/", fs_type="NTFS", identity_certain=True)
            cache.put(dev_v1_z, meta, 0, "hash_disa")
            self.assertEqual(cache.get(dev_v1_e, meta, 0), "hash_disa")
            self.assertIsNone(cache.get(dev_v1_other, meta, 0))

        # Integration: fast mode reuses cache on repeat, accurate mode bypasses cache
        ts = 1_700_000_000_000_000_000
        _write_file(self.src / "moved_new.bin", b"cache-move-payload", ts)
        _write_file(self.dst / "moved_old.bin", b"cache-move-payload", ts)

        p1 = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertEqual(p1.timing.files_hashed, 2)
        self.assertEqual(p1.timing.cache_hits, 0)

        p2 = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertEqual(p2.timing.files_hashed, 0)
        self.assertEqual(p2.timing.cache_hits, 2)
        self.assertTrue(_items_by_key(p2)[("MOVE", "moved_new.bin")].cache_based)

        p3 = build_plan(str(self.src), str(self.dst), mode=CompareMode.ACCURATE, cache_path=self.cache_db)
        self.assertFalse(p3.cache_enabled)
        self.assertEqual(p3.timing.files_hashed, 2)
        self.assertEqual(p3.timing.cache_hits, 0)
        self.assertFalse(_items_by_key(p3)[("MOVE", "moved_new.bin")].cache_based)

    def test_file_changing_during_hash_marked_conflict(self) -> None:
        ts = 1_700_000_000_000_000_000
        _write_file(self.src / "changing.bin", b"abcdef", ts)
        _write_file(self.dst / "changing.bin", b"abcdef", ts)

        src_backend = LocalBackend(str(self.src))
        dst_backend = LocalBackend(str(self.dst))
        from disa_sync.scanner import scan_backend

        s_scan = scan_backend(src_backend, side="source")
        d_scan = scan_backend(dst_backend, side="target")

        with mock.patch.object(
            src_backend,
            "hash",
            side_effect=FileChangedDuringReadError("changed mid-read"),
        ):
            items, _ = compare_scans(
                src_backend,
                dst_backend,
                s_scan,
                d_scan,
                mode=CompareMode.ACCURATE,
                mtime_tolerance_ns=0,
            )
        self.assertEqual(items[0].status, ActionStatus.CONFLICT)

    def test_symlink_excluded_when_supported(self) -> None:
        ts = 1_700_000_000_000_000_000
        target_file = self.tmp / "outside.txt"
        _write_file(target_file, b"outside", ts)
        _write_file(self.src / "normal.txt", b"normal", ts)
        _write_file(self.dst / "normal.txt", b"normal", ts)

        link_path = self.src / "link.txt"
        try:
            os.symlink(target_file, link_path)
        except (OSError, NotImplementedError):
            self.skipTest("현재 환경에서 심볼릭 링크 생성 권한이 없습니다.")

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertEqual(plan.summary.reparse_source_count, 1)
        self.assertEqual(plan.summary.counts_by_status["COPY"], 0)

    def test_timing_report_ai_summary_and_cli(self) -> None:
        ts = 1_700_000_000_000_000_000
        for i in range(7):
            _write_file(self.src / f"new_{i}.txt", f"payload-{i}".encode(), ts)
        _write_file(self.src / "same.txt", b"same", ts)
        _write_file(self.dst / "same.txt", b"same", ts)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "plan",
                    "--source",
                    str(self.src),
                    "--target",
                    str(self.dst),
                    "--cache-path",
                    self.cache_db,
                ]
            )
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("단계별 시간", out)
        self.assertIn("원본 스캔", out)
        self.assertIn("대상 스캔", out)

        plan = build_plan(str(self.src), str(self.dst), mode=CompareMode.FAST, cache_path=self.cache_db)
        self.assertGreaterEqual(plan.timing.total_s, 0.0)
        ai_text = format_ai_summary(plan, max_samples_per_status=5)
        self.assertEqual(ai_text.count("    - new_"), 5)
        self.assertIn("상태별 건수", format_text_report(plan))


if __name__ == "__main__":
    unittest.main()
