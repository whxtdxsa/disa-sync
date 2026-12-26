"""Comparison, classification, and MOVE candidate detection."""
from __future__ import annotations
import time
from collections import defaultdict
from typing import Optional
from .cache import HashCache
from .models import ActionStatus, CompareMode, FileMetadata, PlanItem, ScanIssue, ScanResult, TimingReport
from .path_safety import detect_unicode_and_case_conflicts
from .storage import FileChangedDuringReadError, StorageBackend
from .comparison_hash import DEFAULT_WORKERS, _HashHelper
from .compare_remote import compare_remote
from .compare_local import compare_local


MOVE_DETECTION_MODES = ("smart", "full", "off")


MEDIA_EXTENSIONS = frozenset(
    ".jpg .jpeg .png .gif .heic .heif .webp .bmp .tif .tiff .dng .cr2 .cr3 .nef .arw .raf .orf .rw2 "
    ".mp4 .mov .m4v .avi .mkv .wmv .mts .m2ts .3gp .webm".split()
)


def is_media(rel_path: str) -> bool:
    name = rel_path.rsplit("/", 1)[-1]
    return "." in name and "." + name.rsplit(".", 1)[1].lower() in MEDIA_EXTENSIONS


def _collect_issue_map(issues: list[ScanIssue]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    conflicts: dict[str, list[str]] = defaultdict(list)
    errors: dict[str, list[str]] = defaultdict(list)
    for issue in issues:
        if issue.severity == "ERROR":
            errors[issue.rel_path].append(issue.message)
        elif issue.severity == "CONFLICT":
            conflicts[issue.rel_path].append(issue.message)
    return dict(conflicts), dict(errors)


def _is_under_any_dir(rel_path: str, dirs: set[str]) -> bool:
    if not dirs:
        return False
    parts = rel_path.split("/")
    prefix = ""
    for part in parts[:-1]:
        prefix = f"{prefix}/{part}" if prefix else part
        if prefix in dirs:
            return True
    return False


def compare_scans(
    source_backend: StorageBackend,
    target_backend: StorageBackend,
    source_scan: ScanResult,
    target_scan: ScanResult,
    *,
    mode: CompareMode,
    mtime_tolerance_ns: int,
    cache: Optional[HashCache] = None,
    progress=None,
    move_detection: str = "smart",
    workers: int = DEFAULT_WORKERS,
    remote_mode: bool = False,
    operation: str = "legacy",
    media_by_size: bool = False,
) -> tuple[list[PlanItem], TimingReport]:
    """Compare source and target scans and classify items according to SPEC sections 4 & 5."""
    t_compare_start = time.perf_counter()
    remote = remote_mode and mode == CompareMode.FAST
    media = media_by_size and mode == CompareMode.FAST  # 정밀 비교가 우선
    if remote and cache is None:
        raise ValueError("원격 모드는 해시 캐시(동기화 기록)가 필요합니다.")
    hasher = _HashHelper(
        source_backend=source_backend,
        target_backend=target_backend,
        source_scan=source_scan,
        target_scan=target_scan,
        mode=mode,
        mtime_tolerance_ns=mtime_tolerance_ns,
        cache=cache,
        workers=workers,
        progress=progress,
        remote=remote,
    )
    if move_detection not in MOVE_DETECTION_MODES:
        raise ValueError(f"알 수 없는 이동 찾기 방식: {move_detection}")
    if remote and move_detection == "full":
        move_detection = "smart"  # 원격은 대상을 읽지 않으므로 full 이 따로 없다

    items: list[PlanItem] = []

    src_conflict_issues, src_error_issues = _collect_issue_map(source_scan.issues)
    dst_conflict_issues, dst_error_issues = _collect_issue_map(target_scan.issues)

    # Unicode NFC/NFD and case-only collisions across files & dirs on both sides
    all_src_paths = set(source_scan.files) | source_scan.dirs
    all_dst_paths = set(target_scan.files) | target_scan.dirs
    nfc_conflicts, case_conflicts = detect_unicode_and_case_conflicts(all_src_paths, all_dst_paths)

    # File / Directory type conflicts at the same exact relative path
    type_conflict_dirs: set[str] = set()
    type_conflict_paths: set[str] = set()
    for rel in sorted((set(source_scan.files) & target_scan.dirs) | (set(target_scan.files) & source_scan.dirs)):
        type_conflict_paths.add(rel)
        if rel in source_scan.dirs or rel in target_scan.dirs:
            type_conflict_dirs.add(rel)

    # Build sets of blocked paths (excluded from COPY / UPDATE / ARCHIVE / MOVE)
    conflict_reasons: dict[str, list[str]] = defaultdict(list)
    error_reasons: dict[str, list[str]] = defaultdict(list)

    for rel, msgs in src_error_issues.items():
        error_reasons[rel].extend(f"[원본] {m}" for m in msgs)
    for rel, msgs in dst_error_issues.items():
        error_reasons[rel].extend(f"[대상] {m}" for m in msgs)

    for rel, msgs in src_conflict_issues.items():
        conflict_reasons[rel].extend(f"[원본] {m}" for m in msgs)
    for rel, msgs in dst_conflict_issues.items():
        conflict_reasons[rel].extend(f"[대상] {m}" for m in msgs)
    for rel, msgs in nfc_conflicts.items():
        conflict_reasons[rel].extend(msgs)
    for rel, msgs in case_conflicts.items():
        conflict_reasons[rel].extend(msgs)
    for rel in type_conflict_paths:
        conflict_reasons[rel].append("파일/디렉터리 유형 충돌 (자동 교체 금지)")

    # Files located under a file/dir type conflict directory are also marked CONFLICT
    for rel in all_src_paths | all_dst_paths:
        if _is_under_any_dir(rel, type_conflict_dirs):
            conflict_reasons[rel].append("상위 경로의 파일/디렉터리 유형 충돌 영향")

    excluded_from_ops = set(conflict_reasons) | set(error_reasons)

    # Emit directory-level errors/conflicts (file-level ones are handled below)
    all_files = set(source_scan.files) | set(target_scan.files)
    for rel in sorted(set(error_reasons) - all_files):
        items.append(
            PlanItem(
                status=ActionStatus.ERROR,
                rel_path=rel,
                selected=False,
                reason="; ".join(error_reasons[rel]),
                comparison_basis="scan_or_path",
            )
        )
    for rel in sorted(set(conflict_reasons) - all_files - set(error_reasons)):
        items.append(
            PlanItem(
                status=ActionStatus.CONFLICT,
                rel_path=rel,
                selected=False,
                reason="; ".join(conflict_reasons[rel]),
                comparison_basis="path_validation",
            )
        )

    # Emit file-level errors/conflicts
    for rel in sorted(all_files & set(error_reasons)):
        items.append(
            PlanItem(
                status=ActionStatus.ERROR,
                rel_path=rel,
                selected=False,
                reason="; ".join(error_reasons[rel]),
                source_meta=source_scan.files.get(rel),
                target_meta=target_scan.files.get(rel),
                comparison_basis="scan_or_path",
            )
        )
    for rel in sorted((all_files & set(conflict_reasons)) - set(error_reasons)):
        items.append(
            PlanItem(
                status=ActionStatus.CONFLICT,
                rel_path=rel,
                selected=False,
                reason="; ".join(conflict_reasons[rel]),
                source_meta=source_scan.files.get(rel),
                target_meta=target_scan.files.get(rel),
                comparison_basis="path_validation",
            )
        )

    common_files = sorted((set(source_scan.files) & set(target_scan.files)) - excluded_from_ops)
    source_only_files = sorted((set(source_scan.files) - set(target_scan.files)) - excluded_from_ops)
    target_only_files = sorted((set(target_scan.files) - set(source_scan.files)) - excluded_from_ops)

    # 1) Compare files existing at the exact same relative path
    by_media: set[str] = set()
    if operation == "overwrite":
        for rel in common_files:
            src, dst = source_scan.files[rel], target_scan.files[rel]
            items.append(PlanItem(ActionStatus.UPDATE, rel, True, "전체 덮어쓰기", src, dst,
                                  comparison_basis="overwrite", estimated_transfer_bytes=src.size,
                                  estimated_archive_bytes=dst.size))
        common_files = []
    if media and (not remote or operation == "legacy"):
        for rel in common_files:
            src_meta, dst_meta = source_scan.files[rel], target_scan.files[rel]
            if src_meta.size != dst_meta.size or not is_media(rel):
                continue
            row = hasher.record_row(rel)
            if row is not None and not row["sha256"]:
                continue  # 다르다고 확인됐거나 업로드가 끝나지 않은 파일
            by_media.add(rel)
            items.append(
                PlanItem(
                    status=ActionStatus.SAME,
                    rel_path=rel,
                    selected=False,
                    reason="사진·영상: 이름과 크기 일치 (내용·수정일 미확인)",
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    metadata_differs=src_meta.mtime_ns != dst_meta.mtime_ns,
                    comparison_basis="media_size",
                    notes=("동일 내용 보장 아님",),
                )
            )
    if remote:
        items.extend(compare_remote(hasher, common_files, source_scan, target_scan,
                                    mtime_tolerance_ns, operation != "legacy", by_media, progress))
    else:
        items.extend(compare_local(hasher, common_files, source_scan, target_scan, mode,
                                   mtime_tolerance_ns, progress, by_media))

    # 2) MOVE candidate detection between source-only and target-only files grouped by size
    matched_src_only: set[str] = set()
    matched_dst_only: set[str] = set()

    # 2a) 이름·크기·수정일이 모두 같은 유일한 쌍은 읽지 않고 이동 후보로 제안한다.
    #     실행 직전에 양쪽을 다시 해시하므로 내용이 다르면 이동하지 않는다.
    if mode != CompareMode.ACCURATE and move_detection == "smart":
        src_by_key: dict[tuple[str, int], list[str]] = defaultdict(list)
        dst_by_key: dict[tuple[str, int], list[str]] = defaultdict(list)
        for rel in source_only_files:
            src_by_key[(rel.rsplit("/", 1)[-1], source_scan.files[rel].size)].append(rel)
        for rel in target_only_files:
            dst_by_key[(rel.rsplit("/", 1)[-1], target_scan.files[rel].size)].append(rel)
        for key in sorted(set(src_by_key) & set(dst_by_key)):
            if key[1] == 0 or len(src_by_key[key]) != 1 or len(dst_by_key[key]) != 1:
                continue
            new_rel, old_rel = src_by_key[key][0], dst_by_key[key][0]
            src_meta, dst_meta = source_scan.files[new_rel], target_scan.files[old_rel]
            # 이동은 실행 직전에 내용을 확인하므로, 옵션이 켜진 사진·영상은 수정일을 보지 않는다.
            if abs(src_meta.mtime_ns - dst_meta.mtime_ns) > mtime_tolerance_ns and not (
                media and is_media(new_rel)
            ):
                continue
            matched_src_only.add(new_rel)
            matched_dst_only.add(old_rel)
            items.append(
                PlanItem(
                    status=ActionStatus.MOVE,
                    rel_path=new_rel,
                    target_old_rel_path=old_rel,
                    selected=True,
                    reason=f"이름·크기·수정일 일치 (이동 제안: {old_rel} -> {new_rel})",
                    source_meta=src_meta,
                    target_meta=dst_meta,
                    comparison_basis="name_size_mtime",
                    notes=("승인된 기존 대상 경로 제거(이동) 수반", "실행 직전에 내용 확인 (불일치하면 이동하지 않음)"),
                )
            )

    src_only_by_size: dict[int, list[FileMetadata]] = defaultdict(list)
    dst_only_by_size: dict[int, list[FileMetadata]] = defaultdict(list)
    if move_detection != "off":
        for rel in source_only_files:
            if rel not in matched_src_only:
                meta = source_scan.files[rel]
                src_only_by_size[meta.size].append(meta)
        for rel in target_only_files:
            if rel not in matched_dst_only:
                meta = target_scan.files[rel]
                dst_only_by_size[meta.size].append(meta)

    candidate_sizes = sorted(set(src_only_by_size) & set(dst_only_by_size))
    if remote:
        # 대상을 읽지 않고 해시를 아는 파일만 이동 후보로 삼는다.
        for size in candidate_sizes:
            dst_only_by_size[size] = [
                m for m in dst_only_by_size[size] if hasher.lookup("target", m)
            ]
        candidate_sizes = [s for s in candidate_sizes if dst_only_by_size[s]]
    elif move_detection == "smart":
        # 2b) 읽을 가치가 있는 후보만 남긴다: 이름 또는 수정일이 같거나, 대상 해시를 이미 아는 경우
        for size in candidate_sizes:
            sources, targets = src_only_by_size[size], dst_only_by_size[size]
            keep_src: set[str] = set()
            keep_dst: set[str] = set()
            for dst in targets:
                known = hasher.lookup("target", dst)
                for src in sources:
                    if (
                        known
                        or src.rel_path.rsplit("/", 1)[-1] == dst.rel_path.rsplit("/", 1)[-1]
                        or abs(src.mtime_ns - dst.mtime_ns) <= mtime_tolerance_ns
                    ):
                        keep_src.add(src.rel_path)
                        keep_dst.add(dst.rel_path)
            src_only_by_size[size] = [m for m in sources if m.rel_path in keep_src]
            dst_only_by_size[size] = [m for m in targets if m.rel_path in keep_dst]
        candidate_sizes = [s for s in candidate_sizes if src_only_by_size[s] and dst_only_by_size[s]]
    # Queue both drives from the start, including for large rename batches.
    from itertools import zip_longest
    sources = (m for size in candidate_sizes for m in src_only_by_size[size])
    targets = (m for size in candidate_sizes for m in dst_only_by_size[size])
    hasher.prefetch([
        (side, meta)
        for src, dst in zip_longest(sources, targets)
        for side, meta in (("source", src), ("target", dst))
        if meta is not None
    ])
    for size in candidate_sizes:
        if progress:
            progress.emit("MOVE 후보 비교", str(size))
        src_hash_groups: dict[str, list[tuple[FileMetadata, bool]]] = defaultdict(list)
        dst_hash_groups: dict[str, list[tuple[FileMetadata, bool]]] = defaultdict(list)

        for src_meta in src_only_by_size[size]:
            try:
                digest, cached, latest = hasher.get_hash("source", src_meta)
                src_hash_groups[digest].append((latest, cached))
            except FileChangedDuringReadError as exc:
                matched_src_only.add(src_meta.rel_path)
                items.append(
                    PlanItem(
                        status=ActionStatus.CONFLICT,
                        rel_path=src_meta.rel_path,
                        selected=False,
                        reason=str(exc),
                        source_meta=src_meta,
                        comparison_basis="sha256",
                    )
                )
            except OSError as exc:
                matched_src_only.add(src_meta.rel_path)
                items.append(
                    PlanItem(
                        status=ActionStatus.ERROR,
                        rel_path=src_meta.rel_path,
                        selected=False,
                        reason=f"원본 해시 계산 실패: {exc}",
                        source_meta=src_meta,
                        comparison_basis="sha256",
                    )
                )

        for dst_meta in dst_only_by_size[size]:
            try:
                digest, cached, latest = hasher.get_hash("target", dst_meta)
                dst_hash_groups[digest].append((latest, cached))
            except FileChangedDuringReadError as exc:
                matched_dst_only.add(dst_meta.rel_path)
                items.append(
                    PlanItem(
                        status=ActionStatus.CONFLICT,
                        rel_path=dst_meta.rel_path,
                        selected=False,
                        reason=str(exc),
                        target_meta=dst_meta,
                        comparison_basis="sha256",
                    )
                )
            except OSError as exc:
                matched_dst_only.add(dst_meta.rel_path)
                items.append(
                    PlanItem(
                        status=ActionStatus.ERROR,
                        rel_path=dst_meta.rel_path,
                        selected=False,
                        reason=f"대상 해시 계산 실패: {exc}",
                        target_meta=dst_meta,
                        comparison_basis="sha256",
                    )
                )

        common_hashes = sorted(set(src_hash_groups) & set(dst_hash_groups))
        for digest in common_hashes:
            src_group = src_hash_groups[digest]
            dst_group = dst_hash_groups[digest]

            if len(src_group) == 1 and len(dst_group) == 1:
                src_meta, src_cached = src_group[0]
                dst_meta, dst_cached = dst_group[0]
                matched_src_only.add(src_meta.rel_path)
                matched_dst_only.add(dst_meta.rel_path)
                cache_used = src_cached or dst_cached
                notes_list = ["승인된 기존 대상 경로 제거(이동) 수반"]
                if cache_used:
                    notes_list.append("캐시 기반 MOVE 후보 제안 (확정/실행 전 재해시 필수)")
                items.append(
                    PlanItem(
                        status=ActionStatus.MOVE,
                        rel_path=src_meta.rel_path,
                        target_old_rel_path=dst_meta.rel_path,
                        selected=True,
                        reason=f"유일한 SHA-256 일치 (이동 제안: {dst_meta.rel_path} -> {src_meta.rel_path})",
                        source_meta=src_meta,
                        target_meta=dst_meta,
                        source_sha256=digest,
                        target_sha256=digest,
                        cache_based=cache_used,
                        comparison_basis="sha256",
                        notes=tuple(notes_list),
                    )
                )
            else:
                # Ambiguous duplicate hash: never auto-MOVE; emit COPY + ARCHIVE unselected
                for src_meta, src_cached in src_group:
                    matched_src_only.add(src_meta.rel_path)
                    items.append(
                        PlanItem(
                            status=ActionStatus.COPY,
                            rel_path=src_meta.rel_path,
                            selected=False,
                            reason=(
                                f"중복 해시 MOVE 후보 다수 (원본 {len(src_group)}건 / 대상 {len(dst_group)}건) "
                                "— 자동 이동 제외, 사용자 확인 필요"
                            ),
                            source_meta=src_meta,
                            source_sha256=digest,
                            cache_based=src_cached,
                            comparison_basis="sha256",
                            estimated_transfer_bytes=src_meta.size,
                            notes=("ambiguous_move_group",),
                        )
                    )
                for dst_meta, dst_cached in dst_group:
                    matched_dst_only.add(dst_meta.rel_path)
                    items.append(
                        PlanItem(
                            status=ActionStatus.ARCHIVE,
                            rel_path=dst_meta.rel_path,
                            selected=False,
                            reason=(
                                f"중복 해시 MOVE 후보 다수 (원본 {len(src_group)}건 / 대상 {len(dst_group)}건) "
                                "— 자동 이동 제외, 사용자 확인 필요"
                            ),
                            target_meta=dst_meta,
                            target_sha256=digest,
                            cache_based=dst_cached,
                            comparison_basis="sha256",
                            estimated_archive_bytes=dst_meta.size,
                            notes=("ambiguous_move_group",),
                        )
                    )

    # 3) Remaining source-only -> COPY, target-only -> ARCHIVE
    for rel in source_only_files:
        if rel in matched_src_only:
            continue
        meta = source_scan.files[rel]
        items.append(
            PlanItem(
                status=ActionStatus.COPY,
                rel_path=rel,
                selected=True,
                reason="원본에만 존재하는 파일",
                source_meta=meta,
                comparison_basis="existence",
                estimated_transfer_bytes=meta.size,
            )
        )

    for rel in target_only_files:
        if rel in matched_dst_only:
            continue
        meta = target_scan.files[rel]
        items.append(
            PlanItem(
                status=ActionStatus.ARCHIVE,
                rel_path=rel,
                selected=False,
                reason="대상에만 존재하는 파일 (기본 해제)",
                target_meta=meta,
                comparison_basis="existence",
                estimated_archive_bytes=meta.size,
            )
        )

    # 4) Empty directories present only on source -> separate approval item (never auto-delete)
    for rel in sorted(source_scan.empty_dirs - target_scan.dirs - excluded_from_ops):
        items.append(
            PlanItem(
                status=ActionStatus.CREATE_DIR,
                rel_path=rel,
                selected=False,
                reason="원본에만 존재하는 빈 폴더 (별도 승인 항목)",
                comparison_basis="empty_dir",
            )
        )

    if cache is not None:
        cache.flush()

    compare_elapsed = time.perf_counter() - t_compare_start
    timing = TimingReport(
        source_scan_s=source_scan.scan_duration_s,
        target_scan_s=target_scan.scan_duration_s,
        compare_s=max(0.0, compare_elapsed - hasher.hash_s),
        hash_s=hasher.hash_s,
        files_hashed=hasher.files_hashed,
        bytes_hashed=hasher.bytes_hashed,
        cache_hits=cache.hits if cache is not None else 0,
        cache_misses=cache.misses if cache is not None else 0,
        cache_invalidations=cache.invalidations if cache is not None else 0,
        record_hits=cache.record_hits if cache is not None else 0,
    )
    return items, timing
