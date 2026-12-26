"""PC-only opt-in for ipDISK mounts with volatile Windows volume IDs."""
import ctypes
import hashlib
import json
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .registry import (TargetRegistration, TargetVerificationError,
                       load_registration_from_dir, _compute_volume_relative)
from .safe_fs import assert_safe
from .targets import default_targets_catalog_path
from .fs_info import detect_device_identity


@dataclass(frozen=True)
class BoundTarget(TargetRegistration):
    session_id: str
    share: str


def norm(path):
    return os.path.normcase(os.path.abspath(path))


def pin_path(root):
    key = hashlib.sha256(norm(root).encode("utf8")).hexdigest()
    return Path(default_targets_catalog_path()).parent / "ipdisk" / (key + ".json")


def share_name(root):
    drive = os.path.splitdrive(norm(root))[0]
    if drive.startswith("\\\\"):
        return drive
    if os.name != "nt":
        return ""
    size = ctypes.c_ulong(32768)
    buf = ctypes.create_unicode_buffer(size.value)
    rc = ctypes.windll.mpr.WNetGetConnectionW(ctypes.c_wchar_p(drive), buf, ctypes.byref(size))
    return os.path.normcase(buf.value).rstrip("\\") if rc == 0 else ""


def check_paths(reg, root, current):
    if (not current.identity_certain or not current.device_id
            or norm(root) != norm(reg.target_root)
            or norm(current.root_path) != norm(root)
            or _compute_volume_relative(norm(root), current.volume_mount) != reg.volume_relative_target
            or os.path.splitdrive(norm(root))[0] != os.path.splitdrive(norm(reg.mgmt_dir))[0]):
        raise TargetVerificationError("ipDISK 대상 경로나 현재 연결을 확인할 수 없습니다.")
    if reg.fs_type and current.fs_type and reg.fs_type.casefold() != current.fs_type.casefold():
        raise TargetVerificationError("ipDISK 파일 시스템이 변경되었습니다.")


def remember(reg, root, catalog, confirm):
    current = detect_device_identity(root)
    check_paths(reg, root, current)
    catalog.ensure_outside(root)
    assert_safe(os.path.dirname(reg.mgmt_dir), reg.registration_file)
    entry = catalog.get_target(reg.target_id)
    if entry and (entry.device_id != reg.device_id or norm(entry.target_root) != norm(root)
                  or norm(entry.mgmt_dir) != norm(reg.mgmt_dir)):
        raise TargetVerificationError("기존 PC 등록 정보와 일치하지 않습니다.")
    if not entry and any(norm(e.target_root) == norm(root) for e in catalog.list_targets()):
        raise TargetVerificationError("같은 경로에 다른 대상 ID가 등록되어 있습니다.")
    share = share_name(root)
    if not confirm(share, bool(entry)):
        raise TargetVerificationError("ipDISK 재연결 설정을 취소했습니다. 기존 등록을 유지합니다.")
    if (load_registration_from_dir(reg.mgmt_dir) != reg or share_name(root) != share
            or detect_device_identity(root).device_id != current.device_id):
        raise TargetVerificationError("확인 중 연결이 바뀌었습니다. 다시 비교하세요.")
    path = pin_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf8") as f:
        json.dump({"registration": asdict(reg), "share": share}, f, ensure_ascii=False)
    return resolve(root, os.path.dirname(reg.mgmt_dir), reg.target_id)


def resolve(root, mgmt, target_id):
    path = pin_path(root)
    if not path.is_file():
        return None
    pin = json.loads(path.read_text(encoding="utf8"))
    reg = TargetRegistration(**pin["registration"])
    if (target_id and target_id != reg.target_id) or norm(os.path.dirname(reg.mgmt_dir)) != norm(mgmt):
        raise TargetVerificationError("ipDISK 등록 ID 또는 관리 폴더가 변경되었습니다.")
    current = detect_device_identity(root)
    check_paths(reg, root, current)
    assert_safe(mgmt, reg.registration_file)
    if not os.path.isfile(reg.registration_file) or load_registration_from_dir(reg.mgmt_dir) != reg:
        raise TargetVerificationError("ipDISK의 기존 target.json이 없거나 변경되었습니다. 연결을 확인하세요.")
    share = share_name(root)
    if pin["share"] and pin["share"] != share:
        raise TargetVerificationError("기존 ipDISK 서버 또는 공유 경로를 확인할 수 없습니다.")
    return BoundTarget(**asdict(reg), session_id=current.device_id, share=share)


def stable_identity(reg, root, current):
    check_paths(reg, root, current)
    if current.device_id != reg.session_id:
        raise TargetVerificationError("작업 중 ipDISK 연결이 변경됐습니다. 다시 비교하세요.")
    return replace(current, device_id=reg.device_id, volume_guid=reg.volume_guid,
                   volume_serial=reg.volume_serial, volume_mount=reg.volume_mount,
                   note="ipDISK · 기존 등록 및 기록 재사용")
