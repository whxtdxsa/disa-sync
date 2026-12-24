"""Multi-target catalog and live read-only status checks (V2.0)."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Optional

from .models import DeviceIdentity
from .path_safety import PathSafetyError, _is_same_or_nested
from .registry import (
    TargetRegistration,
    TargetVerificationError,
    load_registration_from_dir,
    verify_target_identity,
)


def default_targets_catalog_path() -> str:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return os.path.join(local_app_data, "DisaSync", "targets.json")
    return os.path.join(os.path.expanduser("~"), ".disa_sync", "targets.json")


@dataclass
class TargetEntry:
    target_id: str
    label: str
    target_root: str
    mgmt_dir: str
    device_id: str
    fs_type: Optional[str]
    added_at: str
    last_verified_at: Optional[str] = None


@dataclass(frozen=True)
class TargetProbeResult:
    entry: TargetEntry
    status: str  # "ONLINE_OK" | "DEVICE_MISMATCH" | "OFFLINE" | "REGISTRATION_MISSING"
    detail: str
    current_device_id: Optional[str] = None


class TargetCatalog:
    """External JSON catalog indexing registered targets for multi-target management."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = os.path.abspath(path or default_targets_catalog_path())

    def ensure_outside(self, target_root: str) -> None:
        if not target_root:
            return
        p_real = os.path.realpath(self.path)
        t_real = os.path.realpath(target_root)
        if _is_same_or_nested(self.path, target_root) or _is_same_or_nested(p_real, t_real):
            raise PathSafetyError(f"대상 목록 카탈로그가 대상 폴더와 겹칠 수 없습니다: {self.path}")

    def list_targets(self) -> list[TargetEntry]:
        if not os.path.isfile(self.path):
            return []
        with open(self.path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, list):
            raise ValueError(f"대상 카탈로그 형식이 올바르지 않습니다: {self.path}")
        entries: list[TargetEntry] = []
        for item in raw:
            if isinstance(item, dict) and item.get("target_id"):
                entries.append(TargetEntry(**item))
        return sorted(entries, key=lambda e: (e.label.casefold(), e.target_id))

    def get_target(self, target_id: str) -> Optional[TargetEntry]:
        for entry in self.list_targets():
            if entry.target_id == target_id:
                return entry
        return None

    def upsert_from_registration(
        self,
        reg: TargetRegistration,
        *,
        label: Optional[str] = None,
    ) -> TargetEntry:
        self.ensure_outside(reg.target_root)
        existing = self.get_target(reg.target_id)
        now = datetime.now(timezone.utc).isoformat()
        entry = TargetEntry(
            target_id=reg.target_id,
            label=label or (existing.label if existing else os.path.basename(reg.target_root) or reg.target_id),
            target_root=reg.target_root,
            mgmt_dir=reg.mgmt_dir,
            device_id=reg.device_id,
            fs_type=reg.fs_type,
            added_at=existing.added_at if existing else now,
            last_verified_at=now,
        )
        entries = [e for e in self.list_targets() if e.target_id != reg.target_id]
        entries.append(entry)
        self._atomic_write([asdict(e) for e in entries])
        return entry

    def remove_target(self, target_id: str) -> bool:
        """Remove a target from the PC catalog index only (never deletes disk files)."""
        entries = self.list_targets()
        filtered = [e for e in entries if e.target_id != target_id]
        if len(filtered) == len(entries):
            return False
        self._atomic_write([asdict(e) for e in filtered])
        return True

    def _atomic_write(self, data: list[dict]) -> None:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{self.path}.{uuid.uuid4().hex[:8]}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, self.path)


def probe_target_status(
    entry: TargetEntry,
    *,
    current_identity: Optional[DeviceIdentity] = None,
) -> TargetProbeResult:
    """Read-only probe checking target accessibility, registration file, and device identity."""
    if not os.path.isdir(entry.target_root):
        return TargetProbeResult(
            entry=entry,
            status="OFFLINE",
            detail=f"대상 경로에 접근할 수 없습니다: {entry.target_root}",
        )
    try:
        reg = load_registration_from_dir(entry.mgmt_dir)
    except (TargetVerificationError, OSError, ValueError) as exc:
        return TargetProbeResult(
            entry=entry,
            status="REGISTRATION_MISSING",
            detail=f"등록 파일 확인 실패: {exc}",
        )

    try:
        ident = verify_target_identity(reg, entry.target_root, current_identity=current_identity)
        return TargetProbeResult(
            entry=entry,
            status="ONLINE_OK",
            detail=f"장치 일치 (FS={ident.fs_type or 'unknown'})",
            current_device_id=ident.device_id,
        )
    except TargetVerificationError as exc:
        return TargetProbeResult(
            entry=entry,
            status="DEVICE_MISMATCH",
            detail=str(exc),
            current_device_id=current_identity.device_id if current_identity else None,
        )
