"""User sync profile persistence stored outside source and target folders (V1.0)."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from typing import Optional

from .models import CompareMode
from .path_safety import PathSafetyError, _is_same_or_nested


def default_profiles_path() -> str:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return os.path.join(local_app_data, "DisaSync", "profiles.json")
    return os.path.join(os.path.expanduser("~"), ".disa_sync", "profiles.json")


@dataclass
class SyncProfile:
    name: str
    source_root: str
    target_root: str
    mgmt_root: Optional[str] = None
    target_id: Optional[str] = None
    compare_mode: str = CompareMode.FAST.value
    excluded_dirs: list[str] = field(default_factory=lambda: [".DisaSync"])
    excluded_extensions: list[str] = field(default_factory=list)
    use_cache: bool = True
    mtime_tolerance_override_ns: Optional[int] = None
    mass_change_threshold: float = 0.50
    move_detection: str = "smart"
    workers: int = 4
    remote_mode: bool = False
    media_by_size: bool = False
    operation: str = "변경분만 복사"


class ProfileStore:
    """JSON-backed profile store with atomic saves."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = os.path.abspath(path or default_profiles_path())

    def ensure_outside(self, source_root: str, target_root: str) -> None:
        p_real = os.path.realpath(self.path)
        for label, root in (("원본", source_root), ("대상", target_root)):
            if not root:
                continue
            if _is_same_or_nested(self.path, root) or _is_same_or_nested(p_real, os.path.realpath(root)):
                raise PathSafetyError(f"프로필 저장 경로가 {label} 폴더와 겹칠 수 없습니다: {self.path}")

    def list_profiles(self) -> list[SyncProfile]:
        if not os.path.isfile(self.path):
            return []
        with open(self.path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, list):
            raise ValueError(f"프로필 파일 형식이 올바르지 않습니다: {self.path}")
        profiles: list[SyncProfile] = []
        for entry in raw:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            profiles.append(SyncProfile(**entry))
        return sorted(profiles, key=lambda p: p.name.casefold())

    def get_profile(self, name: str) -> Optional[SyncProfile]:
        for prof in self.list_profiles():
            if prof.name == name:
                return prof
        return None

    def save_profile(self, profile: SyncProfile, *, original_name: Optional[str] = None,
                     create_only: bool = False) -> None:
        if not profile.name.strip():
            raise ValueError("프로필 이름은 비워둘 수 없습니다.")
        if profile.compare_mode not in (CompareMode.FAST.value, CompareMode.ACCURATE.value):
            raise ValueError(f"지원하지 않는 비교 모드입니다: {profile.compare_mode}")
        if not (0.0 <= profile.mass_change_threshold <= 1.0):
            raise ValueError("대량 변경 경고 임계값은 0.0~1.0 사이여야 합니다.")

        self.ensure_outside(profile.source_root, profile.target_root)

        profiles = self.list_profiles()
        if original_name is not None and not any(p.name == original_name for p in profiles):
            raise ValueError("수정할 프로필을 찾을 수 없습니다. 목록을 다시 확인하세요.")
        if create_only or original_name is not None:
            if any(p.name != original_name and p.name.casefold() == profile.name.casefold()
                   for p in profiles):
                raise ValueError("이미 사용 중인 프로필 이름입니다. 다른 이름을 입력하세요.")
        replaced = profile.name if original_name is None else original_name
        existing = [p for p in profiles if p.name != replaced]
        existing.append(profile)
        existing.sort(key=lambda p: p.name.casefold())
        self._atomic_write([asdict(p) for p in existing])

    def delete_profile(self, name: str) -> bool:
        profiles = self.list_profiles()
        filtered = [p for p in profiles if p.name != name]
        if len(filtered) == len(profiles):
            return False
        self._atomic_write([asdict(p) for p in filtered])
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
