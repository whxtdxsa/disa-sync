"""Safe V0.2 execution engine with temp copy, streaming hash, fsync verify, archive isolation, and restore."""

from __future__ import annotations

import hashlib
from .file_digest import hash_file_checked as _hash_file_direct
import json
import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Callable, Optional

from .approval import (
    ApprovedItem,
    ApprovedPlan,
    PlanApprovalError,
    metadata_matches_expected,
    verify_approved_plan,
)
from .cache import HashCache
from .journal import DurableJournal, JournalItem, JournalState, write_recovery_manifest
from .models import ActionStatus, DeviceIdentity, EntryKind, FileMetadata
from .path_safety import PathSafetyError, join_rel_path, validate_root_pair
from .fs_info import detect_device_identity as detect_source_identity
from .safe_fs import assert_safe, guard, safe_makedirs
from .registry import (
    TargetLock,
    TargetRegistration,
    TargetVerificationError,
    unique_archive_path,
    verify_target_identity,
)
from .storage import DEFAULT_HASH_CHUNK_SIZE, LocalBackend, stat_to_metadata

# Safety margin added on top of temp copy + archive retention space estimate
DEFAULT_SPACE_SAFETY_MARGIN_BYTES = 16 * 1024 * 1024  # 16 MiB

FaultHook = Callable[[str, JournalItem], None]
ProgressCallback = Callable[["ExecutionProgress"], None]


class ExecutionAbortedError(RuntimeError):
    """Raised internally on simulated hard crash or cancellation."""


class InsufficientSpaceError(RuntimeError):
    """Raised when conservative free space check fails."""


@dataclass
class ExecutionProgress:
    job_id: str
    current_rel_path: str
    completed_files: int
    total_files: int
    transferred_bytes: int
    total_bytes: int
    bytes_per_second: float
    eta_seconds_estimate: Optional[float]


@dataclass
class ItemExecutionOutcome:
    item_index: int
    action: str
    rel_path: str
    state: str
    message: str
    bytes_transferred: int = 0
    sha256: Optional[str] = None
    archive_path: Optional[str] = None


@dataclass
class ExecutionReport:
    job_id: str
    target_id: str
    succeeded: list[ItemExecutionOutcome] = field(default_factory=list)
    skipped_done: list[ItemExecutionOutcome] = field(default_factory=list)
    failed: list[ItemExecutionOutcome] = field(default_factory=list)
    cancelled: list[ItemExecutionOutcome] = field(default_factory=list)
    recovery_required: list[ItemExecutionOutcome] = field(default_factory=list)
    aborted: bool = False
    abort_reason: Optional[str] = None
    duration_s: float = 0.0
    total_bytes_transferred: int = 0
    records_saved: int = 0
    manifest_path: Optional[str] = None
    verification_note: str = (
        "복사 후 flush/fsync 및 재읽기 SHA-256 검증 수행 "
        "(OS 파일 캐시 우회 미적용 — 물리 매체 직접 재읽기는 보장하지 않음)"
    )


def _lstat_meta(root: str, rel_path: str) -> FileMetadata:
    full = join_rel_path(root, rel_path)
    assert_safe(root, full)
    st = os.lstat(full)
    return stat_to_metadata(rel_path, st, is_symlink=stat.S_ISLNK(st.st_mode))


def _move_no_overwrite(src_path: str, dst_path: str, *, src_root: str, dst_root: str) -> None:
    """Move a file on the same volume without ever overwriting or following links."""
    assert_safe(dst_root, dst_path)
    if os.path.lexists(dst_path):
        raise FileExistsError(f"대상 경로에 이미 예상치 못한 파일이 존재합니다 (덮어쓰기 차단): {dst_path}")
    safe_makedirs(dst_root, os.path.dirname(dst_path))
    with guard((src_root, src_path), (dst_root, dst_path)):
        if sys.platform == "win32":
            # Windows rename fails if the destination exists (MoveFileEx without replace).
            os.rename(src_path, dst_path)
        else:
            # POSIX rename overwrites silently; link() fails atomically instead.
            os.link(src_path, dst_path)
            os.unlink(src_path)


def _verify_same_file(
    root: str, path: str, before: os.stat_result, digest: Optional[str], fs_type: Optional[str], chunk_size: int
) -> None:
    """Confirm the file at path is the one that was verified before the rename."""
    assert_safe(root, path)
    after = os.lstat(path)
    if before.st_ino and (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino):
        return
    stable_ids = (fs_type or "").upper() in ("NTFS", "REFS") or sys.platform != "win32"
    if stable_ids and before.st_ino:
        raise RuntimeError(f"이동 후 파일 식별 정보가 다릅니다(파일 교체 의심): {path}")
    # FAT/exFAT file IDs may change on rename, so compare content instead.
    if not digest or _hash_file_direct(path, chunk_size)[0] != digest:
        raise RuntimeError(f"이동 후 파일 내용 확인 실패: {path}")


