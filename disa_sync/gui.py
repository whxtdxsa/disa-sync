"""Application lifecycle, scan sessions and execution orchestration."""
from __future__ import annotations
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Optional
from . import adb
from .approval import PlanApprovalError, create_approved_plan
from .cache import default_cache_path
from .comparator import DEFAULT_WORKERS
from .executor import ExecutionProgress, ExecutionReport, InsufficientSpaceError, execute_approved_plan
from .gui_logic import ArchiveEntry, PlanSelectionState, format_eta, format_speed
from .journal import DurableJournal
from .models import CompareMode, SyncPlan
from .planner import DEFAULT_MASS_CHANGE_THRESHOLD, build_plan
from .scan_progress import ScanCancelled
from .scan_session import ScanSession, answer_question
from datetime import datetime
from .profiles import ProfileStore
from . import pending as recovery_ui
from .registry import TargetRegistration, TargetVerificationError, find_target_registration, register_target
from .report import format_ai_summary, format_bytes, format_timing_line
from .targets import TargetCatalog
from .desktop import DesktopTools, OPERATIONS
from .registry import verify_target_identity
from .gui_options import SyncOptions
from .gui_phone import PhoneControls
from .gui_recovery import RecoveryControls
from .gui_history import ArchiveHistoryControls


class ScanMethodDialog(simpledialog.Dialog):
    def body(self, master):
        ttk.Label(master, text="정밀 비교는 같은 크기의 대상 파일도 읽으므로 시간이 오래 걸릴 수 있습니다.",
                  wraplength=400, justify="left").pack(padx=14, pady=12)
        self.first = ttk.Button(master, text="정밀 비교 계속", default="active", padding=6,
                                command=lambda: self.choose("accurate"))
        return self.first

    def buttonbox(self):
        row = self.first.master
        self.first.pack(side="left", padx=5, pady=8)
        for label, value in (("원격 비교로 전환", "remote"), ("취소", None)):
            ttk.Button(row, text=label, padding=6, command=lambda v=value: self.choose(v)).pack(
                side="left", padx=5, pady=8)
        self.bind("<Escape>", self.cancel)
        self.bind("<Return>", self.activate)

    def activate(self, event):
        if isinstance(event.widget, ttk.Button):
            event.widget.invoke()
        else:
            self.first.invoke()
        return "break"

    def choose(self, method):
        self.result = method
        self.cancel()


class RegistrationDialog(simpledialog.Dialog):
    def __init__(self, parent, text):
        self.text = text
        super().__init__(parent, "ipDISK 등록 정보 복구")

    def body(self, master):
        ttk.Label(master, text=self.text, wraplength=460, justify="left").pack(padx=16, pady=12)

    def buttonbox(self):
        row = ttk.Frame(self)
        row.pack(pady=12)
        for label, action in (("기존 등록 복원", "restore"), ("새 대상으로 등록", "new"), ("취소", None)):
            button = ttk.Button(row, text=label, command=lambda a=action: self.choose(a))
            button.pack(side="left", padx=5)
        self.bind("<Escape>", self.cancel)
        self.initial_focus = button

    def choose(self, action):
        self.result = action
        self.cancel()


