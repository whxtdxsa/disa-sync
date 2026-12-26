"""Target registration, management area layout, and per-target execution lock (V0.2)."""

from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Optional

from .fs_info import detect_device_identity
from .models import DeviceIdentity
from .path_safety import MANAGEMENT_DIR_NAME, PathSafetyError, _is_same_or_nested
from .safe_fs import assert_safe

REGISTRATION_FILENAME = "target.json"
LOCK_FILENAME = "target.lock"
TEMP_DIRNAME = "temp"
ARCHIVE_DIRNAME = "archive"
LOGS_DIRNAME = "logs"


class TargetVerificationError(RuntimeError):
    """Raised when target registration, identity, or lock verification fails."""


class TargetLockedError(TargetVerificationError):
    """Raised when another execution already holds the target lock."""


@dataclass(frozen=True)
class TargetRegistration:
    target_id: str
    device_id: str
    volume_guid: Optional[str]
    volume_serial: Optional[str]
    volume_mount: Optional[str]
    fs_type: Optional[str]
    target_root: str
    volume_relative_target: str
    mgmt_dir: str
    created_at: str

    @property
    def registration_file(self) -> str:
        return os.path.join(self.mgmt_dir, REGISTRATION_FILENAME)

    @property
    def temp_root(self) -> str:
        return os.path.join(self.mgmt_dir, TEMP_DIRNAME)

    @property
    def archive_root(self) -> str:
        return os.path.join(self.mgmt_dir, ARCHIVE_DIRNAME)

    @property
    def logs_root(self) -> str:
        from hashlib import sha256
        from .journal import default_journal_path
        key = sha256(self.target_id.encode("utf8")).hexdigest()[:16]
        return os.path.join(os.path.dirname(default_journal_path()), LOGS_DIRNAME, key)

    def prepare_logs(self, *roots):
        from .safe_fs import safe_makedirs
        base = os.path.dirname(os.path.dirname(self.logs_root))
        for root in (*roots, self.target_root, self.mgmt_dir):
            if _is_same_or_nested(os.path.realpath(root), os.path.realpath(self.logs_root)):
                raise PathSafetyError("PC 로그 폴더와 작업 경로가 겹칩니다.")
        os.makedirs(base, exist_ok=True)
        safe_makedirs(base, self.logs_root)

    @property
    def lock_file(self) -> str:
        return os.path.join(self.mgmt_dir, LOCK_FILENAME)


def _compute_volume_relative(target_abs: str, volume_mount: Optional[str]) -> str:
    norm_target = os.path.normcase(os.path.normpath(target_abs))
    if volume_mount:
        norm_mount = os.path.normcase(os.path.normpath(volume_mount))
        try:
            return os.path.relpath(norm_target, norm_mount)
        except ValueError:
            pass
    return norm_target


def default_mgmt_root(target_root: str) -> str:
    """Return default management root outside target folder on the same volume."""
    target_abs = os.path.abspath(target_root)
    parent = os.path.dirname(target_abs)
    if not parent or parent == target_abs:
        raise PathSafetyError(
            f"대상 루트 상위 경로에 관리 영역({MANAGEMENT_DIR_NAME})을 생성할 수 없습니다: {target_abs}. "
            "동일 볼륨의 별도 관리 경로를 명시적으로 지정하세요."
        )
    return os.path.join(parent, MANAGEMENT_DIR_NAME)


def validate_mgmt_root(target_root: str, mgmt_root: str, source_root: Optional[str] = None) -> str:
    """Validate management root is outside target/source and on the same volume as target."""
    target_abs = os.path.abspath(target_root)
    mgmt_abs = os.path.abspath(mgmt_root)

    if _is_same_or_nested(mgmt_abs, target_abs) or _is_same_or_nested(
        os.path.realpath(mgmt_abs), os.path.realpath(target_abs)
    ):
        raise PathSafetyError(
            f"관리 영역은 대상 사용자 폴더 밖에 있어야 합니다: mgmt={mgmt_abs}, target={target_abs}"
        )

    if source_root:
        src_abs = os.path.abspath(source_root)
        if _is_same_or_nested(mgmt_abs, src_abs) or _is_same_or_nested(
            os.path.realpath(mgmt_abs), os.path.realpath(src_abs)
        ):
            raise PathSafetyError(
                f"관리 영역은 원본 폴더와 겹칠 수 없습니다: mgmt={mgmt_abs}, source={src_abs}"
            )

    target_ident = detect_device_identity(target_abs)
    os.makedirs(mgmt_abs, exist_ok=True)
    mgmt_ident = detect_device_identity(mgmt_abs)

    if target_ident.identity_certain and mgmt_ident.identity_certain:
        if target_ident.device_id != mgmt_ident.device_id:
            raise PathSafetyError(
                f"관리 영역은 대상과 동일 볼륨에 있어야 합니다: "
                f"target_device={target_ident.device_id}, mgmt_device={mgmt_ident.device_id}"
            )
    else:
        # Fallback check on drive letter/st_dev when uncertain
        t_drv, _ = os.path.splitdrive(target_abs)
        m_drv, _ = os.path.splitdrive(mgmt_abs)
        if t_drv.casefold() != m_drv.casefold():
            raise PathSafetyError(
                f"관리 영역은 대상과 동일 볼륨(드라이브)에 있어야 합니다: target={target_abs}, mgmt={mgmt_abs}"
            )

    return mgmt_abs


