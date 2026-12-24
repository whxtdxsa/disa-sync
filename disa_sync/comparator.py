"""Comparison, classification, and MOVE candidate detection."""

from __future__ import annotations

import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Optional

from .cache import HashCache
from .models import (
    ActionStatus,
    CompareMode,
    FileMetadata,
    PlanItem,
    ScanIssue,
    ScanResult,
    TimingReport,
)
from .path_safety import detect_unicode_and_case_conflicts
from .storage import FileChangedDuringReadError, StorageBackend

MOVE_DETECTION_MODES = ("smart", "full", "off")
DEFAULT_WORKERS = 4
# 목록 조회와 개별 조회의 시간 표현 차이를 허용하는 범위 (FAT 정밀도)
_SAME_STATE_SLACK_NS = 2_000_000_000


MEDIA_EXTENSIONS = frozenset(
    ".jpg .jpeg .png .gif .heic .heif .webp .bmp .tif .tiff .dng .cr2 .cr3 .nef .arw .raf .orf .rw2 "
    ".mp4 .mov .m4v .avi .mkv .wmv .mts .m2ts .3gp .webm".split()
)


def is_media(rel_path: str) -> bool:
    name = rel_path.rsplit("/", 1)[-1]
    return "." in name and "." + name.rsplit(".", 1)[1].lower() in MEDIA_EXTENSIONS


def _same_state(scanned: FileMetadata, verified: FileMetadata) -> bool:
    """해시하는 동안 확인한 파일이 스캔 때의 파일과 같은 상태인지."""
    return (
        scanned.size == verified.size
        and abs(scanned.mtime_ns - verified.mtime_ns) <= _SAME_STATE_SLACK_NS
    )


@dataclass
class ComparisonResult:
    items: list[PlanItem] = field(default_factory=list)
    hash_s: float = 0.0
    files_hashed: int = 0
    bytes_hashed: int = 0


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
        self._tolerance_ns = mtime_tolerance_ns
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
        if self._cache is not None:
            # 조회는 스캔(목록) 메타로 하므로 저장도 같은 값으로 해야 다음에 맞는다.
            key_meta = meta if _same_state(meta, verified) else verified
            self._cache.put(self._scans[side].device, key_meta, self._tolerance_ns, digest)
        self._memo[(side, meta.rel_path)] = (digest, False, verified)

    def prefetch(self, wanted: list[tuple[str, FileMetadata]]) -> None:
        """읽어야 하는 파일들을 동시에 해시한다. SQLite 접근은 호출 스레드에서만 한다."""
        pending = []
        seen: set[tuple[str, str]] = set()
        for side, meta in wanted:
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
            futures = {
                pool.submit(self._backends[side].hash, meta.rel_path): (side, meta)
                for side, meta in pending
            }
            for future in as_completed(futures):
                side, meta = futures[future]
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


# 기록이 없는 파일에서 PC 쪽이 이보다 더 최근이면 업로드 이후에 수정한 것으로 본다.
_NEWER_SLACK_NS = 2_000_000_000