class DisaSyncApp(DesktopTools, SyncOptions, PhoneControls, RecoveryControls, ArchiveHistoryControls):
    """Main tkinter application controller."""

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
        self.root.title("Disa Sync V3.5 — 안전한 단방향 동기화")
        self.root.geometry("1160x800")
        self.root.minsize(960, 660)

        self.profile_store = profile_store or ProfileStore()
        self.target_catalog = target_catalog or TargetCatalog()
        self.journal_path = journal_path
        self.cache_path = cache_path

        self._events: queue.Queue[tuple[str, object]] = queue.Queue()
        self._cancel_event = threading.Event()
        self._worker_running = False
        self._session = None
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

        self.var_operation = tk.StringVar(value=next(iter(OPERATIONS)))
        self.fast_transfer = tk.BooleanVar(value=False)
        self.rate = tk.StringVar(value="0")
        self.query = tk.StringVar()
        self.show_same = tk.BooleanVar()
        self._retry = None
        self._build_ui()
        self.var_target.trace_add("write", self._target_changed)
        self._refresh_profile_list()
        self._poll_id = self.root.after(100, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Destroy>", self._destroy_ui, add="+")

    def _destroy_ui(self, event):
        if event.widget is self.root:
            self.root.after_cancel(self._poll_id)
            if self._session and self._session.can_detach:
                self._session.stop.set()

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
        self.tab_history = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_sync, text="동기화")
        self.tab_media = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_media, text="사진·영상 수집")
        self.notebook.add(self.tab_restore, text="아카이브")
        self._build_media()
        self._build_sync_tab()
        self._build_recovery_tab()
        self._build_restore_tab()
        self._build_history_tab()


    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _browse_dir(self, var: tk.StringVar) -> None:
        chosen = filedialog.askdirectory(initialdir=var.get() or None)
        if chosen:
            var.set(chosen)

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
    # Target Registration
    # ------------------------------------------------------------------

    def _resolve_registration(self, snapshot=None, session=None) -> TargetRegistration:
        root, mgmt, tid, method = snapshot or (
            self.var_target.get().strip(), self.var_mgmt_root.get().strip(),
            self.var_target_id.get().strip(), self.var_method.get())
        ask = session.ask if session else messagebox.askyesno
        reg = find_target_registration(root, mgmt_root=mgmt or None, target_id=tid or None)
        if session:
            session.check()
        from .ipdisk import BoundTarget, remember, detect_device_identity
        if not isinstance(reg, BoundTarget) and (method == "remote" or root.upper().startswith("Z:")):
            current = detect_device_identity(root)
            if reg.device_id != current.device_id and current.identity_certain:
                def confirm(share, known):
                    status = "PC 등록 일치" if known else "PC 등록 목록 없음 · 기존 NAS인지 직접 확인 필요"
                    return ask("ipDISK 재연결 확인",
                        f"볼륨 ID가 변경되었습니다. 이 경로가 기존 ipDISK Drive가 맞습니까?\n\n"
                        f"{root}\n등록 ID  {reg.target_id}\n{status}\n공유 경로  {share or 'Windows에서 제공하지 않음'}\n\n"
                        "이 PC에서 이 대상만 재연결을 허용합니다. 외장하드·USB 또는 복제한 폴더라면 아니요를 선택하세요.",
                        default="no")
                reg = remember(reg, root, self.target_catalog, confirm)
        return reg

    def _drive_task(self, title, work, completed, *, writing=False):
        if self._worker_running:
            return
        snapshot = (self.var_target.get().strip(), self.var_mgmt_root.get().strip(),
                    self.var_target_id.get().strip(), self.var_method.get())
        if not snapshot[0]:
            messagebox.showwarning(title, "대상 폴더를 지정하세요.")
            return
        self._set_busy(True)
        session = self._session = ScanSession(self._events)
        self._cancel_event = session.stop
        session.can_detach = not writing
        session.phase(title, snapshot[0])
        session.draw(self)
        if writing:
            self.btn_cancel.configure(state=tk.DISABLED)
        def worker():
            try:
                result = work(snapshot, session)
                self._events.put(("drive_result", (session, snapshot, completed, result, None)))
            except Exception as exc:
                self._events.put(("drive_result", (session, snapshot, completed, None, str(exc))))
        threading.Thread(target=worker, daemon=True).start()

    def _drive_result(self, session, snapshot, completed, result, error):
        if session is not self._session:
            return
        session.finish(self)
        self._cancel_event = threading.Event()
        if session.stop.is_set():
            return
        self.var_progress_text.set("대기 중")
        if self._current_plan:
            self._update_summary_text()
        if error is not None:
            self.var_status.set(error)
            messagebox.showerror("작업 확인", error)
        elif snapshot[:3] != (self.var_target.get().strip(), self.var_mgmt_root.get().strip(),
                               self.var_target_id.get().strip()):
            self.var_status.set("대상이 변경되었습니다. 다시 확인하세요.")
        else:
            completed(result)

    def _start_scan(self, *, recovered=False) -> None:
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
            operation = OPERATIONS[self.var_operation.get()]
            self.last_sync = "없음"
            media_by_size = self.var_media.get() and self.var_method.get() == "fast"
            if not recovered and mode == CompareMode.ACCURATE and (dst.upper().startswith(("Z:", "\\\\")) or adb.is_adb_target(dst)):
                choice = ScanMethodDialog(self.root, "정밀 비교 확인").result
                if choice is None:
                    return
                if choice == "remote":
                    self.var_method.set("remote")
                    self._move_key = "off"
                    self._apply_method()
                    mode = CompareMode.FAST
                    move_detection = "off"
            self._scan_config = self._settings()
            snapshot = (dst, self.var_mgmt_root.get().strip(), self.var_target_id.get().strip(), self.var_method.get())
            workers = self._parse_workers()
            remote_mode = self.var_method.get() == "remote"
        except Exception as exc:
            messagebox.showerror("옵션 오류", str(exc))
            return

        self._retry_for_scan = self._retry
        self._retry = None
        self._current_plan = self._selection = None
        self._set_busy(True)
        session = self._session = ScanSession(self._events)
        self._cancel_event = session.stop
        self.tree_plan.delete(*self.tree_plan.get_children())
        session.draw(self)

        def _worker():
            reserved = []
            review = None
            existing = None
            last_sync = "없음"
            try:
                session.check()
                if adb.is_adb_target(dst):
                    from .adb_sync import _Phone, default_log_dir
                    from .phone_recovery import inspect_pending, repair
                    backend = adb.AdbBackend(dst)
                    pending = list(inspect_pending(default_log_dir(), backend))
                    if pending:
                        if not session.ask("중단된 휴대폰 전송", f"{len(pending)}건의 전송이 중단되었습니다. 비어 있는 위치에 이전 파일을 복원하고 해당 작업의 임시 파일을 정리할까요?"):
                            raise ScanCancelled()
                        session.can_detach = False
                        session.check()
                        repair(_Phone(backend), pending)
                        session.can_detach = True
                else:
                    from .ipdisk import MissingRegistration, recover_registration
                    try:
                        existing = self._resolve_registration(snapshot, session)
                    except MissingRegistration as missing:
                        share = missing.bound.share or "서버 정보 없음 · ipDISK 앱에서 직접 확인하세요."
                        action = session.ask("ipDISK 등록 복구",
                            f"대상: {dst}\n공유: {share}\n기존 ID: {missing.bound.target_id}\n\n"
                            "target.json이 없습니다. 연결 상태와 서버를 확인하세요. 기존과 같은 저장소일 때만 복원하세요. "
                            "새 대상으로 등록하면 새 ID를 발급합니다.\n\n"
                            "삭제된 보관 파일과 임시 파일은 복원되지 않습니다. 기존 등록 복원 시 PC 비교 기록과 선택한 비교 방식을 유지합니다. 새 등록 시에는 대상 비교 기록을 초기화하고 정밀 비교합니다.",
                            registration=True)
                        if not action:
                            raise ScanCancelled()
                        session.can_detach = False
                        session.check()
                        reg = recover_registration(missing, src, self.target_catalog, self.cache_path, action)
                        self._events.put(("scan_result", (session, "registered", (reg, action))))
                        return
                    except TargetVerificationError as exc:
                        if "미등록" not in str(exc) and "찾을 수 없습니다" not in str(exc):
                            raise
                    if existing:
                        session.phase("미완료 작업 확인", dst)
                        verify_target_identity(existing, dst)
                        session.check()
                        with DurableJournal(self.journal_path) as journal:
                            jobs = journal.list_jobs(target_id=existing.target_id)
                            last = next((j for j in jobs if j.status == "DONE"), None)
                            if last:
                                last_sync = datetime.fromisoformat(last.updated_at).astimezone().strftime("%Y-%m-%d %H:%M")
                            holds = journal.holds()
                            reserved = [r for r in journal.get_unfinished_items(existing.target_id)
                                        if r.state != "FAILED" or recovery_ui.key(r) in holds]
                            review = self._review(existing, journal, session)
                session.check()
                plan = build_plan(
                    src,
                    dst,
                    mode=mode,
                    exclusions=excl,
                    mtime_tolerance_override_ns=tol_ns,
                    use_cache=use_cache,
                    cache_path=self.cache_path,
                    mass_change_threshold=threshold,
                    progress_callback=session.update,
                    cancel_event=session.stop,
                    move_detection=move_detection,
                    workers=workers,
                    operation=operation, remote_mode=remote_mode, registration=existing,
                    media_by_size=media_by_size, unfinished=reserved,
                )
                session.phase("결과 목록 준비")
                selection = PlanSelectionState(plan)
                session.check()
                self._events.put(("scan_result", (session, "done", (plan, last_sync, selection, review))))
            except ScanCancelled:
                self._events.put(("scan_result", (session, "cancel", None)))
            except Exception as exc:
                self._events.put(("scan_result", (session, "error", str(exc))))

        threading.Thread(target=_worker, daemon=True).start()

    def _receive_scan(self, session, kind, data):
        if self._session is not session:
            return
        if kind == "cancel":
            session.stop.set()
        session.finish(self)
        self._cancel_event = threading.Event()
        if session.stop.is_set():
            return
        if kind == "error":
            self.var_progress_text.set("스캔 실패")
            self.var_status.set(data)
            messagebox.showerror("스캔 실패", data)
            return
        if self._settings() != self._scan_config:
            self.var_progress_text.set("설정 변경 · 다시 비교하세요.")
            return
        if kind == "registered":
            reg, action = data
            self.var_target_id.set(reg.target_id)
            if action == "new":
                self.var_method.set("accurate")
                self._move_key = "off"
                self._apply_method()
            self._start_scan(recovered=True)
            return
        plan, self.last_sync, selection, review = data
        self._display_recovery(review)
        self._render_plan(plan, selection)
        self.var_progress_text.set((f"미완료 {len(self.recovery_rows)}건 · 보류 및 복구 경로 제외 · " if self.recovery_rows else "") + "완료 · " + "  |  ".join(f"{k} {v:.1f}초" for k,v in session.times.items()))

    def _render_plan(self, plan: SyncPlan, selection=None) -> None:
        self._current_plan = plan
        self._selection = selection or PlanSelectionState(plan)
        if getattr(self, "_retry_for_scan", None) is not None:
            for item in plan.items:
                self._selection.set_selected(item.rel_path, item.rel_path in self._retry_for_scan and item.selected)
            self._retry = None
        self._filter_rows()
        self.var_device.set(
            ("ipDISK · 기존 등록 및 기록 재사용  |  " if (plan.target_device.note or "").startswith("ipDISK") else "") +
            f"원본 장치: {plan.source_device.device_id} (FS={plan.source_device.fs_type or 'unknown'})  |  "
            f"대상 장치: {plan.target_device.device_id} (FS={plan.target_device.fs_type or 'unknown'})  |  "
            f"최근 완료: {getattr(self, 'last_sync', '—')}"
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
        if self._settings() != self._scan_config:
            messagebox.showwarning("다시 비교", "경로나 옵션이 변경되었습니다.")
            return
        if plan.blocked:
            messagebox.showwarning("실행 차단", "\n".join(plan.block_reasons))
            return

        if adb.is_adb_target(plan.target_root):
            self._execute_phone(plan)
            return

        def prepare(snapshot, session):
            try:
                reg = self._resolve_registration(snapshot, session)
            except TargetVerificationError as exc:
                if "미등록" not in str(exc) and "찾을 수 없습니다" not in str(exc):
                    raise
                if not session.ask("대상 초기 등록 승인", f"{snapshot[0]}\n이 폴더를 등록하고 target.json을 생성할까요?"):
                    return None
                session.can_detach = False
                session.check()
                reg = register_target(snapshot[0], approved=True, mgmt_root=snapshot[1] or None,
                                      target_id=snapshot[2] or None, source_root=plan.source_root)
                self.target_catalog.upsert_from_registration(reg)
            session.check()
            verify_target_identity(reg, snapshot[0])
            return reg
        self._drive_task("실행 전 등록 및 장치 확인", prepare, self._confirm_execution)

    def _confirm_execution(self, reg):
        plan = self._current_plan
        if not reg or not plan or self._settings() != self._scan_config:
            self.var_status.set("등록 취소 또는 설정 변경 · 실행하지 않았습니다.")
            return
        self.var_target_id.set(reg.target_id)
        confirm_mass = False
        if plan.mass_change_warning:
            confirm_mass = messagebox.askyesno(
                "대량 변경 경고 확인",
                f"ARCHIVE+MOVE 비율이 {plan.summary.archive_and_move_ratio * 100:.1f}% 입니다 "
                f"(임계값 {plan.mass_change_threshold * 100:.1f}%).\n원본·대상 경로가 맞는지 확인하셨습니까?",
            )
            if not confirm_mass:
                return

        fast = self.fast_transfer.get() and self.var_method.get() == "remote"
        if not self.rate.get().isdigit() or len(self.rate.get()) > 6:
            messagebox.showwarning("속도 제한", "0 이상 정수를 입력하세요.")
            return
        rate = int(self.rate.get())
        sel_count = self._selection.selected_count()
        if sel_count == 0:
            messagebox.showinfo("실행", "선택된 실행 항목이 없습니다.")
            return

        if not messagebox.askyesno(
            "실행 계획 최종 승인",
            ("주의 · 전송 후 대상 SHA-256 재읽기 검증 생략\n" if fast else "") +
            f"{self.var_operation.get()} · 전체 선택 기준 (검색 필터와 무관)\n원본: {plan.source_root}\n대상: {reg.target_root} ({reg.target_id})\n"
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
                        journal, network_fast=fast, limit_mib=rate,
                        cancel_event=self._cancel_event,
                        progress_callback=_on_progress, notify_item_start=True,
                        record_path=record_path,
                    )
                self._events.put(("exec_done", report))
            except InsufficientSpaceError as exc:
                self._events.put(("error", f"여유 공간 부족: {exc}"))
            except Exception as exc:
                self._events.put(("error", f"실행 오류: {exc}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _request_cancel(self) -> None:
        if self._session:
            session = self._session
            if not session.can_detach:
                self.var_status.set("파일 작업이 끝날 때까지 기다려 주세요.")
                return
            session.stop.set()
            self._receive_scan(session, "cancel", None)
            self.var_status.set("중단됨 · 대기 중인 드라이브 요청은 응답 후 종료됩니다.")
            return
        if self._worker_running:
            self._cancel_event.set()
            self.var_status.set("중단 요청됨 — 안전한 경계에서 정지합니다...")

    # ------------------------------------------------------------------
    # Event Queue Polling
    # ------------------------------------------------------------------

    def _poll_events(self) -> None:
        try:
            for _ in range(75):
                kind, payload = self._events.get_nowait()
                if kind == "drive_result":
                    self._drive_result(*payload)
                elif kind == "scan_question":
                    answer_question(self, payload, messagebox)
                elif kind == "scan_result":
                    self._receive_scan(*payload)
                elif kind == "media_status":
                    self.media_status.set(payload)
                elif kind == "media_preview":
                    self._set_busy(False)
                    self.media_rows = payload
                    self.preview.insert("end", *list(payload)[:2000])
                    self.media_status.set(f"{len(payload)}개 · {format_bytes(sum(m.size for _,m in payload.values()))} · 최대 2천 건 표시")
                elif kind == "media_done":
                    self.media_rows = {}
                    self.preview.delete(0, "end")
                    self._set_busy(False)
                    self.media_status.set(payload.splitlines()[0])
                    messagebox.showinfo("수집 결과", payload)
                elif kind == "adb_ready":
                    self._set_busy(False)
                    self.var_status.set("adb 준비 완료")
                    self._connect_phone_ui()
                elif kind == "progress":
                    self._render_progress(payload)  # type: ignore[arg-type]
                elif kind == "exec_done":
                    self._set_busy(False)
                    self._render_execution_report(payload)  # type: ignore[arg-type]
                elif kind == "error":
                    self._set_busy(False)
                    self.media_status.set("중단됨 · 오류 메시지를 확인하세요.") if self.notebook.select() == str(self.tab_media) else None
                    self.var_status.set(str(payload))
                    messagebox.showerror("오류", str(payload))
        except queue.Empty:
            pass
        if self.root.winfo_exists():
            if self._session:
                self._session.draw(self)
            self._poll_id = self.root.after(100, self._poll_events)

    def _render_progress(self, prog: ExecutionProgress) -> None:
        pct = (prog.transferred_bytes / prog.total_bytes * 100.0) if prog.total_bytes > 0 else (
            (prog.completed_files / prog.total_files * 100.0) if prog.total_files > 0 else 0.0
        )
        self.var_progress_pct.set(min(100.0, max(0.0, pct)))
        self.var_progress_text.set(
            f"[{prog.completed_files}/{prog.total_files}] {(prog.current_rel_path or '').rsplit('/', 1)[-1] or '처리 중'}  |  "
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
        self._current_plan = self._selection = None
        if report.failed or report.recovery_required or report.aborted:
            retry = {i.rel_path for i in report.failed + report.cancelled}
            if retry and not report.recovery_required and messagebox.askyesno("실행 결과", msg + "\n실패·미실행 파일만 다시 비교하고 선택하시겠습니까?"):
                self._retry = retry
                self._start_scan()
            else:
                messagebox.showwarning("실행 결과 (확인 필요)", msg)
        else:
            if messagebox.askyesno("실행 완료", msg + "\n현재 상태를 다시 비교하시겠습니까?"):
                if self.var_operation.get() == "전체 덮어쓰기":
                    self.var_operation.set("변경분만 복사")
                self._start_scan()

    def _on_close(self) -> None:
        if self._worker_running:
            if not messagebox.askyesno("작업 실행 중", "작업이 진행 중입니다. 안전 중단 요청 후 종료하시겠습니까?"):
                return
            self._request_cancel()
            self.root.after(250, self._close_when_idle)
            return
        self.root.destroy()

    def _close_when_idle(self):
        if self._worker_running:
            self.root.after(250, self._close_when_idle)
        else:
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
