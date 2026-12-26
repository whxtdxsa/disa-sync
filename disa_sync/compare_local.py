from __future__ import annotations
from .models import ActionStatus, CompareMode, FileMetadata, PlanItem
from .storage import FileChangedDuringReadError
from .comparison_hash import _HashHelper, _same_state, size_update


def compare_local(hasher: _HashHelper, common_files, source_scan, target_scan, mode,
                  mtime_tolerance_ns, progress, handled):
    """Classify local fast and accurate comparisons."""
    items = []
    by_record: set[str] = set()
    to_read: list[tuple[str, FileMetadata]] = []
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
            items.append(size_update(rel, src_meta, dst_meta))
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
    return items
