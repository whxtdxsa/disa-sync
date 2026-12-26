"""휴대폰(ADB) 동기화 실행.

원칙: 덮어쓰지 않고 삭제하지 않는다. 바뀌거나 없어지는 파일은 휴대폰의
.DisaSync/archive/<작업ID>/ 로 옮긴다. 새 파일은 임시 위치에 올린 뒤
휴대폰에서 계산한 SHA-256 이 PC 원본과 같을 때만 제자리에 놓는다.
"""

from __future__ import annotations

import json
import os
import posixpath
import shlex
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

from . import phone_recovery
from .adb import AdbBackend, AdbError, find_adb
from .cache import HashCache, default_cache_path
from .executor import ExecutionProgress, ExecutionReport, ItemExecutionOutcome
from .file_digest import local_digest
from .models import ActionStatus, FileMetadata, PlanItem, SyncPlan
from .path_safety import join_rel_path

MARGIN_BYTES = 64 * 1024 * 1024


class Cancelled(RuntimeError):
    pass


def management_root(base: str) -> str:
    """대상과 같은 저장공간의 최상단에 둔다 (이름 변경만으로 옮길 수 있게)."""
    parts = base.split("/")
    if base.startswith("/storage/emulated/"):
        return "/".join(parts[:4]) + "/.DisaSync"
    top = "/sdcard" if parts[1] == "sdcard" else "/".join(parts[:3])
    return f"{top}/.DisaSync"


def default_log_dir() -> str:
    base = os.environ.get("LOCALAPPDATA")
    root = os.path.join(base, "DisaSync") if base else os.path.join(os.path.expanduser("~"), ".disa_sync")
    return os.path.join(root, "phone_logs")