def _atomic_write_json(path: str, payload: dict) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def register_target(
    target_root: str,
    *,
    approved: bool,
    mgmt_root: Optional[str] = None,
    target_id: Optional[str] = None,
    source_root: Optional[str] = None,
) -> TargetRegistration:
    """Explicitly register a target folder under its own target_id inside mgmt_root."""
    if not approved:
        raise TargetVerificationError("대상 초기 등록은 명시적 사용자 승인(approved=True)이 필요합니다.")

    target_abs = os.path.abspath(target_root)
    if not os.path.isdir(target_abs):
        raise PathSafetyError(f"대상 경로가 존재하지 않거나 디렉터리가 아닙니다: {target_abs}")

    ident = detect_device_identity(target_abs)
    if not ident.identity_certain:
        raise TargetVerificationError(
            f"대상 저장장치 식별이 불확실하여 등록할 수 없습니다: {ident.device_id} ({ident.note})"
        )

    base_mgmt = validate_mgmt_root(target_abs, mgmt_root or default_mgmt_root(target_abs), source_root=source_root)
    tid = target_id or f"tgt-{uuid.uuid4().hex[:12]}"
    target_mgmt_dir = os.path.join(base_mgmt, tid)
    reg_file = os.path.join(target_mgmt_dir, REGISTRATION_FILENAME)
    if os.path.exists(reg_file):
        raise TargetVerificationError(f"이미 등록된 target_id 입니다: {tid} ({reg_file})")

    reg = TargetRegistration(
        target_id=tid,
        device_id=ident.device_id,
        volume_guid=ident.volume_guid,
        volume_serial=ident.volume_serial,
        volume_mount=ident.volume_mount,
        fs_type=ident.fs_type,
        target_root=target_abs,
        volume_relative_target=_compute_volume_relative(target_abs, ident.volume_mount),
        mgmt_dir=target_mgmt_dir,
        created_at=datetime.now(timezone.utc).isoformat(),
    )

    os.makedirs(reg.temp_root, exist_ok=True)
    os.makedirs(reg.archive_root, exist_ok=True)
    _atomic_write_json(reg.registration_file, asdict(reg))
    return reg


