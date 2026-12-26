from __future__ import annotations
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from typing import Optional
from .cache import HashCache
from .models import ActionStatus, PlanItem, CompareMode, FileMetadata, ScanResult
from .storage import FileChangedDuringReadError, StorageBackend


DEFAULT_WORKERS = 4
# 목록 조회와 개별 조회의 시간 표현 차이를 허용하는 범위 (FAT 정밀도)
_SAME_STATE_SLACK_NS = 2_000_000_000


def _same_state(scanned: FileMetadata, verified: FileMetadata) -> bool:
    """해시하는 동안 확인한 파일이 스캔 때의 파일과 같은 상태인지."""
    return (
        scanned.size == verified.size
        and abs(scanned.mtime_ns - verified.mtime_ns) <= _SAME_STATE_SLACK_NS
    )


class _HashHelper:
    """Computes SHA-256 once per (side, rel_path) with optional cache usage."""

    def __init__(
        self,
        source_backend: StorageBackend,
        target_backend: StorageBackend,
        source_scan: ScanResult,
        target_scan: ScanResult,
        mode: CompareMode,
        mtime_tolerance_ns: int,
        cache: Optional[HashCache],
        workers: int = DEFAULT_WORKERS,
        progress=None,
        remote: bool = False,
    ) -> None:
        self._backends = {"source": source_backend, "target": target_backend}
        self._scans = {"source": source_scan, "target": target_scan}
        self._mode = mode
        self._tolerance_ns = 0 if remote else mtime_tolerance_ns
        # 정밀 비교는 기록을 읽지 않지만, 확인한 결과는 남겨 원격 모드의 기준을 바로잡는다.
        self._records = cache
        self._cache = cache if mode == CompareMode.FAST else None
        self._remote = remote
        self._workers = max(1, workers)
        self._progress = progress
        self._memo: dict[tuple[str, str], tuple[str, bool, FileMetadata]] = {}
        self._errors: dict[tuple[str, str], Exception] = {}
        self._looked_up: set[tuple[str, str]] = set()
        self.hash_s = 0.0
        self.files_hashed = 0
        self.bytes_hashed = 0

    def _close_enough(self, size: int, mtime_ns: int, meta: FileMetadata) -> bool:
        return size == meta.size and abs(mtime_ns - meta.mtime_ns) <= self._tolerance_ns

    def record_row(self, rel_path: str):
        if self._cache is None:
            return None
        return self._cache.get_record(
            self._scans["source"].device, self._scans["target"].device, rel_path
        )

    def matches_record(self, src: FileMetadata, dst: FileMetadata) -> bool:
        """양쪽 모두 마지막으로 같다고 확인한 상태 그대로인지."""
        row = self.record_row(src.rel_path)
        if row is None or not row["sha256"] or row["assumed"]:
            return False
        if not (
            self._close_enough(row["src_size"], row["src_mtime_ns"], src)
            and self._close_enough(row["dst_size"], row["dst_mtime_ns"], dst)
        ):
            return False
        self._cache.record_hits += 1
        return True

    def source_unchanged(self, row, src: FileMetadata) -> bool:
        return self._close_enough(row["src_size"], row["src_mtime_ns"], src)

    def use_record(self) -> None:
        self._cache.record_hits += 1

    def remember(
        self, src: FileMetadata, dst: FileMetadata, digest: str, *, assumed: bool = False
    ) -> None:
        if self._records is not None:
            self._records.put_record(
                self._scans["source"].device, self._scans["target"].device,
                src, dst, digest, assumed=assumed,
            )

    def remember_different(self, rel_path: str) -> None:
        if self._records is not None:
            self._records.mark_different(
                self._scans["source"].device, self._scans["target"].device, rel_path
            )

    def lookup(self, side: str, meta: FileMetadata) -> bool:
        """파일을 읽지 않고 해시를 알 수 있으면 메모에 담고 True."""
        key = (side, meta.rel_path)
        if key in self._memo:
            return True
        if self._cache is None or key in self._looked_up:
            return False
        self._looked_up.add(key)
        if side == "target":
            row = self.record_row(meta.rel_path)
            if row is not None and row["sha256"] and (
                # 원격 모드는 대상 수정일을 믿지 않는다. 이동은 실행 직전에 내용을 다시 확인한다.
                row["dst_size"] == meta.size if self._remote
                else not row["assumed"]
                and self._close_enough(row["dst_size"], row["dst_mtime_ns"], meta)
            ):
                self._cache.record_hits += 1
                self._memo[key] = (str(row["sha256"]), True, meta)
                return True
        cached = self._cache.get(self._scans[side].device, meta, self._tolerance_ns)
        if cached is None:
            return False
        self._memo[key] = (cached, True, meta)
        return True

    def _store(self, side: str, meta: FileMetadata, digest: str, verified: FileMetadata) -> None:
        self.files_hashed += 1
        self.bytes_hashed += verified.size
        # Accurate scans refresh the fast cache but never read it.
        if self._records is not None:
            # 조회는 스캔(목록) 메타로 하므로 저장도 같은 값으로 해야 다음에 맞는다.
            key_meta = meta if _same_state(meta, verified) else verified
            self._records.put(self._scans[side].device, key_meta, self._tolerance_ns, digest)
        self._memo[(side, meta.rel_path)] = (digest, False, verified)

    def prefetch(self, wanted: list[tuple[str, FileMetadata]]) -> None:
        """읽어야 하는 파일들을 동시에 해시한다. SQLite 접근은 호출 스레드에서만 한다."""
        pending = []
        seen: set[tuple[str, str]] = set()
        for side, meta in wanted:
            if self._progress:
                self._progress.check()
            key = (side, meta.rel_path)
            if key in seen or key in self._errors or self.lookup(side, meta):
                continue
            seen.add(key)
            pending.append((side, meta))
        if not pending:
            return

        if self._progress:
            self._progress.begin_files(len(pending))
        started = time.perf_counter()
        pool = ThreadPoolExecutor(max_workers=self._workers)
        try:
            work = iter(pending)
            futures = {}
            while True:
                if self._progress:
                    self._progress.check()
                while len(futures) < 2 * self._workers:
                    pair = next(work, None)
                    if pair is None:
                        break
                    side, meta = pair
                    futures[pool.submit(self._backends[side].hash, meta.rel_path)] = pair
                if not futures:
                    break
                done, _ = wait(futures, timeout=.15, return_when=FIRST_COMPLETED)
                if not done:
                    continue
                for future in done:
                    side, meta = futures.pop(future)
                    exc = future.exception()
                    if exc is None:
                        self._store(side, meta, *future.result())
                    elif isinstance(exc, (FileChangedDuringReadError, OSError)):
                        self._errors[(side, meta.rel_path)] = exc
                    else:
                        raise exc  # 중단(ScanCancelled) 등
                    if self._progress:
                        self._progress.file_done()
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            self.hash_s += time.perf_counter() - started
            if self._progress:
                self._progress.begin_files(0)

    def get_hash(self, side: str, meta: FileMetadata) -> tuple[str, bool, FileMetadata]:
        """Return (sha256_hex, cache_based, latest_meta)."""
        key = (side, meta.rel_path)
        if key in self._errors:
            raise self._errors[key]
        if not self.lookup(side, meta):
            started = time.perf_counter()
            digest, verified = self._backends[side].hash(meta.rel_path)
            self.hash_s += time.perf_counter() - started
            self._store(side, meta, digest, verified)
        return self._memo[key]


def size_update(rel, src_meta, dst_meta, changed=False):
    return PlanItem(
        status=ActionStatus.UPDATE,
        rel_path=rel,
        selected=not changed,
        reason=("대상 변경 감지 · 직접 선택 " if changed else "") + f"크기 변경 (원본 {src_meta.size}B vs 대상 {dst_meta.size}B)",
        source_meta=src_meta,
        target_meta=dst_meta,
        metadata_differs=True,
        comparison_basis="target_changed" if changed else "size",
        estimated_transfer_bytes=src_meta.size,
        estimated_archive_bytes=dst_meta.size,
    )
