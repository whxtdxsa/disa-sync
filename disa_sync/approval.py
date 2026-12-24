"""Approved plan serialization, digest integrity, and tamper detection (V0.2)."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .models import ActionStatus, CompareMode, FileMetadata, PlanItem, SyncPlan
from .path_safety import PathSafetyError, _is_same_or_nested
from .registry import TargetRegistration

EXECUTABLE_STATUSES = frozenset(
    {
        ActionStatus.COPY.value,
        ActionStatus.UPDATE.value,
        ActionStatus.MOVE.value,
        ActionStatus.ARCHIVE.value,
        ActionStatus.CREATE_DIR.value,
    }
)


class PlanApprovalError(ValueError):
    """Raised when an execution plan is missing approval, blocked, or tampered with."""


@dataclass(frozen=True)
class ApprovedItem:
    item_index: int
    status: str
    rel_path: str
    selected: bool
    target_old_rel_path: Optional[str] = None
    expected_src_size: Optional[int] = None
    expected_src_mtime_ns: Optional[int] = None
    expected_src_ctime_ns: Optional[int] = None
    expected_src_file_id: Optional[int] = None
    expected_dst_size: Optional[int] = None
    expected_dst_mtime_ns: Optional[int] = None
    expected_dst_ctime_ns: Optional[int] = None
    expected_dst_file_id: Optional[int] = None
    source_sha256: Optional[str] = None
    target_sha256: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class ApprovedPlan:
    schema_version: int
    job_id: str
    target_id: str
    source_root: str
    target_root: str
    source_device_id: str
    target_device_id: str
    compare_mode: str
    mtime_tolerance_ns: int
    created_at: str
    approved_at: str
    approved: bool
    blocked: bool
    mass_change_warning: bool
    mass_change_confirmed: bool
    items: list[ApprovedItem] = field(default_factory=list)
    plan_digest: str = ""


def _compute_digest(payload: dict) -> str:
    body = dict(payload)
    body.pop("plan_digest", None)
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _item_from_plan_item(index: int, item: PlanItem, *, selected_override: Optional[bool] = None) -> ApprovedItem:
    src = item.source_meta
    dst = item.target_meta
    return ApprovedItem(
        item_index=index,
        status=item.status.value,
        rel_path=item.rel_path,
        selected=item.selected if selected_override is None else selected_override,
        target_old_rel_path=item.target_old_rel_path,
        expected_src_size=src.size if src else None,
        expected_src_mtime_ns=src.mtime_ns if src else None,
        expected_src_ctime_ns=src.ctime_ns if src else None,
        expected_src_file_id=src.file_id if src else None,
        expected_dst_size=dst.size if dst else None,
        expected_dst_mtime_ns=dst.mtime_ns if dst else None,
        expected_dst_ctime_ns=dst.ctime_ns if dst else None,
        expected_dst_file_id=dst.file_id if dst else None,
        source_sha256=item.source_sha256,
        target_sha256=item.target_sha256,
        reason=item.reason,
    )


def create_approved_plan(
    plan: SyncPlan,
    reg: TargetRegistration,
    *,
    approved: bool,
    confirm_mass_change: bool = False,
    select_rel_paths: Optional[set[str]] = None,
    deselect_rel_paths: Optional[set[str]] = None,
) -> ApprovedPlan:
    """Seal a SyncPlan into an ApprovedPlan bound to target_id and device IDs."""
    if not approved:
        raise PlanApprovalError("실행 계획에는 명시적 승인(approved=True)이 필요합니다.")
    if plan.blocked:
        raise PlanApprovalError(f"차단된 계획은 승인할 수 없습니다: {'; '.join(plan.block_reasons)}")
    if plan.mass_change_warning and not confirm_mass_change:
        raise PlanApprovalError(
            "대량 변경 경고(ARCHIVE+MOVE >= 임계값)가 발생한 계획은 별도 확인(confirm_mass_change=True)이 필요합니다."
        )
    if plan.target_device.device_id != reg.device_id:
        raise PlanApprovalError(
            f"계획의 대상 장치({plan.target_device.device_id})가 등록 장치({reg.device_id})와 다릅니다."
        )

    sel_set = select_rel_paths or set()
    desel_set = deselect_rel_paths or set()

    approved_items: list[ApprovedItem] = []
    idx = 0
    for item in plan.items:
        if item.status.value not in EXECUTABLE_STATUSES:
            continue
        selected = item.selected
        if item.rel_path in sel_set:
            selected = True
        if item.rel_path in desel_set:
            selected = False
        approved_items.append(_item_from_plan_item(idx, item, selected_override=selected))
        idx += 1

    raw = {
        "schema_version": 1,
        "job_id": plan.job_id,
        "target_id": reg.target_id,
        "source_root": plan.source_root,
        "target_root": plan.target_root,
        "source_device_id": plan.source_device.device_id,
        "target_device_id": plan.target_device.device_id,
        "compare_mode": plan.compare_mode.value,
        "mtime_tolerance_ns": plan.mtime_tolerance_ns,
        "created_at": plan.created_at,
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "approved": True,
        "blocked": False,
        "mass_change_warning": plan.mass_change_warning,
        "mass_change_confirmed": confirm_mass_change,
        "items": [asdict(i) for i in approved_items],
    }
    digest = _compute_digest(raw)
    return ApprovedPlan(**{**raw, "items": approved_items, "plan_digest": digest})


def verify_approved_plan(plan: ApprovedPlan) -> None:
    """Verify approval flags and tamper-evident SHA-256 plan_digest."""
    if not plan.approved:
        raise PlanApprovalError("승인되지 않은 계획은 실행할 수 없습니다.")
    if plan.blocked:
        raise PlanApprovalError("차단된 계획은 실행할 수 없습니다.")
    if plan.mass_change_warning and not plan.mass_change_confirmed:
        raise PlanApprovalError("대량 변경 확인이 누락된 계획은 실행할 수 없습니다.")

    payload = asdict(plan)
    expected = _compute_digest(payload)
    if not plan.plan_digest or plan.plan_digest != expected:
        raise PlanApprovalError(
            "승인 계획이 변경되었거나 무결성 해시(plan_digest)가 일치하지 않습니다. 재승인이 필요합니다."
        )


def save_approved_plan(plan: ApprovedPlan, output_path: str) -> str:
    """Save an ApprovedPlan JSON outside source and target folders."""
    out_abs = os.path.abspath(output_path)
    out_real = os.path.realpath(out_abs)
    for label, root in (("원본", plan.source_root), ("대상", plan.target_root)):
        if _is_same_or_nested(out_abs, root) or _is_same_or_nested(out_real, os.path.realpath(root)):
            raise PathSafetyError(f"승인 계획 파일이 {label} 폴더와 겹칠 수 없습니다: {out_abs}")
    parent = os.path.dirname(out_abs)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_abs, "w", encoding="utf-8") as f:
        json.dump(asdict(plan), f, ensure_ascii=False, indent=2)
    return out_abs


def load_approved_plan(plan_path: str) -> ApprovedPlan:
    with open(plan_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    items = [ApprovedItem(**it) for it in data.get("items", [])]
    data["items"] = items
    plan = ApprovedPlan(**data)
    verify_approved_plan(plan)
    return plan


def metadata_matches_expected(
    actual: FileMetadata,
    *,
    expected_size: Optional[int],
    expected_mtime_ns: Optional[int],
    expected_ctime_ns: Optional[int],
    expected_file_id: Optional[int],
) -> tuple[bool, str]:
    """Conservatively check if a file's current metadata matches approved plan expectations."""
    if expected_size is not None and actual.size != expected_size:
        return False, f"크기 변경 ({expected_size} -> {actual.size})"
    if expected_mtime_ns is not None and actual.mtime_ns != expected_mtime_ns:
        return False, f"수정일 변경 ({expected_mtime_ns} -> {actual.mtime_ns})"
    if expected_ctime_ns is not None and actual.ctime_ns is not None and actual.ctime_ns != expected_ctime_ns:
        return False, f"생성/변경 시간 변경 ({expected_ctime_ns} -> {actual.ctime_ns})"
    if expected_file_id is not None and actual.file_id is not None and actual.file_id != expected_file_id:
        return False, f"파일 ID 변경 ({expected_file_id} -> {actual.file_id})"
    return True, ""
