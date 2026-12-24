"""Filesystem type, volume identity, and timestamp tolerance helpers."""

from __future__ import annotations

import os
import sys
from typing import Optional

from .models import DeviceIdentity

# Timestamp tolerance constants in nanoseconds (SPEC section 4)
TOLERANCE_NTFS_NS = 0
TOLERANCE_EXFAT_NS = 10_000_000        # 10 ms
TOLERANCE_FAT32_NS = 2_000_000_000     # 2 s

_WINDOWS_AVAILABLE = sys.platform == "win32"


def _windows_volume_info(path: str) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Return (mount_point, volume_guid, volume_serial_hex, fs_type, note) on Windows."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    GetVolumePathNameW = kernel32.GetVolumePathNameW
    GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    GetVolumePathNameW.restype = wintypes.BOOL

    GetVolumeNameForVolumeMountPointW = kernel32.GetVolumeNameForVolumeMountPointW
    GetVolumeNameForVolumeMountPointW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    GetVolumeNameForVolumeMountPointW.restype = wintypes.BOOL

    GetVolumeInformationW = kernel32.GetVolumeInformationW
    GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    GetVolumeInformationW.restype = wintypes.BOOL

    abs_path = os.path.abspath(path)
    buf_len = max(260, len(abs_path) + 16)
    mount_buf = ctypes.create_unicode_buffer(buf_len)

    if not GetVolumePathNameW(abs_path, mount_buf, len(mount_buf)):
        drive, _ = os.path.splitdrive(abs_path)
        if drive:
            mount_point = drive + "\\"
        else:
            err = ctypes.get_last_error()
            return None, None, None, None, f"GetVolumePathNameW failed (err={err})"
    else:
        mount_point = mount_buf.value

    guid_buf = ctypes.create_unicode_buffer(128)
    volume_guid: Optional[str] = None
    if GetVolumeNameForVolumeMountPointW(mount_point, guid_buf, len(guid_buf)):
        volume_guid = guid_buf.value

    serial_num = wintypes.DWORD(0)
    max_comp = wintypes.DWORD(0)
    fs_flags = wintypes.DWORD(0)
    fs_name_buf = ctypes.create_unicode_buffer(64)
    volume_serial: Optional[str] = None
    fs_type: Optional[str] = None
    note: Optional[str] = None

    if GetVolumeInformationW(
        mount_point,
        None,
        0,
        ctypes.byref(serial_num),
        ctypes.byref(max_comp),
        ctypes.byref(fs_flags),
        fs_name_buf,
        len(fs_name_buf),
    ):
        volume_serial = f"{serial_num.value:08X}"
        fs_type = fs_name_buf.value.strip() or None
    else:
        err = ctypes.get_last_error()
        note = f"GetVolumeInformationW failed (err={err})"

    return mount_point, volume_guid, volume_serial, fs_type, note


def detect_device_identity(root_path: str) -> DeviceIdentity:
    """Detect volume identity and filesystem type without modifying the path."""
    abs_root = os.path.abspath(root_path)

    if _WINDOWS_AVAILABLE:
        try:
            mount_point, volume_guid, volume_serial, fs_type, note = _windows_volume_info(abs_root)
            if volume_guid and volume_serial:
                device_id = f"win:{volume_guid}|{volume_serial}"
                certain = True
            elif volume_guid:
                device_id = f"win:{volume_guid}"
                certain = True
            elif volume_serial:
                device_id = f"win:serial:{volume_serial}|{mount_point or ''}"
                certain = True
            else:
                device_id = f"win:uncertain:{os.path.normcase(abs_root)}"
                certain = False
            return DeviceIdentity(
                root_path=abs_root,
                device_id=device_id,
                volume_guid=volume_guid,
                volume_serial=volume_serial,
                volume_mount=mount_point,
                fs_type=fs_type,
                identity_certain=certain,
                note=note,
            )
        except Exception as exc:  # pragma: no cover - defensive fallback
            return DeviceIdentity(
                root_path=abs_root,
                device_id=f"win:error:{os.path.normcase(abs_root)}",
                fs_type=None,
                identity_certain=False,
                note=f"Windows volume detection error: {exc}",
            )

    # Non-Windows fallback using st_dev
    try:
        st = os.stat(abs_root)
        return DeviceIdentity(
            root_path=abs_root,
            device_id=f"posix:dev:{st.st_dev}",
            volume_mount=None,
            fs_type=None,
            identity_certain=True,
            note="Non-Windows platform: filesystem type cannot be determined via Win32 API",
        )
    except OSError as exc:
        return DeviceIdentity(
            root_path=abs_root,
            device_id=f"posix:uncertain:{abs_root}",
            fs_type=None,
            identity_certain=False,
            note=f"stat failed: {exc}",
        )


def _fs_tolerance_ns(fs_type: Optional[str]) -> Optional[int]:
    """Map a filesystem name to its timestamp precision tolerance in nanoseconds."""
    if not fs_type:
        return None
    normalized = fs_type.strip().upper()
    if normalized == "NTFS":
        return TOLERANCE_NTFS_NS
    if normalized == "EXFAT":
        return TOLERANCE_EXFAT_NS
    if normalized in ("FAT32", "FAT", "FAT16", "FAT12"):
        return TOLERANCE_FAT32_NS
    return None


def resolve_mtime_tolerance(
    source_fs_type: Optional[str],
    target_fs_type: Optional[str],
    user_override_ns: Optional[int] = None,
) -> tuple[int, str]:
    """Return (tolerance_ns, reason) according to SPEC section 4.

    Rules:
    - User override takes precedence.
    - If either filesystem cannot be determined, use 0 ns.
    - Otherwise match the lower timestamp precision of source and target:
      NTFS-NTFS -> 0, either exFAT -> 10 ms, either FAT32/FAT -> 2 s.
    """
    if user_override_ns is not None:
        if user_override_ns < 0:
            raise ValueError("mtime tolerance must be non-negative")
        return user_override_ns, f"사용자 지정값 ({user_override_ns} ns)"

    src_tol = _fs_tolerance_ns(source_fs_type)
    dst_tol = _fs_tolerance_ns(target_fs_type)

    if src_tol is None or dst_tol is None:
        return (
            0,
            f"파일시스템 확인 불가 (source={source_fs_type or 'unknown'}, "
            f"target={target_fs_type or 'unknown'}) -> 0 ns 기본값 적용",
        )

    tol = max(src_tol, dst_tol)
    if tol == TOLERANCE_NTFS_NS:
        label = "NTFS 간 (0 ns)"
    elif tol == TOLERANCE_EXFAT_NS:
        label = "exFAT 포함 (10 ms)"
    else:
        label = "FAT 계열 포함 (2 s)"
    return tol, f"자동 감지: source={source_fs_type}, target={target_fs_type} -> {label}"
