"""Crash recovery engine reconciling SQLite journal with actual filesystem state (V0.2)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

from .approval import metadata_matches_expected
from .executor import (
    _hash_file_direct,
    _lstat_meta,
    _move_no_overwrite,
    _preserve_mtime,
    _write_item_record,
)
from .journal import DurableJournal, JournalItem, JournalState, write_recovery_manifest
from .models import DeviceIdentity
from .path_safety import join_rel_path
from .safe_fs import UnsafePathError, assert_safe
from .registry import (
    TargetLock,
    TargetRegistration,
    unique_archive_path,
    verify_target_identity,
)
from .storage import DEFAULT_HASH_CHUNK_SIZE


@dataclass
class RecoveryDecision:
    job_id: str
    item_index: int
    action: str
    rel_path: str
    previous_state: str
    proposed_action: str  # "COMPLETE_INSTALL" | "MARK_DONE" | "RESTORE_ARCHIVE" | "MARK_CANCELLED" | "RECOVERY_REQUIRED"
    result_state: str
    applied: bool
    reason: str


@dataclass
class RecoveryReport:
    target_id: str
    job_id: Optional[str]
    apply_mode: bool
    decisions: list[RecoveryDecision] = field(default_factory=list)

    @property
    def needs_user_confirmation(self) -> bool:
        return any(d.proposed_action == "RECOVERY_REQUIRED" for d in self.decisions)


def _file_matches_hash(full_path: str, expected_sha256: Optional[str], chunk_size: int) -> bool:
    if not expected_sha256 or not os.path.isfile(full_path):
        return False
    try:
        digest, _ = _hash_file_direct(full_path, chunk_size)
    except OSError:
        return False
    return digest == expected_sha256


def _decide_and_maybe_apply(
    item: JournalItem,
    reg: TargetRegistration,
    journal: DurableJournal,
    *,
    apply: bool,
    chunk_size: int,
) -> RecoveryDecision:
    dst_abs = reg.target_root
    final_full = join_rel_path(dst_abs, item.rel_path)
    assert_safe(dst_abs, final_full)
    if item.target_old_rel_path:
        assert_safe(dst_abs, join_rel_path(dst_abs, item.target_old_rel_path))
    for managed in (item.temp_path, item.archive_path):
        if managed:
            assert_safe(reg.mgmt_dir, managed)
    if item.temp_path:
        assert_safe(reg.temp_root, item.temp_path)
        assert_safe(os.path.join(reg.temp_root, item.job_id), item.temp_path)
    if item.archive_path:
        assert_safe(reg.archive_root, item.archive_path)
    final_exists = os.path.lexists(final_full)
    temp_exists = bool(item.temp_path and os.path.isfile(item.temp_path))
    archive_exists = bool(item.archive_path and os.path.isfile(item.archive_path))
    prev = item.state

    def _install_verified() -> None:
        _move_no_overwrite(item.temp_path, final_full, src_root=reg.mgmt_dir, dst_root=dst_abs)
        journal.update_item_state(item, JournalState.INSTALLED)
        _preserve_mtime(dst_abs, final_full, item.expected_src_mtime_ns)
        journal.update_item_state(item, JournalState.DONE, actual_sha256=item.expected_sha256)

    def _finish(proposed: str, final_state: JournalState, reason: str, did_apply: bool) -> RecoveryDecision:
        if apply and not did_apply:
            journal.update_item_state(item, final_state, error_message=reason)
            did_apply = True
        return RecoveryDecision(
            job_id=item.job_id,
            item_index=item.item_index,
            action=item.action,
            rel_path=item.rel_path,
            previous_state=prev,
            proposed_action=proposed,
            result_state=final_state.value if apply else prev,
            applied=did_apply,
            reason=reason,
        )

    if prev == JournalState.RECOVERY_REQUIRED.value:
        # V3.1 could fail replacing a diagnostic JSON between archive and install.
        error = item.error_message or ""
        if ("WinError 183" in error and f"item-{item.item_index:06d}.json" in error
                and item.action in ("COPY", "UPDATE") and item.expected_sha256):
            if final_exists and _file_matches_hash(final_full, item.expected_sha256, chunk_size):
                return _finish("MARK_DONE", JournalState.DONE, "설치 파일 SHA-256 일치 · 기록만 완료", False)
            if item.action == "UPDATE" and final_exists and not archive_exists and item.archive_path:
                meta = _lstat_meta(dst_abs, item.rel_path)
                ok, _ = metadata_matches_expected(
                    meta, expected_size=None, expected_mtime_ns=item.expected_dst_mtime_ns,
                    expected_ctime_ns=item.expected_dst_ctime_ns, expected_file_id=item.expected_dst_file_id)
                if ok and item.expected_dst_mtime_ns is not None and temp_exists:
                    return _finish("MARK_CANCELLED", JournalState.CANCELLED,
                                   "격리 전 중단 · 기존 대상과 임시 파일 보존 후 재비교", False)
            if not final_exists and temp_exists and (item.action == "COPY" or archive_exists):
                assert_safe(reg.temp_root, item.temp_path)
                assert_safe(os.path.join(reg.temp_root, item.job_id), item.temp_path)
                if item.archive_path:
                    assert_safe(reg.archive_root, item.archive_path)
                if _file_matches_hash(item.temp_path, item.expected_sha256, chunk_size):
                    if apply:
                        journal.update_item_state(item, JournalState.INSTALL_INTENT)
                        _install_verified()
                    return _finish("COMPLETE_INSTALL", JournalState.DONE,
                                   "검증된 임시 파일을 빈 경로에 설치 · 보관본 유지", apply)
        return _finish(
            "RECOVERY_REQUIRED",
            JournalState.RECOVERY_REQUIRED,
            item.error_message or "이전 복구 불가 상태 — 사용자 수동 확인 필요",
            False,
        )

    if prev in (JournalState.PLANNED.value, JournalState.COPYING.value, JournalState.FAILED.value):
        note = "기존 대상 파일 무변경 유지"
        if temp_exists:
            note += f" (임시 파일 보존됨: {item.temp_path})"
        return _finish("MARK_CANCELLED", JournalState.CANCELLED, note, False)

    if item.action == "MOVE":
        if not item.target_old_rel_path:
            return _finish("RECOVERY_REQUIRED", JournalState.RECOVERY_REQUIRED, "MOVE 기존 경로 정보 누락", False)
        old_full = join_rel_path(dst_abs, item.target_old_rel_path)
        old_exists = os.path.lexists(old_full)

        if final_exists and not old_exists and _file_matches_hash(final_full, item.expected_sha256, chunk_size):
            if apply:
                _preserve_mtime(dst_abs, final_full, item.expected_src_mtime_ns)
            return _finish("MARK_DONE", JournalState.DONE, "MOVE 대상 파일 검증 완료 -> DONE 처리", False)

        if old_exists and not final_exists and _file_matches_hash(old_full, item.expected_sha256, chunk_size):
            return _finish("MARK_CANCELLED", JournalState.CANCELLED, "MOVE 미실행(원본 대상 경로 보존됨)", False)

        return _finish(
            "RECOVERY_REQUIRED",
            JournalState.RECOVERY_REQUIRED,
            f"MOVE 상태 모순 (old_exists={old_exists}, final_exists={final_exists}) — 자동 변경 중단",
            False,
        )

    if item.action == "ARCHIVE":
        if archive_exists and not final_exists:
            return _finish("MARK_DONE", JournalState.DONE, "격리 이동 완료 확인 -> DONE 처리", False)
        if final_exists and not archive_exists:
            return _finish("MARK_CANCELLED", JournalState.CANCELLED, "격리 이동 미실행(기존 대상 파일 보존됨)", False)
        return _finish(
            "RECOVERY_REQUIRED",
            JournalState.RECOVERY_REQUIRED,
            f"ARCHIVE 상태 모순 (final_exists={final_exists}, archive_exists={archive_exists}) — 자동 변경 중단",
            False,
        )

    if item.action == "CREATE_DIR":
        if os.path.isdir(final_full):
            return _finish("MARK_DONE", JournalState.DONE, "빈 폴더 생성 확인 -> DONE 처리", False)
        if not final_exists:
            return _finish("MARK_CANCELLED", JournalState.CANCELLED, "빈 폴더 미생성 상태 확인", False)
        return _finish(
            "RECOVERY_REQUIRED",
            JournalState.RECOVERY_REQUIRED,
            "빈 폴더 경로에 파일이 존재함 — 자동 변경 중단",
            False,
        )

    # COPY / UPDATE states: VERIFIED, ARCHIVE_INTENT, ARCHIVED, INSTALL_INTENT, INSTALLED
    is_update = item.action == "UPDATE"

    if prev == JournalState.VERIFIED.value:
        if not temp_exists or not _file_matches_hash(item.temp_path, item.expected_sha256, chunk_size):
            return _finish(
                "MARK_CANCELLED",
                JournalState.CANCELLED,
                "검증된 임시 파일이 유실/불일치하며 기존 대상은 미변경 상태",
                False,
            )
        if is_update:
            if not final_exists:
                return _finish(
                    "RECOVERY_REQUIRED",
                    JournalState.RECOVERY_REQUIRED,
                    "UPDATE VERIFIED 상태에서 기존 대상이 예상과 달리 없음 — 사용자 확인 필요",
                    False,
                )
            final_meta = _lstat_meta(dst_abs, item.rel_path)
            ok_dst, msg_dst = metadata_matches_expected(
                final_meta,
                expected_size=None,
                expected_mtime_ns=item.expected_dst_mtime_ns,
                expected_ctime_ns=item.expected_dst_ctime_ns,
                expected_file_id=item.expected_dst_file_id,
            )
            if not ok_dst:
                return _finish(
                    "RECOVERY_REQUIRED",
                    JournalState.RECOVERY_REQUIRED,
                    f"기존 대상이 승인 당시와 다름 ({msg_dst}) — 자동 변경 중단",
                    False,
                )
            if apply:
                archive_job_dir = os.path.join(reg.archive_root, item.job_id)
                archive_full = unique_archive_path(archive_job_dir, item.rel_path)
                journal.update_item_state(item, JournalState.ARCHIVE_INTENT, archive_path=archive_full)
                _move_no_overwrite(final_full, archive_full, src_root=dst_abs, dst_root=reg.mgmt_dir)
                journal.update_item_state(item, JournalState.ARCHIVED)
                journal.update_item_state(item, JournalState.INSTALL_INTENT)
                _install_verified()
                return _finish("COMPLETE_INSTALL", JournalState.DONE, "격리 및 검증된 임시 파일 설치 완료", True)
            return _finish("COMPLETE_INSTALL", JournalState.DONE, "기존 대상 격리 후 검증된 임시 파일 설치 가능", False)
        else:
            if final_exists:
                return _finish(
                    "RECOVERY_REQUIRED",
                    JournalState.RECOVERY_REQUIRED,
                    "COPY 대상 경로에 예상치 못한 파일 존재 — 덮어쓰기 중단",
                    False,
                )
            if apply:
                journal.update_item_state(item, JournalState.INSTALL_INTENT)
                _install_verified()
                return _finish("COMPLETE_INSTALL", JournalState.DONE, "검증된 임시 파일 설치 완료", True)
            return _finish("COMPLETE_INSTALL", JournalState.DONE, "검증된 임시 파일 설치 가능", False)

    if prev == JournalState.ARCHIVE_INTENT.value:
        if final_exists and archive_exists:
            return _finish(
                "RECOVERY_REQUIRED",
                JournalState.RECOVERY_REQUIRED,
                "최종 파일과 격리 파일이 동시에 존재함(모순) — 자동 변경 중단",
                False,
            )
        if not final_exists and not archive_exists:
            return _finish(
                "RECOVERY_REQUIRED",
                JournalState.RECOVERY_REQUIRED,
                "최종 파일과 격리 파일이 모두 없음(모순) — 자동 변경 중단",
                False,
            )
        if final_exists and not archive_exists:
            return _finish("MARK_CANCELLED", JournalState.CANCELLED, "격리 이동 미실행(기존 대상 보존됨)", False)
        # not final_exists and archive_exists -> archive succeeded before DB commit
        if temp_exists and _file_matches_hash(item.temp_path, item.expected_sha256, chunk_size):
            if apply:
                journal.update_item_state(item, JournalState.ARCHIVED)
                journal.update_item_state(item, JournalState.INSTALL_INTENT)
                _install_verified()
                return _finish("COMPLETE_INSTALL", JournalState.DONE, "격리 완료 확인 후 검증된 새 파일 설치 완료", True)
            return _finish("COMPLETE_INSTALL", JournalState.DONE, "격리 완료 확인, 검증된 새 파일 설치 가능", False)
        if apply:
            _move_no_overwrite(item.archive_path, final_full, src_root=reg.mgmt_dir, dst_root=dst_abs)
            journal.update_item_state(item, JournalState.CANCELLED, error_message="임시 파일 유실/불일치로 기존 파일 복원")
            return _finish("RESTORE_ARCHIVE", JournalState.CANCELLED, "임시 파일 유실/불일치로 기존 파일 복원 완료", True)
        return _finish("RESTORE_ARCHIVE", JournalState.CANCELLED, "임시 파일 유실/불일치 — 격리 파일에서 복원 가능", False)

    if prev == JournalState.ARCHIVED.value:
        if final_exists:
            return _finish(
                "RECOVERY_REQUIRED",
                JournalState.RECOVERY_REQUIRED,
                "ARCHIVED 상태에서 최종 경로에 예상치 못한 파일 존재 — 덮어쓰기 중단",
                False,
            )
        if temp_exists and _file_matches_hash(item.temp_path, item.expected_sha256, chunk_size):
            if apply:
                journal.update_item_state(item, JournalState.INSTALL_INTENT)
                _install_verified()
                return _finish("COMPLETE_INSTALL", JournalState.DONE, "검증된 임시 파일 설치 완료", True)
            return _finish("COMPLETE_INSTALL", JournalState.DONE, "검증된 임시 파일 설치 가능", False)
        if archive_exists:
            if apply:
                _move_no_overwrite(item.archive_path, final_full, src_root=reg.mgmt_dir, dst_root=dst_abs)
                journal.update_item_state(item, JournalState.CANCELLED, error_message="임시 파일 유실/불일치로 기존 파일 복원")
                return _finish("RESTORE_ARCHIVE", JournalState.CANCELLED, "임시 파일 유실로 기존 격리 파일 복원 완료", True)
            return _finish("RESTORE_ARCHIVE", JournalState.CANCELLED, "임시 파일 유실 — 격리 파일에서 복원 가능", False)
        return _finish(
            "RECOVERY_REQUIRED",
            JournalState.RECOVERY_REQUIRED,
            "최종·임시·격리 파일이 모두 없음 — 자동 복구 불가",
            False,
        )

    if prev == JournalState.INSTALL_INTENT.value:
        if final_exists:
            if _file_matches_hash(final_full, item.expected_sha256, chunk_size):
                if apply:
                    _preserve_mtime(dst_abs, final_full, item.expected_src_mtime_ns)
                    journal.update_item_state(item, JournalState.DONE, actual_sha256=item.expected_sha256)
                    return _finish("MARK_DONE", JournalState.DONE, "설치 완료 및 해시 검증 일치 -> DONE 처리", True)
                return _finish("MARK_DONE", JournalState.DONE, "최종 파일 설치 및 해시 일치 확인됨", False)
            return _finish(
                "RECOVERY_REQUIRED",
                JournalState.RECOVERY_REQUIRED,
                "최종 경로 파일의 SHA-256이 예상 해시와 불일치 — 예상치 못한 파일로 판단, 자동 변경 중단",
                False,
            )
        if temp_exists and _file_matches_hash(item.temp_path, item.expected_sha256, chunk_size):
            if apply:
                _install_verified()
                return _finish("COMPLETE_INSTALL", JournalState.DONE, "임시 파일에서 최종 설치 완료", True)
            return _finish("COMPLETE_INSTALL", JournalState.DONE, "임시 파일 검증됨 — 설치 완료 가능", False)
        if is_update and archive_exists:
            if apply:
                _move_no_overwrite(item.archive_path, final_full, src_root=reg.mgmt_dir, dst_root=dst_abs)
                journal.update_item_state(item, JournalState.CANCELLED, error_message="설치 실패/임시 유실로 기존 파일 복원")
                return _finish("RESTORE_ARCHIVE", JournalState.CANCELLED, "격리 파일에서 기존 파일 복원 완료", True)
            return _finish("RESTORE_ARCHIVE", JournalState.CANCELLED, "격리 파일에서 기존 파일 복원 가능", False)
        return _finish(
            "RECOVERY_REQUIRED",
            JournalState.RECOVERY_REQUIRED,
            "최종·임시·격리 파일 상태가 복구 불가 — 사용자 확인 필요",
            False,
        )

    if prev == JournalState.INSTALLED.value:
        if final_exists and _file_matches_hash(final_full, item.expected_sha256, chunk_size):
            if apply:
                _preserve_mtime(dst_abs, final_full, item.expected_src_mtime_ns)
                journal.update_item_state(item, JournalState.DONE, actual_sha256=item.expected_sha256)
                return _finish("MARK_DONE", JournalState.DONE, "최종 해시 검증 및 완료 기록 처리", True)
            return _finish("MARK_DONE", JournalState.DONE, "최종 해시 검증 일치 — DONE 처리 가능", False)
        return _finish(
            "RECOVERY_REQUIRED",
            JournalState.RECOVERY_REQUIRED,
            "INSTALLED 상태에서 최종 파일 누락 또는 해시 불일치 — 자동 변경 중단",
            False,
        )

    return _finish("RECOVERY_REQUIRED", JournalState.RECOVERY_REQUIRED, f"알 수 없는 상태: {prev}", False)


def recover_unfinished_jobs(
    reg: TargetRegistration,
    journal: DurableJournal,
    *,
    job_id: Optional[str] = None,
    apply: bool = False,
    records_only: bool = False,
    progress_callback=None,
    selected=None,
    chunk_size: int = DEFAULT_HASH_CHUNK_SIZE,
    current_target_identity: Optional[DeviceIdentity] = None,
) -> RecoveryReport:
    """Inspect (apply=False) or recover (apply=True) unfinished journal entries for target."""
    verify_target_identity(reg, reg.target_root, current_identity=current_target_identity)
    journal.ensure_outside(reg.target_root, reg.target_root)

    report = RecoveryReport(target_id=reg.target_id, job_id=job_id, apply_mode=apply)
    with TargetLock(reg, f"recover-{job_id or 'all'}"):
        journal.open()
        unfinished = journal.get_unfinished_items(reg.target_id, job_id=job_id)
        holds = journal.holds()
        unfinished = [r for r in unfinished if
                      ((r.job_id, r.item_index) in selected if selected is not None else
                       not apply or (r.job_id, r.item_index) not in holds)]
        if apply and unfinished:
            reg.prepare_logs()
        touched_jobs: set[str] = set()
        for index, item in enumerate(unfinished):
            if progress_callback:
                progress_callback(("미완료 작업 점검", item.rel_path, index, len(unfinished), 0, 0, 0))
            try:
                if apply:
                    verify_target_identity(reg, reg.target_root, current_identity=current_target_identity)
                if records_only and item.action == "COPY" and item.state == "FAILED" and not item.archive_path:
                    # A failed COPY has no original target to restore. Do not follow stale temp paths.
                    reason = "실패한 복사 기록 취소 · 파일 보존, 다음 비교에서 재확인"
                    if apply:
                        journal.update_item_state(item, JournalState.CANCELLED, error_message=reason)
                    decision = RecoveryDecision(
                        job_id=item.job_id, item_index=item.item_index, action=item.action,
                        rel_path=item.rel_path, previous_state="FAILED", proposed_action="MARK_CANCELLED",
                        result_state=item.state, applied=apply, reason=reason)
                else:
                    decision = _decide_and_maybe_apply(
                        item, reg, journal, apply=apply and not records_only, chunk_size=chunk_size)
                    if records_only and apply:
                        if decision.proposed_action in ("MARK_CANCELLED", "MARK_DONE"):
                            state = JournalState.DONE if decision.proposed_action == "MARK_DONE" else JournalState.CANCELLED
                            journal.update_item_state(item, state, error_message=decision.reason)
                            decision.applied = True
                            decision.result_state = state.value
                        else:
                            decision.proposed_action = "RECOVERY_REQUIRED"
                            decision.reason = "기록 정리 제외 · " + decision.reason
            except (UnsafePathError, OSError) as exc:
                # Leave the journal state untouched so recovery can resume once the link is removed.
                decision = RecoveryDecision(
                    job_id=item.job_id,
                    item_index=item.item_index,
                    action=item.action,
                    rel_path=item.rel_path,
                    previous_state=item.state,
                    proposed_action="RECOVERY_REQUIRED",
                    result_state=item.state,
                    applied=False,
                    reason=str(exc),
                )
            if decision.applied:
                if item.state in ("DONE", "CANCELLED"):
                    journal.hold(item, False)
                _write_item_record(reg, item)
            report.decisions.append(decision)
            if decision.applied:
                touched_jobs.add(item.job_id)

        if apply:
            for jid in touched_jobs:
                remaining = journal.get_unfinished_items(reg.target_id, job_id=jid)
                if not remaining:
                    journal.set_job_status(jid, "RECOVERED")
                elif any(r.state == JournalState.RECOVERY_REQUIRED.value for r in remaining):
                    journal.set_job_status(jid, "RECOVERY_REQUIRED")
                write_recovery_manifest(
                    reg.logs_root,
                    jid,
                    reg.target_id,
                    reg.target_root,
                    journal.get_job_items(jid),
                )

    return report