def _write_item_record(reg: TargetRegistration, jitem: JournalItem) -> None:
    """Write the per-item diagnostic record on this PC."""
    job_dir = os.path.join(reg.logs_root, f"job-{jitem.job_id}")
    safe_makedirs(reg.logs_root, job_dir)
    final = os.path.join(job_dir, f"item-{jitem.item_index:06d}.json")
    tmp = f"{final}.{uuid.uuid4().hex[:8]}.tmp"
    with guard((reg.logs_root, tmp), (reg.logs_root, final)):
        with open(tmp, "x", encoding="utf-8") as f:
            json.dump(asdict(jitem), f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)


def _temp_file_path(temp_job_dir: str, item_index: int, rel_path: str) -> str:
    tag = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:12]
    return os.path.join(temp_job_dir, f"{item_index:06d}-{tag}.tmp")


def _default_free_space(path: str) -> int:
    return int(shutil.disk_usage(path).free)


def _preserve_mtime(root: str, full_path: str, mtime_ns: Optional[int]) -> None:
    if mtime_ns is None:
        return
    try:
        with guard((root, full_path)):
            os.utime(full_path, ns=(mtime_ns, mtime_ns))
    except OSError:
        pass


def _make_journal_item(plan: ApprovedPlan, item: ApprovedItem) -> JournalItem:
    return JournalItem(
        job_id=plan.job_id,
        target_id=plan.target_id,
        item_index=item.item_index,
        action=item.status,
        rel_path=item.rel_path,
        target_old_rel_path=item.target_old_rel_path,
        temp_path=None,
        archive_path=None,
        expected_size=item.expected_src_size if item.status in ("COPY", "UPDATE", "MOVE") else item.expected_dst_size,
        expected_src_mtime_ns=item.expected_src_mtime_ns,
        expected_dst_mtime_ns=item.expected_dst_mtime_ns,
        expected_dst_ctime_ns=item.expected_dst_ctime_ns,
        expected_dst_file_id=item.expected_dst_file_id,
        expected_sha256=item.source_sha256 or item.target_sha256,
        actual_sha256=None,
        state=JournalState.PLANNED.value,
        error_message=None,
        updated_at="",
    )


def _copy_stream_and_verify(
    src_full: str,
    temp_full: str,
    *,
    chunk_size: int,
    expected_sha256: Optional[str],
    cancel_event: Optional[threading.Event],
    on_bytes: Callable[[int], None],
    network_fast: bool = False,
) -> tuple[str, int]:
    """Copy source -> temp while computing SHA-256, fsync temp, then re-read temp to verify SHA-256."""

    src_hasher = hashlib.sha256()
    bytes_written = 0

    with open(src_full, "rb") as sf, open(temp_full, "xb") as tf:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise ExecutionAbortedError("사용자 중단 요청 (복사 도중)")
            chunk = sf.read(chunk_size)
            if not chunk:
                break
            src_hasher.update(chunk)
            tf.write(chunk)
            bytes_written += len(chunk)
            on_bytes(len(chunk))
        tf.flush()
        os.fsync(tf.fileno())

    src_digest = src_hasher.hexdigest()
    if expected_sha256 and src_digest != expected_sha256:
        raise RuntimeError(
            f"승인 계획 해시 불일치: expected={expected_sha256}, actual={src_digest}"
        )

    if network_fast:
        return src_digest, bytes_written

    # Re-read temp file and compare SHA-256 (per SPEC sections 7 & 8.2)
    tmp_digest, tmp_stat = _hash_file_direct(temp_full, chunk_size)
    if tmp_stat.st_size != bytes_written:
        raise RuntimeError(
            f"임시 파일 크기 불일치: written={bytes_written}, temp={tmp_stat.st_size}"
        )
    if tmp_digest != src_digest:
        raise RuntimeError(
            f"임시 파일 SHA-256 검증 실패: src={src_digest}, temp={tmp_digest}"
        )

    return src_digest, bytes_written


def _mark_pending(record_path, source_ident, target_ident, items) -> None:
    """올릴 항목을 먼저 '다름'으로 표시한다. 성공한 항목만 다시 기록되므로,
    실패·중단된 파일이 크기가 같다는 이유로 '동일' 처리되지 않는다."""
    try:
        with HashCache(record_path) as store:
            for item in items:
                if item.status in ("COPY", "UPDATE", "MOVE"):
                    store.mark_different(source_ident, target_ident, item.rel_path)
    except (sqlite3.Error, OSError):
        pass


