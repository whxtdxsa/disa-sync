"""tkinter desktop UI for Disa Sync V1.0 (scan, dry-run, execute, progress/ETA, profiles, recovery, restore)."""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Optional

from . import adb
from .adb_sync import execute_phone_plan
from .approval import PlanApprovalError, create_approved_plan
from .cache import default_cache_path
from .comparator import DEFAULT_WORKERS
from .executor import (
    ExecutionProgress,
    ExecutionReport,
    InsufficientSpaceError,
    execute_approved_plan,
    restore_archive_file,
)
from .gui_logic import (
    ArchiveEntry,
    METHOD_HINTS,
    METHOD_LABELS,
    PlanSelectionState,
    method_of,
    move_labels,
    format_eta,
    format_speed,
    list_archive_files,
    parse_csv_patterns,
)
from .history import format_state_counts_short, get_job_detail, list_job_history
from .journal import DurableJournal
from .models import ActionStatus, CompareMode, ExclusionConfig, SyncPlan
from .path_safety import PathSafetyError
from .planner import DEFAULT_MASS_CHANGE_THRESHOLD, build_plan
from .scan_progress import ScanCancelled
from .profiles import ProfileStore, SyncProfile
from .recovery import RecoveryReport, recover_unfinished_jobs
from .registry import (
    TargetRegistration,
    TargetVerificationError,
    find_target_registration,
    register_target,
)
from .report import format_ai_summary, format_bytes, format_timing_line
from .targets import TargetCatalog, probe_target_status


