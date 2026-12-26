"""StorageBackend abstraction and read-only LocalBackend (V0.1)."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import time
from abc import ABC, abstractmethod
from typing import Iterator, Optional

from .fs_info import detect_device_identity
from .models import BackendCapabilities, DeviceIdentity, EntryKind, FileMetadata
from .path_safety import join_rel_path

DEFAULT_HASH_CHUNK_SIZE = 2 * 1024 * 1024  # 2 MiB (SPEC section 8.2: initial 1-4 MiB)
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


class ReadOnlyBackendError(PermissionError):
    """Raised when a write operation is attempted on a read-only backend."""


class FileChangedDuringReadError(RuntimeError):
    """Raised when a file's metadata changes before/after SHA-256 computation."""


def is_reparse_point(st: os.stat_result, is_symlink: bool = False) -> bool:
    """Return True if stat result represents a symlink, junction, or reparse point."""
    if is_symlink or stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _REPARSE_ATTR)


def stat_to_metadata(rel_path: str, st: os.stat_result, is_symlink: bool = False) -> FileMetadata:
    if is_reparse_point(st, is_symlink=is_symlink):
        kind = EntryKind.REPARSE
    elif stat.S_ISDIR(st.st_mode):
        kind = EntryKind.DIR
    elif stat.S_ISREG(st.st_mode):
        kind = EntryKind.FILE
    else:
        kind = EntryKind.OTHER

    file_id = st.st_ino if getattr(st, "st_ino", 0) else None
    ctime_ns = getattr(st, "st_ctime_ns", None)
    return FileMetadata(
        rel_path=rel_path,
        kind=kind,
        size=st.st_size if kind == EntryKind.FILE else 0,
        mtime_ns=st.st_mtime_ns,
        ctime_ns=ctime_ns,
        file_id=file_id,
    )


class StorageBackend(ABC):
    """Abstract storage interface using relative paths only."""

    @abstractmethod
    def capabilities(self) -> BackendCapabilities:
        ...

    @abstractmethod
    def identity(self) -> DeviceIdentity:
        ...

    @abstractmethod
    def list(self, rel_dir: str = "") -> Iterator[tuple[str, FileMetadata]]:
        """Yield (entry_name, FileMetadata) for direct children of rel_dir."""
        ...

    @abstractmethod
    def stat(self, rel_path: str) -> FileMetadata:
        ...

    @abstractmethod
    def hash(self, rel_path: str) -> tuple[str, FileMetadata]:
        """Return (sha256_hex, verified_metadata)."""
        ...

    @abstractmethod
    def free_space(self) -> Optional[int]:
        ...

    @abstractmethod
    def copy(self, src_rel: str, dst_rel: str) -> None:
        ...

    @abstractmethod
    def move(self, src_rel: str, dst_rel: str) -> None:
        ...


class LocalBackend(StorageBackend):
    """Local filesystem backend. Read-only in V0.1."""

    def __init__(
        self,
        root_path: str,
        *,
        read_only: bool = True,
        chunk_size: int = DEFAULT_HASH_CHUNK_SIZE,
    ) -> None:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self.root_path = os.path.abspath(root_path)
        self._read_only = read_only
        self._chunk_size = chunk_size
        self._identity: Optional[DeviceIdentity] = None
        self.scan_progress = None
        self.scan_side = ""

    def identity(self) -> DeviceIdentity:
        if self._identity is None:
            self._identity = detect_device_identity(self.root_path)
        return self._identity

    def capabilities(self) -> BackendCapabilities:
        ident = self.identity()
        return BackendCapabilities(
            read_only=self._read_only,
            supports_copy=not self._read_only,
            supports_move=not self._read_only,
            supports_hash=True,
            supports_free_space=True,
            supports_file_id=True,
            supports_resume_inside_file=False,
            fs_type=ident.fs_type,
        )

    def _full_path(self, rel_path: str) -> str:
        return join_rel_path(self.root_path, rel_path)

    def list(self, rel_dir: str = "") -> Iterator[tuple[str, FileMetadata]]:
        target_dir = self._full_path(rel_dir)
        with os.scandir(target_dir) as it:
            for entry in it:
                if self.scan_progress:
                    self.scan_progress.check()
                entry_rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                is_link = entry.is_symlink()
                st = entry.stat(follow_symlinks=False)
                yield entry.name, stat_to_metadata(entry_rel, st, is_symlink=is_link)

    def stat(self, rel_path: str) -> FileMetadata:
        full = self._full_path(rel_path)
        st = os.lstat(full)
        return stat_to_metadata(rel_path, st, is_symlink=stat.S_ISLNK(st.st_mode))

    def hash(self, rel_path: str) -> tuple[str, FileMetadata]:
        if self.scan_progress:
            self.scan_progress.check()
        full = self._full_path(rel_path)
        before_st = os.lstat(full)
        before_meta = stat_to_metadata(rel_path, before_st, is_symlink=stat.S_ISLNK(before_st.st_mode))
        if before_meta.kind != EntryKind.FILE:
            raise ValueError(f"일반 파일이 아니므로 해시를 계산할 수 없습니다: {rel_path}")

        hasher = hashlib.sha256()
        progress = self.scan_progress
        done = 0
        started = time.monotonic()
        if progress:
            progress.emit(self.scan_side + " SHA-256", rel_path, 0, before_meta.size, force=True)
        with open(full, "rb") as f:
            while True:
                if progress:
                    progress.check()
                chunk = f.read(self._chunk_size)
                if not chunk:
                    break
                hasher.update(chunk)
                done += len(chunk)
                if progress:
                    progress.add_bytes(len(chunk))
                    progress.emit(self.scan_side + " SHA-256", rel_path, done, before_meta.size, done/max(time.monotonic()-started, .001))

        after_st = os.lstat(full)
        after_meta = stat_to_metadata(rel_path, after_st, is_symlink=stat.S_ISLNK(after_st.st_mode))

        if (
            before_meta.kind != after_meta.kind
            or before_meta.size != after_meta.size
            or before_meta.mtime_ns != after_meta.mtime_ns
            or (
                before_meta.file_id is not None
                and after_meta.file_id is not None
                and before_meta.file_id != after_meta.file_id
            )
        ):
            raise FileChangedDuringReadError(
                f"해시 계산 중 파일 메타데이터가 변경되었습니다: {rel_path}"
            )

        return hasher.hexdigest(), after_meta

    def free_space(self) -> Optional[int]:
        try:
            usage = shutil.disk_usage(self.root_path)
            return int(usage.free)
        except OSError:
            return None

    def copy(self, src_rel: str, dst_rel: str) -> None:
        raise ReadOnlyBackendError("V0.1 백엔드는 읽기 전용이며 copy를 허용하지 않습니다.")

    def move(self, src_rel: str, dst_rel: str) -> None:
        raise ReadOnlyBackendError("V0.1 백엔드는 읽기 전용이며 move를 허용하지 않습니다.")
