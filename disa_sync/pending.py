"""Path reservations and explicit journal operations for interrupted backups."""
import os
import stat
import unicodedata
import uuid
from datetime import datetime

from .journal import JournalState
from .path_safety import join_rel_path, validate_root_pair, _is_same_or_nested
from .safe_fs import assert_safe, guard
from .registry import TargetLock, verify_target_identity


def key(row):
    return row.job_id, row.item_index


def protected(rows):
    def paths(row):
        for p in (row.rel_path, row.target_old_rel_path):
            if p:
                yield tuple(unicodedata.normalize("NFC", part).casefold().rstrip(". ")
                            for part in p.replace(chr(92), "/").split("/"))

    reserved = {path for row in rows for path in paths(row)}
    parents = {path[:i] for path in reserved for i in range(1, len(path))}

    def overlaps(row):
        if not reserved:
            return False
        return any(path in parents or any(path[:i] in reserved for i in range(1, len(path)+1))
                   for path in paths(row))
    return overlaps


LABEL = dict(PLANNED="실행 대기", COPYING="복사 중단", FAILED="작업 실패",
             CANCELLED="취소 완료", RECOVERY_REQUIRED="확인 필요", INSTALL_INTENT="파일 설치 중단",
             MARK_CANCELLED="취소 처리 가능", COMPLETE_INSTALL="설치 완료 가능", MARK_DONE="완료 처리 가능",
             RESTORE_ARCHIVE="보관본 복원", VERIFIED="검증 완료", ARCHIVE_INTENT="보관 중단",
             ARCHIVED="보관 완료", INSTALLED="설치됨", DONE="완료",
             MOVE_INTENT="이동 중단", MOVED="이동됨", CREATE_DIR_INTENT="폴더 생성 중단")


def describe(reg, journal, row, decision=None):
    from .recovery import _file_matches_hash, DEFAULT_HASH_CHUNK_SIZE
    src = journal.get_job(row.job_id).source_root
    paths = [(src, join_rel_path(src, row.rel_path)),
             (reg.target_root, join_rel_path(reg.target_root, row.rel_path)),
             (reg.mgmt_dir, row.temp_path), (reg.mgmt_dir, row.archive_path)]
    cells, details, folders = [], [], {}
    for label, (root, path) in zip(("원본","대상","임시","보관"), paths):
        info = "기록 없음" if not path else "미점검"
        if path and decision:
            try:
                assert_safe(root, path)
                st = os.lstat(path)
                info = "있음" if stat.S_ISREG(st.st_mode) else "일반 파일 아님"
                if label == "임시" and info == "있음":
                    info = ("검증값 없음" if not row.expected_sha256 else
                            "일치" if _file_matches_hash(path, row.expected_sha256, DEFAULT_HASH_CHUNK_SIZE)
                            else "검증 실패")
                folders[label] = (root, os.path.dirname(path))
                info += f" · {st.st_size:,} B · {datetime.fromtimestamp(st.st_mtime):%Y-%m-%d %H:%M:%S}"
            except FileNotFoundError:
                info = "없음"
            except (ValueError, RuntimeError, OSError) as exc:
                info = f"확인 불가 · {exc}"
        cells.append(info.split(" · ")[0])
        details.append(f"{label}  {path or '-'}  [{info}]")
    advice = "상태 다시 확인"
    if decision:
        advice = LABEL.get(decision.proposed_action, "확인 필요")
        if advice == "확인 필요":
            advice = "원본 재복사" if cells[0]=="있음" and cells[1] in ("있음","없음") else "보류"
        details.append(decision.reason)
    details.append(f"{row.job_id} / {row.item_index}  {row.error_message or ''}")
    return cells + [advice], "\n".join(details), folders