def load_registration_from_dir(mgmt_dir: str) -> TargetRegistration:
    reg_file = os.path.join(os.path.abspath(mgmt_dir), REGISTRATION_FILENAME)
    if not os.path.isfile(reg_file):
        raise TargetVerificationError(f"등록 파일(target.json)이 없습니다: {reg_file}")
    with open(reg_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    reg = TargetRegistration(**data)
    if (os.path.normcase(os.path.abspath(reg.mgmt_dir)) != os.path.normcase(os.path.abspath(mgmt_dir))
            or os.path.basename(os.path.abspath(mgmt_dir)) != reg.target_id):
        raise TargetVerificationError("등록 파일의 관리 경로가 일치하지 않습니다.")
    return reg


def find_target_registration(
    target_root: str,
    *,
    mgmt_root: Optional[str] = None,
    target_id: Optional[str] = None,
) -> TargetRegistration:
    """Locate target registration inside mgmt_root matching target_root (and optional target_id)."""
    target_abs = os.path.abspath(target_root)
    base_mgmt = os.path.abspath(mgmt_root or default_mgmt_root(target_abs))
    from .ipdisk import resolve
    pinned = resolve(target_abs, base_mgmt, target_id)
    if pinned is not None:
        return pinned
    if not os.path.isdir(base_mgmt):
        raise TargetVerificationError(
            f"관리 영역이 존재하지 않습니다(미등록 대상): {base_mgmt}. 먼저 register를 수행하세요."
        )

    if target_id:
        return load_registration_from_dir(os.path.join(base_mgmt, target_id))

    current_ident = detect_device_identity(target_abs)
    current_rel = _compute_volume_relative(target_abs, current_ident.volume_mount)
    matches: list[TargetRegistration] = []
    for entry in os.scandir(base_mgmt):
        if not entry.is_dir():
            continue
        reg_path = os.path.join(entry.path, REGISTRATION_FILENAME)
        if not os.path.isfile(reg_path):
            continue
        try:
            reg = load_registration_from_dir(entry.path)
        except Exception:
            continue
        if (
            os.path.normcase(os.path.normpath(reg.target_root))
            == os.path.normcase(os.path.normpath(target_abs))
            or reg.volume_relative_target == current_rel
        ):
            matches.append(reg)

    if not matches:
        raise TargetVerificationError(f"대상 경로에 대한 등록 정보를 찾을 수 없습니다: {target_abs}")
    if len(matches) > 1:
        ids = ", ".join(m.target_id for m in matches)
        raise TargetVerificationError(
            f"동일 경로에 여러 대상 등록이 발견되었습니다({ids}). target_id를 명시하세요."
        )
    return matches[0]


def verify_target_identity(
    reg: TargetRegistration,
    target_root: str,
    *,
    current_identity: Optional[DeviceIdentity] = None,
) -> DeviceIdentity:
    """Verify the connected storage device matches the registered target identity."""
    target_abs = os.path.abspath(target_root)
    if not os.path.isdir(target_abs):
        raise TargetVerificationError(f"대상 경로에 접근할 수 없습니다(연결 해제 가능): {target_abs}")

    ident = current_identity or detect_device_identity(target_abs)
    from .ipdisk import BoundTarget, stable_identity
    if isinstance(reg, BoundTarget):
        return stable_identity(reg, target_abs, ident)
    if not ident.identity_certain:
        raise TargetVerificationError(
            f"현재 장치 식별이 불확실하여 실행을 차단합니다: {ident.device_id} ({ident.note})"
        )

    if ident.device_id != reg.device_id:
        raise TargetVerificationError(
            f"저장장치 식별 불일치! 등록={reg.device_id}, 현재={ident.device_id} "
            "(동일 드라이브 문자에 다른 저장장치가 연결되었을 수 있음)"
        )

    if reg.volume_guid and ident.volume_guid and reg.volume_guid != ident.volume_guid:
        raise TargetVerificationError(
            f"볼륨 GUID 불일치! 등록={reg.volume_guid}, 현재={ident.volume_guid}"
        )

    if reg.volume_serial and ident.volume_serial and reg.volume_serial != ident.volume_serial:
        raise TargetVerificationError(
            f"볼륨 시리얼 불일치! 등록={reg.volume_serial}, 현재={ident.volume_serial}"
        )

    current_rel = _compute_volume_relative(target_abs, ident.volume_mount)
    if current_rel != reg.volume_relative_target:
        raise TargetVerificationError(
            f"등록 경로 불일치! 등록={reg.volume_relative_target}, 현재={current_rel}"
        )

    return ident


def unique_archive_path(archive_job_dir: str, rel_path: str) -> str:
    """Compute a collision-free archive path without ever overwriting existing files."""
    parts = [p for p in rel_path.split("/") if p]
    candidate = os.path.join(archive_job_dir, *parts)
    if not os.path.exists(candidate):
        return candidate

    base, ext = os.path.splitext(candidate)
    version = 2
    while True:
        alt = f"{base}-v{version}{ext}"
        if not os.path.exists(alt):
            return alt
        version += 1


class TargetLock:
    """Exclusive per-target lock preventing concurrent executions on the same target."""

    def __init__(self, reg: TargetRegistration, job_id: str) -> None:
        self.reg = reg
        self.job_id = job_id
        self._fp = None

    def acquire(self) -> None:
        assert_safe(self.reg.mgmt_dir, self.reg.lock_file)
        os.makedirs(self.reg.mgmt_dir, exist_ok=True)
        fp = open(self.reg.lock_file, "a+", encoding="utf-8")
        try:
            fp.seek(0)
            if sys.platform == "win32":
                import msvcrt

                # Lock 1 byte at offset 0 in non-blocking mode
                try:
                    msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise TargetLockedError(
                        f"대상({self.reg.target_id})에서 이미 다른 작업이 실행 중입니다: {self.reg.lock_file}"
                    ) from exc
            else:
                import fcntl

                try:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise TargetLockedError(
                        f"대상({self.reg.target_id})에서 이미 다른 작업이 실행 중입니다: {self.reg.lock_file}"
                    ) from exc

            fp.seek(0)
            fp.truncate()
            json.dump(
                {
                    "target_id": self.reg.target_id,
                    "job_id": self.job_id,
                    "pid": os.getpid(),
                    "acquired_at": datetime.now(timezone.utc).isoformat(),
                },
                fp,
            )
            fp.flush()
            self._fp = fp
        except Exception:
            fp.close()
            raise

    def release(self) -> None:
        if self._fp is None:
            return
        fp = self._fp
        self._fp = None
        try:
            fp.seek(0)
            if sys.platform == "win32":
                import msvcrt

                try:
                    msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            fp.close()

    def __enter__(self) -> "TargetLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