class _Phone:
    """동기화에 필요한 최소한의 휴대폰 명령."""

    def __init__(self, backend: AdbBackend) -> None:
        self.backend = backend

    def sh(self, command: str) -> str:
        return self.backend._shell(command)

    def exists(self, path: str) -> bool:
        q = shlex.quote(path)
        return self.sh(f"if [ -e {q} ] || [ -L {q} ]; then echo y; else echo n; fi").strip() == "y"

    def refuse_links(self, path: str) -> None:
        """저장공간 아래 경로에 링크가 끼어 있으면 거부한다."""
        parts = path.split("/")
        levels = ["/".join(parts[:i]) for i in range(3, len(parts) + 1)]
        tests = "; ".join(f"[ -L {shlex.quote(p)} ] && echo link" for p in levels)
        if tests and "link" in self.sh(f"{tests}; true"):
            raise AdbError(f"링크가 있어 작업을 차단합니다: {path}")

    def sha256(self, path: str) -> str:
        return self.sh(f"sha256sum {shlex.quote(path)}").split(" ", 1)[0].lstrip("\\")

    def move(self, src: str, dst: str) -> None:
        """덮어쓰지 않는 이동. mv -n 은 건너뛰어도 성공으로 끝나므로 결과를 확인한다."""
        if self.exists(dst):
            raise AdbError(f"이미 파일이 있어 옮기지 않습니다: {dst}")
        self.refuse_links(dst)
        self.sh(f"mkdir -p {shlex.quote(posixpath.dirname(dst))} && mv -n {shlex.quote(src)} {shlex.quote(dst)}")
        if self.exists(src) or not self.exists(dst):
            raise AdbError(f"이동 결과를 확인하지 못했습니다: {src} -> {dst}")

    def push(self, local: str, remote: str, cancel: Optional[threading.Event]) -> None:
        proc = subprocess.Popen(
            [find_adb(), "-s", self.backend.serial, "push", local, remote],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        while True:
            try:
                _, err = proc.communicate(timeout=0.3)
                break
            except subprocess.TimeoutExpired:
                if cancel is not None and cancel.is_set():
                    proc.kill()
                    proc.communicate()
                    raise Cancelled("사용자 중단 (전송 도중)")
        if proc.returncode != 0:
            raise AdbError(f"전송 실패: {err.decode('utf-8', errors='replace').strip()}")


def _unchanged_source(plan: SyncPlan, item: PlanItem) -> str:
    path = join_rel_path(plan.source_root, item.rel_path)
    st = os.lstat(path)
    meta = item.source_meta
    if meta is None or os.path.islink(path) or st.st_size != meta.size or st.st_mtime_ns != meta.mtime_ns:
        raise RuntimeError(f"비교 이후 PC 파일이 바뀌었습니다. 다시 비교하세요: {item.rel_path}")
    return path


def _unchanged_target(phone: _Phone, rel: str, meta: Optional[FileMetadata]) -> None:
    now = phone.backend.stat(rel)
    if meta is None or (now.size, now.mtime_ns) != (meta.size, meta.mtime_ns):
        raise RuntimeError(f"비교 이후 휴대폰 파일이 바뀌었습니다. 다시 비교하세요: {rel}")


def execute_phone_plan(
    plan: SyncPlan,
    selected: set[str],
    *,
    approved: bool,
    confirm_mass_change: bool = False,
    record_path: Optional[str] = None,
    log_dir: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_callback: Optional[Callable[[ExecutionProgress], None]] = None,
) -> ExecutionReport:
    if not approved:
        raise RuntimeError("실행에는 명시적 승인이 필요합니다.")
    if plan.blocked:
        raise RuntimeError("차단된 계획은 실행할 수 없습니다: " + "; ".join(plan.block_reasons))
    if plan.mass_change_warning and not confirm_mass_change:
        raise RuntimeError("대량 변경 경고를 확인해야 실행할 수 있습니다.")

    backend = AdbBackend(plan.target_root)
    if backend.identity().device_id != plan.target_device.device_id:
        raise RuntimeError("비교했던 휴대폰과 다른 기기가 연결되어 있습니다.")
    phone = _Phone(backend)
    items = [i for i in plan.items if i.rel_path in selected and i.status.value in
             ("COPY", "UPDATE", "MOVE", "ARCHIVE", "CREATE_DIR")]

    job_dir = f"{management_root(backend.base)}/{plan.job_id}"
    log_dir = log_dir or default_log_dir()
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"{plan.job_id}.jsonl")
    report = ExecutionReport(job_id=plan.job_id, target_id=plan.target_device.device_id, manifest_path=log_path)
    report.verification_note = "휴대폰에서 계산한 SHA-256 이 PC 원본과 같은 것을 확인했습니다."
    total_bytes = sum(i.source_meta.size for i in items
                      if i.status in (ActionStatus.COPY, ActionStatus.UPDATE))
    sent = 0
    started = time.monotonic()

    def log(**entry) -> None:
        entry["at"] = datetime.now(timezone.utc).isoformat()
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def emit(rel: str, done: int) -> None:
        if progress_callback:
            speed = sent / max(time.monotonic() - started, 0.001)
            eta = (total_bytes - sent) / speed if speed > 0 else None
            progress_callback(ExecutionProgress(plan.job_id, rel, done, len(items), sent, total_bytes, speed, eta))

    def record(action, *args) -> None:
        """동기화 기록 실패는 실행 결과에 영향을 주지 않는다."""
        if not record_path:
            return
        try:
            with HashCache(record_path) as store:
                getattr(store, action)(plan.source_device, plan.target_device, *args)
        except (sqlite3.Error, OSError):
            pass

    for index, item in enumerate(items):
        rel = item.rel_path
        outcome = dict(item_index=index, action=item.status.value, rel_path=rel)
        if cancel_event is not None and cancel_event.is_set():
            report.aborted, report.abort_reason = True, "사용자 중단"
            report.cancelled.append(ItemExecutionOutcome(**outcome, state="CANCELLED", message="미실행"))
            continue
        emit(rel, index)
        dst = posixpath.join(backend.base, rel)
        archive: Optional[str] = None
        pending = None
        digest: Optional[str] = None
        try:
            log(phase="start", action=item.status.value, path=rel)
            phone.refuse_links(dst)
            if item.status in (ActionStatus.COPY, ActionStatus.UPDATE):
                local = _unchanged_source(plan, item)
                size = item.source_meta.size
                if item.status == ActionStatus.UPDATE:
                    _unchanged_target(phone, rel, item.target_meta)
                elif phone.exists(dst):
                    raise RuntimeError(f"휴대폰에 이미 같은 이름의 파일이 있습니다: {rel}")
                free = backend.free_space()
                if free is not None and free < size + MARGIN_BYTES:
                    raise RuntimeError("휴대폰의 여유 공간이 부족합니다.")
                record("mark_different", rel)  # 끝까지 성공해야 '동일'로 기록된다
                digest = local_digest(local)
                temp = f"{job_dir}/temp/{index:06d}.tmp"
                phone.refuse_links(temp)
                if phone.exists(temp):
                    raise RuntimeError("기존 임시 파일을 먼저 점검하세요.")
                pending = phone_recovery.begin(log_dir, backend, plan.job_id, index, rel,
                                               item.status == ActionStatus.UPDATE, digest)
                phone.sh(f"mkdir -p {shlex.quote(posixpath.dirname(temp))}")
                phone.push(local, temp, cancel_event)
                if phone.sha256(temp) != digest:
                    raise RuntimeError("전송한 파일의 해시가 PC 원본과 다릅니다.")
                _unchanged_source(plan, item)
                when = datetime.fromtimestamp(item.source_meta.mtime_ns // 10**9, timezone.utc)
                phone.sh(f"touch -m -d {when:%Y-%m-%dT%H:%M:%SZ} {shlex.quote(temp)} 2>/dev/null || true")
                if item.status == ActionStatus.UPDATE:
                    archive = f"{job_dir}/archive/{rel}"
                    log(phase="archive", path=rel, archive=archive)
                    _unchanged_target(phone, rel, item.target_meta)
                    phone.move(dst, archive)
                try:
                    phone.move(temp, dst)
                except OSError:
                    if archive and not phone.exists(dst):
                        phone.move(archive, dst)  # 설치에 실패하면 이전 파일을 되돌린다
                    raise
                sent += size
                report.total_bytes_transferred += size
            elif item.status == ActionStatus.MOVE:
                local = _unchanged_source(plan, item)
                old = posixpath.join(backend.base, item.target_old_rel_path)
                record("mark_different", rel)
                digest = local_digest(local)
                if phone.sha256(old) != digest:
                    raise RuntimeError("이동할 휴대폰 파일의 내용이 PC 파일과 다릅니다.")
                log(phase="move", path=rel, old=old)
                phone.move(old, dst)
            elif item.status == ActionStatus.ARCHIVE:
                _unchanged_target(phone, rel, item.target_meta)
                archive = f"{job_dir}/archive/{rel}"
                log(phase="archive", path=rel, archive=archive)
                from .presence import require_absent
                require_absent(plan.source_root, rel)
                phone.move(dst, archive)
            else:
                phone.sh(f"mkdir -p {shlex.quote(dst)}")

            if digest:
                saved = backend.stat(rel)
                if saved.size == item.source_meta.size:
                    record("put_record", item.source_meta, saved, digest)
                    report.records_saved += bool(record_path)
            log(phase="done", path=rel)
            if pending:
                pending.unlink()
            report.succeeded.append(ItemExecutionOutcome(
                **outcome, state="DONE", message="완료", sha256=digest, archive_path=archive))
        except Cancelled as exc:
            report.aborted, report.abort_reason = True, str(exc)
            log(phase="cancelled", path=rel)
            report.cancelled.append(ItemExecutionOutcome(**outcome, state="CANCELLED", message=str(exc)))
        except (OSError, RuntimeError) as exc:
            log(phase="failed", path=rel, error=str(exc))
            report.failed.append(ItemExecutionOutcome(
                **outcome, state="FAILED", message=str(exc), archive_path=archive))
            try:
                backend._shell("true")
            except OSError:
                report.aborted, report.abort_reason = True, "휴대폰 연결이 끊어졌습니다."
                for n, rest in enumerate(items[index+1:], index+1):
                    report.cancelled.append(ItemExecutionOutcome(item_index=n, action=rest.status.value,
                        rel_path=rest.rel_path, state="CANCELLED", message="연결 끊김 · 미실행"))
                break
        emit(rel, index + 1)

    report.duration_s = time.monotonic() - started
    return report