def _compare_remote(
    hasher: "_HashHelper",
    rels: list[str],
    source_scan: ScanResult,
    target_scan: ScanResult,
    tolerance_ns: int,
) -> list[PlanItem]:
    """크기가 같은 동일 경로 파일을 대상 내용을 읽지 않고 분류한다."""
    decisions: list[tuple[str, str, object]] = []
    to_hash: list[tuple[str, FileMetadata]] = []
    for rel in rels:
        src, dst = source_scan.files[rel], target_scan.files[rel]
        row = hasher.record_row(rel)
        mtime_equal = abs(src.mtime_ns - dst.mtime_ns) <= tolerance_ns
        if row is not None and not row["sha256"]:
            kind = "pending"
        elif row is not None and hasher.source_unchanged(row, src):
            kind = "record"
        elif mtime_equal:
            kind = "metadata"
        elif row is not None:
            kind = "changed"
        elif src.mtime_ns > dst.mtime_ns + max(tolerance_ns, _NEWER_SLACK_NS):
            kind = "newer"
        else:
            kind = "assume"
        decisions.append((rel, kind, row))
        if kind in ("metadata", "changed", "assume"):
            to_hash.append(("source", src))  # PC 파일만 읽는다
    hasher.prefetch(to_hash)

    items: list[PlanItem] = []
    for rel, kind, row in decisions:
        src, dst = source_scan.files[rel], target_scan.files[rel]
        common = dict(
            rel_path=rel,
            source_meta=src,
            target_meta=dst,
            metadata_differs=src.mtime_ns != dst.mtime_ns,
        )
        update = dict(
            status=ActionStatus.UPDATE,
            selected=True,
            estimated_transfer_bytes=src.size,
            estimated_archive_bytes=dst.size,
        )
        same = dict(status=ActionStatus.SAME, selected=False)
        if kind == "pending":
            items.append(PlanItem(**common, **update, comparison_basis="sync_record",
                                  reason="지난번에 내용이 달랐고 아직 반영되지 않음"))
            continue
        if kind == "newer":
            items.append(PlanItem(**common, **update, comparison_basis="mtime_newer",
                                  reason="기록이 없고 PC 파일이 대상보다 나중에 수정됨"))
            continue
        if kind == "record":
            hasher.use_record()
            items.append(PlanItem(**common, **same, comparison_basis="sync_record",
                                  reason="지난번 이후 PC 파일 변화 없음 (대상 내용 미확인)"))
            continue

        try:
            digest, cached, latest = hasher.get_hash("source", src)
        except FileChangedDuringReadError as exc:
            items.append(PlanItem(**common, status=ActionStatus.CONFLICT, selected=False,
                                  reason=str(exc), comparison_basis="sha256"))
            continue
        except OSError as exc:
            items.append(PlanItem(**common, status=ActionStatus.ERROR, selected=False,
                                  reason=f"해시 계산 실패: {exc}", comparison_basis="sha256"))
            continue
        stable = _same_state(src, latest)
        if kind == "changed":
            if digest == row["sha256"]:
                if stable:
                    hasher.remember(src, dst, digest, assumed=bool(row["assumed"]))
                items.append(PlanItem(**common, **same, source_sha256=digest, comparison_basis="sync_record",
                                      reason="수정일만 바뀌고 PC 파일 내용은 지난번과 같음"))
            else:
                common["source_meta"] = latest
                items.append(PlanItem(**common, **update, source_sha256=digest, comparison_basis="sync_record",
                                      reason="지난번 이후 PC 파일 내용이 바뀜"))
            continue
        if stable:
            hasher.remember(src, dst, digest, assumed=True)
        if kind == "metadata":
            items.append(PlanItem(**common, **same, comparison_basis="metadata",
                                  reason="크기 및 수정일 일치 (메타데이터 기준)",
                                  notes=("메타데이터 기준 (동일 내용 보장 아님)",)))
        else:
            items.append(PlanItem(**common, **same, comparison_basis="size_assumed",
                                  reason="크기만 일치 — 같다고 간주 (내용 미확인)",
                                  notes=("동일 내용 보장 아님",)))
    return items