def _save_records(record_path, source_ident, target_ident, src_abs, dst_abs, plan, outcomes, network_fast=False) -> int:
    """검증을 마친 COPY/UPDATE/MOVE 결과를 비교 때와 같은 목록 조회 값으로 기록한다."""
    done = [o for o in outcomes if o.action in ("COPY", "UPDATE", "MOVE") and o.sha256]
    if not done:
        return 0
    items = {it.item_index: it for it in plan.items}
    backends = (LocalBackend(src_abs), LocalBackend(dst_abs))
    listings: dict[tuple[int, str], dict[str, FileMetadata]] = {}

    def _listed(side: int, rel: str) -> Optional[FileMetadata]:
        parent, _, name = rel.rpartition("/")
        if (side, parent) not in listings:
            listings[(side, parent)] = dict(backends[side].list(parent))
        return listings[(side, parent)].get(name)

    saved = 0
    try:
        with HashCache(record_path) as store:
            for outcome in done:
                item = items[outcome.item_index]
                try:
                    src, dst = _listed(0, item.rel_path), _listed(1, item.rel_path)
                except OSError:
                    continue
                if src is None or dst is None or src.size != dst.size:
                    continue
                # 승인 이후 원본이 바뀌었으면 기록하지 않는다.
                if src.size != item.expected_src_size or (
                    src.mtime_ns != item.expected_src_mtime_ns
                ):
                    continue
                saved += store.put_record(source_ident, target_ident, src, dst, outcome.sha256, assumed=network_fast)
    except (sqlite3.Error, OSError):
        pass
    return saved


