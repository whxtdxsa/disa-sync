from __future__ import annotations
import tkinter as tk
from tkinter import messagebox, ttk
from .cache import default_cache_path
from .executor import restore_archive_file
from .gui_logic import list_archive_files
from .history import format_state_counts_short, get_job_detail, list_job_history
from .journal import DurableJournal
from .report import format_bytes
from . import archive_tools
from .registry import verify_target_identity


class ArchiveHistoryControls:
    def _build_restore_tab(self) -> None:
        parent = self.tab_restore
        top = ttk.Frame(parent, padding=6)
        top.pack(fill=tk.X)
        ttk.Button(top, text="아카이브 목록 새로고침", command=self._refresh_archive_list).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(top, text="복원 대상 상대 경로:").pack(side=tk.LEFT)
        ttk.Entry(top, textvariable=self.var_restore_dest, width=40).pack(side=tk.LEFT, padx=6)
        ttk.Button(top, text="선택 파일 복원", command=self._restore_selected_archive).pack(side=tk.LEFT)

        self._archive_controls(parent)
        cols = ("job", "rel", "size", "date", "full")
        self.tree_archive = ttk.Treeview(parent, columns=cols, show="headings", selectmode="extended")
        self.tree_archive.heading("date", text="보관일")
        self.tree_archive.column("date", width=110)
        self.tree_archive.heading("job", text="작업 ID")
        self.tree_archive.heading("rel", text="아카이브 상대 경로")
        self.tree_archive.heading("size", text="크기")
        self.tree_archive.heading("full", text="전체 경로")
        self.tree_archive.column("job", width=150, anchor=tk.W)
        self.tree_archive.column("rel", width=300, anchor=tk.W)
        self.tree_archive.column("size", width=100, anchor=tk.E)
        self.tree_archive.column("full", width=500, anchor=tk.W)
        scroll = ttk.Scrollbar(parent, command=self.tree_archive.yview)
        self.tree_archive.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree_archive.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 6))
        self.tree_archive.bind("<<TreeviewSelect>>", lambda _e: self._on_archive_select())

    def _build_history_tab(self) -> None:
        parent = self.tab_history
        top = ttk.Frame(parent, padding=6)
        top.pack(fill=tk.X)
        ttk.Label(top, text="target_id 필터(선택):").pack(side=tk.LEFT)
        ttk.Entry(top, textvariable=self.var_history_filter, width=22).pack(side=tk.LEFT, padx=6)
        ttk.Button(top, text="닫기", command=lambda: self.notebook.forget(self.tab_history)).pack(side=tk.RIGHT)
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

    def _refresh_archive_list(self) -> None:
        def worker(snapshot, session):
            reg = self._resolve_registration(snapshot, session)
            verify_target_identity(reg, snapshot[0])
            entries = list_archive_files(reg)
            session.check()
            with DurableJournal(self.journal_path) as journal:
                return reg, entries, archive_tools.eligible(reg, journal, entries)
        self._drive_task("아카이브 목록 확인", worker, self._show_archive)

    def _show_archive(self, result):
        self.archive_reg, self._archive_entries, self.dates = result
        self.tree_archive.delete(*self.tree_archive.get_children())
        for idx, entry in enumerate(self._archive_entries):
            self.tree_archive.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(entry.job_id, entry.rel_path, format_bytes(entry.size), self.dates[entry.full_path].astimezone().strftime("%Y-%m-%d") if entry.full_path in self.dates else "보호", entry.full_path),
            )
        self._archive_summary()
        self.var_status.set(f"아카이브 파일 {len(self._archive_entries)}건 조회됨")

    def _on_archive_select(self) -> None:
        self._archive_summary()
        focus = self.tree_archive.focus()
        if not focus:
            return
        idx = int(focus)
        if 0 <= idx < len(self._archive_entries):
            self.var_restore_dest.set(self._archive_entries[idx].rel_path)

    def _restore_selected_archive(self) -> None:
        focus = self.tree_archive.focus()
        if self._worker_running or len(self.tree_archive.selection()) != 1 or focus not in self.tree_archive.selection():
            messagebox.showinfo("복원", "복원할 아카이브 파일을 선택하세요.")
            return
        entry = self._archive_entries[int(focus)]
        dest_rel = self.var_restore_dest.get().strip()
        if not dest_rel:
            messagebox.showwarning("복원", "복원될 대상 상대 경로를 입력하세요.")
            return
        expected = self.archive_reg
        if not messagebox.askyesno(
            "아카이브 복원 승인",
            f"다음 파일을 대상으로 복원하시겠습니까?\n\n원본(아카이브): {entry.full_path}\n복원 위치(상대): {dest_rel}\n\n대상 경로에 파일이 이미 있으면 덮어쓰지 않고 중단됩니다.",
        ):
            return
        def restore(snapshot, session):
            reg = self._resolve_registration(snapshot, session)
            if reg != expected:
                raise ValueError("대상이 변경되었습니다. 목록을 새로고침하세요.")
            return restore_archive_file(reg, entry.full_path, dest_rel, approved=True,
                                        record_path=self.cache_path or default_cache_path())
        def done(restored):
            messagebox.showinfo("복원 완료", f"복원됨: {restored}")
            self._refresh_archive_list()
        self._drive_task("아카이브 복원", restore, done, writing=True)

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