def _collect_issue_map(issues: list[ScanIssue]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    conflicts: dict[str, list[str]] = defaultdict(list)
    errors: dict[str, list[str]] = defaultdict(list)
    for issue in issues:
        if issue.severity == "ERROR":
            errors[issue.rel_path].append(issue.message)
        elif issue.severity == "CONFLICT":
            conflicts[issue.rel_path].append(issue.message)
    return dict(conflicts), dict(errors)


def _is_under_any_dir(rel_path: str, dirs: set[str]) -> bool:
    if not dirs:
        return False
    parts = rel_path.split("/")
    prefix = ""
    for part in parts[:-1]:
        prefix = f"{prefix}/{part}" if prefix else part
        if prefix in dirs:
            return True
    return False


def compare_scans(
    source_backend: StorageBackend,
    target_backend: StorageBackend,
    source_scan: ScanResult,
    target_scan: ScanResult,
    *,
    mode: CompareMode,
    mtime_tolerance_ns: int,
    cache: Optional[HashCache] = None,
    progress=None,
    move_detection: str = "smart",
    workers: int = DEFAULT_WORKERS,
    remote_mode: bool = False,
    media_by_size: bool = False,
) -> tuple[list[PlanItem], TimingReport]:
    """Compare source and target scans and classify items according to SPEC sections 4 & 5."""
    t_compare_start = time.perf_counter()
    remote = remote_mode and mode == CompareMode.FAST
    media = media_by_size and mode == CompareMode.FAST  # 정밀 비교가 우선
    if remote and cache is None:
        raise ValueError("원격 모드는 해시 캐시(동기화 기록)가 필요합니다.")
    hasher = _HashHelper(
        source_backend=source_backend,
        target_backend=target_backend,
        source_scan=source_scan,
        target_scan=target_scan,
        mode=mode,
        mtime_tolerance_ns=mtime_tolerance_ns,
        cache=cache,
        workers=workers,
        progress=progress,
        remote=remote,
    )
    if move_detection not in MOVE_DETECTION_MODES:
        raise ValueError(f"알 수 없는 이동 찾기 방식: {move_detection}")
    if mode == CompareMode.ACCURATE and move_detection == "smart":
        move_detection = "full"
    if remote and move_detection == "full":
        move_detection = "smart"  # 원격은 대상을 읽지 않으므로 full 이 따로 없다

    items: list[PlanItem] = []

    src_conflict_issues, src_error_issues = _collect_issue_map(source_scan.issues)
    dst_conflict_issues, dst_error_issues = _collect_issue_map(target_scan.issues)

    # Unicode NFC/NFD and case-only collisions across files & dirs on both sides
    all_src_paths = set(source_scan.files) | source_scan.dirs
    all_dst_paths = set(target_scan.files) | target_scan.dirs
    nfc_conflicts, case_conflicts = detect_unicode_and_case_conflicts(all_src_paths, all_dst_paths)

    # File / Directory type conflicts at the same exact relative path
    type_conflict_dirs: set[str] = set()
    type_conflict_paths: set[str] = set()
    for rel in sorted((set(source_scan.files) & target_scan.dirs) | (set(target_scan.files) & source_scan.dirs)):
        type_conflict_paths.add(rel)
        if rel in source_scan.dirs or rel in target_scan.dirs:
            type_conflict_dirs.add(rel)

    # Build sets of blocked paths (excluded from COPY / UPDATE / ARCHIVE / MOVE)
    conflict_reasons: dict[str, list[str]] = defaultdict(list)
    error_reasons: dict[str, list[str]] = defaultdict(list)

    for rel, msgs in src_error_issues.items():
        error_reasons[rel].extend(f"[원본] {m}" for m in msgs)
    for rel, msgs in dst_error_issues.items():
        error_reasons[rel].extend(f"[대상] {m}" for m in msgs)

    for rel, msgs in src_conflict_issues.items():
        conflict_reasons[rel].extend(f"[원본] {m}" for m in msgs)
    for rel, msgs in dst_conflict_issues.items():
        conflict_reasons[rel].extend(f"[대상] {m}" for m in msgs)
    for rel, msgs in nfc_conflicts.items():
        conflict_reasons[rel].extend(msgs)
    for rel, msgs in case_conflicts.items():
        conflict_reasons[rel].extend(msgs)
    for rel in type_conflict_paths:
        conflict_reasons[rel].append("파일/디렉터리 유형 충돌 (자동 교체 금지)")

    # Files located under a file/dir type conflict directory are also marked CONFLICT
    for rel in all_src_paths | all_dst_paths:
        if _is_under_any_dir(rel, type_conflict_dirs):
            conflict_reasons[rel].append("상위 경로의 파일/디렉터리 유형 충돌 영향")

    excluded_from_ops = set(conflict_reasons) | set(error_reasons)

    # Emit directory-level errors/conflicts (file-level ones are handled below)
    all_files = set(source_scan.files) | set(target_scan.files)
    for rel in sorted(set(error_reasons) - all_files):
        items.append(
            PlanItem(
                status=ActionStatus.ERROR,
                rel_path=rel,
                selected=False,
                reason="; ".join(error_reasons[rel]),
                comparison_basis="scan_or_path",
            )
        )
    for rel in sorted(set(conflict_reasons) - all_files - set(error_reasons)):
        items.append(
            PlanItem(
                status=ActionStatus.CONFLICT,
                rel_path=rel,
                selected=False,
                reason="; ".join(conflict_reasons[rel]),
                comparison_basis="path_validation",
            )
        )

    # Emit file-level errors/conflicts
    for rel in sorted(all_files & set(error_reasons)):
        items.append(
            PlanItem(
                status=ActionStatus.ERROR,
                rel_path=rel,
                selected=False,
                reason="; ".join(error_reasons[rel]),
                source_meta=source_scan.files.get(rel),
                target_meta=target_scan.files.get(rel),
                comparison_basis="scan_or_path",
            )
        )
    for rel in sorted((all_files & set(conflict_reasons)) - set(error_reasons)):
        items.append(
            PlanItem(
                status=ActionStatus.CONFLICT,
                rel_path=rel,
                selected=False,
                reason="; ".join(conflict_reasons[rel]),
                source_meta=source_scan.files.get(rel),
                target_meta=target_scan.files.get(rel),
                comparison_basis="path_validation",
            )
        )

    common_files = sorted((set(source_scan.files) & set(target_scan.files)) - excluded_from_ops)
    source_only_files = sorted((set(source_scan.files) - set(target_scan.files)) - excluded_from_ops)
    target_only_files = sorted((set(target_scan.files) - set(source_scan.files)) - excluded_from_ops)

    # 1) Compare files existing at the exact same relative path
    by_record: set[str] = set()
    to_read: list[tuple[str, FileMetadata]] = []
    remote_rels: list[str] = []
    by_media: set[str] = set()
    if media:
        for rel in common_files:
            src_meta, dst_meta = source_scan.files[rel], target_scan.files[rel]
            if src_meta.size != dst_meta.size or not is_media(rel):
                continue
            row = hasher.record_row(rel)
            if row is not None and not row["sha256"]:
                continue  # 다르다고 확인됐거나 업로드가 끝나지 않은 파일
            by_media.add(rel)
            items.append(
                PlanItem(
                    status=ActionStatus.SAME,
                    rel_path=rel,
                    selected=False,
                    reason="사진·영상: 이름과 크기 일치 (내용·수정일 미확인)",
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    metadata_differs=src_meta.mtime_ns != dst_meta.mtime_ns,
                    comparison_basis="media_size",
                    notes=("동일 내용 보장 아님",),
                )
            )
    if remote:
        remote_rels = [
            r for r in common_files
            if r not in by_media and source_scan.files[r].size == target_scan.files[r].size
        ]
        items.extend(
            _compare_remote(hasher, remote_rels, source_scan, target_scan, mtime_tolerance_ns)
        )
    handled = set(remote_rels) | by_media
    for rel in common_files:
        src_meta, dst_meta = source_scan.files[rel], target_scan.files[rel]
        if src_meta.size != dst_meta.size or rel in handled:
            continue
        if mode == CompareMode.FAST:
            if abs(src_meta.mtime_ns - dst_meta.mtime_ns) <= mtime_tolerance_ns:
                continue
            if hasher.matches_record(src_meta, dst_meta):
                by_record.add(rel)
                continue
        to_read.append(("source", src_meta))
        to_read.append(("target", dst_meta))
    hasher.prefetch(to_read)

    for index, rel in enumerate(common_files):
        if progress:
            progress.emit("동일 경로 비교", rel, index, len(common_files))
        if rel in handled:
            continue
        src_meta = source_scan.files[rel]
        dst_meta = target_scan.files[rel]
        mtime_diff = abs(src_meta.mtime_ns - dst_meta.mtime_ns)
        meta_differs = src_meta.mtime_ns != dst_meta.mtime_ns

        if src_meta.size != dst_meta.size:
            items.append(
                PlanItem(
                    status=ActionStatus.UPDATE,
                    rel_path=rel,
                    selected=True,
                    reason=f"크기 변경 (원본 {src_meta.size}B vs 대상 {dst_meta.size}B)",
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    metadata_differs=True,
                    comparison_basis="size",
                    estimated_transfer_bytes=src_meta.size,
                    estimated_archive_bytes=dst_meta.size,
                )
            )
            continue

        if mode == CompareMode.FAST and mtime_diff <= mtime_tolerance_ns:
            notes = ("메타데이터 기준 (동일 내용 보장 아님)",)
            if meta_differs:
                notes = notes + (f"수정일 미세 차이 {mtime_diff} ns (허용오차 {mtime_tolerance_ns} ns 이내)",)
            items.append(
                PlanItem(
                    status=ActionStatus.SAME,
                    rel_path=rel,
                    selected=False,
                    reason="크기 및 수정일 일치 (메타데이터 기준)",
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    metadata_differs=meta_differs,
                    comparison_basis="metadata",
                    notes=notes,
                )
            )
            continue

        if rel in by_record:
            items.append(
                PlanItem(
                    status=ActionStatus.SAME,
                    rel_path=rel,
                    selected=False,
                    reason="지난 동기화 확인 이후 양쪽 크기·수정일 변화 없음",
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    metadata_differs=True,
                    comparison_basis="sync_record",
                    notes=("동기화 기록 기준 (동일 내용 보장 아님)",),
                )
            )
            continue

        # Either ACCURATE mode (same size) or FAST mode with same size & mtime mismatch: hash both
        try:
            src_hash, src_cached, src_latest = hasher.get_hash("source", src_meta)
            dst_hash, dst_cached, dst_latest = hasher.get_hash("target", dst_meta)
        except FileChangedDuringReadError as exc:
            items.append(
                PlanItem(
                    status=ActionStatus.CONFLICT,
                    rel_path=rel,
                    selected=False,
                    reason=str(exc),
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    comparison_basis="sha256",
                )
            )
            continue
        except OSError as exc:
            items.append(
                PlanItem(
                    status=ActionStatus.ERROR,
                    rel_path=rel,
                    selected=False,
                    reason=f"해시 계산 실패: {exc}",
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    comparison_basis="sha256",
                )
            )
            continue

        cache_used = src_cached or dst_cached
        notes_list: list[str] = []
        if meta_differs:
            notes_list.append(f"수정일 차이 있음 ({mtime_diff} ns)")
        if cache_used:
            notes_list.append("해시 캐시 참조")

        if src_hash == dst_hash:
            if _same_state(src_meta, src_latest) and _same_state(dst_meta, dst_latest):
                hasher.remember(src_meta, dst_meta, src_hash)
            items.append(
                PlanItem(
                    status=ActionStatus.SAME,
                    rel_path=rel,
                    selected=False,
                    reason=(
                        "SHA-256 일치 (수정일 차이만 있음)"
                        if meta_differs
                        else "SHA-256 일치"
                    ),
                    source_meta=src_latest,
                    target_meta=dst_latest,
                    source_sha256=src_hash,
                    target_sha256=dst_hash,
                    cache_based=cache_used,
                    metadata_differs=meta_differs,
                    comparison_basis="sha256",
                    notes=tuple(notes_list),
                )
            )
        else:
            hasher.remember_different(rel)
            items.append(
                PlanItem(
                    status=ActionStatus.UPDATE,
                    rel_path=rel,
                    selected=True,
                    reason="동일 크기이나 SHA-256 불일치 (내용 변경)",
                    source_meta=src_latest,
                    target_meta=dst_latest,
                    source_sha256=src_hash,
                    target_sha256=dst_hash,
                    cache_based=cache_used,
                    metadata_differs=meta_differs,
                    comparison_basis="sha256",
                    estimated_transfer_bytes=src_latest.size,
                    estimated_archive_bytes=dst_latest.size,
                    notes=tuple(notes_list),
                )
            )

    # 2) MOVE candidate detection between source-only and target-only files grouped by size
    matched_src_only: set[str] = set()
    matched_dst_only: set[str] = set()

    # 2a) 이름·크기·수정일이 모두 같은 유일한 쌍은 읽지 않고 이동 후보로 제안한다.
    #     실행 직전에 양쪽을 다시 해시하므로 내용이 다르면 이동하지 않는다.
    if move_detection == "smart":
        src_by_key: dict[tuple[str, int], list[str]] = defaultdict(list)
        dst_by_key: dict[tuple[str, int], list[str]] = defaultdict(list)
        for rel in source_only_files:
            src_by_key[(rel.rsplit("/", 1)[-1], source_scan.files[rel].size)].append(rel)
        for rel in target_only_files:
            dst_by_key[(rel.rsplit("/", 1)[-1], target_scan.files[rel].size)].append(rel)
        for key in sorted(set(src_by_key) & set(dst_by_key)):
            if key[1] == 0 or len(src_by_key[key]) != 1 or len(dst_by_key[key]) != 1:
                continue
            new_rel, old_rel = src_by_key[key][0], dst_by_key[key][0]
            src_meta, dst_meta = source_scan.files[new_rel], target_scan.files[old_rel]
            # 이동은 실행 직전에 내용을 확인하므로, 옵션이 켜진 사진·영상은 수정일을 보지 않는다.
            if abs(src_meta.mtime_ns - dst_meta.mtime_ns) > mtime_tolerance_ns and not (
                media and is_media(new_rel)
            ):
                continue
            matched_src_only.add(new_rel)
            matched_dst_only.add(old_rel)
            items.append(
                PlanItem(
                    status=ActionStatus.MOVE,
                    rel_path=new_rel,
                    target_old_rel_path=old_rel,
                    selected=True,
                    reason=f"이름·크기·수정일 일치 (이동 제안: {old_rel} -> {new_rel})",
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    comparison_basis="name_size_mtime",
                    notes=("승인된 기존 대상 경로 제거(이동) 수반", "실행 직전에 내용 확인 (불일치하면 이동하지 않음)"),
                )
            )

    src_only_by_size: dict[int, list[FileMetadata]] = defaultdict(list)
    dst_only_by_size: dict[int, list[FileMetadata]] = defaultdict(list)
    for rel in source_only_files:
        if rel not in matched_src_only:
            meta = source_scan.files[rel]
            src_only_by_size[meta.size].append(meta)
    for rel in target_only_files:
        if rel not in matched_dst_only:
            meta = target_scan.files[rel]
            dst_only_by_size[meta.size].append(meta)

    candidate_sizes = sorted(set(src_only_by_size) & set(dst_only_by_size))
    if move_detection == "off":
        candidate_sizes = []
    elif remote:
        # 대상을 읽지 않고 해시를 아는 파일만 이동 후보로 삼는다.
        for size in candidate_sizes:
            dst_only_by_size[size] = [
                m for m in dst_only_by_size[size] if hasher.lookup("target", m)
            ]
        candidate_sizes = [s for s in candidate_sizes if dst_only_by_size[s]]
    elif move_detection == "smart":
        # 2b) 읽을 가치가 있는 후보만 남긴다: 이름 또는 수정일이 같거나, 대상 해시를 이미 아는 경우
        for size in candidate_sizes:
            sources, targets = src_only_by_size[size], dst_only_by_size[size]
            keep_src: set[str] = set()
            keep_dst: set[str] = set()
            for dst in targets:
                known = hasher.lookup("target", dst)
                for src in sources:
                    if (
                        known
                        or src.rel_path.rsplit("/", 1)[-1] == dst.rel_path.rsplit("/", 1)[-1]
                        or abs(src.mtime_ns - dst.mtime_ns) <= mtime_tolerance_ns
                    ):
                        keep_src.add(src.rel_path)
                        keep_dst.add(dst.rel_path)
            src_only_by_size[size] = [m for m in sources if m.rel_path in keep_src]
            dst_only_by_size[size] = [m for m in targets if m.rel_path in keep_dst]
        candidate_sizes = [s for s in candidate_sizes if src_only_by_size[s] and dst_only_by_size[s]]
    hasher.prefetch(
        [("source", m) for s in candidate_sizes for m in src_only_by_size[s]]
        + [("target", m) for s in candidate_sizes for m in dst_only_by_size[s]]
    )
    for size in candidate_sizes:
        if progress:
            progress.emit("MOVE 후보 비교", str(size))
        src_hash_groups: dict[str, list[tuple[FileMetadata, bool]]] = defaultdict(list)
        dst_hash_groups: dict[str, list[tuple[FileMetadata, bool]]] = defaultdict(list)

        for src_meta in src_only_by_size[size]:
            try:
                digest, cached, latest = hasher.get_hash("source", src_meta)
                src_hash_groups[digest].append((latest, cached))
            except FileChangedDuringReadError as exc:
                matched_src_only.add(src_meta.rel_path)
                items.append(
                    PlanItem(
                        status=ActionStatus.CONFLICT,
                        rel_path=src_meta.rel_path,
                        selected=False,
                        reason=str(exc),
                        source_meta=src_meta,
                        comparison_basis="sha256",
                    )
                )
            except OSError as exc:
                matched_src_only.add(src_meta.rel_path)
                items.append(
                    PlanItem(
                        status=ActionStatus.ERROR,
                        rel_path=src_meta.rel_path,
                        selected=False,
                        reason=f"원본 해시 계산 실패: {exc}",
                        source_meta=src_meta,
                        comparison_basis="sha256",
                    )
                )

        for dst_meta in dst_only_by_size[size]:
            try:
                digest, cached, latest = hasher.get_hash("target", dst_meta)
                dst_hash_groups[digest].append((latest, cached))
            except FileChangedDuringReadError as exc:
                matched_dst_only.add(dst_meta.rel_path)
                items.append(
                    PlanItem(
                        status=ActionStatus.CONFLICT,
                        rel_path=dst_meta.rel_path,
                        selected=False,
                        reason=str(exc),
                        target_meta=dst_meta,
                        comparison_basis="sha256",
                    )
                )
            except OSError as exc:
                matched_dst_only.add(dst_meta.rel_path)
                items.append(
                    PlanItem(
                        status=ActionStatus.ERROR,
                        rel_path=dst_meta.rel_path,
                        selected=False,
                        reason=f"대상 해시 계산 실패: {exc}",
                        target_meta=dst_meta,
                        comparison_basis="sha256",
                    )
                )

        common_hashes = sorted(set(src_hash_groups) & set(dst_hash_groups))
        for digest in common_hashes:
            src_group = src_hash_groups[digest]
            dst_group = dst_hash_groups[digest]

            if len(src_group) == 1 and len(dst_group) == 1:
                src_meta, src_cached = src_group[0]
                dst_meta, dst_cached = dst_group[0]
                matched_src_only.add(src_meta.rel_path)
                matched_dst_only.add(dst_meta.rel_path)
                cache_used = src_cached or dst_cached
                notes_list = ["승인된 기존 대상 경로 제거(이동) 수반"]
                if cache_used:
                    notes_list.append("캐시 기반 MOVE 후보 제안 (확정/실행 전 재해시 필수)")
                items.append(
                    PlanItem(
                        status=ActionStatus.MOVE,
                        rel_path=src_meta.rel_path,
                        target_old_rel_path=dst_meta.rel_path,
                        selected=True,
                        reason=f"유일한 SHA-256 일치 (이동 제안: {dst_meta.rel_path} -> {src_meta.rel_path})",
                        source_meta=src_meta,
                        target_meta=dst_meta,
                        source_sha256=digest,
                        target_sha256=digest,
                        cache_based=cache_used,
                        comparison_basis="sha256",
                        notes=tuple(notes_list),
                    )
                )
            else:
                # Ambiguous duplicate hash: never auto-MOVE; emit COPY + ARCHIVE unselected
                for src_meta, src_cached in src_group:
                    matched_src_only.add(src_meta.rel_path)
                    items.append(
                        PlanItem(
                            status=ActionStatus.COPY,
                            rel_path=src_meta.rel_path,
                            selected=False,
                            reason=(
                                f"중복 해시 MOVE 후보 다수 (원본 {len(src_group)}건 / 대상 {len(dst_group)}건) "
                                "— 자동 이동 제외, 사용자 확인 필요"
                            ),
                            source_meta=src_meta,
                            source_sha256=digest,
                            cache_based=src_cached,
                            comparison_basis="sha256",
                            estimated_transfer_bytes=src_meta.size,
                            notes=("ambiguous_move_group",),
                        )
                    )
                for dst_meta, dst_cached in dst_group:
                    matched_dst_only.add(dst_meta.rel_path)
                    items.append(
                        PlanItem(
                            status=ActionStatus.ARCHIVE,
                            rel_path=dst_meta.rel_path,
                            selected=False,
                            reason=(
                                f"중복 해시 MOVE 후보 다수 (원본 {len(src_group)}건 / 대상 {len(dst_group)}건) "
                                "— 자동 이동 제외, 사용자 확인 필요"
                            ),
                            target_meta=dst_meta,
                            target_sha256=digest,
                            cache_based=dst_cached,
                            comparison_basis="sha256",
                            estimated_archive_bytes=dst_meta.size,
                            notes=("ambiguous_move_group",),
                        )
                    )

    # 3) Remaining source-only -> COPY, target-only -> ARCHIVE
    for rel in source_only_files:
        if rel in matched_src_only:
            continue
        meta = source_scan.files[rel]
        items.append(
            PlanItem(
                status=ActionStatus.COPY,
                rel_path=rel,
                selected=True,
                reason="원본에만 존재하는 파일",
                source_meta=meta,
                comparison_basis="existence",
                estimated_transfer_bytes=meta.size,
            )
        )

    for rel in target_only_files:
        if rel in matched_dst_only:
            continue
        meta = target_scan.files[rel]
        items.append(
            PlanItem(
                status=ActionStatus.ARCHIVE,
                rel_path=rel,
                selected=False,
                reason="대상에만 존재하는 파일 (기본 해제)",
                target_meta=meta,
                comparison_basis="existence",
                estimated_archive_bytes=meta.size,
            )
        )

    # 4) Empty directories present only on source -> separate approval item (never auto-delete)
    for rel in sorted(source_scan.empty_dirs - target_scan.dirs - excluded_from_ops):
        items.append(
            PlanItem(
                status=ActionStatus.CREATE_DIR,
                rel_path=rel,
                selected=False,
                reason="원본에만 존재하는 빈 폴더 (별도 승인 항목)",
                comparison_basis="empty_dir",
            )
        )

    if cache is not None:
        cache.flush()

    compare_elapsed = time.perf_counter() - t_compare_start
    timing = TimingReport(
        source_scan_s=source_scan.scan_duration_s,
        target_scan_s=target_scan.scan_duration_s,
        compare_s=max(0.0, compare_elapsed - hasher.hash_s),
        hash_s=hasher.hash_s,
        files_hashed=hasher.files_hashed,
        bytes_hashed=hasher.bytes_hashed,
        cache_hits=cache.hits if cache is not None else 0,
        cache_misses=cache.misses if cache is not None else 0,
        cache_invalidations=cache.invalidations if cache is not None else 0,
        record_hits=cache.record_hits if cache is not None else 0,
    )
    return items, timing
