"""CLI, JSON, and AI summary report formatters for Disa Sync V0.1."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import asdict
from typing import Any

from .models import ActionStatus, PlanItem, SyncPlan
from .path_safety import PathSafetyError, _is_same_or_nested


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def _format_item_line(item: PlanItem) -> str:
    sel = "[x]" if item.selected else "[ ]"
    if item.status == ActionStatus.MOVE and item.target_old_rel_path:
        path_desc = f"{item.target_old_rel_path} -> {item.rel_path}"
    else:
        path_desc = item.rel_path
    extras: list[str] = []
    if item.comparison_basis:
        extras.append(item.comparison_basis)
    if item.cache_based:
        extras.append("cache")
    if item.metadata_differs:
        extras.append("meta-diff")
    extra_str = f" ({', '.join(extras)})" if extras else ""
    return f"  {sel} {item.status.value:<10} {path_desc}{extra_str} — {item.reason}"


def format_timing_line(t) -> str:
    """GUI 요약용 한 줄: 어느 단계에서 시간이 걸렸는지."""
    return (
        f"소요 {t.total_s:.1f}초 (원본 스캔 {t.source_scan_s:.1f}, 대상 스캔 {t.target_scan_s:.1f}, "
        f"내용 읽기 {t.hash_s:.1f})  |  읽은 파일 {t.files_hashed}개 ({format_bytes(t.bytes_hashed)})  |  "
        f"캐시 재사용 {t.cache_hits}, 동기화 기록 재사용 {t.record_hits}"
    )


def format_text_report(plan: SyncPlan, *, max_items_per_status: int = 50) -> str:
    s = plan.summary
    t = plan.timing
    lines: list[str] = [
        f"=== Disa Sync V0.1 읽기 전용 보고서 ({plan.job_id}) ===",
        f"생성 시각: {plan.created_at}",
        f"원본: {plan.source_root}  [장치={plan.source_device.device_id}, FS={plan.source_device.fs_type or 'unknown'}, 식별확실={plan.source_device.identity_certain}]",
        f"대상: {plan.target_root}  [장치={plan.target_device.device_id}, FS={plan.target_device.fs_type or 'unknown'}, 식별확실={plan.target_device.identity_certain}]",
        f"비교 모드: {plan.compare_mode.value} — {plan.compare_guarantee_note}",
        f"수정일 허용오차: {plan.mtime_tolerance_ns} ns ({plan.mtime_tolerance_reason})",
        f"해시 캐시: {'사용 (' + (plan.cache_path or '') + ')' if plan.cache_enabled else '비활성/우회'}",
        f"실행 상태: {'차단됨 (BLOCKED)' if plan.blocked else '계획 생성 완료 (V0.1 읽기 전용 — 실행 안 함)'}",
    ]

    if plan.block_reasons:
        lines.append("")
        lines.append("[차단 사유]")
        for reason in plan.block_reasons:
            lines.append(f"  - {reason}")

    if plan.warnings:
        lines.append("")
        lines.append("[경고]")
        for warn in plan.warnings:
            lines.append(f"  - {warn}")

    lines.extend(
        [
            "",
            "[요약]",
            f"  원본 파일: {s.source_file_count}개 ({format_bytes(s.source_total_bytes)}), 빈 폴더: {s.source_empty_dir_count}개, 제외: {s.excluded_source_count}개, 링크제외: {s.reparse_source_count}개",
            f"  대상 파일: {s.target_file_count}개 ({format_bytes(s.target_total_bytes)}), 빈 폴더: {s.target_empty_dir_count}개, 제외: {s.excluded_target_count}개, 링크제외: {s.reparse_target_count}개",
            f"  예상 전송량(선택 항목): {format_bytes(s.estimated_transfer_bytes)}",
            f"  예상 격리량(선택 항목): {format_bytes(s.estimated_archive_bytes)}",
            f"  대상 여유 공간: {format_bytes(s.target_free_bytes) if s.target_free_bytes is not None else '확인 불가'}",
            f"  ARCHIVE+MOVE 비율: {s.archive_and_move_ratio * 100:.1f}% (임계값 {plan.mass_change_threshold * 100:.1f}%)",
        ]
    )
    if s.estimated_seconds is not None:
        lines.append(f"  예상 소요 시간(추정치): {s.estimated_seconds:.1f}초")

    lines.append("")
    lines.append("[상태별 건수]")
    for status in ActionStatus:
        lines.append(f"  {status.value:<10}: {s.counts_by_status.get(status.value, 0)}")

    lines.extend(
        [
            "",
            "[단계별 시간]",
            f"  원본 스캔 : {t.source_scan_s * 1000:.2f} ms",
            f"  대상 스캔 : {t.target_scan_s * 1000:.2f} ms",
            f"  비교 로직 : {t.compare_s * 1000:.2f} ms",
            f"  해시 계산 : {t.hash_s * 1000:.2f} ms ({t.files_hashed}개, {format_bytes(t.bytes_hashed)})",
            f"  계획 집계 : {t.plan_s * 1000:.2f} ms",
            f"  전체 경과 : {t.total_s * 1000:.2f} ms",
            f"  캐시 통계 : hit={t.cache_hits}, miss={t.cache_misses}, invalidated={t.cache_invalidations}",
            f"  동기화 기록 재사용 : {t.record_hits}",
        ]
    )

    grouped: dict[ActionStatus, list[PlanItem]] = defaultdict(list)
    for item in plan.items:
        grouped[item.status].append(item)

    lines.append("")
    lines.append("[상세 항목]")
    for status in ActionStatus:
        group = grouped.get(status, [])
        if not group:
            continue
        lines.append(f"-- {status.value} ({len(group)}건) --")
        shown = group[:max_items_per_status]
        for item in shown:
            lines.append(_format_item_line(item))
        if len(group) > max_items_per_status:
            lines.append(f"  ... 외 {len(group) - max_items_per_status}건 생략")

    return "\n".join(lines)


def format_ai_summary(plan: SyncPlan, *, max_samples_per_status: int = 5) -> str:
    """Compact summary with status counts and up to 5 samples per status (SPEC section 6.3)."""
    grouped: dict[ActionStatus, list[PlanItem]] = defaultdict(list)
    for item in plan.items:
        grouped[item.status].append(item)

    lines = [
        f"Disa Sync 요약 ({plan.job_id})",
        f"- 모드: {plan.compare_mode.value} ({plan.compare_guarantee_note})",
        f"- 허용오차: {plan.mtime_tolerance_ns} ns",
        f"- 차단 여부: {'BLOCKED' if plan.blocked else 'OK (읽기 전용)'}",
        f"- 대량 변경 경고: {'YES' if plan.mass_change_warning else 'NO'} ({plan.summary.archive_and_move_ratio * 100:.1f}%)",
        f"- 원본/대상 파일: {plan.summary.source_file_count} / {plan.summary.target_file_count}",
        f"- 예상 전송/격리: {format_bytes(plan.summary.estimated_transfer_bytes)} / {format_bytes(plan.summary.estimated_archive_bytes)}",
    ]
    if plan.block_reasons:
        lines.append(f"- 차단 사유: {'; '.join(plan.block_reasons)}")

    lines.append("- 상태별 통계 및 샘플 (최대 5건):")
    for status in ActionStatus:
        group = grouped.get(status, [])
        if not group:
            continue
        lines.append(f"  * {status.value}: {len(group)}건")
        for item in group[:max_samples_per_status]:
            if item.status == ActionStatus.MOVE and item.target_old_rel_path:
                sample = f"{item.target_old_rel_path} -> {item.rel_path}"
            else:
                sample = item.rel_path
            lines.append(f"    - {sample} ({item.reason})")

    return "\n".join(lines)


def plan_to_dict(plan: SyncPlan) -> dict[str, Any]:
    return asdict(plan)


def write_json_report(plan: SyncPlan, output_path: str) -> str:
    """Write JSON report outside source and target roots."""
    out_abs = os.path.abspath(output_path)
    out_real = os.path.realpath(out_abs)
    for label, root in (("원본", plan.source_root), ("대상", plan.target_root)):
        if _is_same_or_nested(out_abs, root) or _is_same_or_nested(out_real, os.path.realpath(root)):
            raise PathSafetyError(
                f"보고서 출력 경로가 {label} 폴더와 겹칠 수 없습니다: {out_abs}"
            )
    parent = os.path.dirname(out_abs)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_abs, "w", encoding="utf-8") as f:
        json.dump(plan_to_dict(plan), f, ensure_ascii=False, indent=2, default=str)
    return out_abs