def execute_approved_plan(
    plan: ApprovedPlan,
    reg: TargetRegistration,
    journal: DurableJournal,
    *,
    chunk_size: int = DEFAULT_HASH_CHUNK_SIZE,
    cancel_event: Optional[threading.Event] = None,
    fault_hook: Optional[FaultHook] = None,
    progress_callback: Optional[ProgressCallback] = None,
    notify_item_start: bool = False,
    free_space_provider: Optional[Callable[[str], int]] = None,
    current_target_identity: Optional[DeviceIdentity] = None,
    space_safety_margin_bytes: int = DEFAULT_SPACE_SAFETY_MARGIN_BYTES,
    record_path: Optional[str] = None,
    network_fast: bool = False,
    limit_mib: float = 0,
) -> ExecutionReport:
    """Execute only selected items of a verified ApprovedPlan under target lock & durable journal."""
    t_start = time.perf_counter()
    verify_approved_plan(plan)

    if plan.target_id != reg.target_id:
        raise TargetVerificationError(
            f"승인 계획의 target_id({plan.target_id})와 등록 target_id({reg.target_id})가 다릅니다."
        )

    # Re-validate root paths and ensure journal DB is outside source & target
    src_abs, dst_abs = validate_root_pair(plan.source_root, plan.target_root, cache_path=record_path)
    journal.ensure_outside(src_abs, dst_abs)

    # Verify target identity BEFORE locking/writing (blocks different device on same drive letter)
    target_ident = verify_target_identity(reg, dst_abs, current_identity=current_target_identity)

    source_ident = detect_source_identity(src_abs)
    if not source_ident.identity_certain or source_ident.device_id != plan.source_device_id:
        raise TargetVerificationError(
            f"원본 장치가 승인 당시와 다르거나 확인할 수 없습니다: 승인={plan.source_device_id}, 현재={source_ident.device_id}"
        )
    reg.prepare_logs(src_abs)
    for managed in (reg.temp_root, reg.archive_root, reg.lock_file):
        assert_safe(reg.mgmt_dir, managed)

    free_fn = free_space_provider or _default_free_space
    report = ExecutionReport(job_id=plan.job_id, target_id=reg.target_id)
    if network_fast:
        report.verification_note = "원격 고속 전송 · 원본 SHA-256 및 전송 크기 확인, 대상 내용 재검증 생략"
    selected_items = [it for it in plan.items if it.selected]
    total_bytes_planned = sum(
        (it.expected_src_size or 0) for it in selected_items if it.status in ("COPY", "UPDATE")
    )
    transferred_so_far = 0
    completed_count = 0
    last_ui_update = 0.0

    def _emit_progress(current_rel: str, force: bool = False) -> None:
        nonlocal last_ui_update
        if progress_callback is None:
            return
        now = time.perf_counter()
        if not force and (now - last_ui_update) < 0.1:
            return
        last_ui_update = now
        elapsed = max(now - t_start, 1e-6)
        bps = transferred_so_far / elapsed
        remaining = max(0, total_bytes_planned - transferred_so_far)
        eta = (remaining / bps) if bps > 0 else None
        progress_callback(
            ExecutionProgress(
                job_id=plan.job_id,
                current_rel_path=current_rel,
                completed_files=completed_count,
                total_files=len(selected_items),
                transferred_bytes=transferred_so_far,
                total_bytes=total_bytes_planned,
                bytes_per_second=bps,
                eta_seconds_estimate=eta,
            )
        )

    def _trigger_fault(stage: str, jitem: JournalItem) -> None:
        if fault_hook is not None:
            fault_hook(stage, jitem)

    def _bump_bytes(n: int) -> None:
        nonlocal transferred_so_far
        transferred_so_far += n
        if limit_mib > 0:
            delay = transferred_so_far / (limit_mib * 1048576) - (time.perf_counter() - t_start)
            if delay > 0:
                (cancel_event or threading.Event()).wait(delay)
        _emit_progress(item.rel_path)

    temp_job_dir = os.path.join(reg.temp_root, plan.job_id)
    archive_job_dir = os.path.join(reg.archive_root, plan.job_id)

    with TargetLock(reg, plan.job_id):
        # Conservative initial free-space check (temp copy + retained archive cost + safety margin)
        required_initial = sum(
            (it.expected_src_size or 0)
            for it in selected_items
            if it.status in ("COPY", "UPDATE")
        ) + space_safety_margin_bytes
        if selected_items and any(it.status in ("COPY", "UPDATE") for it in selected_items):
            free_now = free_fn(dst_abs)
            if free_now < required_initial:
                raise InsufficientSpaceError(
                    f"대상 여유 공간 부족: 필요(보수적)={required_initial} B, 가용={free_now} B"
                )


        journal.open()
        from .pending import protected
        holds = journal.holds()
        blocked = protected(r for r in journal.get_unfinished_items(reg.target_id)
                            if (r.job_id != plan.job_id and r.state != "FAILED") or (r.job_id, r.item_index) in holds)
        if any(blocked(it) for it in selected_items):
            raise RuntimeError("미완료 작업과 경로가 겹칩니다. 다시 스캔하세요.")
        journal.upsert_job(
            job_id=plan.job_id,
            target_id=reg.target_id,
            source_root=src_abs,
            target_root=dst_abs,
            plan_digest=plan.plan_digest,
            status="RUNNING",
        )

        # Ensure all selected items exist in journal (preserve already DONE items on resume)
        journal_items: list[JournalItem] = []
        for item in selected_items:
            existing = journal.get_item(plan.job_id, item.item_index)
            if existing is not None:
                journal_items.append(existing)
            else:
                new_jitem = _make_journal_item(plan, item)
                journal.put_item(new_jitem)
                journal_items.append(new_jitem)

        if record_path:
            _mark_pending(record_path, source_ident, target_ident,
                          (it for it, row in zip(selected_items, journal_items) if row.state != "DONE"))
        manifest_path = write_recovery_manifest(reg.logs_root, plan.job_id, reg.target_id, dst_abs, journal_items)
        report.manifest_path = manifest_path

        try:
            for item, jitem in zip(selected_items, journal_items):
                # Skip already DONE items (never re-copy on re-run / resume)
                if jitem.state == JournalState.DONE.value:
                    completed_count += 1
                    report.skipped_done.append(
                        ItemExecutionOutcome(
                            item_index=item.item_index,
                            action=item.status,
                            rel_path=item.rel_path,
                            state=jitem.state,
                            message="이미 완료됨 (재복사 건너뜀)",
                            sha256=jitem.actual_sha256,
                            archive_path=jitem.archive_path,
                        )
                    )
                    continue

                # An interrupted item must go through recovery first. Re-running it here
                # would overwrite the journal state that recovery depends on.
                if jitem.state in (
                    JournalState.ARCHIVE_INTENT.value,
                    JournalState.ARCHIVED.value,
                    JournalState.INSTALL_INTENT.value,
                    JournalState.INSTALLED.value,
                    JournalState.RECOVERY_REQUIRED.value,
                ):
                    report.recovery_required.append(
                        ItemExecutionOutcome(
                            item_index=item.item_index,
                            action=item.status,
                            rel_path=item.rel_path,
                            state=jitem.state,
                            message="중단된 작업입니다. 다시 실행하기 전에 복구(recover)를 먼저 하세요.",
                            archive_path=jitem.archive_path,
                        )
                    )
                    continue

                if cancel_event is not None and cancel_event.is_set():
                    journal.update_item_state(jitem, JournalState.CANCELLED, error_message="사용자 중단")
                    report.cancelled.append(
                        ItemExecutionOutcome(
                            item_index=item.item_index,
                            action=item.status,
                            rel_path=item.rel_path,
                            state=JournalState.CANCELLED.value,
                            message="사용자 중단으로 미실행",
                        )
                    )
                    report.aborted = True
                    report.abort_reason = "사용자 중단"
                    continue

                if notify_item_start:
                    _emit_progress(item.rel_path, force=True)
                else:
                    last_ui_update = 0.0

                # Re-verify target device identity before each item (catches disconnect/swap mid-run)
                verify_target_identity(reg, dst_abs, current_identity=current_target_identity)

                try:
                    if item.status in ("COPY", "UPDATE"):
                        outcome = _execute_copy_or_update(
                            reg=reg,
                            network_fast=network_fast,
                            is_update=item.status == "UPDATE",
                            item=item,
                            jitem=jitem,
                            src_abs=src_abs,
                            dst_abs=dst_abs,
                            temp_job_dir=temp_job_dir,
                            archive_job_dir=archive_job_dir,
                            journal=journal,
                            chunk_size=chunk_size,
                            cancel_event=cancel_event,
                            free_fn=free_fn,
                            margin_bytes=space_safety_margin_bytes,
                            on_bytes=_bump_bytes,
                            trigger_fault=_trigger_fault,
                        )
                    elif item.status == "MOVE":
                        outcome = _execute_move(
                            reg=reg,
                            item=item,
                            jitem=jitem,
                            src_abs=src_abs,
                            dst_abs=dst_abs,
                            journal=journal,
                            chunk_size=chunk_size,
                            trigger_fault=_trigger_fault,
                        )
                    elif item.status == "ARCHIVE":
                        outcome = _execute_archive(
                            src_abs=src_abs,
                            reg=reg,
                            item=item,
                            jitem=jitem,
                            dst_abs=dst_abs,
                            archive_job_dir=archive_job_dir,
                            journal=journal,
                            chunk_size=chunk_size,
                            trigger_fault=_trigger_fault,
                        )
                    elif item.status == "CREATE_DIR":
                        outcome = _execute_create_dir(reg=reg, item=item, jitem=jitem, dst_abs=dst_abs, journal=journal)
                    else:
                        raise ValueError(f"지원하지 않는 실행 작업 유형: {item.status}")

                    if not network_fast:
                        _write_item_record(reg, jitem)
                    report.succeeded.append(outcome)
                    report.total_bytes_transferred += outcome.bytes_transferred
                    completed_count += 1
                    _emit_progress(item.rel_path, force=True)

                except ExecutionAbortedError as exc:
                    journal.update_item_state(jitem, JournalState.CANCELLED, error_message=str(exc))
                    report.cancelled.append(
                        ItemExecutionOutcome(
                            item_index=item.item_index,
                            action=item.status,
                            rel_path=item.rel_path,
                            state=JournalState.CANCELLED.value,
                            message=str(exc),
                        )
                    )
                    report.aborted = True
                    report.abort_reason = str(exc)
                except InsufficientSpaceError as exc:
                    journal.update_item_state(jitem, JournalState.FAILED, error_message=str(exc))
                    report.failed.append(
                        ItemExecutionOutcome(
                            item_index=item.item_index,
                            action=item.status,
                            rel_path=item.rel_path,
                            state=JournalState.FAILED.value,
                            message=str(exc),
                        )
                    )
                    report.aborted = True
                    report.abort_reason = str(exc)
                    break
                except (PermissionError, OSError, RuntimeError, FileExistsError) as exc:
                    if jitem.state in (
                        JournalState.ARCHIVE_INTENT.value,
                        JournalState.ARCHIVED.value,
                        JournalState.INSTALL_INTENT.value,
                        JournalState.INSTALLED.value,
                    ):
                        journal.update_item_state(jitem, JournalState.RECOVERY_REQUIRED, error_message=str(exc))
                        report.recovery_required.append(
                            ItemExecutionOutcome(
                                item_index=item.item_index,
                                action=item.status,
                                rel_path=item.rel_path,
                                state=JournalState.RECOVERY_REQUIRED.value,
                                message=str(exc),
                                archive_path=jitem.archive_path,
                            )
                        )
                    else:
                        journal.update_item_state(jitem, JournalState.FAILED, error_message=str(exc))
                        report.failed.append(
                            ItemExecutionOutcome(
                                item_index=item.item_index,
                                action=item.status,
                                rel_path=item.rel_path,
                                state=JournalState.FAILED.value,
                                message=str(exc),
                            )
                        )
        except TargetVerificationError as exc:
            report.aborted = True
            report.abort_reason = str(exc)
        finally:
            final_status = (
                "ABORTED"
                if report.aborted
                else ("RECOVERY_REQUIRED" if report.recovery_required else ("COMPLETED_WITH_ERRORS" if report.failed else "DONE"))
            )
            journal.set_job_status(plan.job_id, final_status)
            write_recovery_manifest(
                reg.logs_root,
                plan.job_id,
                reg.target_id,
                dst_abs,
                journal.get_job_items(plan.job_id),
            )
            if record_path:
                verify_target_identity(reg, dst_abs, current_identity=current_target_identity)
                report.records_saved = _save_records(
                    record_path, source_ident, target_ident, src_abs, dst_abs, plan,
                    report.succeeded, network_fast,
                )
            report.duration_s = time.perf_counter() - t_start

    return report


