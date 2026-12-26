"""Command-line interface for Disa Sync (V0.1 read-only + V0.2 safe execution/recovery)."""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from .approval import (
    PlanApprovalError,
    create_approved_plan,
    load_approved_plan,
    save_approved_plan,
)
from .executor import (
    InsufficientSpaceError,
    execute_approved_plan,
    restore_archive_file,
)
from .history import (
    export_history_json,
    format_state_counts_short,
    get_job_detail,
    list_job_history,
)
from .journal import DurableJournal
from .models import CompareMode, ExclusionConfig
from .path_safety import PathSafetyError
from .planner import DEFAULT_MASS_CHANGE_THRESHOLD, build_plan
from . import adb
from .cache import default_cache_path
from .comparator import DEFAULT_WORKERS, MOVE_DETECTION_MODES
from .recovery import recover_unfinished_jobs
from .registry import (
    TargetVerificationError,
    find_target_registration,
    register_target,
)
from .report import format_ai_summary, format_text_report, write_json_report
from .scanner import scan_backend
from .storage import DEFAULT_HASH_CHUNK_SIZE, LocalBackend
from .targets import TargetCatalog, probe_target_status


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="disa_sync",
        description="Disa Sync — 안전한 단방향 동기화 CLI (V0.1 읽기 전용 + V0.2 실행·저널·복구)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # V0.1 scan subcommand
    p_scan = sub.add_parser("scan", help="단일 폴더 읽기 전용 스캔")
    p_scan.add_argument("path", help="스캔할 디렉터리 경로")
    p_scan.add_argument("--exclude-dir", action="append", default=[], help="제외 폴더명 (반복 지정 가능)")
    p_scan.add_argument("--exclude-ext", action="append", default=[], help="제외 확장자 (예: .tmp)")

    # V0.1 plan subcommand
    p_plan = sub.add_parser("plan", help="원본/대상 비교 및 읽기 전용 동기화 계획 생성")
    p_plan.add_argument("--source", required=True, help="기준 원본 폴더 경로 (읽기 전용)")
    p_plan.add_argument("--target", required=True, help="대상 폴더 경로 (V0.1에서는 읽기 전용)")
    p_plan.add_argument(
        "--mode",
        choices=[m.value for m in CompareMode],
        default=CompareMode.FAST.value,
        help="비교 모드 (기본: fast)",
    )
    p_plan.add_argument("--exclude-dir", action="append", default=[], help="제외 폴더명 (반복 지정 가능)")
    p_plan.add_argument("--exclude-ext", action="append", default=[], help="제외 확장자 (예: .tmp)")
    p_plan.add_argument(
        "--mtime-tolerance-ns",
        type=int,
        default=None,
        help="수정일 허용오차 직접 지정 (나노초 단위, 미지정 시 파일시스템 자동 감지)",
    )
    p_plan.add_argument("--no-cache", action="store_true", help="해시 캐시·동기화 기록 비활성화")
    p_plan.add_argument("--move-detection", choices=MOVE_DETECTION_MODES, default=None, help="이동 찾기 (빠른 비교 smart, 정밀·원격 off)")
    p_plan.add_argument("--media-by-size", action="store_true", help="사진·영상은 이름·크기만 비교")
    p_plan.add_argument("--operation", choices=["legacy", "changes", "overwrite", "mirror"], default="legacy")
    p_plan.add_argument("--remote", action="store_true", help="원격 모드: 비교 때 대상 파일 내용을 읽지 않음")
    p_plan.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="동시 읽기 수 (외장 HDD는 1)")
    p_plan.add_argument("--cache-path", default=None, help="외부 SQLite 캐시 파일 경로")
    p_plan.add_argument(
        "--mass-change-threshold",
        type=float,
        default=DEFAULT_MASS_CHANGE_THRESHOLD,
        help="대량 변경 경고 비율 임계값 (기본: 0.5)",
    )
    p_plan.add_argument("--max-items", type=int, default=50, help="텍스트 보고서 상태별 최대 표시 항목 수")
    p_plan.add_argument("--ai-summary", action="store_true", help="AI용 요약(상태별 최대 5건 샘플) 출력")
    p_plan.add_argument("--json-out", default=None, help="JSON 보고서 저장 경로 (원본/대상 외부만 허용)")

    # V0.2 register subcommand
    p_reg = sub.add_parser("register", help="대상 저장장치 초기 등록 (사용자 승인 필요)")
    p_reg.add_argument("--target", required=True, help="등록할 대상 폴더 경로")
    p_reg.add_argument("--mgmt-root", default=None, help="관리 영역 루트 경로 (기본: 대상 상위/.DisaSync)")
    p_reg.add_argument("--target-id", default=None, help="지정할 target_id (기본: 자동 UUID)")
    p_reg.add_argument("--approve", action="store_true", help="초기 등록을 명시적으로 승인")

    # V0.2 approve subcommand
    p_app = sub.add_parser("approve", help="동기화 계획을 검토/승인하여 승인 파일 생성")
    p_app.add_argument("--source", required=True, help="기준 원본 폴더 경로")
    p_app.add_argument("--target", required=True, help="등록된 대상 폴더 경로")
    p_app.add_argument("--plan-out", required=True, help="승인 계획 JSON 출력 경로 (원본/대상 외부)")
    p_app.add_argument("--mgmt-root", default=None, help="관리 영역 루트 경로")
    p_app.add_argument("--target-id", default=None, help="대상 ID")
    p_app.add_argument("--mode", choices=[m.value for m in CompareMode], default=CompareMode.FAST.value)
    p_app.add_argument("--exclude-dir", action="append", default=[])
    p_app.add_argument("--exclude-ext", action="append", default=[])
    p_app.add_argument("--mtime-tolerance-ns", type=int, default=None)
    p_app.add_argument("--no-cache", action="store_true")
    p_app.add_argument("--move-detection", choices=MOVE_DETECTION_MODES, default=None)
    p_app.add_argument("--media-by-size", action="store_true")
    p_app.add_argument("--operation", choices=["legacy", "changes", "overwrite", "mirror"], default="legacy")
    p_app.add_argument("--remote", action="store_true", help="원격 모드")
    p_app.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    p_app.add_argument("--cache-path", default=None)
    p_app.add_argument("--mass-change-threshold", type=float, default=DEFAULT_MASS_CHANGE_THRESHOLD)
    p_app.add_argument("--select", action="append", default=[], help="추가로 선택할 상대 경로 (예: ARCHIVE)")
    p_app.add_argument("--deselect", action="append", default=[], help="제외할 상대 경로")
    p_app.add_argument("--confirm-mass-change", action="store_true", help="대량 변경 경고 확인")
    p_app.add_argument("--approve", action="store_true", help="계획 실행을 명시적으로 승인")

    # V0.2 execute subcommand
    p_exec = sub.add_parser("execute", help="승인된 동기화 계획 실행 (임시 복사·검증·격리·저널)")
    p_exec.add_argument("--plan", required=True, help="승인 계획 JSON 경로")
    p_exec.add_argument("--mgmt-root", default=None, help="관리 영역 루트 경로")
    p_exec.add_argument("--journal-path", default=None, help="외부 SQLite 저널 DB 경로")
    p_exec.add_argument("--chunk-size", type=int, default=DEFAULT_HASH_CHUNK_SIZE, help="복사 청크 크기(바이트)")

    p_exec.add_argument("--cache-path", default=None, help="동기화 기록을 저장할 캐시 DB 경로")
    p_exec.add_argument("--no-cache", action="store_true", help="동기화 기록을 저장하지 않음")

    # V0.2 recover subcommand
    p_rec = sub.add_parser("recover", help="미완료 SQLite 저널과 디스크 상태 대조 및 복구")
    p_rec.add_argument("--target", required=True, help="등록된 대상 폴더 경로")
    p_rec.add_argument("--mgmt-root", default=None, help="관리 영역 루트 경로")
    p_rec.add_argument("--target-id", default=None, help="대상 ID")
    p_rec.add_argument("--journal-path", default=None, help="외부 SQLite 저널 DB 경로")
    p_rec.add_argument("--job-id", default=None, help="특정 job_id만 검사/복구")
    p_rec.add_argument("--apply", action="store_true", help="안전하게 판정된 복구 작업을 실제로 적용")

    # V0.2 restore subcommand
    p_rst = sub.add_parser("restore", help="아카이브 파일을 대상으로 복원 (덮어쓰기 금지)")
    p_rst.add_argument("--target", required=True, help="등록된 대상 폴더 경로")
    p_rst.add_argument("--archive-file", required=True, help="복원할 아카이브 파일 경로")
    p_rst.add_argument("--dest-rel", required=True, help="복원될 대상 상대 경로")
    p_rst.add_argument("--mgmt-root", default=None, help="관리 영역 루트 경로")
    p_rst.add_argument("--target-id", default=None, help="대상 ID")
    p_rst.add_argument("--cache-path", default=None, help="동기화 기록이 있는 캐시 DB 경로")
    p_rst.add_argument("--approve", action="store_true", help="복원 작업을 명시적으로 승인")

    p_phone = sub.add_parser("phone", help="휴대폰(ADB) 연결: devices / pair / connect")
    phone_sub = p_phone.add_subparsers(dest="phone_command", required=True)
    phone_sub.add_parser("devices", help="연결된 휴대폰 목록")
    p_pair = phone_sub.add_parser("pair", help="무선 디버깅 페어링 (처음 한 번)")
    p_pair.add_argument("address", help="IP:페어링포트")
    p_pair.add_argument("code", help="6자리 코드")
    p_conn = phone_sub.add_parser("connect", help="무선 연결")
    p_conn.add_argument("address", help="IP:포트")

    # V1.0 gui subcommand
    sub.add_parser("gui", help="tkinter 데스크톱 GUI 실행")

    # V3.0 targets subcommand
    p_tgts = sub.add_parser("targets", help="다중 대상 카탈로그 관리")
    tgt_sub = p_tgts.add_subparsers(dest="targets_action", required=True)
    p_tlist = tgt_sub.add_parser("list", help="등록된 대상 목록 및 연결 상태 조회")
    p_tlist.add_argument("--catalog-path", default=None, help="대상 카탈로그 JSON 경로")
    p_tadd = tgt_sub.add_parser("add", help="기존 등록 대상을 카탈로그에 추가/갱신")
    p_tadd.add_argument("--target", required=True, help="등록된 대상 폴더 경로")
    p_tadd.add_argument("--mgmt-root", default=None, help="관리 영역 루트 경로")
    p_tadd.add_argument("--target-id", default=None, help="대상 ID")
    p_tadd.add_argument("--label", default=None, help="표시 별칭")
    p_tadd.add_argument("--catalog-path", default=None, help="대상 카탈로그 JSON 경로")
    p_trem = tgt_sub.add_parser("remove", help="카탈로그 목록에서만 대상 제거 (디스크 파일 보존)")
    p_trem.add_argument("--target-id", required=True, help="제거할 target_id")
    p_trem.add_argument("--catalog-path", default=None, help="대상 카탈로그 JSON 경로")

    # V3.0 history subcommand
    p_hist = sub.add_parser("history", help="SQLite 저널 작업 이력 조회")
    hist_sub = p_hist.add_subparsers(dest="history_action", required=True)
    p_hlist = hist_sub.add_parser("list", help="작업 이력 목록 조회")
    p_hlist.add_argument("--journal-path", default=None, help="외부 SQLite 저널 DB 경로")
    p_hlist.add_argument("--target-id", default=None, help="특정 target_id 필터")
    p_hlist.add_argument("--limit", type=int, default=50, help="최대 표시 건수")
    p_hlist.add_argument("--json-out", default=None, help="JSON 이력 내보내기 경로")
    p_hshow = hist_sub.add_parser("show", help="특정 작업 상세 항목 조회")
    p_hshow.add_argument("--job-id", required=True, help="조회할 job_id")
    p_hshow.add_argument("--journal-path", default=None, help="외부 SQLite 저널 DB 경로")

    return parser


