"""Local SHA-256 verification shared by sync, recovery and Android transfers."""
import hashlib
import os


def hash_file_checked(full_path: str, chunk_size: int = 2 * 1024 * 1024) -> tuple[str, os.stat_result]:
    before = os.lstat(full_path)
    hasher = hashlib.sha256()
    with open(full_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    after = os.lstat(full_path)
    if (
        before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or (before.st_ino and after.st_ino and before.st_ino != after.st_ino)
    ):
        raise RuntimeError(f"해시 검증 중 파일 메타데이터가 변경되었습니다: {full_path}")
    return hasher.hexdigest(), after


def local_digest(path: str) -> str:
    return hash_file_checked(path)[0]