def _execute_copy_or_update(
    *,
    reg: TargetRegistration,
    is_update: bool,
    network_fast: bool = False,
    item: ApprovedItem,
    jitem: JournalItem,
    src_abs: str,
    dst_abs: str,
    temp_job_dir: str,
    archive_job_dir: str,
    journal: DurableJournal,
    chunk_size: int,
    cancel_event: Optional[threading.Event],
    free_fn: Callable[[str], int],
    margin_bytes: int,
    on_bytes: Callable[[int], None],
    trigger_fault: FaultHook,
) -> ItemExecutionOutcome:
    src_full = join_rel_path(src_abs, item.rel_path)
    dst_full = join_rel_path(dst_abs, item.rel_path)
    temp_full = _temp_file_path(temp_job_dir, item.item_index, item.rel_path)

    # Pre-check source exists and matches approved plan
    src_before = _lstat_meta(src_abs, item.rel_path)
    if src_before.kind != EntryKind.FILE:
        raise RuntimeError(f"원본이 일반 파일이 아닙니다: {item.rel_path}")
    ok, msg = metadata_matches_expected(
        src_before,
        expected_size=item.expected_src_size,
        expected_mtime_ns=item.expected_src_mtime_ns,
        expected_ctime_ns=item.expected_src_ctime_ns,
        expected_file_id=item.expected_src_file_id,
    )
    if not ok:
        raise RuntimeError(f"승인 후 원본 변경 감지 ({msg}): {item.rel_path}")

    # Pre-check target state
    if is_update:
        dst_before = _lstat_meta(dst_abs, item.rel_path)
        if dst_before.kind != EntryKind.FILE:
            raise RuntimeError(f"기존 대상이 일반 파일이 아닙니다: {item.rel_path}")
        ok_dst, msg_dst = metadata_matches_expected(
            dst_before,
            expected_size=item.expected_dst_size,
            expected_mtime_ns=item.expected_dst_mtime_ns,
            expected_ctime_ns=item.expected_dst_ctime_ns,
            expected_file_id=item.expected_dst_file_id,
        )
        if not ok_dst:
            raise RuntimeError(f"승인 후 기존 대상 변경 감지 ({msg_dst}): {item.rel_path}")
    else:
        if os.path.lexists(dst_full):
            raise FileExistsError(f"COPY 대상 경로에 이미 파일이 존재합니다: {item.rel_path}")

    # Per-item free space check
    needed = src_before.size + margin_bytes
    free_now = free_fn(dst_abs)
    if free_now < needed:
        raise InsufficientSpaceError(
            f"항목 복사 중 여유 공간 부족: 필요={needed} B, 가용={free_now} B ({item.rel_path})"
        )

    safe_makedirs(reg.mgmt_dir, temp_job_dir)
    base, n = temp_full, 0
    while os.path.lexists(temp_full):  # never truncate or delete an earlier partial copy
        n += 1
        temp_full = f"{base}.{n}"

    # 1. Record COPYING intent
    journal.update_item_state(jitem, JournalState.COPYING, temp_path=temp_full)
    trigger_fault("after_copying_intent", jitem)

    # 2. Stream copy + source SHA-256 + fsync + temp re-read SHA-256 verify
    with guard((src_abs, src_full), (reg.mgmt_dir, temp_full)):
        digest, bytes_written = _copy_stream_and_verify(
            src_full,
            temp_full,
            chunk_size=chunk_size,
            expected_sha256=item.source_sha256,
            cancel_event=cancel_event,
            on_bytes=on_bytes, network_fast=network_fast,
        )
        temp_stat = os.lstat(temp_full)
        if bytes_written != src_before.size or temp_stat.st_size != bytes_written:
            raise RuntimeError(f"전송 크기 불일치: {item.rel_path}")

    # Verify source did not change during copy
    src_after = _lstat_meta(src_abs, item.rel_path)
    ok_after, msg_after = metadata_matches_expected(
        src_after,
        expected_size=src_before.size,
        expected_mtime_ns=src_before.mtime_ns,
        expected_ctime_ns=src_before.ctime_ns,
        expected_file_id=src_before.file_id,
    )
    if not ok_after:
        raise RuntimeError(f"복사 도중 원본이 변경되었습니다 ({msg_after}): {item.rel_path}")

    # 3. Record VERIFIED
    journal.update_item_state(
        jitem,
        JournalState.VERIFIED,
        expected_sha256=digest,
        actual_sha256=digest,
    )
    trigger_fault("after_verified", jitem)
    if cancel_event is not None and cancel_event.is_set():
        raise ExecutionAbortedError("사용자 중단 요청 (설치 직전)")

    archive_full: Optional[str] = None
    if is_update:
        # 4. Re-check source & existing target before moving target to archive
        dst_recheck = _lstat_meta(dst_abs, item.rel_path)
        ok_dst2, msg_dst2 = metadata_matches_expected(
            dst_recheck,
            expected_size=dst_before.size,
            expected_mtime_ns=dst_before.mtime_ns,
            expected_ctime_ns=dst_before.ctime_ns,
            expected_file_id=dst_before.file_id,
        )
        if not ok_dst2:
            raise RuntimeError(f"격리 직전 기존 대상 변경 감지 ({msg_dst2}): {item.rel_path}")

        archive_full = unique_archive_path(archive_job_dir, item.rel_path)
        journal.update_item_state(jitem, JournalState.ARCHIVE_INTENT, archive_path=archive_full)
        if not network_fast:
            _write_item_record(reg, jitem)
        trigger_fault("after_archive_intent", jitem)

        _move_no_overwrite(dst_full, archive_full, src_root=dst_abs, dst_root=reg.mgmt_dir)
        journal.update_item_state(jitem, JournalState.ARCHIVED)
        trigger_fault("after_archived", jitem)

    # 5. Record INSTALL_INTENT and install verified temp file without overwriting
    journal.update_item_state(jitem, JournalState.INSTALL_INTENT)
    if not network_fast:
        _write_item_record(reg, jitem)
    trigger_fault("after_install_intent", jitem)

    _move_no_overwrite(temp_full, dst_full, src_root=reg.mgmt_dir, dst_root=dst_abs)
    journal.update_item_state(jitem, JournalState.INSTALLED)
    trigger_fault("after_installed", jitem)

    # 6. Preserve supported metadata & verify final state
    _verify_same_file(dst_abs, dst_full, temp_stat, digest, reg.fs_type, chunk_size)
    _preserve_mtime(dst_abs, dst_full, src_after.mtime_ns)
    final_meta = _lstat_meta(dst_abs, item.rel_path)
    if final_meta.size != bytes_written:
        raise RuntimeError(f"최종 파일 크기 검증 실패: expected={bytes_written}, actual={final_meta.size}")

    journal.update_item_state(jitem, JournalState.DONE, actual_sha256=digest)
    return ItemExecutionOutcome(
        item_index=item.item_index,
        action=item.status,
        rel_path=item.rel_path,
        state=JournalState.DONE.value,
        message="완료 (전송 크기 확인)" if network_fast else "완료 (임시 복사·fsync·SHA-256 검증 통과)",
        bytes_transferred=bytes_written,
        sha256=digest,
        archive_path=archive_full,
    )


