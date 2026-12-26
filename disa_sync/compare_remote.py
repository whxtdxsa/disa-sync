from __future__ import annotations
from .models import ActionStatus, FileMetadata, PlanItem, ScanResult
from .storage import FileChangedDuringReadError
from .comparison_hash import _HashHelper, _same_state, size_update


# 기록이 없는 파일에서 PC 쪽이 이보다 더 최근이면 업로드 이후에 수정한 것으로 본다.
_NEWER_SLACK_NS = 2_000_000_000


def _compare_remote(
    hasher: _HashHelper,
    rels: list[str],
    source_scan: ScanResult,
    target_scan: ScanResult,
    tolerance_ns: int,
    initial_by_size=False,
) -> list[PlanItem]:
    """크기가 같은 동일 경로 파일을 대상 내용을 읽지 않고 분류한다."""
    decisions: list[tuple[str, str, object]] = []
    to_hash: list[tuple[str, FileMetadata]] = []
    records = hasher._cache.records_for_pair(source_scan.device, target_scan.device)
    for idx, rel in enumerate(rels):
        if hasher._progress:
            hasher._progress.emit("원격 기록 비교", rel, idx, len(rels))
        src, dst = source_scan.files[rel], target_scan.files[rel]
        row = records.get(rel)
        if row is not None:
            if not row["sha256"] and not row["assumed"]:
                kind = "pending"
            elif (row["dst_size"], row["dst_mtime_ns"]) != (dst.size, dst.mtime_ns):
                kind = "target_changed"
            elif hasher.source_unchanged(row, src):
                kind = "record"
            elif not row["sha256"]:
                kind = "no_baseline"
            else:
                kind = "changed"
        elif initial_by_size:
            kind = "first"
        elif abs(src.mtime_ns - dst.mtime_ns) <= tolerance_ns:
            kind = "metadata"
        elif src.mtime_ns > dst.mtime_ns + max(tolerance_ns, _NEWER_SLACK_NS):
            kind = "newer"
        else:
            kind = "assume"
        decisions.append((rel, kind, row))
        if kind in ("metadata", "changed", "assume"):
            to_hash.append(("source", src))  # PC 파일만 읽는다
    hasher.prefetch(to_hash)

    items: list[PlanItem] = []
    for idx, (rel, kind, row) in enumerate(decisions):
        if hasher._progress:
            hasher._progress.emit("원격 비교 결과", rel, idx, len(decisions))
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
        if kind == "first":
            # No baseline digest is available. Never invent a verified hash.
            hasher.remember(src, dst, "", assumed=True)
            items.append(PlanItem(**common, **same, comparison_basis="size_assumed",
                                  reason="최초 경로·크기 일치 (내용 미검증)"))
            continue
        if kind == "no_baseline":
            items.append(PlanItem(**common, **update, comparison_basis="sync_record",
                                  reason="원본 변경 · 이전 해시 없음"))
            continue
        if kind == "target_changed":
            update["selected"] = False
            items.append(PlanItem(**common, **update, comparison_basis="target_changed",
                                  reason="대상 변경 감지 · 원본으로 교체하려면 직접 선택"))
            continue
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
                                  reason="양쪽 기록 일치" + (" (초기 내용 미검증)" if row["assumed"] else "")))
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


def target_changed(hasher, rel, dst):
    prev = hasher.record_row(rel)
    return bool(prev and (prev["sha256"] or prev["assumed"]) and
                (prev["dst_size"], prev["dst_mtime_ns"]) != (dst.size, dst.mtime_ns))


def compare_remote(hasher, common_files, source_scan, target_scan, tolerance_ns,
                   initial_by_size, handled, progress):
    equal_size = [rel for rel in common_files if rel not in handled
                  and source_scan.files[rel].size == target_scan.files[rel].size]
    items = _compare_remote(hasher, equal_size, source_scan, target_scan, tolerance_ns, initial_by_size)
    for index, rel in enumerate(common_files):
        if progress:
            progress.emit("동일 경로 비교", rel, index, len(common_files))
        if rel in handled:
            continue
        src, dst = source_scan.files[rel], target_scan.files[rel]
        if src.size != dst.size:
            items.append(size_update(rel, src, dst, target_changed(hasher, rel, dst)))
    return items
