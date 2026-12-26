import json
import sqlite3
from pathlib import Path
from contextlib import closing
import threading
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog
from . import adb, collect_media
from .cache import default_cache_path
from .gui_logic import parse_exclusions


class MediaControls:
    def _build_media(self):
        tab = self.tab_media
        def bar():
            b = ttk.Frame(tab, padding=7)
            b.pack(fill="x")
            return b
        profiles = bar()
        ttk.Label(profiles, text="수집 프로필").pack(side="left")
        self.media_profile = ttk.Combobox(profiles, width=26, state="readonly")
        self.media_profile.pack(side="left", padx=6)
        self.media_profile.bind("<<ComboboxSelected>>", lambda event:self._media_profile("load"))
        for label, action in (("새로 저장","new"),("수정","edit"),("삭제","delete")):
            ttk.Button(profiles, text=label, command=lambda a=action:self._media_profile(a)).pack(side="left")
        self._media_profile("list")
        top = bar()
        self.folders = tk.Listbox(tab, height=6, selectmode="extended", exportselection=False)
        self.folders.pack(fill="x", padx=12)
        ttk.Button(top, text="휴대폰 연결 · 폴더 추가", command=self._connect_phone_ui).pack(side="left")
        ttk.Button(top, text="선택 폴더 제외", command=self._remove_media).pack(side="left")
        self.media_move = tk.BooleanVar(value=False)
        for label, value in (("복사 (원본 유지)",False),("이동 (검증 후 휴대폰 원본 삭제)",True)):
            ttk.Radiobutton(top,text=label,variable=self.media_move,value=value).pack(side="left",padx=8)
        ttk.Label(top,text="하위 폴더 포함").pack(side="left")
        options = bar()
        self.groups = {}
        for g in collect_media.GROUPS:
            self.groups[g] = tk.BooleanVar(value=g in ("사진", "동영상"))
            ttk.Checkbutton(options, text=g, variable=self.groups[g]).pack(side="left", padx=4)
        self.layout = ttk.Combobox(options, values=collect_media.LAYOUTS, state="readonly")
        self.layout.current(0)
        self.layout.pack(side="left", padx=10)
        ttk.Label(options, text="날짜 기준은 파일 수정일입니다.").pack(side="left")
        filters = bar()
        self.media_excl_dirs = tk.StringVar()
        self.media_excl_exts = tk.StringVar()
        for label, var, width in (("제외 폴더", self.media_excl_dirs, 28),
                                  ("제외 확장자", self.media_excl_exts, 16)):
            ttk.Label(filters, text=label).pack(side="left")
            ttk.Entry(filters, textvariable=var, width=width).pack(side="left", padx=(6,12))
        ttk.Label(filters, text="쉼표로 구분  예) Screenshots, DCIM/임시  ·  png, .mov").pack(side="left")
        output = bar()
        self.media_dest = tk.StringVar()
        ttk.Label(output, text="저장 위치").pack(side="left")
        ttk.Entry(output, textvariable=self.media_dest).pack(side="left", expand=True, fill="x", padx=6)
        ttk.Button(output, text="PC 폴더", command=lambda: self._browse_dir(self.media_dest)).pack(side="left")
        ttk.Button(output, text="휴대폰 폴더", command=lambda: self._choose_phone_folder(True)).pack(side="left")
        actions = bar()
        self.media_status = tk.StringVar(value="미리보기 후 수집하세요. 이름이 겹치면 번호를 붙입니다.")
        for label, cmd in (("미리보기", lambda: self._media(False)), ("수집 시작", lambda: self._media(True)),
                           ("중단", self._request_cancel)):
            ttk.Button(actions, text=label, command=cmd).pack(side="left")
        ttk.Label(actions, textvariable=self.media_status).pack(side="left", padx=8)
        self.preview = tk.Listbox(tab)
        self.preview.pack(fill="both", expand=True, padx=12, pady=6)
        self.media_rows = {}

    def _media_profile(self, action):
        if self._worker_running:
            if action == "load":
                self.media_profile.set("")
                messagebox.showinfo("수집 프로필","작업이 끝난 뒤 프로필을 선택하세요.")
            return
        name = self.media_profile.get().strip()
        path = Path(str(self.profile_store.path) + ".media.sqlite3")
        if action == "list" and not path.exists():
            return
        original = name if action == "edit" else None
        if action == "edit" and not original:
            messagebox.showinfo("수집 프로필 수정", "먼저 수정할 수집 프로필을 선택하세요.")
            return
        if action in ("new", "edit"):
            value = simpledialog.askstring(
                "수집 프로필 수정" if original else "새 수집 프로필 저장",
                f"‘{original}’에 현재 수집 설정을 저장합니다.\n이름도 변경할 수 있습니다." if original else "새 수집 프로필 이름을 입력하세요.",
                initialvalue=original or "", parent=self.root)
            if value is None:
                return
            name = value.strip()
            action = "save"
        if action != "list" and not name:
            messagebox.showwarning("수집 프로필","이름을 입력하거나 목록에서 선택하세요.")
            return
        try:
            path.parent.mkdir(parents=True,exist_ok=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS profiles(name TEXT PRIMARY KEY, settings TEXT)")
                row = db.execute("SELECT settings FROM profiles WHERE name=?", (name,)).fetchone()
                if action == "save":
                    config = [self.folders.get(0,"end"), [g for g,v in self.groups.items() if v.get()],
                              self.media_dest.get().strip(), self.layout.current(), self.media_move.get(),
                              self.media_excl_dirs.get(), self.media_excl_exts.get()]
                    if not all(config[:3]):
                        raise ValueError("수집 폴더, 파일 종류, 저장 위치를 지정하세요.")
                    db.execute("BEGIN IMMEDIATE")
                    if any(n != original and n.casefold() == name.casefold()
                           for n, in db.execute("SELECT name FROM profiles")):
                        raise ValueError("이미 사용 중인 수집 프로필 이름입니다.")
                    if original:
                        changed = db.execute("UPDATE profiles SET name=?, settings=? WHERE name=?",
                                             (name, json.dumps(config), original))
                        if not changed.rowcount:
                            raise ValueError("수정할 수집 프로필을 찾을 수 없습니다.")
                    else:
                        db.execute("INSERT INTO profiles VALUES(?,?)", (name, json.dumps(config)))
                    db.commit()
                    self.media_profile.set(name)
                    self.media_status.set(f"{name} 저장 완료")
                elif action in ("load","delete"):
                    if not row:
                        raise ValueError("저장된 프로필을 선택하세요.")
                    if action == "delete":
                        if not messagebox.askyesno("수집 프로필",f"{name} 프로필만 삭제할까요?"):
                            return
                        db.execute("DELETE FROM profiles WHERE name=?", (name,))
                        self.media_profile.set("")
                    else:
                        folders, groups, dest, layout, move, *filters = json.loads(row[0])
                        # V3.4.x profiles contain only the first five fields.
                        dirs, extensions = filters or ("", "")
                        for folder in folders:
                            adb.parse_adb_target("adb:"+folder)
                        self.folders.delete(0,"end")
                        self.folders.insert("end",*folders)
                        for g,v in self.groups.items():
                            v.set(g in groups)
                        self.media_dest.set(dest)
                        self.layout.current(layout)
                        self.media_move.set(move is True)
                        self.media_excl_dirs.set(dirs)
                        self.media_excl_exts.set(extensions)
                        self.media_rows = {}
                        self.preview.delete(0,"end")
                        self.media_status.set(("이동 · 검증 후 원본 삭제" if move else "복사") + " · 미리보기를 실행하세요.")
                self.media_profile.configure(values=[r[0] for r in db.execute("SELECT name FROM profiles ORDER BY name")])
        except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError, tk.TclError) as exc:
            messagebox.showerror("수집 프로필",str(exc))

    def _remove_media(self):
        for i in reversed(self.folders.curselection()):
            self.folders.delete(i)

    def _media(self, run):
        if self._worker_running:
            return
        exclusions = parse_exclusions(self.media_excl_dirs.get(), self.media_excl_exts.get())
        config = (self.folders.get(0, "end"), tuple(g for g,v in self.groups.items() if v.get()), exclusions)
        dest = self.media_dest.get().strip()
        layout = self.layout.current()
        move = self.media_move.get()
        if not config[0] or not config[1]:
            messagebox.showwarning("수집", "휴대폰 폴더와 파일 종류를 선택하세요.")
            return
        if run:
            if not self.media_rows or config != self.media_config or not dest:
                messagebox.showwarning("수집", "현재 조건으로 미리보기 후 저장 위치를 지정하세요.")
                return
            prompt = f"{len(self.media_rows)}개 후보 → {dest}\n"
            if move:
                prompt += "원본 폴더  " + ", ".join(config[0]) + "\n"
            prompt += ("새로 저장하고 SHA-256 검증을 마친 파일은 휴대폰 원본을 삭제합니다.\n"
                       "중복 파일은 휴대폰에 남습니다. 이동할까요?" if move else "복사하시겠습니까?")
            if not messagebox.askyesno("이동 · 원본 삭제 확인" if move else "복사", prompt, default="no"):
                return
        else:
            self.media_rows = {}
            self.media_config = config
            self.preview.delete(0, "end")
        if run:
            self._current_plan = self._selection = None
        self._set_busy(True)
        self._cancel_event.clear()
        self.media_status.set("진행 중…")
        def emit(text):
            self._events.put(("media_status", text))
        def worker():
            try:
                if run:
                    result = collect_media.collect(self.media_rows, dest, layout,
                        (self.cache_path or default_cache_path()) + ".media", self._cancel_event, emit, move=move)
                    self._events.put(("media_done", result))
                else:
                    rows = collect_media.inventory(config[0], config[1], self._cancel_event, emit, exclusions)
                    self._events.put(("media_preview", rows))
            except Exception as exc:
                self._events.put(("error", str(exc)))
        threading.Thread(target=worker, daemon=True).start()