def _execute_move(
    *,
    reg: TargetRegistration,
    item: ApprovedItem,
    jitem: JournalItem,
    src_abs: str,
    dst_abs: str,
    journal: DurableJournal,
    chunk_size: int,
    trigger_fault: FaultHook,
) -> ItemExecutionOutcome:
    if not item.target_old_rel_path:
        raise ValueError(f"MOVE 항목에 기존 대상 경로가 없습니다: {item.rel_path}")

    src_full = join_rel_path(src_abs, item.rel_path)
    old_dst_full = join_rel_path(dst_abs, item.target_old_rel_path)
    new_dst_full = join_rel_path(dst_abs, item.rel_path)

    if os.path.lexists(new_dst_full):
        raise FileExistsError(f"MOVE 대상 경로에 이미 파일이 존재합니다: {item.rel_path}")

    # Mandatory fresh re-hash on BOTH sides (NO cache allowed per SPEC section 8.1)
    with guard((src_abs, src_full), (dst_abs, old_dst_full)):
        src_hash, src_st = _hash_file_direct(src_full, chunk_size)
        old_hash, old_st = _hash_file_direct(old_dst_full, chunk_size)
    if src_hash != old_hash:
        raise RuntimeError(f"MOVE 직전 해시 불일치: src={src_hash}, target_old={old_hash}")
    if item.source_sha256 and src_hash != item.source_sha256:
        raise RuntimeError(f"승인 계획 MOVE 해시 불일치: expected={item.source_sha256}, actual={src_hash}")

    journal.update_item_state(jitem, JournalState.INSTALL_INTENT, expected_sha256=src_hash)
    _write_item_record(reg, jitem)
    trigger_fault("after_install_intent", jitem)

    _move_no_overwrite(old_dst_full, new_dst_full, src_root=dst_abs, dst_root=dst_abs)
    journal.update_item_state(jitem, JournalState.INSTALLED, actual_sha256=src_hash)
    trigger_fault("after_installed", jitem)

    _verify_same_file(dst_abs, new_dst_full, old_st, src_hash, reg.fs_type, chunk_size)
    _preserve_mtime(dst_abs, new_dst_full, src_st.st_mtime_ns)
    final_st = os.lstat(new_dst_full)
    if final_st.st_size != old_st.st_size:
        raise RuntimeError("MOVE 후 최종 파일 크기 검증 실패")

    journal.update_item_state(jitem, JournalState.DONE, actual_sha256=src_hash)
    return ItemExecutionOutcome(
        item_index=item.item_index,
        action="MOVE",
        rel_path=item.rel_path,
        state=JournalState.DONE.value,
        message=f"이동 완료 ({item.target_old_rel_path} -> {item.rel_path})",
        sha256=src_hash,
    )