class DisaSyncApp:
    """Main tkinter application controller for Disa Sync V1.0."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        profile_store: Optional[ProfileStore] = None,
        target_catalog: Optional[TargetCatalog] = None,
        journal_path: Optional[str] = None,
        cache_path: Optional[str] = None,
    ) -> None:
        self.root = root
        self.root.title("Disa Sync V2.0 — 안전한 단방향 동기화")
        self.root.geometry("1160x800")
        self.root.minsize(960, 660)

        self.profile_store = profile_store or ProfileStore()
        self.target_catalog = target_catalog or TargetCatalog()
        self.journal_path = journal_path
        self.cache_path = cache_path

        self._events: queue.Queue[tuple[str, object]] = queue.Queue()
        self._cancel_event = threading.Event()
        self._worker_running = False
        self._current_plan: Optional[SyncPlan] = None
        self._selection: Optional[PlanSelectionState] = None
        self._archive_entries: list[ArchiveEntry] = []
        self._item_id_to_rel: dict[str, str] = {}

        # Form state variables
        self.var_profile = tk.StringVar()
        self.var_source = tk.StringVar()
        self.var_target = tk.StringVar()
        self.var_mgmt_root = tk.StringVar()
        self.var_target_id = tk.StringVar()
        self.var_method = tk.StringVar(value="fast")
        self.var_method_hint = tk.StringVar()
        self.var_excl_dirs = tk.StringVar(value=".DisaSync")
        self.var_excl_exts = tk.StringVar(value="")
        self.var_use_cache = tk.BooleanVar(value=True)
        self.var_move = tk.StringVar()
        self._move_key = "smart"
        self.var_media = tk.BooleanVar(value=False)
        self.var_workers = tk.StringVar(value=str(DEFAULT_WORKERS))
        self.var_tolerance = tk.StringVar(value="")
        self.var_threshold = tk.StringVar(value=str(DEFAULT_MASS_CHANGE_THRESHOLD))
        self.var_status = tk.StringVar(value="준비됨 (원본은 읽기 전용으로 취급합니다)")
        self.var_summary = tk.StringVar(value="아직 스캔하지 않았습니다.")
        self.var_device = tk.StringVar(value="장치 상태: 미확인")
        self.var_progress_text = tk.StringVar(value="대기 중")
        self.var_progress_pct = tk.DoubleVar(value=0.0)
        self.var_restore_dest = tk.StringVar(value="")
        self.var_history_filter = tk.StringVar(value="")

        self._build_ui()
        self._refresh_profile_list()
        self._refresh_targets_list()
        self.root.after(100, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------
    # UI Layout
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        # 창이 좁아도 잘리지 않도록 상태 표시줄의 자리를 먼저 잡는다.
        status_bar = ttk.Label(self.root, textvariable=self.var_status, relief=tk.SUNKEN, anchor=tk.W, padding=(6, 3))
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        self.tab_sync = ttk.Frame(self.notebook)
        self.tab_recovery = ttk.Frame(self.notebook)
        self.tab_restore = ttk.Frame(self.notebook)
        self.tab_targets = ttk.Frame(self.notebook)
        self.tab_history = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_sync, text="동기화")
        self.notebook.add(self.tab_recovery, text="복구 점검/적용")
        self.notebook.add(self.tab_restore, text="아카이브 복원")
        self.notebook.add(self.tab_targets, text="대상 관리")
        self.notebook.add(self.tab_history, text="작업 이력")

        self._build_sync_tab()
        self._build_recovery_tab()
        self._build_restore_tab()
        self._build_targets_tab()
        self._build_history_tab()


    def _build_sync_tab(self) -> None:
        parent = self.tab_sync

        # Profile bar
        prof_frame = ttk.LabelFrame(parent, text="프로필", padding=6)
        prof_frame.pack(fill=tk.X, padx=6, pady=(6, 3))

        ttk.Label(prof_frame, text="저장된 프로필:").pack(side=tk.LEFT)
        self.cmb_profile = ttk.Combobox(prof_frame, textvariable=self.var_profile, state="readonly", width=26)
        self.cmb_profile.pack(side=tk.LEFT, padx=6)
        self.cmb_profile.bind("<<ComboboxSelected>>", lambda _e: self._load_selected_profile())

        ttk.Button(prof_frame, text="불러오기", command=self._load_selected_profile).pack(side=tk.LEFT, padx=2)
        ttk.Button(prof_frame, text="저장", command=self._save_current_profile).pack(side=tk.LEFT, padx=2)
        ttk.Button(prof_frame, text="삭제", command=self._delete_selected_profile).pack(side=tk.LEFT, padx=2)

        # Paths & options frame
        cfg_frame = ttk.LabelFrame(parent, text="경로 및 비교 옵션", padding=6)
        cfg_frame.pack(fill=tk.X, padx=6, pady=3)
        cfg_frame.columnconfigure(1, weight=1)

        ttk.Label(cfg_frame, text="원본 (읽기 전용):").grid(row=0, column=0, sticky=tk.W, pady=2)
        ttk.Entry(cfg_frame, textvariable=self.var_source).grid(row=0, column=1, sticky=tk.EW, padx=6, pady=2)
        ttk.Button(cfg_frame, text="찾아보기", command=lambda: self._browse_dir(self.var_source)).grid(row=0, column=2, pady=2)

        ttk.Label(cfg_frame, text="대상 저장소:").grid(row=1, column=0, sticky=tk.W, pady=2)
        ttk.Entry(cfg_frame, textvariable=self.var_target).grid(row=1, column=1, sticky=tk.EW, padx=6, pady=2)
        ttk.Button(cfg_frame, text="찾아보기", command=lambda: self._browse_dir(self.var_target)).grid(row=1, column=2, pady=2)
        ttk.Button(cfg_frame, text="휴대폰 연결", command=self._connect_phone_ui).grid(row=1, column=3, padx=(4, 0), pady=2)

        ttk.Label(cfg_frame, text="관리 영역(선택):").grid(row=2, column=0, sticky=tk.W, pady=2)
        ttk.Entry(cfg_frame, textvariable=self.var_mgmt_root).grid(row=2, column=1, sticky=tk.EW, padx=6, pady=2)
        ttk.Button(cfg_frame, text="대상 등록", command=self._register_target_ui).grid(row=2, column=2, pady=2)

        method = ttk.Frame(cfg_frame)
        method.grid(row=3, column=0, columnspan=4, sticky=tk.EW, pady=(6, 2))
        ttk.Label(method, text="비교 방식:").pack(side=tk.LEFT)
        for key, label in METHOD_LABELS.items():
            ttk.Radiobutton(
                method, text=label, variable=self.var_method, value=key, command=self._apply_method
            ).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(method, textvariable=self.var_method_hint).pack(side=tk.LEFT, padx=(8, 0))

        speed = ttk.Frame(cfg_frame)
        speed.grid(row=4, column=0, columnspan=4, sticky=tk.EW, pady=2)
        ttk.Label(speed, text="이동 찾기:").pack(side=tk.LEFT)
        self.cmb_move = ttk.Combobox(speed, textvariable=self.var_move, state="readonly", width=16)
        self.cmb_move.pack(side=tk.LEFT, padx=(4, 12))
        self.cmb_move.bind("<<ComboboxSelected>>", lambda _e: self._on_move_selected())
        ttk.Label(speed, text="동시 읽기 수:").pack(side=tk.LEFT)
        ttk.Spinbox(speed, from_=1, to=8, textvariable=self.var_workers, width=4).pack(side=tk.LEFT, padx=(4, 4))
        ttk.Label(speed, text="(HDD는 1)").pack(side=tk.LEFT, padx=(0, 16))
        self.chk_cache = ttk.Checkbutton(speed, text="해시 캐시 사용", variable=self.var_use_cache)
        self.chk_cache.pack(side=tk.LEFT)
        self.chk_media = ttk.Checkbutton(speed, text="사진·영상은 크기만 비교", variable=self.var_media)
        self.chk_media.pack(side=tk.LEFT, padx=(12, 0))

        opts = ttk.Frame(cfg_frame)
        opts.grid(row=5, column=0, columnspan=4, sticky=tk.EW, pady=2)
        ttk.Label(opts, text="제외 폴더:").pack(side=tk.LEFT)
        ttk.Entry(opts, textvariable=self.var_excl_dirs, width=18).pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(opts, text="제외 확장자:").pack(side=tk.LEFT)
        ttk.Entry(opts, textvariable=self.var_excl_exts, width=14).pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(opts, text="대량경고 비율:").pack(side=tk.LEFT)
        ttk.Entry(opts, textvariable=self.var_threshold, width=6).pack(side=tk.LEFT, padx=(4, 10))
        ttk.Label(opts, text="허용오차(ns):").pack(side=tk.LEFT)
        ttk.Entry(opts, textvariable=self.var_tolerance, width=10).pack(side=tk.LEFT, padx=(4, 0))
        self._apply_method()

        # Action toolbar
        act = ttk.Frame(parent, padding=(6, 3))
        act.pack(fill=tk.X)
        self.btn_scan = ttk.Button(act, text="스캔 / Dry Run", command=self._start_scan)
        self.btn_scan.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_toggle = ttk.Button(act, text="선택 토글", command=self._toggle_selected_row)
        self.btn_toggle.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_ai_copy = ttk.Button(act, text="AI 요약 복사", command=self._copy_ai_summary)
        self.btn_ai_copy.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_execute = ttk.Button(act, text="실행 승인 및 시작", command=self._approve_and_execute, state=tk.DISABLED)
        self.btn_execute.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_cancel = ttk.Button(act, text="중단", command=self._request_cancel, state=tk.DISABLED)
        self.btn_cancel.pack(side=tk.LEFT, padx=(0, 6))

        # Summary labels
        sum_frame = ttk.LabelFrame(parent, text="계획 및 장치 상태 요약", padding=6)
        sum_frame.pack(fill=tk.X, padx=6, pady=3)
        ttk.Label(sum_frame, textvariable=self.var_device, anchor=tk.W).pack(fill=tk.X)
        ttk.Label(sum_frame, textvariable=self.var_summary, anchor=tk.W, wraplength=1060, justify=tk.LEFT).pack(fill=tk.X, pady=(2, 0))

        # Plan items Treeview
        table_frame = ttk.Frame(parent, padding=(6, 3))
        table_frame.pack(fill=tk.BOTH, expand=True)

        cols = ("sel", "status", "path", "size", "basis", "reason")
        self.tree_plan = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="browse", height=6)
        self.tree_plan.heading("sel", text="선택")
        self.tree_plan.heading("status", text="상태")
        self.tree_plan.heading("path", text="상대 경로")
        self.tree_plan.heading("size", text="크기")
        self.tree_plan.heading("basis", text="비교 기준")
        self.tree_plan.heading("reason", text="사유 / 비고")

        self.tree_plan.column("sel", width=48, anchor=tk.CENTER, stretch=False)
        self.tree_plan.column("status", width=92, anchor=tk.CENTER, stretch=False)
        self.tree_plan.column("path", width=320, anchor=tk.W)
        self.tree_plan.column("size", width=96, anchor=tk.E, stretch=False)
        self.tree_plan.column("basis", width=110, anchor=tk.CENTER, stretch=False)
        self.tree_plan.column("reason", width=390, anchor=tk.W)

        y_scroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree_plan.yview)
        self.tree_plan.configure(yscrollcommand=y_scroll.set)
        self.tree_plan.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        y_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_plan.bind("<Double-1>", lambda _e: self._toggle_selected_row())

        # Progress bar area
        prog_frame = ttk.LabelFrame(parent, text="실행 진행률", padding=6)
        prog_frame.pack(fill=tk.X, padx=6, pady=(3, 6))
        self.progress_bar = ttk.Progressbar(prog_frame, variable=self.var_progress_pct, maximum=100.0)
        self.progress_bar.pack(fill=tk.X)
        ttk.Label(prog_frame, textvariable=self.var_progress_text, anchor=tk.W).pack(fill=tk.X, pady=(3, 0))

    def _build_recovery_tab(self) -> None:
        parent = self.tab_recovery
        top = ttk.Frame(parent, padding=6)
        top.pack(fill=tk.X)
        ttk.Button(top, text="복구 점검 (읽기 전용)", command=lambda: self._run_recovery(apply=False)).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top, text="안전 복구 적용", command=lambda: self._run_recovery(apply=True)).pack(side=tk.LEFT)

        cols = ("job", "idx", "action", "path", "prev", "proposed", "result", "reason")
        self.tree_recovery = ttk.Treeview(parent, columns=cols, show="headings")
        for key, label, width in (
            ("job", "작업 ID", 120),
            ("idx", "순번", 46),
            ("action", "작업", 82),
            ("path", "상대 경로", 220),
            ("prev", "이전 상태", 120),
            ("proposed", "복구 판단", 130),
            ("result", "결과 상태", 120),
            ("reason", "사유", 260),
        ):
            self.tree_recovery.heading(key, text=label)
            self.tree_recovery.column(key, width=width, anchor=tk.W)
        self.tree_recovery.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 6))

    def _build_restore_tab(self) -> None:
        parent = self.tab_restore
        top = ttk.Frame(parent, padding=6)
        top.pack(fill=tk.X)
        ttk.Button(top, text="아카이브 목록 새로고침", command=self._refresh_archive_list).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(top, text="복원 대상 상대 경로:").pack(side=tk.LEFT)
        ttk.Entry(top, textvariable=self.var_restore_dest, width=40).pack(side=tk.LEFT, padx=6)
        ttk.Button(top, text="선택 파일 복원", command=self._restore_selected_archive).pack(side=tk.LEFT)

        cols = ("job", "rel", "size", "full")
        self.tree_archive = ttk.Treeview(parent, columns=cols, show="headings", selectmode="browse")
        self.tree_archive.heading("job", text="작업 ID")
        self.tree_archive.heading("rel", text="아카이브 상대 경로")
        self.tree_archive.heading("size", text="크기")
        self.tree_archive.heading("full", text="전체 경로")
        self.tree_archive.column("job", width=150, anchor=tk.W)
        self.tree_archive.column("rel", width=300, anchor=tk.W)
        self.tree_archive.column("size", width=100, anchor=tk.E)
        self.tree_archive.column("full", width=500, anchor=tk.W)
        self.tree_archive.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 6))
        self.tree_archive.bind("<<TreeviewSelect>>", lambda _e: self._on_archive_select())

    def _build_targets_tab(self) -> None:
        parent = self.tab_targets
        top = ttk.Frame(parent, padding=6)
        top.pack(fill=tk.X)
        ttk.Button(top, text="상태 새로고침", command=self._refresh_targets_list).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top, text="현재 대상 목록에 추가", command=self._add_current_target_to_catalog).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top, text="동기화 탭에 적용", command=self._apply_selected_target).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top, text="목록에서 제거", command=self._remove_selected_target).pack(side=tk.LEFT)

        cols = ("id", "label", "status", "path", "device", "detail")
        self.tree_targets = ttk.Treeview(parent, columns=cols, show="headings", selectmode="browse")
        for key, label, width in (
            ("id", "target_id", 130),
            ("label", "별칭", 140),
            ("status", "상태", 130),
            ("path", "등록 경로", 250),
            ("device", "장치 ID", 240),
            ("detail", "상세", 220),
        ):
            self.tree_targets.heading(key, text=label)
            self.tree_targets.column(key, width=width, anchor=tk.W)
        self.tree_targets.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 6))

    def _build_history_tab(self) -> None:
        parent = self.tab_history
        top = ttk.Frame(parent, padding=6)
        top.pack(fill=tk.X)
        ttk.Label(top, text="target_id 필터(선택):").pack(side=tk.LEFT)
        ttk.Entry(top, textvariable=self.var_history_filter, width=22).pack(side=tk.LEFT, padx=6)
        ttk.Button(top, text="이력 새로고침", command=self._refresh_history_list).pack(side=tk.LEFT)

        paned = ttk.PanedWindow(parent, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 6))

        job_cols = ("job", "target", "status", "total", "counts", "updated")
        self.tree_jobs = ttk.Treeview(paned, columns=job_cols, show="headings", selectmode="browse", height=10)
        for key, label, width in (
            ("job", "작업 ID", 140),
            ("target", "target_id", 130),
            ("status", "상태", 130),
            ("total", "항목 수", 64),
            ("counts", "상태별 건수", 300),
            ("updated", "갱신 시각", 190),
        ):
            self.tree_jobs.heading(key, text=label)
            self.tree_jobs.column(key, width=width, anchor=tk.W)
        self.tree_jobs.bind("<<TreeviewSelect>>", lambda _e: self._on_history_job_select())
        paned.add(self.tree_jobs, weight=1)

        item_cols = ("idx", "action", "path", "state", "msg")
        self.tree_job_items = ttk.Treeview(paned, columns=item_cols, show="headings", height=10)
        for key, label, width in (
            ("idx", "순번", 50),
            ("action", "작업", 85),
            ("path", "상대 경로", 320),
            ("state", "상태", 130),
            ("msg", "오류/비고", 380),
        ):
            self.tree_job_items.heading(key, text=label)
            self.tree_job_items.column(key, width=width, anchor=tk.W)
        paned.add(self.tree_job_items, weight=1)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _browse_dir(self, var: tk.StringVar) -> None:
        chosen = filedialog.askdirectory(initialdir=var.get() or None)
        if chosen:
            var.set(chosen)

    def _exclusions(self) -> ExclusionConfig:
        dirs = parse_csv_patterns(self.var_excl_dirs.get())
        exts = parse_csv_patterns(self.var_excl_exts.get())
        merged_dirs = tuple(dict.fromkeys([".DisaSync", *dirs]))
        return ExclusionConfig(excluded_dirs=merged_dirs, excluded_extensions=tuple(dict.fromkeys(exts)))

    def _parse_tolerance_ns(self) -> Optional[int]:
        raw = self.var_tolerance.get().strip()
        if not raw:
            return None
        val = int(raw)
        if val < 0:
            raise ValueError("수정일 허용오차는 0 이상이어야 합니다.")
        return val

    def _parse_threshold(self) -> float:
        val = float(self.var_threshold.get().strip() or str(DEFAULT_MASS_CHANGE_THRESHOLD))
        if not (0.0 <= val <= 1.0):
            raise ValueError("대량 변경 경고 비율은 0.0~1.0 사이여야 합니다.")
        return val

    def _apply_method(self) -> None:
        """비교 방식에 맞춰 이동 찾기 선택지와 캐시 체크박스를 바꾼다."""
        method = self.var_method.get()
        labels = move_labels(method)
        if self._move_key not in labels:
            self._move_key = "smart"
        self.cmb_move["values"] = list(labels.values())
        self.var_move.set(labels[self._move_key])
        self.var_method_hint.set(METHOD_HINTS[method])
        # 원격은 기록이 필요하고, 정밀은 확인 결과를 기록해야 하므로 빠른 비교에서만 끌 수 있다.
        self.chk_cache.configure(state=tk.NORMAL if method == "fast" else tk.DISABLED)
        if hasattr(self, "chk_media"):
            self.chk_media.configure(state=tk.DISABLED if method == "accurate" else tk.NORMAL)

    def _on_move_selected(self) -> None:
        labels = move_labels(self.var_method.get())
        self._move_key = next((k for k, v in labels.items() if v == self.var_move.get()), "smart")

    def _compare_mode(self) -> CompareMode:
        return CompareMode.ACCURATE if self.var_method.get() == "accurate" else CompareMode.FAST

    def _uses_records(self) -> bool:
        return self.var_use_cache.get() or self.var_method.get() != "fast"

    def _parse_workers(self) -> int:
        val = int(self.var_workers.get().strip() or DEFAULT_WORKERS)
        if not (1 <= val <= 8):
            raise ValueError("동시 읽기 수는 1~8 사이여야 합니다.")
        return val

    def _set_busy(self, busy: bool) -> None:
        self._worker_running = busy
        scan_state = tk.DISABLED if busy else tk.NORMAL
        self.btn_scan.configure(state=scan_state)
        self.btn_toggle.configure(state=scan_state)
        self.btn_cancel.configure(state=tk.NORMAL if busy else tk.DISABLED)
        if busy or not self._current_plan or self._current_plan.blocked:
            self.btn_execute.configure(state=tk.DISABLED)
        else:
            self.btn_execute.configure(state=tk.NORMAL)

    # ------------------------------------------------------------------
    # Profiles
    # ------------------------------------------------------------------

    def _refresh_profile_list(self) -> None:
        try:
            names = [p.name for p in self.profile_store.list_profiles()]
        except Exception as exc:
            self.var_status.set(f"프로필 목록 읽기 실패: {exc}")
            return
        self.cmb_profile["values"] = names

    def _load_selected_profile(self) -> None:
        name = self.var_profile.get().strip()
        if not name:
            return
        prof = self.profile_store.get_profile(name)
        if not prof:
            return
        self.var_source.set(prof.source_root)
        self.var_target.set(prof.target_root)
        self.var_mgmt_root.set(prof.mgmt_root or "")
        self.var_target_id.set(prof.target_id or "")
        self.var_method.set(method_of(prof.compare_mode, prof.remote_mode))
        self.var_excl_dirs.set(", ".join(prof.excluded_dirs))
        self.var_excl_exts.set(", ".join(prof.excluded_extensions))
        self.var_use_cache.set(prof.use_cache)
        self._move_key = prof.move_detection
        self.var_media.set(prof.media_by_size)
        self._apply_method()
        self.var_workers.set(str(prof.workers))
        self.var_tolerance.set("" if prof.mtime_tolerance_override_ns is None else str(prof.mtime_tolerance_override_ns))
        self.var_threshold.set(str(prof.mass_change_threshold))
        self.var_status.set(f"프로필 불러옴: {name}")

    def _save_current_profile(self) -> None:
        name = simpledialog.askstring("프로필 저장", "프로필 이름을 입력하세요:", initialvalue=self.var_profile.get() or "")
        if not name or not name.strip():
            return
        try:
            prof = SyncProfile(
                name=name.strip(),
                source_root=self.var_source.get().strip(),
                target_root=self.var_target.get().strip(),
                mgmt_root=self.var_mgmt_root.get().strip() or None,
                target_id=self.var_target_id.get().strip() or None,
                compare_mode=self._compare_mode().value,
                excluded_dirs=parse_csv_patterns(self.var_excl_dirs.get()) or [".DisaSync"],
                excluded_extensions=parse_csv_patterns(self.var_excl_exts.get()),
                use_cache=self.var_use_cache.get(),
                move_detection=self._move_key,
                media_by_size=self.var_media.get(),
                workers=self._parse_workers(),
                remote_mode=self.var_method.get() == "remote",
                mtime_tolerance_override_ns=self._parse_tolerance_ns(),
                mass_change_threshold=self._parse_threshold(),
            )
            self.profile_store.save_profile(prof)
            self._refresh_profile_list()
            self.var_profile.set(prof.name)
            self.var_status.set(f"프로필 저장 완료: {prof.name}")
        except Exception as exc:
            messagebox.showerror("프로필 저장 오류", str(exc))

    def _delete_selected_profile(self) -> None:
        name = self.var_profile.get().strip()
        if not name:
            return
        if not messagebox.askyesno("프로필 삭제", f"프로필 '{name}'을(를) 삭제하시겠습니까?"):
            return
        if self.profile_store.delete_profile(name):
            self.var_profile.set("")
            self._refresh_profile_list()
            self.var_status.set(f"프로필 삭제됨: {name}")

    # ------------------------------------------------------------------
    # Phone (ADB)
    # ------------------------------------------------------------------

    def _connect_phone_ui(self) -> None:
        """USB 는 버튼 한 번. 휴대폰이 안 보일 때만 무선을 묻는다."""
        if self._worker_running:
            return
        if not adb.has_adb():
            self._offer_adb_download()
            return
        try:
            adb.select_device()
        except adb.AdbError as exc:
            if not messagebox.askyesno(
                "휴대폰 연결",
                f"{exc}\n\nUSB: 케이블을 꽂고 휴대폰의 'USB 디버깅'을 켠 뒤 다시 누르세요.\n\n"
                "대신 무선으로 연결할까요?",
            ):
                return
            if not self._connect_wireless():
                return
        self._choose_phone_folder()

    def _connect_wireless(self) -> bool:
        try:
            if messagebox.askyesno("페어링", "이 PC와 처음 무선 연결하나요? (페어링 필요)"):
                address = simpledialog.askstring("페어링 1/2", "'페어링 코드로 기기 페어링' 화면의 IP 주소:포트")
                code = address and simpledialog.askstring("페어링 2/2", "6자리 페어링 코드")
                if not code:
                    return False
                adb.pair(address, code)
            address = simpledialog.askstring("무선 연결", "'무선 디버깅' 첫 화면의 IP 주소:포트 (페어링 포트와 다름)")
            if not address:
                return False
            adb.connect(address)
            adb.select_device()
        except adb.AdbError as exc:
            messagebox.showerror("휴대폰 연결 실패", str(exc))
            return False
        return True

    def _offer_adb_download(self) -> None:
        if not messagebox.askyesno(
            "adb 내려받기",
            "휴대폰 연결에 필요한 adb가 없습니다.\n"
            "Google 공식 Android Platform-Tools(약 8MB)를 프로그램 폴더에 내려받을까요?\n\n"
            "계속하면 Android SDK 사용 약관에 동의하는 것으로 봅니다.",
        ):
            return
        self._set_busy(True)
        self.btn_cancel.configure(state=tk.DISABLED)
        self.var_status.set("adb 내려받는 중...")

        def _worker() -> None:
            try:
                adb.download_platform_tools()
                self._events.put(("adb_ready", None))
            except Exception as exc:
                self._events.put(("error", str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _choose_phone_folder(self) -> None:
        """휴대폰 폴더를 눌러 가며 고른다 (직접 입력하지 않아도 된다)."""
        win = tk.Toplevel(self.root)
        win.title("휴대폰 폴더 선택")
        win.geometry("420x460")
        current = tk.StringVar(value="/sdcard")
        ttk.Label(win, textvariable=current, padding=6).pack(fill=tk.X)
        buttons = ttk.Frame(win, padding=6)
        buttons.pack(fill=tk.X, side=tk.BOTTOM)
        box = tk.Listbox(win)
        box.pack(fill=tk.BOTH, expand=True, padx=6)

        def _show(path: str) -> None:
            try:
                entries = adb.AdbBackend(adb.ADB_PREFIX + path).list("")
                names = sorted(
                    (n for n, m in entries if m.kind.value == "dir" and not n.startswith(".")),
                    key=str.casefold,
                )
            except OSError as exc:
                messagebox.showerror("폴더 열기 실패", str(exc), parent=win)
                return
            current.set(path)
            box.delete(0, tk.END)
            for name in names:
                box.insert(tk.END, name)

        def _open(_event=None) -> None:
            if box.curselection():
                _show(f"{current.get()}/{box.get(box.curselection()[0])}")

        def _up() -> None:
            if current.get() != "/sdcard":
                _show(current.get().rsplit("/", 1)[0])

        def _pick() -> None:
            path = current.get()
            if box.curselection():
                path = f"{path}/{box.get(box.curselection()[0])}"
            self.var_target.set(adb.ADB_PREFIX + path)
            self.var_status.set(f"휴대폰 폴더 선택됨: {path} — '스캔 / Dry Run'으로 먼저 비교하세요.")
            win.destroy()

        box.bind("<Double-1>", _open)
        ttk.Button(buttons, text="위로", command=_up).pack(side=tk.LEFT)
        ttk.Button(buttons, text="이 폴더 선택", command=_pick).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="열기", command=_open).pack(side=tk.RIGHT, padx=6)
        win.transient(self.root)
        self._phone_picker = (win, box, current, _open, _pick)
        _show("/sdcard")

    # ------------------------------------------------------------------
    # Target Registration
    # ------------------------------------------------------------------

    def _resolve_registration(self) -> TargetRegistration:
        return find_target_registration(
            self.var_target.get().strip(),
            mgmt_root=self.var_mgmt_root.get().strip() or None,
            target_id=self.var_target_id.get().strip() or None,
        )

    def _register_target_ui(self) -> None:
        target = self.var_target.get().strip()
        if not target:
            messagebox.showwarning("대상 등록", "대상 저장소 경로를 먼저 지정하세요.")
            return
        mgmt = self.var_mgmt_root.get().strip() or None
        if not messagebox.askyesno(
            "대상 초기 등록 승인",
            f"다음 대상 저장장치를 Disa Sync 대상으로 초기 등록하시겠습니까?\n\n대상: {target}\n관리 영역: {mgmt or '(대상 상위/.DisaSync)'}\n\n등록 파일(target.json)이 관리 영역에 생성됩니다.",
        ):
            return
        try:
            reg = register_target(
                target,
                approved=True,
                mgmt_root=mgmt,
                target_id=self.var_target_id.get().strip() or None,
                source_root=self.var_source.get().strip() or None,
            )
            self.var_target_id.set(reg.target_id)
            try:
                self.target_catalog.upsert_from_registration(reg)
                self._refresh_targets_list()
            except Exception:
                pass
            self.var_status.set(f"대상 등록 완료: {reg.target_id}")
            messagebox.showinfo("대상 등록 완료", f"target_id: {reg.target_id}\n장치 ID: {reg.device_id}\n관리 영역: {reg.mgmt_dir}")
        except Exception as exc:
            messagebox.showerror("대상 등록 실패", str(exc))

    # ------------------------------------------------------------------
    # Scan / Dry Run
    # ------------------------------------------------------------------

    def _start_scan(self) -> None:
        if self._worker_running:
            return
        src = self.var_source.get().strip()
        dst = self.var_target.get().strip()
        if not src or not dst:
            messagebox.showwarning("입력 확인", "원본 및 대상 경로를 모두 입력하세요.")
            return
        try:
            excl = self._exclusions()
            tol_ns = self._parse_tolerance_ns()
            threshold = self._parse_threshold()
            mode = self._compare_mode()
            use_cache = self._uses_records()
            move_detection = self._move_key
            media_by_size = self.var_media.get()
            workers = self._parse_workers()
            remote_mode = self.var_method.get() == "remote"
        except Exception as exc:
            messagebox.showerror("옵션 오류", str(exc))
            return

        self._set_busy(True)
        self._cancel_event.clear()
        self._current_plan = None
        self._selection = None
        self.var_status.set("읽기 전용 스캔 및 비교 진행 중...")
        self.var_progress_pct.set(0.0)
        self.var_progress_text.set("스캔 중...")

        def _worker() -> None:
            try:
                plan = build_plan(
                    src,
                    dst,
                    mode=mode,
                    exclusions=excl,
                    mtime_tolerance_override_ns=tol_ns,
                    use_cache=use_cache,
                    cache_path=self.cache_path,
                    mass_change_threshold=threshold,
                    progress_callback=lambda event: self._events.put(("scan_progress", event)),
                    cancel_event=self._cancel_event,
                    move_detection=move_detection,
                    workers=workers,
                    remote_mode=remote_mode,
                    media_by_size=media_by_size,
                )
                if self._cancel_event.is_set():
                    raise ScanCancelled()
                self._events.put(("scan_done", plan))
            except ScanCancelled:
                self._events.put(("scan_cancelled", None))
            except Exception as exc:
                self._events.put(("error", f"스캔 실패: {exc}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _render_plan(self, plan: SyncPlan) -> None:
        self._current_plan = plan
        self._selection = PlanSelectionState(plan)
        self.tree_plan.delete(*self.tree_plan.get_children())
        self._item_id_to_rel.clear()

        for item in plan.items:
            if item.status == ActionStatus.MOVE and item.target_old_rel_path:
                path_text = f"{item.target_old_rel_path} -> {item.rel_path}"
            else:
                path_text = item.rel_path
            size_val = (item.source_meta.size if item.source_meta else (item.target_meta.size if item.target_meta else 0))
            basis = item.comparison_basis + ("/cache" if item.cache_based else "")
            sel_text = "✓" if self._selection.is_selected(item) else ("-" if not self._selection.is_selectable(item) else "")
            iid = self.tree_plan.insert(
                "",
                tk.END,
                values=(sel_text, item.status.value, path_text, format_bytes(size_val), basis, item.reason),
            )
            self._item_id_to_rel[iid] = item.rel_path

        self.var_device.set(
            f"원본 장치: {plan.source_device.device_id} (FS={plan.source_device.fs_type or 'unknown'})  |  "
            f"대상 장치: {plan.target_device.device_id} (FS={plan.target_device.fs_type or 'unknown'})  |  "
            f"허용오차: {plan.mtime_tolerance_ns} ns"
        )
        self._update_summary_text()
        self.var_progress_pct.set(100.0)
        self.var_progress_text.set("스캔 완료 — 항목을 확인한 뒤 '실행 승인 및 시작'을 누르세요.")
        if plan.blocked:
            self.var_status.set(f"실행 차단됨: {'; '.join(plan.block_reasons)}")
            self.btn_execute.configure(state=tk.DISABLED)
            messagebox.showwarning("계획 실행 차단", "\n".join(plan.block_reasons))
        else:
            self.var_status.set(f"Dry Run 완료 ({plan.job_id}, {plan.timing.total_s * 1000:.1f} ms)")
            self.btn_execute.configure(state=tk.NORMAL)

    def _update_summary_text(self) -> None:
        plan = self._current_plan
        sel = self._selection
        if not plan or not sel:
            return
        s = plan.summary
        counts = ", ".join(f"{k}:{v}" for k, v in s.counts_by_status.items() if v > 0) or "없음"
        free_str = format_bytes(s.target_free_bytes) if s.target_free_bytes is not None else "확인 불가"
        warn_str = "  [대량 변경 경고]" if plan.mass_change_warning else ""
        self.var_summary.set(
            f"{plan.compare_guarantee_note}{warn_str}\n"
            f"상태: {counts}  |  선택 항목: {sel.selected_count()}건  |  "
            f"예상 전송: {format_bytes(sel.selected_transfer_bytes())}  |  "
            f"예상 격리: {format_bytes(sel.selected_archive_bytes())}  |  "
            f"대상 여유: {free_str}\n"
            f"{format_timing_line(plan.timing)}"
            + "".join(f"\n{w}" for w in plan.warnings if w.startswith(("원격 모드", "사진·영상")))
        )

    def _toggle_selected_row(self) -> None:
        if not self._selection or not self._current_plan or self._worker_running:
            return
        focus = self.tree_plan.focus()
        if not focus or focus not in self._item_id_to_rel:
            return
        rel = self._item_id_to_rel[focus]
        target_item = next((i for i in self._current_plan.items if i.rel_path == rel), None)
        if not target_item or not self._selection.is_selectable(target_item):
            self.var_status.set("SAME / CONFLICT / ERROR 항목은 선택할 수 없습니다.")
            return
        new_val = self._selection.toggle(rel)
        vals = list(self.tree_plan.item(focus, "values"))
        vals[0] = "✓" if new_val else ""
        self.tree_plan.item(focus, values=vals)
        self._update_summary_text()
        self.var_status.set(f"선택 변경: {rel} -> {'선택됨' if new_val else '해제됨'} (실행 시 재승인 반영)")

    def _copy_ai_summary(self) -> None:
        if not self._current_plan:
            messagebox.showinfo("AI 요약", "먼저 스캔 / Dry Run을 수행하세요.")
            return
        summary = format_ai_summary(self._current_plan, max_samples_per_status=5)
        self.root.clipboard_clear()
        self.root.clipboard_append(summary)
        self.var_status.set("AI용 요약을 클립보드에 복사했습니다 (상태별 최대 5건 샘플).")

    # ------------------------------------------------------------------
    # Approve & Execute
    # ------------------------------------------------------------------

    def _approve_and_execute(self) -> None:
        if self._worker_running or not self._current_plan or not self._selection:
            return
        plan = self._current_plan
        if plan.blocked:
            messagebox.showwarning("실행 차단", "\n".join(plan.block_reasons))
            return

        if adb.is_adb_target(plan.target_root):
            self._execute_phone(plan)
            return

        try:
            reg = self._resolve_registration()
        except TargetVerificationError as exc:
            messagebox.showerror("미등록/검증 오류", f"{exc}\n\n먼저 '대상 등록' 버튼으로 대상을 등록하세요.")
            return

        confirm_mass = False
        if plan.mass_change_warning:
            confirm_mass = messagebox.askyesno(
                "대량 변경 경고 확인",
                f"ARCHIVE+MOVE 비율이 {plan.summary.archive_and_move_ratio * 100:.1f}% 입니다 "
                f"(임계값 {plan.mass_change_threshold * 100:.1f}%).\n원본·대상 경로가 맞는지 확인하셨습니까?",
            )
            if not confirm_mass:
                return

        sel_count = self._selection.selected_count()
        if sel_count == 0:
            messagebox.showinfo("실행", "선택된 실행 항목이 없습니다.")
            return

        if not messagebox.askyesno(
            "실행 계획 최종 승인",
            f"대상: {reg.target_root} ({reg.target_id})\n"
            f"선택 항목: {sel_count}건\n"
            f"예상 전송량: {format_bytes(self._selection.selected_transfer_bytes())}\n"
            f"예상 격리량: {format_bytes(self._selection.selected_archive_bytes())}\n\n"
            "승인 후 실행을 시작하시겠습니까? (사용자 파일은 영구 삭제하지 않습니다.)",
        ):
            return

        select_set, deselect_set = self._selection.approval_overrides()
        try:
            approved_plan = create_approved_plan(
                plan,
                reg,
                approved=True,
                confirm_mass_change=confirm_mass,
                select_rel_paths=select_set,
                deselect_rel_paths=deselect_set,
            )
        except PlanApprovalError as exc:
            messagebox.showerror("승인 오류", str(exc))
            return

        record_path = (self.cache_path or default_cache_path()) if self._uses_records() else None
        self._cancel_event.clear()
        self._set_busy(True)
        self.var_progress_pct.set(0.0)
        self.var_progress_text.set("실행 시작 중...")
        self.var_status.set(f"실행 중 ({approved_plan.job_id})...")

        def _on_progress(prog: ExecutionProgress) -> None:
            self._events.put(("progress", prog))

        def _worker() -> None:
            try:
                with DurableJournal(self.journal_path) as journal:
                    report = execute_approved_plan(
                        approved_plan,
                        reg,
                        journal,
                        cancel_event=self._cancel_event,
                        progress_callback=_on_progress,
                        record_path=record_path,
                    )
                self._events.put(("exec_done", report))
            except InsufficientSpaceError as exc:
                self._events.put(("error", f"여유 공간 부족: {exc}"))
            except Exception as exc:
                self._events.put(("error", f"실행 오류: {exc}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _execute_phone(self, plan: SyncPlan) -> None:
        """휴대폰은 대상 등록 없이, 비교한 기기와 같은지 확인하고 실행한다."""
        selected = {i.rel_path for i in plan.items if self._selection.is_selected(i)}
        if not selected:
            messagebox.showinfo("실행", "선택된 실행 항목이 없습니다.")
            return
        confirm_mass = False
        if plan.mass_change_warning:
            confirm_mass = messagebox.askyesno(
                "대량 변경 경고 확인", "옮기거나 보관할 파일이 많습니다. 휴대폰 폴더가 맞습니까?"
            )
            if not confirm_mass:
                return
        if not messagebox.askyesno(
            "휴대폰 동기화 승인",
            f"대상: {plan.target_root}\n선택 항목: {len(selected)}건\n"
            f"예상 전송량: {format_bytes(self._selection.selected_transfer_bytes())}\n\n"
            "바뀌는 이전 파일은 휴대폰의 .DisaSync 폴더에 보관합니다(삭제하지 않음). 시작할까요?",
        ):
            return
        record_path = (self.cache_path or default_cache_path()) if self._uses_records() else None
        self._cancel_event.clear()
        self._set_busy(True)
        self.var_progress_pct.set(0.0)
        self.var_progress_text.set("휴대폰 동기화 시작 중...")
        self.var_status.set(f"실행 중 ({plan.job_id})...")

        def _worker() -> None:
            try:
                report = execute_phone_plan(
                    plan,
                    selected,
                    approved=True,
                    confirm_mass_change=confirm_mass,
                    record_path=record_path,
                    cancel_event=self._cancel_event,
                    progress_callback=lambda p: self._events.put(("progress", p)),
                )
                self._events.put(("exec_done", report))
            except Exception as exc:
                self._events.put(("error", f"실행 오류: {exc}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _request_cancel(self) -> None:
        if self._worker_running:
            self._cancel_event.set()
            self.var_status.set("중단 요청됨 — 안전한 경계에서 정지합니다...")

    # ------------------------------------------------------------------
    # Recovery & Archive Restore Tabs
    # ------------------------------------------------------------------

    def _run_recovery(self, *, apply: bool) -> None:
        try:
            reg = self._resolve_registration()
        except Exception as exc:
            messagebox.showerror("복구 오류", str(exc))
            return
        if apply and not messagebox.askyesno(
            "안전 복구 적용",
            "점검 결과 안전하다고 판정된 미완료 항목을 실제로 복구/완료 처리하시겠습니까?\n(모순/예상치 못한 파일은 건드리지 않습니다.)",
        ):
            return
        try:
            with DurableJournal(self.journal_path) as journal:
                report = recover_unfinished_jobs(reg, journal, apply=apply)
        except Exception as exc:
            messagebox.showerror("복구 오류", str(exc))
            return

        self.tree_recovery.delete(*self.tree_recovery.get_children())
        for d in report.decisions:
            self.tree_recovery.insert(
                "",
                tk.END,
                values=(d.job_id, d.item_index, d.action, d.rel_path, d.previous_state, d.proposed_action, d.result_state, d.reason),
            )
        if not report.decisions:
            self.var_status.set("미완료 저널 항목이 없습니다.")
        elif report.needs_user_confirmation:
            self.var_status.set("복구 필요(수동 확인 필요) 항목이 있습니다.")
            messagebox.showwarning("수동 확인 필요", "상태 모순 또는 예상치 못한 파일이 있는 항목은 자동 변경하지 않았습니다.")
        else:
            self.var_status.set(f"복구 {'적용' if apply else '점검'} 완료: {len(report.decisions)}건")

    def _refresh_archive_list(self) -> None:
        try:
            reg = self._resolve_registration()
        except Exception as exc:
            messagebox.showerror("아카이브 조회 오류", str(exc))
            return
        self._archive_entries = list_archive_files(reg)
        self.tree_archive.delete(*self.tree_archive.get_children())
        for idx, entry in enumerate(self._archive_entries):
            self.tree_archive.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(entry.job_id, entry.rel_path, format_bytes(entry.size), entry.full_path),
            )
        self.var_status.set(f"아카이브 파일 {len(self._archive_entries)}건 조회됨")

    def _on_archive_select(self) -> None:
        focus = self.tree_archive.focus()
        if not focus:
            return
        idx = int(focus)
        if 0 <= idx < len(self._archive_entries):
            self.var_restore_dest.set(self._archive_entries[idx].rel_path)

    def _restore_selected_archive(self) -> None:
        focus = self.tree_archive.focus()
        if not focus:
            messagebox.showinfo("복원", "복원할 아카이브 파일을 선택하세요.")
            return
        entry = self._archive_entries[int(focus)]
        dest_rel = self.var_restore_dest.get().strip()
        if not dest_rel:
            messagebox.showwarning("복원", "복원될 대상 상대 경로를 입력하세요.")
            return
        try:
            reg = self._resolve_registration()
        except Exception as exc:
            messagebox.showerror("복원 오류", str(exc))
            return
        if not messagebox.askyesno(
            "아카이브 복원 승인",
            f"다음 파일을 대상으로 복원하시겠습니까?\n\n원본(아카이브): {entry.full_path}\n복원 위치(상대): {dest_rel}\n\n대상 경로에 파일이 이미 있으면 덮어쓰지 않고 중단됩니다.",
        ):
            return
        try:
            restored = restore_archive_file(
                reg, entry.full_path, dest_rel, approved=True,
                record_path=self.cache_path or default_cache_path(),
            )
            self._refresh_archive_list()
            self.var_status.set(f"아카이브 복원 완료: {restored}")
            messagebox.showinfo("복원 완료", f"복원됨: {restored}")
        except Exception as exc:
            messagebox.showerror("복원 실패", str(exc))

    # ------------------------------------------------------------------
    # Multi-target & History Tabs (V2.0)
    # ------------------------------------------------------------------

    def _refresh_targets_list(self) -> None:
        if not hasattr(self, "tree_targets"):
            return
        self.tree_targets.delete(*self.tree_targets.get_children())
        try:
            entries = self.target_catalog.list_targets()
        except Exception as exc:
            self.var_status.set(f"대상 목록 읽기 실패: {exc}")
            return
        for entry in entries:
            probe = probe_target_status(entry)
            self.tree_targets.insert(
                "",
                tk.END,
                iid=entry.target_id,
                values=(entry.target_id, entry.label, probe.status, entry.target_root, entry.device_id, probe.detail),
            )

    def _add_current_target_to_catalog(self) -> None:
        try:
            reg = self._resolve_registration()
            entry = self.target_catalog.upsert_from_registration(reg)
            self._refresh_targets_list()
            self.var_status.set(f"대상 목록 추가/갱신: {entry.target_id}")
        except Exception as exc:
            messagebox.showerror("대상 추가 실패", str(exc))

    def _apply_selected_target(self) -> None:
        tid = self.tree_targets.focus()
        if not tid:
            return
        entry = self.target_catalog.get_target(tid)
        if not entry:
            return
        self.var_target.set(entry.target_root)
        self.var_target_id.set(entry.target_id)
        self.var_mgmt_root.set(os.path.dirname(entry.mgmt_dir))
        self.notebook.select(self.tab_sync)
        self.var_status.set(f"대상 선택 적용: {entry.label} ({entry.target_id})")

    def _remove_selected_target(self) -> None:
        tid = self.tree_targets.focus()
        if not tid:
            return
        if not messagebox.askyesno("목록에서 제거", f"대상 '{tid}'을(를) PC 목록에서만 제거합니다. 디스크 파일과 target.json은 삭제되지 않습니다. 계속할까요?"):
            return
        self.target_catalog.remove_target(tid)
        self._refresh_targets_list()
        self.var_status.set(f"목록에서 제거됨: {tid}")

    def _refresh_history_list(self) -> None:
        self.tree_jobs.delete(*self.tree_jobs.get_children())
        self.tree_job_items.delete(*self.tree_job_items.get_children())
        tid_filter = self.var_history_filter.get().strip() or None
        try:
            with DurableJournal(self.journal_path) as journal:
                records = list_job_history(journal, target_id=tid_filter, limit=200)
        except Exception as exc:
            messagebox.showerror("이력 조회 오류", str(exc))
            return
        for rec in records:
            self.tree_jobs.insert(
                "",
                tk.END,
                iid=rec.job.job_id,
                values=(
                    rec.job.job_id,
                    rec.job.target_id,
                    rec.job.status,
                    rec.total_items,
                    format_state_counts_short(rec.state_counts),
                    rec.job.updated_at,
                ),
            )
        self.var_status.set(f"작업 이력 {len(records)}건 조회됨")

    def _on_history_job_select(self) -> None:
        job_id = self.tree_jobs.focus()
        if not job_id:
            return
        self.tree_job_items.delete(*self.tree_job_items.get_children())
        try:
            with DurableJournal(self.journal_path) as journal:
                _job, items = get_job_detail(journal, job_id)
        except Exception as exc:
            self.var_status.set(f"이력 상세 조회 실패: {exc}")
            return
        for it in items:
            self.tree_job_items.insert(
                "",
                tk.END,
                values=(it.item_index, it.action, it.rel_path, it.state, it.error_message or ""),
            )

    # ------------------------------------------------------------------
    # Event Queue Polling
    # ------------------------------------------------------------------

    def _poll_events(self) -> None:
        try:
            while True:
                kind, payload = self._events.get_nowait()
                if kind == "scan_done":
                    self._set_busy(False)
                    self._render_plan(payload)  # type: ignore[arg-type]
                elif kind == "adb_ready":
                    self._set_busy(False)
                    self.var_status.set("adb 준비 완료")
                    self._connect_phone_ui()
                elif kind == "scan_progress":
                    phase, path, done, total, speed, read, elapsed = payload
                    self.var_progress_pct.set(100 * done / total if total else 0)
                    detail = f"{format_bytes(done)}/{format_bytes(total)} | {format_speed(speed)}" if "SHA-256" in phase else (f"{done}/{total}개" if total else "")
                    self.var_progress_text.set(f"{phase}: {path} | {detail} | 누적 읽기 {format_bytes(read)} | {elapsed:.1f}초")
                elif kind == "scan_cancelled":
                    self._set_busy(False)
                    self.var_progress_pct.set(0)
                    self.var_progress_text.set("비교 중단 — 실행 가능한 계획 없음")
                    self.var_status.set("비교 중단")
                elif kind == "progress":
                    self._render_progress(payload)  # type: ignore[arg-type]
                elif kind == "exec_done":
                    self._set_busy(False)
                    self._render_execution_report(payload)  # type: ignore[arg-type]
                elif kind == "error":
                    self._set_busy(False)
                    self.var_status.set(str(payload))
                    messagebox.showerror("오류", str(payload))
        except queue.Empty:
            pass
        if self.root.winfo_exists():
            self.root.after(100, self._poll_events)

    def _render_progress(self, prog: ExecutionProgress) -> None:
        pct = (prog.transferred_bytes / prog.total_bytes * 100.0) if prog.total_bytes > 0 else (
            (prog.completed_files / prog.total_files * 100.0) if prog.total_files > 0 else 0.0
        )
        self.var_progress_pct.set(min(100.0, max(0.0, pct)))
        self.var_progress_text.set(
            f"[{prog.completed_files}/{prog.total_files}] {prog.current_rel_path or '처리 중'}  |  "
            f"{format_bytes(prog.transferred_bytes)} / {format_bytes(prog.total_bytes)} ({pct:.1f}%)  |  "
            f"속도: {format_speed(prog.bytes_per_second)}  |  남은 시간: {format_eta(prog.eta_seconds_estimate)}"
        )

    def _render_execution_report(self, report: ExecutionReport) -> None:
        self.var_progress_pct.set(100.0 if not report.aborted else self.var_progress_pct.get())
        msg = (
            f"작업 ID: {report.job_id}\n"
            f"성공: {len(report.succeeded)}건\n"
            f"건너뜀(기존 완료): {len(report.skipped_done)}건\n"
            f"실패: {len(report.failed)}건\n"
            f"중단/미실행: {len(report.cancelled)}건\n"
            f"복구 필요: {len(report.recovery_required)}건\n"
            f"전송량: {format_bytes(report.total_bytes_transferred)} ({report.duration_s * 1000:.1f} ms)\n\n"
            f"{report.verification_note}"
        )
        if report.aborted:
            msg += f"\n\n중단 사유: {report.abort_reason}"
        self.var_progress_text.set(
            f"완료 — 성공 {len(report.succeeded)}, 건너뜀 {len(report.skipped_done)}, "
            f"실패 {len(report.failed)}, 중단 {len(report.cancelled)}, 복구필요 {len(report.recovery_required)}"
        )
        self.var_status.set(f"실행 종료 ({report.job_id})")
        self.btn_execute.configure(state=tk.DISABLED)
        if report.failed or report.recovery_required or report.aborted:
            messagebox.showwarning("실행 결과 (확인 필요)", msg)
        else:
            messagebox.showinfo("실행 완료", msg)

    def _on_close(self) -> None:
        if self._worker_running:
            if not messagebox.askyesno("작업 실행 중", "작업이 진행 중입니다. 안전 중단 요청 후 종료하시겠습니까?"):
                return
            self._cancel_event.set()
        self.root.destroy()


def launch_gui(
    *,
    profile_store: Optional[ProfileStore] = None,
    target_catalog: Optional[TargetCatalog] = None,
    journal_path: Optional[str] = None,
    cache_path: Optional[str] = None,
) -> None:
    root = tk.Tk()
    DisaSyncApp(
        root,
        profile_store=profile_store,
        target_catalog=target_catalog,
        journal_path=journal_path,
        cache_path=cache_path,
    )
    root.mainloop()
