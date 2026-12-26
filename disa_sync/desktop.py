import os
import tkinter as tk
from tkinter import ttk, messagebox
from datetime import datetime, timezone
from . import archive_tools
from .journal import DurableJournal
from .registry import verify_target_identity
from .report import format_bytes
from .models import ActionStatus
from .gui_media import MediaControls


OPERATIONS = {"변경분만 복사": "changes", "전체 덮어쓰기": "overwrite", "원본과 맞추기": "mirror"}


class DesktopTools(MediaControls):
    def _target_changed(self, *_):
        self.var_target_id.set("")
        target = self.var_target.get().strip().upper()
        if target.startswith(("Z:", "\\\\")):
            self.var_method.set("remote")
            self._move_key = "off"
            self._apply_method()
        self._archive_entries = []
        self.tree_archive.delete(*self.tree_archive.get_children())
        self.archive_info.set("목록을 새로고침하세요.")

    def _settings(self):
        return tuple(v.get() for v in (self.var_source, self.var_target, self.var_mgmt_root,
            self.var_operation, self.var_method, self.var_media, self.var_move, self.var_excl_dirs,
            self.var_excl_exts, self.var_use_cache, self.var_tolerance, self.var_threshold))

    def _open_history(self):
        if str(self.tab_history) not in self.notebook.tabs():
            self.notebook.add(self.tab_history, text="작업 이력")
        self.notebook.select(self.tab_history)
        self._refresh_history_list()

    def _filter_rows(self):
        if not self._current_plan:
            return
        self.tree_plan.delete(*self.tree_plan.get_children())
        self._item_id_to_rel.clear()
        query = self.query.get().casefold()
        matches = (it for it in self._current_plan.items
                   if (self.show_same.get() or it.status != ActionStatus.SAME)
                   and query in it.rel_path.casefold())
        token = self._filter_token = object()
        rows = enumerate(matches)
        def batch():
            if token is not self._filter_token or not self._current_plan:
                return
            for _ in range(75):
                result = next(rows, None)
                if result is None:
                    return
                i, item = result
                if i == 2000:
                    self.tree_plan.insert("", "end", values=("", "", "표시 2,000건 초과 · 검색으로 범위를 좁히세요"))
                    return
                path = item.rel_path
                if item.target_old_rel_path:
                    path = item.target_old_rel_path + " → " + path
                meta = item.source_meta or item.target_meta
                tick = "✓" if self._selection.is_selected(item) else ""
                iid = self.tree_plan.insert("", "end", values=(tick, item.status.value, path,
                    format_bytes(meta.size if meta else 0), item.comparison_basis, item.reason))
                self._item_id_to_rel[iid] = item.rel_path

            self.root.after(10, batch)
        batch()

    def _archive_controls(self, parent):
        self.archive_info = tk.StringVar(value="동기화 탭에서 대상을 선택한 뒤 새로고침하세요.")
        bar = ttk.Frame(parent, padding=6)
        bar.pack(fill="x")
        for label, cmd in (("저장 폴더 열기", self._open_archive),
                           ("30일 이전", lambda: self._older(30)),
                           ("90일 이전", lambda: self._older(90)),
                           ("선택 영구 삭제", lambda: self._delete_archive(False)),
                           ("완료분 비우기", lambda: self._delete_archive(True))):
            ttk.Button(bar, text=label, command=cmd).pack(side="left", padx=3)
        ttk.Label(parent, textvariable=self.archive_info, padding=6).pack(anchor="w")

    def _open_archive(self):
        def open_folder(snapshot, session):
            reg = self._resolve_registration(snapshot, session)
            verify_target_identity(reg, snapshot[0])
            session.check()
            os.startfile(reg.archive_root)
        self._drive_task("아카이브 폴더 열기", open_folder, lambda _: self.var_status.set("폴더 열기 완료"))

    def _older(self, days):
        now = datetime.now(timezone.utc)
        self.tree_archive.selection_set([str(i) for i, e in enumerate(self._archive_entries)
            if e.full_path in self.dates and (now - self.dates[e.full_path]).days >= days])

    def _archive_summary(self):
        total = sum(e.size for e in self._archive_entries)
        selected = sum(self._archive_entries[int(i)].size for i in self.tree_archive.selection())
        self.archive_info.set(f"전체 {len(self._archive_entries)}개 · {format_bytes(total)}   |   선택 {format_bytes(selected)}   |   완료 기록이 없는 파일은 보호됩니다.")

    def _delete_archive(self, all_done):
        if self._worker_running or not self._archive_entries:
            return
        selected = [self._archive_entries[int(i)] for i in self.tree_archive.selection()]
        entries = [e for e in self._archive_entries if e.full_path in self.dates] if all_done else selected
        if not entries or any(e.full_path not in self.dates for e in entries):
            messagebox.showwarning("삭제", "삭제 가능한 완료 파일을 선택하세요.")
            return
        expected = self.archive_reg
        if not messagebox.askyesno("영구 삭제", f"{expected.archive_root}\n{len(entries)}개 · {format_bytes(sum(e.size for e in entries))}\n휴지통 없이 영구 삭제하시겠습니까?", default="no"):
            return
        def purge(snapshot, session):
            reg = self._resolve_registration(snapshot, session)
            if reg != expected:
                raise ValueError("대상이 변경되었습니다. 목록을 새로고침하세요.")
            with DurableJournal(self.journal_path) as journal:
                archive_tools.purge(reg, journal, entries)
        self._drive_task("아카이브 삭제", purge, lambda _: self._refresh_archive_list(), writing=True)
