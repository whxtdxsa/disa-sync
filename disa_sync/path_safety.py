"""Path validation, overlap checks, exclusion rules, and Unicode/case conflict detection."""

from __future__ import annotations

import os
import sys
import unicodedata
from collections import defaultdict
from typing import Iterable, Optional

from .models import ExclusionConfig, ScanIssue

MANAGEMENT_DIR_NAME = ".DisaSync"

WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

WINDOWS_INVALID_CHARS = frozenset('<>:"|?*')
WINDOWS_MAX_PATH_DEFAULT = 260


class PathSafetyError(ValueError):
    """Raised when source/target root configuration violates safety rules."""


def join_rel_path(root: str, rel_path: str) -> str:
    """Join root and POSIX-style relative path without altering filename characters."""
    if not rel_path:
        return root
    parts = [p for p in rel_path.split("/") if p]
    return os.path.join(root, *parts)


def make_rel_path(parent_rel: str, name: str) -> str:
    """Append an exact entry name to a POSIX-style relative path."""
    return f"{parent_rel}/{name}" if parent_rel else name


def _is_same_or_nested(path_a: str, path_b: str) -> bool:
    norm_a = os.path.normcase(os.path.normpath(path_a))
    norm_b = os.path.normcase(os.path.normpath(path_b))
    try:
        common = os.path.commonpath([norm_a, norm_b])
    except ValueError:
        return False
    return common == norm_a or common == norm_b


def validate_root_pair(
    source_root: str,
    target_root: str,
    cache_path: Optional[str] = None,
) -> tuple[str, str]:
    """Validate that source, target, management area, and cache paths do not overlap."""
    src_abs = os.path.abspath(source_root)
    dst_abs = os.path.abspath(target_root)
    src_real = os.path.realpath(src_abs)
    dst_real = os.path.realpath(dst_abs)

    if not os.path.exists(src_abs):
        raise PathSafetyError(f"원본 경로가 존재하지 않습니다: {src_abs}")
    if not os.path.isdir(src_abs):
        raise PathSafetyError(f"원본 경로가 디렉터리가 아닙니다: {src_abs}")
    if not os.path.exists(dst_abs):
        raise PathSafetyError(f"대상 경로가 존재하지 않습니다: {dst_abs}")
    if not os.path.isdir(dst_abs):
        raise PathSafetyError(f"대상 경로가 디렉터리가 아닙니다: {dst_abs}")

    if _is_same_or_nested(src_abs, dst_abs) or _is_same_or_nested(src_real, dst_real):
        raise PathSafetyError(
            f"원본과 대상이 동일하거나 중첩되어 있습니다: source={src_abs}, target={dst_abs}"
        )

    # Check if source or target is inside or equal to a .DisaSync management folder
    for label, path in (("원본", src_abs), ("대상", dst_abs)):
        parts = [p.casefold() for p in path.replace("/", "\\").split("\\") if p]
        if MANAGEMENT_DIR_NAME.casefold() in parts:
            raise PathSafetyError(
                f"{label} 경로가 관리 영역({MANAGEMENT_DIR_NAME})과 충돌합니다: {path}"
            )

    if cache_path:
        cache_abs = os.path.abspath(cache_path)
        cache_real = os.path.realpath(cache_abs)
        if _is_same_or_nested(cache_abs, src_abs) or _is_same_or_nested(cache_real, src_real):
            raise PathSafetyError(
                f"캐시 경로가 원본 폴더와 겹칠 수 없습니다: cache={cache_abs}, source={src_abs}"
            )
        if _is_same_or_nested(cache_abs, dst_abs) or _is_same_or_nested(cache_real, dst_real):
            raise PathSafetyError(
                f"캐시 경로가 대상 폴더와 겹칠 수 없습니다: cache={cache_abs}, target={dst_abs}"
            )

    return src_abs, dst_abs


def is_excluded_dir(name: str, rel_path: str, config: ExclusionConfig) -> bool:
    """Return True if a directory name matches configured exclusion folders."""
    excluded_dirs = config.normalized_dirs()
    if name.casefold() in excluded_dirs:
        return True
    if rel_path.casefold() in excluded_dirs:
        return True
    return False


