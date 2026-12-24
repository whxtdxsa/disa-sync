"""Core data models and enumerations for Disa Sync."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class CompareMode(str, Enum):
    FAST = "fast"
    ACCURATE = "accurate"


class EntryKind(str, Enum):
    FILE = "file"
    DIR = "dir"
    REPARSE = "reparse"
    OTHER = "other"


class ActionStatus(str, Enum):
    SAME = "SAME"
    COPY = "COPY"
    UPDATE = "UPDATE"
    MOVE = "MOVE"
    ARCHIVE = "ARCHIVE"
    CONFLICT = "CONFLICT"
    ERROR = "ERROR"
    CREATE_DIR = "CREATE_DIR"


@dataclass(frozen=True)
class BackendCapabilities:
    read_only: bool = True
    supports_copy: bool = False
    supports_move: bool = False
    supports_hash: bool = True
    supports_free_space: bool = True
    supports_file_id: bool = True
    supports_resume_inside_file: bool = False
    fs_type: Optional[str] = None


@dataclass(frozen=True)
class DeviceIdentity:
    root_path: str
    device_id: str
    volume_guid: Optional[str] = None
    volume_serial: Optional[str] = None
    volume_mount: Optional[str] = None
    fs_type: Optional[str] = None
    identity_certain: bool = False
    note: Optional[str] = None


@dataclass(frozen=True)
class FileMetadata:
    rel_path: str
    kind: EntryKind
    size: int
    mtime_ns: int
    ctime_ns: Optional[int] = None
    file_id: Optional[int] = None


@dataclass(frozen=True)
class ScanIssue:
    rel_path: str
    kind: str  # "scan_error" | "stat_error" | "path_validation" | "excluded" | "reparse" | "hash_error"
    severity: str  # "ERROR" | "CONFLICT" | "INFO"
    message: str


@dataclass
class ScanResult:
    side: str  # "source" | "target"
    root_path: str
    device: DeviceIdentity
    files: dict[str, FileMetadata] = field(default_factory=dict)
    dirs: set[str] = field(default_factory=set)
    empty_dirs: set[str] = field(default_factory=set)
    excluded_paths: list[str] = field(default_factory=list)
    reparse_paths: list[str] = field(default_factory=list)
    issues: list[ScanIssue] = field(default_factory=list)
    scan_duration_s: float = 0.0

    @property
    def incomplete(self) -> bool:
        return any(issue.severity == "ERROR" for issue in self.issues)

    @property
    def total_bytes(self) -> int:
        return sum(meta.size for meta in self.files.values())


@dataclass(frozen=True)
class ExclusionConfig:
    excluded_dirs: tuple[str, ...] = (".DisaSync",)
    excluded_extensions: tuple[str, ...] = ()
    exclude_reparse_points: bool = True

    def normalized_dirs(self) -> set[str]:
        return {d.strip("/\\").casefold() for d in self.excluded_dirs if d.strip("/\\")}

    def normalized_extensions(self) -> set[str]:
        result: set[str] = set()
        for ext in self.excluded_extensions:
            cleaned = ext.strip().casefold()
            if not cleaned:
                continue
            if not cleaned.startswith("."):
                cleaned = "." + cleaned
            result.add(cleaned)
        return result


@dataclass(frozen=True)
class PlanItem:
    status: ActionStatus
    rel_path: str
    selected: bool
    reason: str
    source_meta: Optional[FileMetadata] = None
    target_meta: Optional[FileMetadata] = None
    target_old_rel_path: Optional[str] = None
    source_sha256: Optional[str] = None
    target_sha256: Optional[str] = None
    cache_based: bool = False
    metadata_differs: bool = False
    comparison_basis: str = ""  # e.g., "metadata", "sha256", "size", "path_validation"
    estimated_transfer_bytes: int = 0
    estimated_archive_bytes: int = 0
    notes: tuple[str, ...] = ()


@dataclass
class TimingReport:
    source_scan_s: float = 0.0
    target_scan_s: float = 0.0
    compare_s: float = 0.0
    hash_s: float = 0.0
    plan_s: float = 0.0
    total_s: float = 0.0
    files_hashed: int = 0
    bytes_hashed: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    cache_invalidations: int = 0
    record_hits: int = 0


@dataclass
class PlanSummary:
    counts_by_status: dict[str, int] = field(default_factory=dict)
    source_file_count: int = 0
    source_total_bytes: int = 0
    target_file_count: int = 0
    target_total_bytes: int = 0
    source_empty_dir_count: int = 0
    target_empty_dir_count: int = 0
    excluded_source_count: int = 0
    excluded_target_count: int = 0
    reparse_source_count: int = 0
    reparse_target_count: int = 0
    estimated_transfer_bytes: int = 0
    estimated_archive_bytes: int = 0
    target_free_bytes: Optional[int] = None
    estimated_seconds: Optional[float] = None
    archive_and_move_ratio: float = 0.0


@dataclass
class SyncPlan:
    job_id: str
    created_at: str
    source_root: str
    target_root: str
    source_device: DeviceIdentity
    target_device: DeviceIdentity
    compare_mode: CompareMode
    compare_guarantee_note: str
    mtime_tolerance_ns: int
    mtime_tolerance_reason: str
    cache_enabled: bool
    cache_path: Optional[str]
    items: list[PlanItem] = field(default_factory=list)
    source_issues: list[ScanIssue] = field(default_factory=list)
    target_issues: list[ScanIssue] = field(default_factory=list)
    summary: PlanSummary = field(default_factory=PlanSummary)
    timing: TimingReport = field(default_factory=TimingReport)
    blocked: bool = False
    block_reasons: list[str] = field(default_factory=list)
    mass_change_warning: bool = False
    mass_change_threshold: float = 0.50
    warnings: list[str] = field(default_factory=list)
    read_only_v01: bool = True