def _execute_archive(
    *,
    src_abs: str,
    reg: TargetRegistration,
    item: ApprovedItem,
    jitem: JournalItem,
    dst_abs: str,
    archive_job_dir: str,
    journal: DurableJournal,
    chunk_size: int,
    trigger_fault: FaultHook,
) -> ItemExecutionOutcome:
    dst_full = join_rel_path(dst_abs, item.rel_path)
    dst_meta = _lstat_meta(dst_abs, item.rel_path)
    ok, msg = metadata_matches_expected(
        dst_meta,
        expected_size=item.expected_dst_size,
        expected_mtime_ns=item.expected_dst_mtime_ns,
        expected_ctime_ns=item.expected_dst_ctime_ns,
        expected_file_id=item.expected_dst_file_id,
    )
    if not ok:
        raise RuntimeError(f"승인 후 격리 대상 변경 감지 ({msg}): {item.rel_path}")

    digest: Optional[str] = None
    if item.target_sha256:
        digest, _ = _hash_file_direct(dst_full, chunk_size)
        if digest != item.target_sha256:
            raise RuntimeError(f"격리 직전 해시 불일치: expected={item.target_sha256}, actual={digest}")

    from .presence import require_absent
    require_absent(src_abs, item.rel_path)
    archive_full = unique_archive_path(archive_job_dir, item.rel_path)
    journal.update_item_state(jitem, JournalState.ARCHIVE_INTENT, archive_path=archive_full)
    _write_item_record(reg, jitem)
    trigger_fault("after_archive_intent", jitem)

    _move_no_overwrite(dst_full, archive_full, src_root=dst_abs, dst_root=reg.mgmt_dir)
    journal.update_item_state(jitem, JournalState.ARCHIVED, actual_sha256=digest)
    trigger_fault("after_archived", jitem)

    journal.update_item_state(jitem, JournalState.DONE, actual_sha256=digest)
    return ItemExecutionOutcome(
        item_index=item.item_index,
        action="ARCHIVE",
        rel_path=item.rel_path,
        state=JournalState.DONE.value,
        message=f"격리 완료 -> {archive_full}",
        sha256=digest,
        archive_path=archive_full,
    )