def _make_exclusions(dirs: list[str], exts: list[str]) -> ExclusionConfig:
    merged_dirs = tuple(dict.fromkeys([".DisaSync", *dirs]))
    merged_exts = tuple(dict.fromkeys(exts))
    return ExclusionConfig(
        excluded_dirs=merged_dirs,
        excluded_extensions=merged_exts,
        exclude_reparse_points=True,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if hasattr(args, "move_detection") and args.move_detection is None:
        args.move_detection = "off" if args.remote or args.mode == "accurate" else "smart"

    try:
        if args.command == "gui":
            from .gui import launch_gui

            launch_gui()
            return 0

        if args.command == "targets":
            catalog = TargetCatalog(args.catalog_path)
            if args.targets_action == "list":
                entries = catalog.list_targets()
                if not entries:
                    print("등록된 다중 대상이 없습니다.")
                    return 0
                for entry in entries:
                    probe = probe_target_status(entry)
                    print(f"[{probe.status}] {entry.target_id} ({entry.label}) — {entry.target_root} | {probe.detail}")
                return 0
            if args.targets_action == "add":
                reg = find_target_registration(
                    args.target,
                    mgmt_root=args.mgmt_root,
                    target_id=args.target_id,
                )
                entry = catalog.upsert_from_registration(reg, label=args.label)
                print(f"대상 카탈로그 추가/갱신 완료: {entry.target_id} ({entry.label})")
                return 0
            if args.targets_action == "remove":
                removed = catalog.remove_target(args.target_id)
                print(f"목록 제거 {'완료' if removed else '대상 없음'}: {args.target_id}")
                return 0 if removed else 2

        if args.command == "history":
            with DurableJournal(args.journal_path) as journal:
                if args.history_action == "list":
                    records = list_job_history(journal, target_id=args.target_id, limit=args.limit)
                    if not records:
                        print("기록된 작업 이력이 없습니다.")
                        return 0
                    for rec in records:
                        print(
                            f"[{rec.job.status}] {rec.job.job_id} target={rec.job.target_id} "
                            f"items={rec.total_items} ({format_state_counts_short(rec.state_counts)}) "
                            f"updated={rec.job.updated_at}"
                        )
                    if args.json_out:
                        protected: list[str] = []
                        for rec in records:
                            protected.extend([rec.job.source_root, rec.job.target_root])
                        saved = export_history_json(records, args.json_out, protected_roots=protected)
                        print(f"이력 JSON 저장 완료: {saved}")
                    return 0
                if args.history_action == "show":
                    job, items = get_job_detail(journal, args.job_id)
                    if not job:
                        print(f"작업을 찾을 수 없습니다: {args.job_id}", file=sys.stderr)
                        return 2
                    print(f"=== 작업 상세 ({job.job_id}) ===")
                    print(f"대상: {job.target_id} ({job.target_root})")
                    print(f"원본: {job.source_root}")
                    print(f"상태: {job.status}, 갱신: {job.updated_at}")
                    for it in items:
                        msg = f" — {it.error_message}" if it.error_message else ""
                        print(f"  #{it.item_index:03d} [{it.state}] {it.action} {it.rel_path}{msg}")
                    return 0

        if args.command == "scan":
            excl = _make_exclusions(args.exclude_dir, args.exclude_ext)
            backend = LocalBackend(args.path, read_only=True)
            res = scan_backend(backend, side="source", exclusions=excl)
            print(f"경로: {res.root_path}")
            print(f"장치: {res.device.device_id} (FS={res.device.fs_type or 'unknown'}, 확실={res.device.identity_certain})")
            print(f"파일: {len(res.files)}개 ({res.total_bytes} B), 디렉터리: {len(res.dirs)}개, 빈 폴더: {len(res.empty_dirs)}개")
            print(f"제외: {len(res.excluded_paths)}개, 링크제외: {len(res.reparse_paths)}개, 불완전: {res.incomplete}")
            print(f"스캔 시간: {res.scan_duration_s * 1000:.2f} ms")
            for issue in res.issues:
                if issue.severity != "INFO":
                    print(f"  [{issue.severity}] {issue.rel_path}: {issue.message}")
            return 2 if res.incomplete else 0

        if getattr(args, "remote", False) and args.mode == CompareMode.ACCURATE.value:
            parser.error("--remote 와 --mode accurate 는 함께 쓸 수 없습니다.")

        if args.command == "phone":
            try:
                if args.phone_command == "pair":
                    print(adb.pair(args.address, args.code))
                elif args.phone_command == "connect":
                    print(adb.connect(args.address))
                else:
                    for serial, state in adb.list_devices():
                        print(f"{serial}\t{state}")
            except adb.AdbError as exc:
                print(exc, file=sys.stderr)
                return 1
            return 0

        if args.command == "plan":
            excl = _make_exclusions(args.exclude_dir, args.exclude_ext)
            plan = build_plan(
                args.source,
                args.target,
                mode=CompareMode(args.mode),
                exclusions=excl,
                mtime_tolerance_override_ns=args.mtime_tolerance_ns,
                use_cache=not args.no_cache,
                cache_path=args.cache_path,
                mass_change_threshold=args.mass_change_threshold,
                move_detection=args.move_detection,
                workers=args.workers,
                remote_mode=args.remote, operation=args.operation,
                media_by_size=args.media_by_size,
            )
            if args.ai_summary:
                print(format_ai_summary(plan))
            else:
                print(format_text_report(plan, max_items_per_status=args.max_items))

            if args.json_out:
                saved = write_json_report(plan, args.json_out)
                print(f"\nJSON 보고서 저장 완료: {saved}")

            return 2 if plan.blocked else 0

        if args.command == "register":
            reg = register_target(
                args.target,
                approved=args.approve,
                mgmt_root=args.mgmt_root,
                target_id=args.target_id,
            )
            print(f"대상 등록 완료: target_id={reg.target_id}")
            print(f"  장치 ID : {reg.device_id} (FS={reg.fs_type or 'unknown'})")
            print(f"  등록 경로: {reg.target_root}")
            print(f"  관리 영역: {reg.mgmt_dir}")
            print(f"  등록 파일: {reg.registration_file}")
            return 0

        if args.command == "approve":
            reg = find_target_registration(
                args.target,
                mgmt_root=args.mgmt_root,
                target_id=args.target_id,
            )
            excl = _make_exclusions(args.exclude_dir, args.exclude_ext)
            plan = build_plan(
                args.source,
                args.target,
                registration=reg,
                mode=CompareMode(args.mode),
                exclusions=excl,
                mtime_tolerance_override_ns=args.mtime_tolerance_ns,
                use_cache=not args.no_cache,
                cache_path=args.cache_path,
                mass_change_threshold=args.mass_change_threshold,
                move_detection=args.move_detection,
                workers=args.workers,
                remote_mode=args.remote, operation=args.operation,
                media_by_size=args.media_by_size,
            )
            approved_plan = create_approved_plan(
                plan,
                reg,
                approved=args.approve,
                confirm_mass_change=args.confirm_mass_change,
                select_rel_paths=set(args.select),
                deselect_rel_paths=set(args.deselect),
            )
            saved = save_approved_plan(approved_plan, args.plan_out)
            selected_cnt = sum(1 for i in approved_plan.items if i.selected)
            print(f"승인 계획 생성 완료: job_id={approved_plan.job_id}, 선택 항목={selected_cnt}건")
            print(f"  plan_digest: {approved_plan.plan_digest}")
            print(f"  저장 경로  : {saved}")
            return 0

        if args.command == "execute":
            approved_plan = load_approved_plan(args.plan)
            reg = find_target_registration(
                approved_plan.target_root,
                mgmt_root=args.mgmt_root,
                target_id=approved_plan.target_id,
            )
            with DurableJournal(args.journal_path) as journal:
                report = execute_approved_plan(
                    approved_plan,
                    reg,
                    journal,
                    chunk_size=args.chunk_size,
                    record_path=None if args.no_cache else (args.cache_path or default_cache_path()),
                )
            print(f"=== Disa Sync 실행 결과 ({report.job_id}) ===")
            print(f"성공: {len(report.succeeded)}, 건너뜀(완료): {len(report.skipped_done)}, 실패: {len(report.failed)}, 중단: {len(report.cancelled)}, 복구필요: {len(report.recovery_required)}")
            print(f"전송 바이트: {report.total_bytes_transferred} B, 소요 시간: {report.duration_s * 1000:.2f} ms")
            print(f"검증 참고: {report.verification_note}")
            if report.manifest_path:
                print(f"복구 매니페스트: {report.manifest_path}")
            if report.aborted:
                print(f"중단 사유: {report.abort_reason}")
            return 2 if (report.failed or report.recovery_required or report.aborted) else 0

        if args.command == "recover":
            reg = find_target_registration(
                args.target,
                mgmt_root=args.mgmt_root,
                target_id=args.target_id,
            )
            with DurableJournal(args.journal_path) as journal:
                rec_report = recover_unfinished_jobs(
                    reg,
                    journal,
                    job_id=args.job_id,
                    apply=args.apply,
                )
            print(f"=== Disa Sync 복구 {'적용' if args.apply else '점검'} 결과 ({reg.target_id}) ===")
            if not rec_report.decisions:
                print("미완료 저널 항목이 없습니다.")
                return 0
            for d in rec_report.decisions:
                print(
                    f"  [{d.job_id}#{d.item_index}] {d.action} {d.rel_path}: "
                    f"{d.previous_state} -> {d.proposed_action} ({d.result_state}) — {d.reason}"
                )
            return 2 if rec_report.needs_user_confirmation else 0

        if args.command == "restore":
            reg = find_target_registration(
                args.target,
                mgmt_root=args.mgmt_root,
                target_id=args.target_id,
            )
            restored_path = restore_archive_file(
                reg,
                args.archive_file,
                args.dest_rel,
                approved=args.approve,
                record_path=args.cache_path or default_cache_path(),
            )
            print(f"아카이브 복원 완료: {restored_path}")
            return 0

    except (PathSafetyError, TargetVerificationError, PlanApprovalError, InsufficientSpaceError) as exc:
        print(f"[안전/승인 오류] {exc}", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"[입력 오류] {exc}", file=sys.stderr)
        return 4

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
