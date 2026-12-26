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
    try:
        path.stat()
    except FileNotFoundError:
        return None
    pin = json.loads(path.read_text(encoding="utf8"))
    reg = TargetRegistration(**pin["registration"])
    if (target_id and target_id != reg.target_id) or norm(os.path.dirname(reg.mgmt_dir)) != norm(mgmt):
        raise TargetVerificationError("ipDISK 등록 ID 또는 관리 폴더가 변경되었습니다.")
    current = detect_device_identity(root)
    check_paths(reg, root, current)
    assert_safe(mgmt, reg.registration_file)
    share = share_name(root)
    if pin["share"] and pin["share"] != share:
        raise TargetVerificationError("기존 ipDISK 서버 또는 공유 경로를 확인할 수 없습니다.")
    bound = BoundTarget(**asdict(reg), session_id=current.device_id, share=share)
    try:
        os.lstat(reg.registration_file)
    except FileNotFoundError:
        if not os.path.isdir(root):
            raise TargetVerificationError("ipDISK 대상 폴더에 접근할 수 없습니다.")
        raise MissingRegistration(bound, pin) from None
    if load_registration_from_dir(reg.mgmt_dir) != reg:
        raise TargetVerificationError("ipDISK의 기존 target.json이 변경되었습니다. 연결을 확인하세요.")
    return bound


class MissingRegistration(TargetVerificationError):
    def __init__(self, bound, pin):
        super().__init__("ipDISK의 기존 target.json이 없습니다. 스캔에서 등록 복구를 진행하세요.")
        self.bound = bound
        self.pin = pin


def recover_registration(missing, source, catalog, cache_path, action):
    """Recheck the confirmed mount before creating any missing registration."""
    import uuid
    from .registry import validate_mgmt_root, register_target, _atomic_write_json
    from .safe_fs import safe_makedirs, guard
    from .cache import HashCache, default_cache_path
    from .path_safety import validate_root_pair

    if action not in ("restore", "new"):
        raise ValueError("등록 복구가 취소되었습니다.")
    old = TargetRegistration(**missing.pin["registration"])
    root, base = old.target_root, os.path.dirname(old.mgmt_dir)
    if os.path.basename(old.mgmt_dir) != old.target_id or old.target_id in ("", ".", ".."):
        raise TargetVerificationError("등록 경로가 잘못되었습니다.")
    validate_root_pair(source, root, cache_path=cache_path or default_cache_path())
    catalog.ensure_outside(root)
    entry = catalog.get_target(old.target_id)
    if entry and (entry.device_id != old.device_id or norm(entry.target_root) != norm(root)
                  or norm(entry.mgmt_dir) != norm(old.mgmt_dir)):
        raise TargetVerificationError("PC 등록 정보가 일치하지 않습니다.")

    def recheck():
        try:
            resolve(root, base, old.target_id)
        except MissingRegistration as now:
            if now.bound == missing.bound and now.pin == missing.pin:
                return
        raise TargetVerificationError("확인 중 연결 또는 등록이 변경되었습니다. 다시 스캔하세요.")

    recheck()
    assert_safe(os.path.dirname(base), base)
    validate_mgmt_root(root, base, source)
    recheck()
    current = detect_device_identity(root)
    previous = stable_identity(missing.bound, root, current)
    if action == "new":
        with HashCache(cache_path or default_cache_path()) as cache:
            cache.invalidate_target(previous)
            cache.invalidate_target(current)
    recheck()
    if action == "restore":
        reg = old
        for directory in (reg.temp_root, reg.archive_root):
            safe_makedirs(base, directory)
        with guard((base, reg.registration_file)):
            recheck()
            with open(reg.registration_file, "x", encoding="utf8") as out:
                json.dump(asdict(reg), out, ensure_ascii=False, indent=2)
                out.flush()
                os.fsync(out.fileno())
    else:
        reg = register_target(root, approved=True, mgmt_root=base, source_root=source,
                              target_id="tgt-" + uuid.uuid4().hex)
        recheck()
        if reg.device_id != current.device_id:
            raise TargetVerificationError("등록 중 장치가 변경되었습니다.")
    if load_registration_from_dir(reg.mgmt_dir) != reg or share_name(root) != missing.bound.share or detect_device_identity(root).device_id != current.device_id:
        raise TargetVerificationError("복구 중 연결이 변경되었습니다. 다시 확인하세요.")
    if action == "new":
        _atomic_write_json(str(pin_path(root)), {"registration": asdict(reg), "share": missing.bound.share})
    catalog.upsert_from_registration(reg)
    return resolve(root, base, reg.target_id)


def stable_identity(reg, root, current):
    check_paths(reg, root, current)
    if current.device_id != reg.session_id:
        raise TargetVerificationError("작업 중 ipDISK 연결이 변경됐습니다. 다시 비교하세요.")
    return replace(current, device_id=reg.device_id, volume_guid=reg.volume_guid,
                   volume_serial=reg.volume_serial, volume_mount=reg.volume_mount,
                   note="ipDISK · 기존 등록 및 기록 재사용")
