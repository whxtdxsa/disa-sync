"""Pure testable UI controller logic, archive listing, and progress formatters (V1.0)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from .approval import EXECUTABLE_STATUSES
from .models import ActionStatus, PlanItem, SyncPlan
from .registry import TargetRegistration
from .report import format_bytes


@dataclass(frozen=True)
class ArchiveEntry:
    job_id: str
    rel_path: str
    size: int
    mtime_ns: int
    full_path: str


def format_speed(bytes_per_sec: float) -> str:
    if bytes_per_sec <= 0:
        return "0 B/s"
    return f"{format_bytes(int(bytes_per_sec))}/s"


def format_eta(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return "계산 중 (추정치)"
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"약 {hours}시간 {mins}분 {secs}초 (추정치)"
    if mins > 0:
        return f"약 {mins}분 {secs}초 (추정치)"
    return f"약 {secs}초 (추정치)"


METHOD_LABELS = {"remote": "원격", "fast": "빠른", "accurate": "정밀"}
METHOD_HINTS = {
    "remote": "Z드라이브(네트워크)용. 대상 파일을 내려받지 않고 PC에서 바뀐 것을 찾습니다.",
    "fast": "USB·외장 드라이브용. 크기·수정일이 다를 때만 양쪽 내용을 읽습니다.",
    "accurate": "가끔 점검용. 크기가 같은 파일은 모두 읽습니다 (대상도 내려받음).",
}


def move_labels(method: str) -> dict[str, str]:
    """비교 방식에 따라 의미가 있는 이동 찾기 선택지만 돌려준다."""
    if method == "fast":
        return {"smart": "빠르게(권장)", "full": "내용 전부 읽기", "off": "끄기"}
    return {"smart": "켬(권장)", "off": "끄기"}


def method_of(compare_mode: str, remote_mode: bool) -> str:
    """저장된 프로필 값 -> 화면의 비교 방식. 정밀이 원격보다 우선한다."""
    if compare_mode == "accurate":
        return "accurate"
    return "remote" if remote_mode else "fast"


def parse_csv_patterns(text: str) -> list[str]:
    return [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]


class PlanSelectionState:
    """Tracks user item selection toggles safely before plan approval."""

    def __init__(self, plan: SyncPlan) -> None:
        self.plan = plan
        self._selected: dict[str, bool] = {}
        self._items_by_rel: dict[str, PlanItem] = {}
        for item in plan.items:
            if item.status.value in EXECUTABLE_STATUSES:
                self._selected[item.rel_path] = item.selected
                self._items_by_rel[item.rel_path] = item

    def is_selectable(self, item: PlanItem) -> bool:
        return item.status.value in EXECUTABLE_STATUSES

    def is_selected(self, item: PlanItem) -> bool:
        if not self.is_selectable(item):
            return False
        return self._selected.get(item.rel_path, False)

    def toggle(self, rel_path: str) -> bool:
        if rel_path not in self._items_by_rel:
            return False
        new_val = not self._selected[rel_path]
        self._selected[rel_path] = new_val
        return new_val

    def set_selected(self, rel_path: str, selected: bool) -> bool:
        if rel_path not in self._items_by_rel:
            return False
        self._selected[rel_path] = selected
        return True

    def selected_transfer_bytes(self) -> int:
        total = 0
        for rel, sel in self._selected.items():
            if sel:
                total += self._items_by_rel[rel].estimated_transfer_bytes
        return total

    def selected_archive_bytes(self) -> int:
        total = 0
        for rel, sel in self._selected.items():
            if sel:
                total += self._items_by_rel[rel].estimated_archive_bytes
        return total

    def selected_count(self) -> int:
        return sum(1 for sel in self._selected.values() if sel)

    def approval_overrides(self) -> tuple[set[str], set[str]]:
        select_set: set[str] = set()
        deselect_set: set[str] = set()
        for rel, sel in self._selected.items():
            item = self._items_by_rel[rel]
            if sel and not item.selected:
                select_set.add(rel)
            elif not sel and item.selected:
                deselect_set.add(rel)
        return select_set, deselect_set


def list_archive_files(reg: TargetRegistration) -> list[ArchiveEntry]:
    """Enumerate archived files under a registered target's archive directory."""
    entries: list[ArchiveEntry] = []
    if not os.path.isdir(reg.archive_root):
        return entries

    for job_entry in sorted(os.scandir(reg.archive_root), key=lambda e: e.name, reverse=True):
        if not job_entry.is_dir():
            continue
        job_id = job_entry.name
        for dirpath, dirnames, filenames in os.walk(job_entry.path):
            dirnames.sort()
            filenames.sort()
            for fname in filenames:
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, job_entry.path).replace("\\", "/")
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                entries.append(
                    ArchiveEntry(
                        job_id=job_id,
                        rel_path=rel,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        full_path=full,
                    )
                )
    return entries


def status_label_ko(status: ActionStatus) -> str:
    return {
        ActionStatus.SAME: "동일",
        ActionStatus.COPY: "복사",
        ActionStatus.UPDATE: "업데이트",
        ActionStatus.MOVE: "이동",
        ActionStatus.ARCHIVE: "격리",
        ActionStatus.CONFLICT: "충돌",
        ActionStatus.ERROR: "오류",
        ActionStatus.CREATE_DIR: "빈폴더생성",
    }.get(status, status.value)
