"""Worker-to-Tk bridge. A stopped scan never publishes a plan."""
import threading
import time


from .scan_progress import ScanCancelled
from .report import format_bytes
from .gui_logic import format_speed


class ScanSession:
    def __init__(self, events):
        self.events = events
        self.stop = threading.Event()
        self.started = self.last = self.since = time.monotonic()
        self.stage = "연결 확인"
        self.times = {}
        self.latest = ("대상 연결 및 등록 확인", "", 0, 0, 0, 0, 0)
        self.counts = {}
        self.lock = threading.Lock()
        self.can_detach = True

    def check(self):
        if self.stop.is_set():
            raise ScanCancelled()

    def ask(self, title, text, **kwargs):
        self.check()
        answer = threading.Event()
        result = []
        self.events.put(("scan_question", (self, title, text, kwargs, result, answer)))
        while not answer.wait(.1):
            self.check()
        self.check()
        return result[0]

    def phase(self, text, path=""):
        self.update((text, path, 0, 0, 0, 0, 0))

    def update(self, event):
        self.check()
        phase, path, done, total, speed, read, elapsed = event
        stage = ("원본 탐색" if phase.startswith("원본 스캔") else
                 "대상 탐색" if phase.startswith("대상 스캔") else
                 "해시 검사" if "SHA-256" in phase else
                 "비교" if "비교" in phase else
                 "결과 생성" if "결과" in phase or "여유" in phase else
                 "복구 점검" if "미완료" in phase else "연결 확인")
        with self.lock:
            now = time.monotonic()
            if stage != self.stage:
                self.times[self.stage] = self.times.get(self.stage, 0) + now - self.since
                self.since, self.stage = now, stage
            if phase.endswith("스캔") and done:
                self.counts[phase] = (done, total)
            self.last, self.latest = now, event

    def draw(self, app):
        now = time.monotonic()
        with self.lock:
            phase, path, done, total, speed, read, _ = self.latest
            times = dict(self.times)
            times[self.stage] = times.get(self.stage, 0) + now - self.since
            counts = dict(self.counts)
            idle = now - self.last
        detail = ""
        if phase.endswith("스캔"):
            detail = f"파일 {done:,}개 · 폴더 {total:,}개 · {speed:,.0f}개/초"
            total = 0
        elif total:
            detail = (f"{format_bytes(done)} / {format_bytes(total)} · {format_speed(speed)}"
                      if "SHA-256" in phase else f"{done:,} / {total:,}개")
            detail += f" · {100*done/total:.1f}%"
        mode = "determinate" if total else "indeterminate"
        if str(app.progress_bar.cget("mode")) != mode:
            app.progress_bar.stop()
            app.progress_bar.configure(mode=mode)
        if not total:
            app.progress_bar.step(4)
        if total:
            app.var_progress_pct.set(min(100, 100*done/total))
        status = "중단 요청 처리 중" if self.stop.is_set() else phase
        wait = f" · 응답 대기 {idle:.0f}초 (드라이브 또는 처리 지연)" if idle >= 3 else ""
        app.var_status.set(f"{status} · 총 {now-self.started:.1f}초{wait}")
        app.var_device.set("   |   ".join(f"{k} {v:.1f}초" for k,v in times.items()))
        app.var_summary.set("   |   ".join(f"{k} · 파일 {a:,}개 / 폴더 {b:,}개" for k,(a,b) in counts.items())
                            or "저장장치를 확인하고 있습니다.")
        app.var_progress_text.set(f"{phase}  {detail}  ·  누적 읽기 {format_bytes(read)}  {path[-65:]}")

    def finish(self, app):
        with self.lock:
            self.times[self.stage] = self.times.get(self.stage, 0) + time.monotonic() - self.since
        app._session = None
        app.progress_bar.stop()
        app.progress_bar.configure(mode="determinate")
        app.var_progress_pct.set(0)
        app._set_busy(False)
        if self.stop.is_set():
            app._current_plan = app._selection = None
            app.btn_execute.configure(state="disabled")
            app.var_progress_text.set("중단됨 · 실행 가능한 계획 없음")
            app.var_status.set("스캔 중단")
            app.var_summary.set("중단한 비교 결과는 사용하지 않습니다.")


def answer_question(app, data, messagebox):
    session, title, text, options, result, ready = data
    try:
        if app._session is not session or session.stop.is_set():
            result.append(False)
        elif options.get("registration"):
            from .gui import RegistrationDialog
            result.append(RegistrationDialog(app.root, text).result)
        else:
            result.append(messagebox.askyesno(title, text, **options))
    finally:
        ready.set()
