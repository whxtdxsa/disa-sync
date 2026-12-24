"""Link/junction guards shared by every operation that reads or changes files.

assert_safe() rejects any symlink, junction or other reparse point from the
managed root down to the leaf. guard() additionally holds Windows handles on the
existing directories (without FILE_SHARE_DELETE) so they cannot be renamed or
removed and replaced while the operation runs. Ancestors above the root are not
checked. On non-Windows platforms only the check is performed.
"""

from __future__ import annotations

import os
import stat
import sys
from contextlib import contextmanager
from typing import Iterator

from .path_safety import PathSafetyError

_REPARSE_POINT = 0x400


class UnsafePathError(PathSafetyError, RuntimeError):
    """A path left its managed root or contains a link/junction."""


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def _chain(root: str, path: str) -> list[str]:
    """Return [root, ..., path], refusing paths outside root."""
    root_abs, path_abs = os.path.abspath(root), os.path.abspath(path)
    try:
        rel = os.path.relpath(path_abs, root_abs)
    except ValueError:
        raise UnsafePathError(f"경로가 관리 루트를 벗어납니다: {path_abs}")
    parts = [] if rel == os.curdir else rel.split(os.sep)
    if os.pardir in parts:
        raise UnsafePathError(f"경로가 관리 루트를 벗어납니다: {path_abs}")
    chain = [root_abs]
    for part in parts:
        chain.append(os.path.join(chain[-1], part))
    return chain


def _check_one(current: str) -> bool:
    """Reject a link at this one component; return False if it does not exist."""
    try:
        st = os.lstat(current)
    except FileNotFoundError:
        return False
    if _is_link(st):
        raise UnsafePathError(f"링크 또는 정션이 있어 작업을 차단합니다: {current}")
    return True


def _check_chain(components: list[str]) -> None:
    for current in components:
        if not _check_one(current):
            return


def assert_safe(root: str, path: str) -> None:
    _check_chain(_chain(root, path))


def safe_makedirs(root: str, directory: str) -> None:
    """Create directories one level at a time without ever passing through a link."""
    chain = _chain(root, directory)
    _check_one(chain[0])
    for current in chain[1:]:
        try:
            os.mkdir(current)
        except FileExistsError:
            if not os.path.isdir(current):
                _check_one(current)
                raise
        # Parents were checked in earlier iterations; check only the new level.
        _check_one(current)


def _hold_directory(path: str):
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    close = kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    handle = create(
        path,
        0x0001,  # FILE_LIST_DIRECTORY
        0x0001 | 0x0002,  # share read/write, NOT delete
        None,
        3,  # OPEN_EXISTING
        0x02000000 | 0x00200000,  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise UnsafePathError(f"디렉터리를 고정할 수 없습니다(err={ctypes.get_last_error()}): {path}")
    return lambda: close(handle)


@contextmanager
def guard(*pairs: tuple[str, str]) -> Iterator[None]:
    """Guard (root, path) pairs for the duration of a file operation."""
    releases = []
    try:
        for root, path in pairs:
            chain = _chain(root, path)
            held = 0
            if sys.platform == "win32":
                for directory in chain[:-1]:
                    if not os.path.isdir(directory):
                        break
                    releases.append(_hold_directory(directory))
                    # Held ancestors cannot be swapped, so one check per level is enough.
                    _check_one(directory)
                    held += 1
            _check_chain(chain[held:])
        yield
    finally:
        for release in reversed(releases):
            release()