def _execute_create_dir(
    *,
    reg: TargetRegistration,
    item: ApprovedItem,
    jitem: JournalItem,
    dst_abs: str,
    journal: DurableJournal,
) -> ItemExecutionOutcome:
    dst_full = join_rel_path(dst_abs, item.rel_path)
    assert_safe(dst_abs, dst_full)
    if os.path.lexists(dst_full) and not os.path.isdir(dst_full):
        raise FileExistsError(f"빈 폴더 생성 경로에 파일이 이미 존재합니다: {item.rel_path}")
    journal.update_item_state(jitem, JournalState.INSTALL_INTENT)
    safe_makedirs(dst_abs, dst_full)
    journal.update_item_state(jitem, JournalState.DONE)
    return ItemExecutionOutcome(
        item_index=item.item_index,
        action="CREATE_DIR",
        rel_path=item.rel_path,
        state=JournalState.DONE.value,
        message="빈 폴더 생성 완료",
    )


def restore_archive_file(
    reg: TargetRegistration,
    archive_file_path: str,
    dest_rel_path: str,
    *,
    approved: bool,
    chunk_size: int = DEFAULT_HASH_CHUNK_SIZE,
    current_target_identity: Optional[DeviceIdentity] = None,
    record_path: Optional[str] = None,
) -> str:
    """Restore an archived file back into target_root under explicit approval without overwriting."""
    if not approved:
        raise PlanApprovalError("아카이브 복원은 명시적 승인(approved=True)이 필요합니다.")

    target_ident = verify_target_identity(reg, reg.target_root, current_identity=current_target_identity)

    arch_abs = os.path.abspath(archive_file_path)
    arch_real = os.path.realpath(arch_abs)
    arch_root_real = os.path.realpath(reg.archive_root)
    try:
        common = os.path.commonpath([os.path.normcase(arch_real), os.path.normcase(arch_root_real)])
    except ValueError:
        raise PathSafetyError(f"아카이브 파일이 등록된 아카이브 영역 밖에 있습니다: {arch_abs}")
    if common != os.path.normcase(arch_root_real):
        raise PathSafetyError(f"아카이브 파일이 등록된 아카이브 영역 밖에 있습니다: {arch_abs}")
    if not os.path.isfile(arch_abs):
        raise FileNotFoundError(f"복원할 아카이브 파일이 존재하지 않습니다: {arch_abs}")

    dest_full = join_rel_path(reg.target_root, dest_rel_path)
    dest_norm = os.path.normcase(os.path.abspath(dest_full))
    root_norm = os.path.normcase(os.path.abspath(reg.target_root))
    if os.path.commonpath([dest_norm, root_norm]) != root_norm or dest_norm == root_norm:
        raise PathSafetyError(f"복원 대상 경로가 대상 루트를 벗어납니다: {dest_rel_path}")

    with TargetLock(reg, f"restore-{int(time.time())}"):
        assert_safe(reg.mgmt_dir, arch_abs)
        expected_hash, _ = _hash_file_direct(arch_abs, chunk_size)
        _move_no_overwrite(arch_abs, dest_full, src_root=reg.mgmt_dir, dst_root=reg.target_root)
        restored_hash, _ = _hash_file_direct(dest_full, chunk_size)
        if restored_hash != expected_hash:
            raise RuntimeError("아카이브 복원 후 해시 검증 불일치")
    if record_path:
        try:
            with HashCache(record_path) as store:
                rel = os.path.relpath(dest_full, reg.target_root).replace(os.sep, "/")
                store.mark_target_different(target_ident, rel)
        except (sqlite3.Error, OSError):
            pass
    return dest_full
