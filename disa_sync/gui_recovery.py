from __future__ import annotations
import os
import tkinter as tk
from tkinter import messagebox, ttk
from .journal import DurableJournal
from . import pending as recovery_ui
from .recovery import recover_unfinished_jobs


class RecoveryControls:
    def _build_recovery_tab(self) -> None:
        parent = self.tab_recovery
        top = ttk.Frame(parent, padding=6)
        top.pack(fill=tk.X)
        self.recovery_rows = {}
        for label, mode in (("상태 다시 확인","inspect"), ("원본에서 재복사","copy"),
                            ("선택 복구","recover"), ("선택 보류","hold"), ("전체 보류 후 스캔","scan")):
            ttk.Button(top, text=label, command=lambda m=mode: self._run_recovery(m)).pack(side="left", padx=3)
        ttk.Button(top, text="점검 중단", command=lambda: self._session and self._request_cancel()).pack(side="left")
        bar = ttk.Frame(parent, padding=6)
        bar.pack(fill="x")
        for label, mode in (("선택 기록 정리","clear"), ("전체 기록 정리","all"), ("기록만 안전 정리","safe")):
            ttk.Button(bar, text=label, command=lambda m=mode: self._run_recovery(m)).pack(side="left", padx=3)
        ttk.Label(bar, text="Ctrl / Shift로 여러 항목 선택 · 미완료 경로는 동기화에서 자동 제외").pack(side="left")
        ttk.Label(parent, textvariable=self.var_progress_text).pack(fill="x", padx=8)
        links = ttk.Frame(parent, padding=6)
        links.pack(side="bottom", fill="x")
        for label in ("원본","대상","보관"):
            ttk.Button(links, text=label+" 폴더 열기", command=lambda k=label:self._detail(k)).pack(side="left")
        self.detail = tk.Text(parent, height=8, wrap="word", state="disabled")
        self.detail.pack(side="bottom", fill="x", padx=6)
        cols = ("상태","파일 경로","원본","대상","임시","보관","권장 조치")
        tree = self.tree_recovery = ttk.Treeview(parent, columns=cols, show="headings", selectmode="extended")
        for col, width in zip(cols,(130,320,85,85,95,85,130)):
            tree.heading(col,text=col)
            tree.column(col,width=width)
        scroll = ttk.Scrollbar(parent,command=tree.yview)
        scroll.pack(side="right",fill="y")
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(fill="both",expand=True,padx=6)
        tree.bind("<<TreeviewSelect>>",lambda e:self._detail())

    def _detail(self, folder=None):
        selected = self.tree_recovery.selection()
        if not selected:
            return
        _, detail, folders = self.recovery_rows[selected[0]]
        if folder:
            if folder not in folders:
                messagebox.showinfo("폴더 열기","상태 점검에서 확인된 파일만 열 수 있습니다.")
                return
            root, path = folders[folder]
            def check(snapshot, session):
                from .safe_fs import assert_safe
                assert_safe(root,path)
                if not os.path.isdir(path):
                    raise FileNotFoundError(path)
                return path
            self._drive_task("폴더 확인",check,os.startfile)
            return
        self.detail.configure(state="normal")
        self.detail.delete("1.0","end")
        self.detail.insert("end",detail)
        self.detail.configure(state="disabled")

    def _review(self, reg, journal, session, decisions=()):
        held = journal.holds()
        by_key = {recovery_ui.key(d):d for d in decisions}
        rows = []
        remaining = journal.get_unfinished_items(reg.target_id)
        for index, row in enumerate(remaining):
            session.check()
            if decisions:
                session.update(("미완료 파일 상태 확인",row.rel_path,index,len(remaining),0,0,0))
            k = recovery_ui.key(row)
            cells, detail, folders = recovery_ui.describe(reg,journal,row,by_key.get(k))
            state = ("보류 · " if k in held else "") + recovery_ui.LABEL.get(row.state,row.state)
            rows.append((k, (state,row.rel_path,*cells), detail, folders))
        return reg.target_id, rows

    def _run_recovery(self, mode):
        if self._worker_running:
            return
        source = self.var_source.get().strip()
        target = self.review_target
        selected = {self.recovery_rows[i][0] for i in self.tree_recovery.selection()}
        if mode in ("scan","all","safe","inspect"):
            selected = {v[0] for v in self.recovery_rows.values()}
        if not selected and mode != "inspect":
            messagebox.showinfo("미완료 작업","항목을 선택하세요.")
            return
        prompt = {"clear":"파일은 그대로 두고 선택 기록을 취소합니다. 다음 스캔부터 경로 보호가 해제됩니다.",
                  "all":"보류 포함 전체 기록을 취소합니다. 파일은 유지되며 다음 스캔부터 경로 보호가 해제됩니다.",
                  "copy":f"{source}에서 다시 복사합니다. 기존 대상은 보관하고 검증 성공 후 기록을 완료합니다.",
                  "recover":"검증된 임시 파일 설치 또는 보관본 복원 등 실제 파일 복구를 적용합니다.",
                  "safe":"안전하게 완료 또는 취소할 수 있는 기록만 정리합니다. 파일은 유지합니다.",
                  "scan":"전체 항목을 보류하고 다시 비교합니다. 동기화 실행은 별도 승인합니다."}
        if mode in prompt and not messagebox.askyesno("미완료 작업",f"{len(selected)}건 · "+prompt[mode]):
            return
        writing = mode != "inspect"
        if writing:
            self._current_plan = self._selection = None
            self.btn_execute.configure(state=tk.DISABLED)
        def worker(snapshot,session):
            reg = self._resolve_registration(snapshot,session)
            if target != reg.target_id:
                raise RuntimeError("대상이 바뀌었습니다. 다시 스캔하세요.")
            with DurableJournal(self.journal_path) as journal:
                decisions, errors = [], []
                if mode in ("inspect","recover","safe"):
                    decisions = recover_unfinished_jobs(reg,journal,apply=writing,
                        selected=selected if mode=="recover" else None,
                        records_only=mode=="safe",progress_callback=session.update).decisions
                    if writing:
                        errors = [d.rel_path+" · "+d.reason for d in decisions if d.proposed_action=="RECOVERY_REQUIRED"]
                else:
                    errors = recovery_ui.change(reg,journal,selected,{"all":"clear","scan":"hold"}.get(mode,mode),
                                                source,session.update)
                return self._review(reg,journal,session,decisions),errors
        def complete(result):
            review,errors = result
            self._display_recovery(review)
            self.var_status.set(f"처리 후 미완료 {len(review[1])}건")
            if errors:
                messagebox.showwarning("확인 필요", "\n".join(errors[:10]))
            elif mode=="scan":
                self.notebook.select(self.tab_sync)
                self._start_scan()
        self._drive_task("미완료 작업 확인",worker,complete,writing=writing)

    def _display_recovery(self, review):
        self.review_target, rows = review or (None, [])
        tree = self.tree_recovery
        tree.delete(*tree.get_children())
        self.recovery_rows.clear()
        self.detail.configure(state="normal")
        self.detail.delete("1.0","end")
        self.detail.configure(state="disabled")
        if not rows:
            if str(self.tab_recovery) in self.notebook.tabs():
                self.notebook.select(self.tab_sync)
                self.notebook.forget(self.tab_recovery)
            return
        self.notebook.add(self.tab_recovery,text=f"미완료 작업 ({len(rows)})")
        self.notebook.tab(self.tab_recovery,text=f"미완료 작업 ({len(rows)})")
        for k, values, detail, folders in rows:
            iid = tree.insert("", "end", values=values)
            self.recovery_rows[iid] = k, detail, folders
