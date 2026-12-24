"""Synthetic V0.1 benchmark script (never touches real user folders)."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from disa_sync.models import CompareMode
from disa_sync.planner import build_plan


def _create_synthetic_tree(base: Path, file_count: int, payload_size: int) -> None:
    base.mkdir(parents=True, exist_ok=True)
    for i in range(file_count):
        sub = base / f"dir_{i // 25:03d}"
        sub.mkdir(parents=True, exist_ok=True)
        fp = sub / f"file_{i:05d}.bin"
        seed = f"{i:08d}:".encode("ascii")
        data = (seed * ((payload_size // len(seed)) + 1))[:payload_size]
        fp.write_bytes(data)


def _mirror_copy(src: Path, dst: Path) -> None:
    for p in src.rglob("*"):
        rel = p.relative_to(src)
        target = dst / rel
        if p.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            data = p.read_bytes()
            target.write_bytes(data)
            st = p.stat()
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))


def _print_timing(label: str, plan) -> None:
    t = plan.timing
    print(f"\n[{label}]")
    print(f"  mode={plan.compare_mode.value}, cache={plan.cache_enabled}")
    print(f"  source_scan={t.source_scan_s * 1000:.2f} ms, target_scan={t.target_scan_s * 1000:.2f} ms")
    print(f"  compare={t.compare_s * 1000:.2f} ms, hash={t.hash_s * 1000:.2f} ms ({t.files_hashed} files, {t.bytes_hashed} B)")
    print(f"  plan={t.plan_s * 1000:.2f} ms, total={t.total_s * 1000:.2f} ms")
    print(f"  cache: hit={t.cache_hits}, miss={t.cache_misses}, invalidated={t.cache_invalidations}")
    print(f"  status counts: {plan.summary.counts_by_status}")


def run_benchmark(file_count: int = 200, payload_size: int = 4096) -> None:
    print(f"=== Disa Sync V0.1 Synthetic Benchmark ({file_count} files x {payload_size} B) ===")
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="disa_sync_bench_") as tmp:
        tmp_path = Path(tmp)
        src = tmp_path / "source"
        dst = tmp_path / "target"
        cache_db = str(tmp_path / "cache" / "bench_cache.sqlite3")

        _create_synthetic_tree(src, file_count, payload_size)
        _mirror_copy(src, dst)
        print(f"Setup finished in {(time.perf_counter() - t0) * 1000:.2f} ms")

        # 1. No-change repeat comparison (FAST)
        p1 = build_plan(str(src), str(dst), mode=CompareMode.FAST, cache_path=cache_db)
        _print_timing("1. 변경 없음 - 빠른 비교 (1회차)", p1)

        # 2. Introduce MOVE candidate + mtime-only drift + content change
        moved_src = src / "dir_000" / "file_00000.bin"
        moved_dst = src / "moved_folder" / "renamed_00000.bin"
        moved_dst.parent.mkdir(parents=True, exist_ok=True)
        moved_src.rename(moved_dst)

        drift = src / "dir_000" / "file_00001.bin"
        st = drift.stat()
        os.utime(drift, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

        # Cold cache run on candidates
        p2 = build_plan(str(src), str(dst), mode=CompareMode.FAST, cache_path=cache_db)
        _print_timing("2. 변경 후보 포함 - 빠른 비교 (콜드 캐시)", p2)

        # Warm cache repeat run on candidates
        p3 = build_plan(str(src), str(dst), mode=CompareMode.FAST, cache_path=cache_db)
        _print_timing("3. 변경 후보 포함 - 빠른 비교 (웜 캐시)", p3)

        # Accurate mode bypasses cache
        p4 = build_plan(str(src), str(dst), mode=CompareMode.ACCURATE, cache_path=cache_db)
        _print_timing("4. 변경 후보 포함 - 정밀 비교 (캐시 우회)", p4)


if __name__ == "__main__":
    run_benchmark()
