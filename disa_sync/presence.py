import os
from .safe_fs import assert_safe
from .path_safety import join_rel_path


def require_absent(root, rel):
    path = join_rel_path(root, rel)
    assert_safe(root, path)
    try:
        os.lstat(path)
    except FileNotFoundError:
        os.stat(root)
        return
    raise RuntimeError(f"원본이 다시 생성되어 격리하지 않았습니다: {rel}")
