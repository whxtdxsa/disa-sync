"""Pure testable UI controller logic, archive listing, and progress formatters (V1.0)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from .approval import EXECUTABLE_STATUSES
from .models import ExclusionConfig, ActionStatus, PlanItem, SyncPlan
from .registry import TargetRegistration
from .report import format_bytes


@dataclass(frozen=True)
class ArchiveEntry:
    job_id: str
    rel_path: str
    size: int
    mtime_ns: int
    full_path: str
    inode: int = 0
    ctime_ns: int = 0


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
    "remote": "NAS·ipDISK용. 각 파일을 지난 기록과 비교합니다. 처음에는 경로와 크기가 같으면 같은 파일로 봅니다.",
    "fast": "PC·외장하드용. 크기와 수정일이 같으면 건너뛰고, 크기는 같지만 수정일이 다르면 내용을 확인합니다.",
    "accurate": "내용 점검용. 크기가 같아도 양쪽 파일을 직접 읽어 비교합니다. NAS에서는 오래 걸릴 수 있습니다.",
}


def move_labels(method: str) -> dict[str, str]:
    """비교 방식에 따라 의미가 있는 이동 찾기 선택지만 돌려준다."""
    if method == "fast":
        return {"smart": "유력 후보만 (권장)", "full": "같은 크기 후보 전체", "off": "끄기"}
    if method == "accurate":
        return {"off": "끄기 (권장)", "smart": "유력 후보만", "full": "같은 크기 후보 전체"}
    return {"off": "끄기 (권장)", "smart": "유력 후보만"}


def move_hint(method, key):
    if key == "off":
        return "이동한 파일을 찾지 않습니다. 경로가 바뀐 파일은 새 파일로 복사합니다."
    if method == "remote":
        return "이름·크기·수정일과 이전 기록으로 이동 후보를 찾습니다. NAS 파일을 전부 읽지 않습니다."
    if key == "full":
        return "크기가 같은 후보를 모두 비교해 이름과 수정일이 함께 바뀐 파일도 찾습니다. 시간이 더 걸립니다."
    return "이름이나 수정일이 같거나 기록이 있는 후보 위주로 찾습니다. 이름과 날짜가 모두 바뀌면 놓칠 수 있습니다."


def method_of(compare_mode: str, remote_mode: bool) -> str:
    """저장된 프로필 값 -> 화면의 비교 방식. 정밀이 원격보다 우선한다."""
    if compare_mode == "accurate":
        return "accurate"
    return "remote" if remote_mode else "fast"


def parse_csv_patterns(text: str) -> list[str]:
    return [part.strip() for part in text.replace(";", ",").split(",") if part.strip()]


def parse_exclusions(folders: str, extensions: str) -> ExclusionConfig:
    dirs = parse_csv_patterns(folders.replace(chr(92), "/"))
    exts = (part.removeprefix("*.") for part in parse_csv_patterns(extensions))
    return ExclusionConfig(excluded_dirs=tuple(dict.fromkeys([".DisaSync", *dirs])),
                           excluded_extensions=tuple(dict.fromkeys(exts)))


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
    from .safe_fs import assert_safe
    assert_safe(os.path.dirname(reg.mgmt_dir), reg.archive_root)
    entries: list[ArchiveEntry] = []
    if not os.path.isdir(reg.archive_root):
        return entries

    for job_entry in sorted(os.scandir(reg.archive_root), key=lambda e: e.name, reverse=True):
        assert_safe(reg.archive_root, job_entry.path)
        if not job_entry.is_dir():
            continue
        job_id = job_entry.name
        for dirpath, dirnames, filenames in os.walk(job_entry.path):
            for d in dirnames:
                assert_safe(reg.archive_root, os.path.join(dirpath, d))
            dirnames.sort()
            filenames.sort()
            for fname in filenames:
                full = os.path.join(dirpath, fname)
                rel = os.path.relpath(full, job_entry.path).replace("\\", "/")
                try:
                    assert_safe(reg.archive_root, full)
                    st = os.lstat(full)
                except OSError:
                    continue
                entries.append(
                    ArchiveEntry(
                        job_id=job_id,
                        rel_path=rel,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        full_path=full, inode=st.st_ino, ctime_ns=st.st_ctime_ns,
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
