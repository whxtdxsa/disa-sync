"""Read-only recursive directory scanner."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from .models import EntryKind, ExclusionConfig, ScanIssue, ScanResult
from .path_safety import (
    is_excluded_dir,
    is_excluded_file,
    validate_entry_path,
)
from .storage import StorageBackend


def scan_backend(
    backend: StorageBackend,
    *,
    side: str,
    exclusions: Optional[ExclusionConfig] = None,
    is_windows: Optional[bool] = None,
    workers: int = 1,
) -> ScanResult:
    """Scan a storage backend read-only and return structured metadata and issues."""
    excl = exclusions or ExclusionConfig()
    start = time.perf_counter()
    ident = backend.identity()
    result = ScanResult(
        side=side,
        root_path=ident.root_path,
        device=ident,
    )

    def _list(rel_dir: str):
        try:
            return rel_dir, list(backend.list(rel_dir)), None
        except OSError as exc:
            return rel_dir, [], exc

    def _walk():
        # 같은 깊이의 폴더 목록을 동시에 요청한다 (원격 드라이브의 왕복 지연 감소).
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            frontier = [""]
            while frontier:
                children: list[str] = []
                for listing in pool.map(_list, frontier):
                    yield (*listing, children)
                frontier = children

    for current_rel, entries, exc, children in _walk():
        has_any_child = False
        if exc is not None:
            result.issues.append(
                ScanIssue(
                    rel_path=current_rel or ".",
                    kind="scan_error",
                    severity="ERROR",
                    message=f"디렉터리 스캔 실패: {exc}",
                )
            )
            continue

        # Sort deterministically by exact name
        entries.sort(key=lambda item: item[0])

        for name, meta in entries:
            rel_path = meta.rel_path

            # Reparse points (symlinks/junctions) are excluded by default
            if meta.kind == EntryKind.REPARSE and excl.exclude_reparse_points:
                has_any_child = True
                result.reparse_paths.append(rel_path)
                result.issues.append(
                    ScanIssue(
                        rel_path=rel_path,
                        kind="reparse",
                        severity="INFO",
                        message="재분석 지점(심볼릭 링크/정션) 기본 제외",
                    )
                )
                continue

            if meta.kind == EntryKind.DIR:
                if is_excluded_dir(name, rel_path, excl):
                    has_any_child = True
                    result.excluded_paths.append(rel_path)
                    result.issues.append(
                        ScanIssue(
                            rel_path=rel_path,
                            kind="excluded",
                            severity="INFO",
                            message="제외 폴더 패턴 일치",
                        )
                    )
                    continue

                path_issues = validate_entry_path(
                    ident.root_path,
                    rel_path,
                    is_windows=is_windows,
                )
                if path_issues:
                    result.issues.extend(path_issues)

                has_any_child = True
                result.dirs.add(rel_path)
                children.append(rel_path)
                continue

            if meta.kind == EntryKind.FILE:
                if is_excluded_file(name, excl):
                    has_any_child = True
                    result.excluded_paths.append(rel_path)
                    result.issues.append(
                        ScanIssue(
                            rel_path=rel_path,
                            kind="excluded",
                            severity="INFO",
                            message="제외 확장자 패턴 일치",
                        )
                    )
                    continue

                path_issues = validate_entry_path(
                    ident.root_path,
                    rel_path,
                    is_windows=is_windows,
                )
                if path_issues:
                    result.issues.extend(path_issues)

                has_any_child = True
                result.files[rel_path] = meta
                continue

            # Unknown / special file or non-excluded reparse point
            has_any_child = True
            result.issues.append(
                ScanIssue(
                    rel_path=rel_path,
                    kind="stat_error",
                    severity="CONFLICT",
                    message=f"지원하지 않는 파일 유형: {meta.kind.value}",
                )
            )

        if current_rel and not has_any_child:
            result.empty_dirs.add(current_rel)

    result.scan_duration_s = time.perf_counter() - start
    return result
