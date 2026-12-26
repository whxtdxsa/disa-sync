from __future__ import annotations
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from typing import Optional
from .comparator import DEFAULT_WORKERS
from .gui_logic import METHOD_HINTS, METHOD_LABELS, method_of, move_labels, move_hint, parse_exclusions
from .models import CompareMode, ExclusionConfig
from .planner import DEFAULT_MASS_CHANGE_THRESHOLD
from .profiles import SyncProfile
from .desktop import OPERATIONS


class SyncOptions:
    def _build_sync_tab(self) -> None:
        parent = self.tab_sync

        # Profile bar
        prof_frame = ttk.LabelFrame(parent, text="프로필", padding=6)
        prof_frame.pack(fill=tk.X, padx=6, pady=(6, 3))

        ttk.Label(prof_frame, text="저장된 프로필:").pack(side=tk.LEFT)
        self.cmb_profile = ttk.Combobox(prof_frame, textvariable=self.var_profile, state="readonly", width=26)
        self.cmb_profile.pack(side=tk.LEFT, padx=6)
        self.cmb_profile.bind("<<ComboboxSelected>>", lambda _e: self._load_selected_profile())

        ttk.Button(prof_frame, text="새로 저장", command=self._save_current_profile).pack(side=tk.LEFT, padx=2)
        ttk.Button(prof_frame, text="수정", command=lambda: self._save_current_profile(edit=True)).pack(side=tk.LEFT, padx=2)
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

        ttk.Label(cfg_frame, text="작업 방식:").grid(row=2, column=0, sticky=tk.W, pady=2)
        ttk.Combobox(cfg_frame, values=list(OPERATIONS), state="readonly", width=17,
                     textvariable=self.var_operation).grid(row=2, column=1, sticky=tk.W, padx=6, pady=2)
        ttk.Button(prof_frame, text="작업 이력", command=self._open_history).pack(side="right")

        method = ttk.Frame(cfg_frame)
        method.grid(row=3, column=0, columnspan=4, sticky=tk.EW, pady=(6, 2))
        ttk.Label(method, text="비교 방식:").pack(side=tk.LEFT)
        for key, label in METHOD_LABELS.items():
            ttk.Radiobutton(
                method, text=label, variable=self.var_method, value=key, command=self._apply_method
            ).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(method, textvariable=self.var_method_hint, wraplength=650).pack(side=tk.LEFT, padx=(8, 0))

        speed = ttk.Frame(cfg_frame)
        speed.grid(row=4, column=0, columnspan=4, sticky=tk.EW, pady=2)
        ttk.Label(speed, text="이동 찾기:").pack(side=tk.LEFT)
        self.cmb_move = ttk.Combobox(speed, textvariable=self.var_move, state="readonly", width=20)
        self.cmb_move.pack(side=tk.LEFT, padx=(4, 12))
        self.cmb_move.bind("<<ComboboxSelected>>", lambda _e: self._on_move_selected())
        self.move_description = ttk.Label(speed, wraplength=650)
        self.move_description.pack(side="left")
        self._build_advanced_options()

        opts = ttk.Frame(cfg_frame)
        opts.grid(row=5, column=0, columnspan=4, sticky=tk.EW, pady=2)
        ttk.Label(opts, text="제외 폴더:").pack(side=tk.LEFT)
        ttk.Entry(opts, textvariable=self.var_excl_dirs, width=30).pack(side=tk.LEFT, padx=(4, 6))
        ttk.Label(opts,text="여러 개는 쉼표로 구분  예) Temp, 사진/임시").pack(side="left",padx=(0,12))
        ttk.Label(opts, text="제외 확장자:").pack(side=tk.LEFT)
        ttk.Entry(opts, textvariable=self.var_excl_exts, width=14).pack(side=tk.LEFT, padx=(4, 10))
        self.advanced_button = ttk.Button(opts, text="고급 설정", command=self._show_advanced)
        self.advanced_button.pack(side="right")
        for setting in (self.fast_transfer, self.var_media, self.var_method, self.rate, self.var_tolerance, self.var_mgmt_root):
            setting.trace_add("write", self._refresh_advanced_label)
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

        ttk.Label(act, text="검색").pack(side="left", padx=4)
        ttk.Entry(act, textvariable=self.query, width=18).pack(side="left")
        self.query.trace_add("write", lambda *_: self._filter_rows())
        ttk.Checkbutton(act, text="동일 포함", variable=self.show_same, command=self._filter_rows).pack(side="left")
        ttk.Label(act, text="표시 최대 2천 건 · 실행은 전체 선택 기준").pack(side="left")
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
        prog_frame = ttk.LabelFrame(parent, text="스캔 및 실행 진행률", padding=6)
        prog_frame.pack(fill=tk.X, padx=6, pady=(3, 6), before=table_frame)
        self.progress_bar = ttk.Progressbar(prog_frame, variable=self.var_progress_pct, maximum=100.0)
        self.progress_bar.pack(fill=tk.X)
        ttk.Label(prog_frame, textvariable=self.var_progress_text, anchor=tk.W).pack(fill=tk.X, pady=(3, 0))

    def _build_advanced_options(self):
        win = self.advanced_options = tk.Toplevel(self.root)
        win.withdraw()
        win.title("동기화 고급 설정")
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", win.withdraw)
        body = ttk.Frame(win, padding=16)
        body.pack(fill="both", expand=True)
        def field(label, var, note):
            row = ttk.Frame(body)
            row.pack(fill="x", pady=5)
            ttk.Label(row,text=label,width=25).pack(side="left")
            ttk.Entry(row,textvariable=var,width=12).pack(side="left",padx=6)
            ttk.Label(row,text=note).pack(side="left")
        ttk.Label(body,text="비교 및 이동 찾기").pack(anchor="w")
        field("동시 읽기 수",self.var_workers,"1~8개 · 일반 하드디스크는 1 권장")
        self.chk_cache = ttk.Checkbutton(body,text="빠른 비교에서 이전 파일 검사 결과 재사용",variable=self.var_use_cache)
        self.chk_cache.pack(anchor="w")
        self.chk_media = ttk.Checkbutton(body,text="빠른 비교에서 사진·영상은 크기만 비교 (같은 크기의 변경을 놓칠 수 있음)",variable=self.var_media)
        self.chk_media.pack(anchor="w")
        field("수정일 허용 오차 (ns)",self.var_tolerance,"빈칸이면 자동 · 저장장치의 시간 기록 단위 차이를 보정합니다.")
        field("대량 변경 경고 비율",self.var_threshold,"0~1 사이 · 0.3은 30%")
        ttk.Separator(body).pack(fill="x",pady=10)
        ttk.Label(body,text="PC·드라이브 전송").pack(anchor="w")
        field("전송 속도 제한 (MiB/s)",self.rate,"0은 무제한 · 다른 작업이 느려질 때만 낮추세요.")
        self.skip_verify = ttk.Checkbutton(body,variable=self.fast_transfer,
            text="원격 모드에서 전송한 파일을 다시 읽어 확인하는 단계 생략 (기본 꺼짐)")
        self.skip_verify.pack(anchor="w")
        ttk.Label(body,text="속도는 빨라지지만 NAS에 저장된 내용이 원본과 같은지 확인할 수 없습니다.").pack(anchor="w")
        ttk.Separator(body).pack(fill="x", pady=10)
        location = ttk.Frame(body)
        location.pack(fill="x", pady=5)
        ttk.Label(location, text="관리 영역 (선택)").pack(side="left")
        ttk.Entry(location, textvariable=self.var_mgmt_root, width=40).pack(
            side="left", fill="x", expand=True, padx=8)
        ttk.Button(location, text="찾아보기", command=lambda: self._browse_dir(self.var_mgmt_root)).pack(side="right")
        ttk.Label(body, text="비워 두면 대상 폴더의 상위 폴더에 .DisaSync를 사용합니다.").pack(anchor="w")
        ttk.Button(body,text="닫기",command=win.withdraw).pack(anchor="e",pady=(12,0))

    def _refresh_advanced_label(self, *_):
        method = self.var_method.get()
        note = ""
        if method == "remote" and self.fast_transfer.get():
            note = " · 검증 생략"
        elif method == "fast" and self.var_media.get():
            note = " · 미디어 크기만"
        elif self.rate.get() != "0" or self.var_tolerance.get() or self.var_mgmt_root.get().strip():
            note = " · 사용자 지정"
        self.advanced_button.configure(text="고급 설정" + note)

    def _show_advanced(self):
        self.advanced_options.deiconify()
        self.advanced_options.lift()

    def _exclusions(self) -> ExclusionConfig:
        return parse_exclusions(self.var_excl_dirs.get(), self.var_excl_exts.get())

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
        if self._move_key not in labels or (getattr(self, "_last_method", None) != method):
            self._move_key = "smart" if method == "fast" else "off"
        self._last_method = method
        self.cmb_move["values"] = list(labels.values())
        self.var_move.set(labels[self._move_key])
        self.var_method_hint.set(METHOD_HINTS[method])
        self.move_description.configure(text=move_hint(method,self._move_key))
        self.skip_verify.configure(state="normal" if method=="remote" else "disabled")
        # 원격은 기록이 필요하고, 정밀은 확인 결과를 기록해야 하므로 빠른 비교에서만 끌 수 있다.
        self.chk_cache.configure(state=tk.NORMAL if method == "fast" else tk.DISABLED)
        if hasattr(self, "chk_media"):
            self.chk_media.configure(state=tk.NORMAL if method == "fast" else tk.DISABLED)

    def _on_move_selected(self) -> None:
        labels = move_labels(self.var_method.get())
        self._move_key = next((k for k, v in labels.items() if v == self.var_move.get()), "smart")

        self.move_description.configure(text=move_hint(self.var_method.get(),self._move_key))

    def _compare_mode(self) -> CompareMode:
        return CompareMode.ACCURATE if self.var_method.get() == "accurate" else CompareMode.FAST

    def _uses_records(self) -> bool:
        return self.var_use_cache.get() or self.var_method.get() != "fast"

    def _parse_workers(self) -> int:
        val = int(self.var_workers.get().strip() or DEFAULT_WORKERS)
        if not (1 <= val <= 8):
            raise ValueError("동시 읽기 수는 1~8 사이여야 합니다.")
        return val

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
        self.var_operation.set(prof.operation)
        self.var_source.set(prof.source_root)
        self.var_target.set(prof.target_root)
        self.var_mgmt_root.set(prof.mgmt_root or "")
        self.var_target_id.set(prof.target_id or "")
        self.var_method.set(method_of(prof.compare_mode, prof.remote_mode))
        self.var_excl_dirs.set(", ".join(prof.excluded_dirs))
        self.var_excl_exts.set(", ".join(prof.excluded_extensions))
        self.var_use_cache.set(prof.use_cache)
        self._last_method = self.var_method.get()
        self._move_key = prof.move_detection
        self.var_media.set(prof.media_by_size)
        self._apply_method()
        self.var_workers.set(str(prof.workers))
        self.var_tolerance.set("" if prof.mtime_tolerance_override_ns is None else str(prof.mtime_tolerance_override_ns))
        self.var_threshold.set(str(prof.mass_change_threshold))
        self.var_status.set(f"프로필 불러옴: {name}")

    def _save_current_profile(self, *, edit=False) -> None:
        original = self.var_profile.get().strip() if edit else None
        if edit and not original:
            messagebox.showinfo("프로필 수정", "먼저 수정할 프로필을 선택하세요.")
            return
        prompt = (f"‘{original}’에 현재 화면의 설정을 저장합니다.\n이름도 변경할 수 있습니다."
                  if edit else "새 프로필 이름을 입력하세요.")
        name = simpledialog.askstring("프로필 수정" if edit else "새 프로필 저장",
                                      prompt, initialvalue=original or "", parent=self.root)
        if name is None:
            return
        try:
            exclusions = self._exclusions()
            prof = SyncProfile(
                name=name.strip(), operation=self.var_operation.get(),
                source_root=self.var_source.get().strip(),
                target_root=self.var_target.get().strip(),
                mgmt_root=self.var_mgmt_root.get().strip() or None,
                target_id=self.var_target_id.get().strip() or None,
                compare_mode=self._compare_mode().value,
                excluded_dirs=list(exclusions.excluded_dirs),
                excluded_extensions=list(exclusions.excluded_extensions),
                use_cache=self.var_use_cache.get(),
                move_detection=self._move_key,
                media_by_size=self.var_media.get(),
                workers=self._parse_workers(),
                remote_mode=self.var_method.get() == "remote",
                mtime_tolerance_override_ns=self._parse_tolerance_ns(),
                mass_change_threshold=self._parse_threshold(),
            )
            self.profile_store.save_profile(prof, original_name=original, create_only=not edit)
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
