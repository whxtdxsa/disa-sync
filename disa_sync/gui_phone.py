from __future__ import annotations
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from . import adb
from .adb_sync import execute_phone_plan
from .cache import default_cache_path
from .models import SyncPlan
from .report import format_bytes


class PhoneControls:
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

    def _choose_phone_folder(self, output=False) -> None:
        """휴대폰 폴더를 눌러 가며 고른다 (직접 입력하지 않아도 된다)."""
        collecting = self.notebook.select() == str(self.tab_media)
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
            if output:
                self.media_dest.set(adb.ADB_PREFIX + path)
            elif collecting:
                if path not in self.folders.get(0, "end"):
                    self.folders.insert("end", path)
            else:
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
