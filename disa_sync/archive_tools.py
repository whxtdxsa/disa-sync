"""Only completed, locally journaled archive entries may be purged."""
import os
import stat
from datetime import datetime, timezone

from .registry import TargetLock, verify_target_identity
from .safe_fs import guard, assert_safe


def eligible(reg, journal, entries):
    jobs = {}
    result = {}
    for entry in entries:
        if entry.job_id not in jobs:
            job = journal.get_job(entry.job_id)
            completed = {}
            if job and job.target_id == reg.target_id and job.status == "DONE":
                for item in journal.get_job_items(job.job_id):
                    if item.state == "DONE" and item.archive_path:
                        completed[os.path.abspath(item.archive_path)] = datetime.fromisoformat(item.updated_at)
            jobs[entry.job_id] = completed
        date = jobs[entry.job_id].get(os.path.abspath(entry.full_path))
        if date:
            result[entry.full_path] = date
    return result


def purge(reg, journal, entries):
    verify_target_identity(reg, reg.target_root)
    root = os.path.abspath(reg.archive_root)
    assert_safe(os.path.dirname(reg.mgmt_dir), root)
    with TargetLock(reg, "archive-cleanup"):
        allowed = eligible(reg, journal, entries)
        for entry in entries:
            path = os.path.abspath(entry.full_path)
            if path not in allowed or os.path.commonpath([root, path]) != root:
                raise ValueError("미완료 또는 기록 없는 항목은 보호됩니다.")
            with guard((reg.mgmt_dir, path)):
                info = os.lstat(path)
                if not stat.S_ISREG(info.st_mode) or (
                    info.st_size, info.st_mtime_ns, info.st_ino, info.st_ctime_ns
                ) != (entry.size, entry.mtime_ns, entry.inode, entry.ctime_ns):
                    raise ValueError(f"목록 조회 이후 바뀐 파일입니다. {path}")
                os.unlink(path)