def is_excluded_file(name: str, config: ExclusionConfig) -> bool:
    """Return True if a file extension matches configured exclusion patterns."""
    excluded_exts = config.normalized_extensions()
    if not excluded_exts:
        return False
    _, ext = os.path.splitext(name)
    return ext.casefold() in excluded_exts


def validate_entry_path(
    root: str,
    rel_path: str,
    *,
    is_windows: Optional[bool] = None,
    max_path_length: int = WINDOWS_MAX_PATH_DEFAULT,
) -> list[ScanIssue]:
    """Validate a relative path for traversal, reserved names, invalid chars, and long paths."""
    if is_windows is None:
        is_windows = sys.platform == "win32"

    issues: list[ScanIssue] = []

    if not rel_path or rel_path.startswith("/") or rel_path.startswith("\\"):
        issues.append(
            ScanIssue(rel_path, "path_validation", "ERROR", "비정상적인 절대/빈 상대 경로")
        )
        return issues

    parts = rel_path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            issues.append(
                ScanIssue(rel_path, "path_validation", "ERROR", f"경로 탈출 또는 비정상 세그먼트: {part!r}")
            )
            continue

        if any(ord(ch) < 32 for ch in part) or "\\" in part or "/" in part:
            issues.append(
                ScanIssue(rel_path, "path_validation", "CONFLICT", f"지원하지 않는 제어/구분 문자 포함: {part!r}")
            )

        if is_windows:
            if any(ch in WINDOWS_INVALID_CHARS for ch in part):
                issues.append(
                    ScanIssue(rel_path, "path_validation", "CONFLICT", f"Windows 금지 문자 포함: {part!r}")
                )
            if part.endswith(" ") or part.endswith("."):
                issues.append(
                    ScanIssue(rel_path, "path_validation", "CONFLICT", f"Windows 비권장 끝 문자(공백/점): {part!r}")
                )
            base_name = part.split(".", 1)[0].upper()
            if base_name in WINDOWS_RESERVED_NAMES:
                issues.append(
                    ScanIssue(rel_path, "path_validation", "CONFLICT", f"Windows 예약 장치 이름: {part!r}")
                )

    if is_windows:
        full_path = join_rel_path(root, rel_path)
        if not full_path.startswith("\\\\?\\") and len(full_path) >= max_path_length:
            issues.append(
                ScanIssue(
                    rel_path,
                    "path_validation",
                    "CONFLICT",
                    f"긴 경로 ({len(full_path)}자 >= {max_path_length}자)",
                )
            )

    return issues


def detect_unicode_and_case_conflicts(
    source_paths: Iterable[str],
    target_paths: Iterable[str],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Detect exact-string-different paths that collide under NFC or casefold.

    Returns (nfc_conflicts, case_conflicts) where each dict maps a conflicting
    exact rel_path to a list of peer/description strings.
    IMPORTANT: This never normalizes paths used for file I/O.
    """
    src_set = set(source_paths)
    dst_set = set(target_paths)
    all_paths = src_set | dst_set

    nfc_groups: dict[str, set[str]] = defaultdict(set)
    case_groups: dict[str, set[str]] = defaultdict(set)

    for rel in all_paths:
        nfc_key = unicodedata.normalize("NFC", rel)
        nfc_groups[nfc_key].add(rel)
        case_key = nfc_key.casefold()
        case_groups[case_key].add(rel)

    nfc_conflicts: dict[str, list[str]] = defaultdict(list)
    for group in nfc_groups.values():
        if len(group) > 1:
            sorted_group = sorted(group)
            for rel in sorted_group:
                others = [p for p in sorted_group if p != rel]
                nfc_conflicts[rel].append(
                    f"유니코드 정규화(NFC/NFD) 충돌: {', '.join(repr(o) for o in others)}"
                )

    case_conflicts: dict[str, list[str]] = defaultdict(list)
    for group in case_groups.values():
        if len(group) > 1:
            sorted_group = sorted(group)
            for rel in sorted_group:
                # Avoid duplicating pure NFC/NFD pairs as case conflicts
                rel_nfc = unicodedata.normalize("NFC", rel)
                others = [
                    p
                    for p in sorted_group
                    if p != rel and unicodedata.normalize("NFC", p) != rel_nfc
                ]
                if others:
                    case_conflicts[rel].append(
                        f"대소문자 충돌: {', '.join(repr(o) for o in others)}"
                    )

    return dict(nfc_conflicts), dict(case_conflicts)
