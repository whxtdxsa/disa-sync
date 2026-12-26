"""Read-only V0.1 planner orchestrating validation, scan, compare, cache, and safety checks."""

from __future__ import annotations

import os
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Optional

from .adb import ADB_TOLERANCE_NS, AdbBackend, is_adb_target
from .cache import HashCache, default_cache_path
from .comparator import DEFAULT_WORKERS, compare_scans
from .fs_info import resolve_mtime_tolerance
from .models import (
    ActionStatus,
    CompareMode,
    ExclusionConfig,
    PlanSummary,
    SyncPlan,
)
from .path_safety import PathSafetyError, _is_same_or_nested, validate_root_pair
from .scanner import scan_backend
from .scan_progress import ScanProgress
from .storage import DEFAULT_HASH_CHUNK_SIZE, LocalBackend

DEFAULT_MASS_CHANGE_THRESHOLD = 0.50


def build_plan(
    source_root: str,
    target_root: str,
    *,
    mode: CompareMode = CompareMode.FAST,
    exclusions: Optional[ExclusionConfig] = None,
    mtime_tolerance_override_ns: Optional[int] = None,
    use_cache: bool = True,
    cache_path: Optional[str] = None,
    mass_change_threshold: float = DEFAULT_MASS_CHANGE_THRESHOLD,
    chunk_size: int = DEFAULT_HASH_CHUNK_SIZE,
    estimated_throughput_bps: Optional[float] = None,
    is_windows: Optional[bool] = None,
    progress_callback=None,
    cancel_event=None,
    move_detection: Optional[str] = None,
    workers: int = DEFAULT_WORKERS,
    remote_mode: bool = False,
    registration=None,
    operation: str = "legacy",
    media_by_size: bool = False,
    unfinished=(),
) -> SyncPlan:
    """Create a read-only V0.1 SyncPlan without writing to source or target."""
    t_total_start = time.perf_counter()
    progress = ScanProgress(progress_callback, cancel_event)
    progress.emit("경로 및 장치 확인", force=True)

    if operation not in ("legacy", "changes", "overwrite", "mirror"):
        raise ValueError("잘못된 작업 방식")
    if move_detection is None:
        if operation == "legacy":
            # Preserve implicit moves for existing Python API callers.
            move_detection = "full" if mode == CompareMode.ACCURATE else "smart"
        else:
            move_detection = "off" if remote_mode or mode == CompareMode.ACCURATE else "smart"
    if operation in ("changes", "overwrite"):
        move_detection = "off"
    remote_mode = remote_mode and mode == CompareMode.FAST  # 정밀 비교가 우선
    if remote_mode:
        use_cache = True  # 동기화 기록 없이는 원격 모드를 쓸 수 없다
    effective_cache_path: Optional[str] = None
    record_path: Optional[str] = None
    if use_cache:
        record_path = cache_path or default_cache_path()
        if mode == CompareMode.FAST:
            effective_cache_path = record_path

    phone = is_adb_target(target_root)
    if phone:
        src_abs = os.path.abspath(source_root)
        if not os.path.isdir(src_abs):
            raise PathSafetyError(f"원본 경로가 디렉터리가 아닙니다: {src_abs}")
        if record_path and _is_same_or_nested(os.path.abspath(record_path), src_abs):
            raise PathSafetyError(f"캐시 경로가 원본 폴더와 겹칠 수 없습니다: {record_path}")
    else:
        src_abs, dst_abs = validate_root_pair(
            source_root,
            target_root,
            cache_path=record_path,
        )

    excl = exclusions or ExclusionConfig()
    source_backend = LocalBackend(src_abs, read_only=True, chunk_size=chunk_size)
    if phone:
        target_backend = AdbBackend(target_root)
        dst_abs = target_backend.root_path
    else:
        target_backend = LocalBackend(dst_abs, read_only=True, chunk_size=chunk_size)

    source_backend.scan_progress = target_backend.scan_progress = progress
    source_backend.scan_side = "원본"
    target_backend.scan_side = "대상"
    src_ident = source_backend.identity()
    dst_ident = target_backend.identity()
    from .ipdisk import BoundTarget, resolve
    from .registry import verify_target_identity
    if not phone and registration is None:
        from .ipdisk import pin_path
        if pin_path(dst_abs).is_file():
            from .registry import default_mgmt_root
            registration = resolve(dst_abs, default_mgmt_root(dst_abs), None)
    if isinstance(registration, BoundTarget):
        dst_ident = verify_target_identity(registration, dst_abs, current_identity=dst_ident)

    if remote_mode and not (src_ident.identity_certain and dst_ident.identity_certain):
        raise ValueError("저장장치를 식별할 수 없어 원격 모드를 쓸 수 없습니다. 원격 모드를 끄고 비교하세요.")

    tolerance_ns, tolerance_reason = resolve_mtime_tolerance(
        src_ident.fs_type,
        dst_ident.fs_type,
        user_override_ns=mtime_tolerance_override_ns,
    )
    if phone and mtime_tolerance_override_ns is None:
        tolerance_ns, tolerance_reason = ADB_TOLERANCE_NS, "휴대폰 (수정일 초 단위) -> 2초"

    progress.emit("원본 스캔", force=True)
    source_scan = scan_backend(
        source_backend,
        side="source",
        exclusions=excl,
        is_windows=is_windows,
        workers=workers,
    )
    progress.emit("대상 스캔", force=True)
    target_scan = scan_backend(
        target_backend,
        side="target",
        exclusions=excl,
        is_windows=is_windows,
        workers=workers,
    )

    if isinstance(registration, BoundTarget):
        target_scan.device = verify_target_identity(registration, dst_abs)
    progress.emit("비교 및 캐시 확인", force=True)
    cache_obj: Optional[HashCache] = None
    if record_path is not None:
        cache_obj = HashCache(record_path)
        cache_obj.open()

    try:
        items, timing = compare_scans(
            source_backend,
            target_backend,
            source_scan,
            target_scan,
            mode=mode,
            mtime_tolerance_ns=tolerance_ns,
            cache=cache_obj,
            progress=progress,
            move_detection=move_detection,
            workers=workers,
            operation=operation, remote_mode=remote_mode,
            media_by_size=media_by_size,
        )
    finally:
        if cache_obj is not None:
            cache_obj.close()

    progress.emit("결과 생성", force=True)
    t_plan_start = time.perf_counter()
    from dataclasses import replace
    if operation in ("changes", "overwrite"):
        items = [it for it in items if it.status != ActionStatus.ARCHIVE]
    elif operation == "mirror":
        items = [replace(it, selected=True, reason="원본과 맞추기 · 대상 전용 파일 보관") if it.status == ActionStatus.ARCHIVE else it for it in items]
    if unfinished:
        from .pending import protected
        blocked = protected(unfinished)
        items = [it for it in items if not blocked(it)]
    counts = Counter(item.status.value for item in items)
    counts_by_status = {status.value: counts.get(status.value, 0) for status in ActionStatus}

    estimated_transfer = sum(item.estimated_transfer_bytes for item in items if item.selected)
    estimated_archive = sum(item.estimated_archive_bytes for item in items if item.selected)
    progress.emit("대상 여유 공간 확인", force=True)
    target_free = target_backend.free_space()
    progress.check()

    estimated_seconds: Optional[float] = None
    if estimated_throughput_bps and estimated_throughput_bps > 0 and estimated_transfer > 0:
        estimated_seconds = estimated_transfer / estimated_throughput_bps

    target_file_count = len(target_scan.files)
    source_file_count = len(source_scan.files)
    archive_and_move = counts_by_status[ActionStatus.ARCHIVE.value] + counts_by_status[ActionStatus.MOVE.value]
    ratio = (archive_and_move / target_file_count) if target_file_count > 0 else 0.0

    summary = PlanSummary(
        counts_by_status=counts_by_status,
        source_file_count=source_file_count,
        source_total_bytes=source_scan.total_bytes,
        target_file_count=target_file_count,
        target_total_bytes=target_scan.total_bytes,
        source_empty_dir_count=len(source_scan.empty_dirs),
        target_empty_dir_count=len(target_scan.empty_dirs),
        excluded_source_count=len(source_scan.excluded_paths),
        excluded_target_count=len(target_scan.excluded_paths),
        reparse_source_count=len(source_scan.reparse_paths),
        reparse_target_count=len(target_scan.reparse_paths),
        estimated_transfer_bytes=estimated_transfer,
        estimated_archive_bytes=estimated_archive,
        target_free_bytes=target_free,
        estimated_seconds=estimated_seconds,
        archive_and_move_ratio=ratio,
    )

    blocked = False
    block_reasons: list[str] = []
    warnings: list[str] = []

    if source_scan.incomplete:
        blocked = True
        block_reasons.append("원본 스캔이 불완전합니다 (ERROR 발생). 실행 차단.")
    if target_scan.incomplete:
        blocked = True
        block_reasons.append("대상 스캔이 불완전합니다 (ERROR 발생). 실행 차단.")
    if counts_by_status[ActionStatus.ERROR.value] > 0:
        blocked = True
        block_reasons.append(f"비교/경로 ERROR 항목이 {counts_by_status[ActionStatus.ERROR.value]}건 있습니다. 실행 차단.")
    if source_file_count == 0 and target_file_count > 0:
        blocked = True
        block_reasons.append(
            f"원본에 파일이 없는데 대상에 파일 {target_file_count}건이 존재합니다. 실행 차단."
        )

    mass_change_warning = False
    if target_file_count > 0 and ratio >= mass_change_threshold:
        mass_change_warning = True
        warnings.append(
            f"대량 변경 경고: ARCHIVE+MOVE 후보 {archive_and_move}건 / 대상 {target_file_count}건 "
            f"({ratio * 100:.1f}% >= 임계값 {mass_change_threshold * 100:.1f}%). 경로 확인 및 별도 승인 필요."
        )

    if not src_ident.identity_certain or not dst_ident.identity_certain:
        warnings.append("장치 식별 정보가 불확실합니다. 캐시 재사용이 제한됩니다.")

    changed = sum(it.comparison_basis == "target_changed" for it in items)
    if changed:
        warnings.append(f"원격 모드: 대상 변경 {changed}건은 직접 선택해야 합니다.")
    assumed = sum(1 for item in items if item.comparison_basis == "size_assumed")
    if assumed:
        warnings.append(f"원격 모드: 파일 {assumed}개는 내용 확인 없이 크기만으로 '동일' 처리했습니다.")

    by_media = sum(1 for item in items if item.comparison_basis == "media_size")
    if by_media:
        warnings.append(f"사진·영상 {by_media}개는 이름·크기만으로 '동일' 처리했습니다.")

    if remote_mode:
        guarantee_note = "원격 비교 (대상 파일 내용을 읽지 않음, SAME은 동일 내용 보장이 아님)"
    elif mode == CompareMode.FAST:
        guarantee_note = "빠른 비교 (메타데이터 기준 SAME은 동일 내용 보장이 아님)"
    else:
        guarantee_note = "정밀 비교 (동일 크기 파일 SHA-256 직접 계산, 캐시 무시)"

    timing.plan_s = time.perf_counter() - t_plan_start
    timing.total_s = time.perf_counter() - t_total_start

    return SyncPlan(
        job_id=f"v01-{uuid.uuid4().hex[:12]}",
        created_at=datetime.now(timezone.utc).isoformat(),
        source_root=src_abs,
        target_root=dst_abs,
        source_device=src_ident,
        target_device=dst_ident,
        compare_mode=mode,
        compare_guarantee_note=guarantee_note,
        mtime_tolerance_ns=tolerance_ns,
        mtime_tolerance_reason=tolerance_reason,
        cache_enabled=effective_cache_path is not None,
        cache_path=effective_cache_path,
        items=items,
        source_issues=source_scan.issues,
        target_issues=target_scan.issues,
        summary=summary,
        timing=timing,
        blocked=blocked,
        block_reasons=block_reasons,
        mass_change_warning=mass_change_warning,
        mass_change_threshold=mass_change_threshold,
        warnings=warnings,
        read_only_v01=True,
    )