def _recopy(reg, journal, row, source):
    from .executor import (ApprovedItem, _make_journal_item, _execute_copy_or_update,
                           _lstat_meta, _default_free_space, DEFAULT_SPACE_SAFETY_MARGIN_BYTES,
                           DEFAULT_HASH_CHUNK_SIZE, _hash_file_direct, _write_item_record)
    job = journal.get_job(row.job_id)
    src, dst = validate_root_pair(source, reg.target_root)
    if not os.path.samefile(src, job.source_root) or _is_same_or_nested(
            os.path.realpath(src), os.path.realpath(reg.mgmt_dir)):
        raise ValueError("기존 작업의 원본과 다르거나 관리 폴더와 겹칩니다.")
    journal.ensure_outside(src, dst)
    rel = row.rel_path
    if any(not part or part.endswith((".", " ")) or ":" in part or chr(92) in part
           or part.casefold()==".disasync" for part in rel.split("/")):
        raise ValueError("잘못된 상대 경로")
    path = join_rel_path(src, rel)
    before = _lstat_meta(src, rel)
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise ValueError("일반 파일만 재복사할 수 있습니다.")
    with guard((src, path)):
        digest, _ = _hash_file_direct(path, DEFAULT_HASH_CHUNK_SIZE)
    try:
        old = _lstat_meta(dst, rel)
    except FileNotFoundError:
        old = None
    expected = {f"expected_{side}_{attr}": getattr(meta, attr)
                for side, meta in (("src", before), ("dst", old)) if meta
                for attr in ("size", "mtime_ns", "ctime_ns", "file_id")}
    item = ApprovedItem(0, "UPDATE" if old else "COPY", rel, True, source_sha256=digest, **expected)
    reg.prepare_logs(src)
    jid = uuid.uuid4().hex
    journal.upsert_job(job_id=jid, target_id=reg.target_id, source_root=src, target_root=dst,
                       plan_digest=digest, status="RUNNING")
    fresh = _make_journal_item(journal.get_job(jid), item)
    journal.put_item(fresh)
    try:
        _execute_copy_or_update(reg=reg, is_update=bool(old), item=item, jitem=fresh,
            src_abs=src, dst_abs=dst, temp_job_dir=os.path.join(reg.temp_root, jid),
            archive_job_dir=os.path.join(reg.archive_root, jid), journal=journal,
            chunk_size=DEFAULT_HASH_CHUNK_SIZE, cancel_event=None, free_fn=_default_free_space,
            margin_bytes=DEFAULT_SPACE_SAFETY_MARGIN_BYTES, on_bytes=lambda n: None,
            trigger_fault=lambda *args: None)
    except Exception:
        journal.set_job_status(jid, "RECOVERY_REQUIRED")
        raise
    journal.set_job_status(jid, "DONE")
    _write_item_record(reg, fresh)
    journal.update_item_state(row, JournalState.DONE, error_message="원본 재복사 완료 " + jid)


def change(reg, journal, selected, operation, source="", progress=None):
    errors = []
    verify_target_identity(reg, reg.target_root)
    with TargetLock(reg, "manage-" + uuid.uuid4().hex):
        rows = [r for r in journal.get_unfinished_items(reg.target_id) if key(r) in selected]
        for i, row in enumerate(rows):
            if progress:
                progress(("미완료 작업 처리", row.rel_path, i, len(rows), 0, 0, 0))
            try:
                if operation == "hold":
                    journal.hold(row, True)
                    continue
                if operation == "clear":
                    journal.update_item_state(row, JournalState.CANCELLED,
                                              error_message="기록만 정리 · " + (row.error_message or ""))
                elif operation == "copy":
                    verify_target_identity(reg, reg.target_root)
                    _recopy(reg, journal, row, source)
                else:
                    raise ValueError(operation)
                journal.hold(row, False)
                if not journal.get_unfinished_items(reg.target_id, job_id=row.job_id):
                    journal.set_job_status(row.job_id, "RECOVERED")
            except Exception as exc:
                errors.append(f"{row.rel_path} · {exc}")
    return errors
