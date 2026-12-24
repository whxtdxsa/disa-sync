"""Job history query and safe export service (V2.0)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from typing import Optional

from .journal import DurableJournal, JournalItem, JournalJob
from .path_safety import PathSafetyError, _is_same_or_nested


@dataclass(frozen=True)
class JobHistoryRecord:
    job: JournalJob
    state_counts: dict[str, int]
    total_items: int


def list_job_history(
    journal: DurableJournal,
    *,
    target_id: Optional[str] = None,
    limit: int = 100,
) -> list[JobHistoryRecord]:
    journal.open()
    jobs = journal.list_jobs(target_id=target_id, limit=limit)
    records: list[JobHistoryRecord] = []
    for job in jobs:
        counts = journal.get_job_state_counts(job.job_id)
        records.append(
            JobHistoryRecord(
                job=job,
                state_counts=counts,
                total_items=sum(counts.values()),
            )
        )
    return records


def get_job_detail(journal: DurableJournal, job_id: str) -> tuple[Optional[JournalJob], list[JournalItem]]:
    journal.open()
    return journal.get_job(job_id), journal.get_job_items(job_id)


def format_state_counts_short(counts: dict[str, int]) -> str:
    if not counts:
        return "-"
    parts = [f"{k}:{v}" for k, v in sorted(counts.items()) if v > 0]
    return ", ".join(parts) if parts else "-"


def export_history_json(
    records: list[JobHistoryRecord],
    output_path: str,
    *,
    protected_roots: Optional[list[str]] = None,
) -> str:
    out_abs = os.path.abspath(output_path)
    out_real = os.path.realpath(out_abs)
    for root in protected_roots or []:
        if not root:
            continue
        if _is_same_or_nested(out_abs, root) or _is_same_or_nested(out_real, os.path.realpath(root)):
            raise PathSafetyError(f"이력 내보내기 경로가 보호 폴더와 겹칠 수 없습니다: {out_abs}")

    parent = os.path.dirname(out_abs)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = [asdict(r) for r in records]
    with open(out_abs, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return out_abs
