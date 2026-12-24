"""비교용 Android(ADB) 백엔드. USB와 무선 디버깅을 모두 지원한다.

이 백엔드는 읽기만 한다(실행은 adb_sync.py). 해시는 휴대폰에서 sha256sum 으로 계산해
파일을 PC로 가져오지 않는다. 대상 경로 표기는 'adb:/sdcard/폴더'.
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from typing import Iterator, Optional

from .models import BackendCapabilities, DeviceIdentity, EntryKind, FileMetadata
from .storage import FileChangedDuringReadError, ReadOnlyBackendError, StorageBackend

ADB_PREFIX = "adb:"
# 휴대폰의 수정일은 초 단위로 읽으므로 비교 허용오차를 둔다.
ADB_TOLERANCE_NS = 2_000_000_000
_STAT_FORMAT = "%f|%s|%Y|%Z|%n"
_STAT_LINE = re.compile(r"^([0-9a-f]+)\|(\d+)\|(-?\d+)\|(-?\d+)\|(/.*)$")


class AdbError(OSError):
    """adb 실행 또는 휴대폰 명령 실패."""


def is_adb_target(path: str) -> bool:
    return path.strip().lower().startswith(ADB_PREFIX)


def parse_adb_target(path: str) -> str:
    """'adb:/sdcard/DCIM' -> '/sdcard/DCIM'. 공용 저장소 밖은 거부한다."""
    raw = path.strip()[len(ADB_PREFIX):]
    if ".." in raw.split("/") or not raw.startswith("/"):
        raise AdbError(f"휴대폰 경로는 adb:/sdcard/폴더 형식이어야 합니다: {path}")
    clean = posixpath.normpath(raw)
    if not (clean == "/sdcard" or clean.startswith("/sdcard/") or clean.startswith("/storage/")):
        raise AdbError(f"휴대폰의 저장공간(/sdcard 또는 /storage) 안의 폴더를 지정하세요: {path}")
    return clean


PLATFORM_TOOLS_URL = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"


def program_dir() -> str:
    """EXE 가 있는 폴더, 소스로 실행하면 launcher.py 가 있는 폴더."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def has_adb() -> bool:
    try:
        find_adb()
    except AdbError:
        return False
    return True


def download_platform_tools(url: str = PLATFORM_TOOLS_URL) -> str:
    """Google 공식 Platform-Tools 를 프로그램 폴더에 풀고 adb.exe 경로를 돌려준다."""
    folder = program_dir()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, "platform-tools.zip")
            with urllib.request.urlopen(url, timeout=60) as response, open(archive, "wb") as out:
                shutil.copyfileobj(response, out)
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(folder)
    except (OSError, zipfile.BadZipFile) as exc:
        raise AdbError(f"내려받기 실패: {exc}") from exc
    path = os.path.join(folder, "platform-tools", "adb.exe")
    if not os.path.isfile(path):
        raise AdbError("내려받은 파일에 adb.exe 가 없습니다.")
    return path


def find_adb() -> str:
    candidates = [os.environ.get("DISA_ADB")]
    name = "adb.exe" if os.name == "nt" else "adb"
    candidates += [os.path.join(program_dir(), sub, name) for sub in ("platform-tools", "adb")]
    candidates.append(shutil.which("adb"))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise AdbError(
        "adb를 찾을 수 없습니다. '휴대폰 연결' 버튼으로 내려받거나, "
        "프로그램 폴더의 platform-tools 폴더에 adb.exe를 넣으세요."
    )


def run_adb(*args: str, timeout: float = 600.0) -> str:
    try:
        done = subprocess.run(
            [find_adb(), *args],
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"휴대폰 응답 시간 초과: {' '.join(args[:3])}") from exc
    out = done.stdout.decode("utf-8", errors="surrogateescape")
    if done.returncode != 0:
        message = done.stderr.decode("utf-8", errors="replace").strip() or out.strip()
        raise AdbError(f"adb 실패: {message}")
    return out


def list_devices() -> list[tuple[str, str]]:
    """[(연결 이름, 상태)]. 상태는 device / unauthorized / offline."""
    rows = []
    for line in run_adb("devices").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            rows.append((parts[0], parts[1]))
    return rows


def pair(address: str, code: str) -> str:
    """무선 디버깅 페어링 (Android 11 이상, 처음 한 번)."""
    out = run_adb("pair", address.strip(), code.strip(), timeout=60).strip()
    if "Successfully paired" not in out:
        raise AdbError(f"페어링 실패: {out}")
    return out


def connect(address: str) -> str:
    out = run_adb("connect", address.strip(), timeout=60).strip()
    # adb connect 는 실패해도 종료 코드 0 인 경우가 있다.
    if not out.startswith(("connected to", "already connected")):
        raise AdbError(f"연결 실패: {out}")
    return out


def _is_wireless(serial: str) -> bool:
    return ":" in serial or "._adb-tls" in serial


def select_device() -> tuple[str, str]:
    """(연결 이름, 휴대폰 일련번호). 같은 휴대폰이 USB와 무선에 모두 있으면 USB를 쓴다."""
    rows = list_devices()
    ready = sorted((s for s, state in rows if state == "device"), key=_is_wireless)
    if not ready:
        if any(state == "unauthorized" for _, state in rows):
            raise AdbError("휴대폰 화면에서 'USB 디버깅 허용'을 눌러 주세요.")
        raise AdbError("연결된 휴대폰이 없습니다. USB 케이블을 연결하거나 무선 연결을 먼저 하세요.")
    phones: dict[str, str] = {}
    for serial in ready:
        number = run_adb("-s", serial, "shell", "getprop ro.serialno", timeout=30).strip()
        phones.setdefault(number or serial, serial)
    if len(phones) > 1:
        raise AdbError("휴대폰이 여러 대 연결되어 있습니다. 한 대만 남겨 주세요.")
    number, serial = next(iter(phones.items()))
    return serial, number


class AdbBackend(StorageBackend):
    def __init__(self, target: str) -> None:
        self.base = parse_adb_target(target)
        self.root_path = ADB_PREFIX + self.base
        self.serial, self.serial_number = select_device()
        self.scan_progress = None
        self.scan_side = ""
        # 없는 폴더를 빈 폴더로 보지 않도록 미리 확인한다.
        self._shell(f"test -d {shlex.quote(self.base + '/')}")

    def _shell(self, command: str) -> str:
        return run_adb("-s", self.serial, "shell", command)

    def _full(self, rel_path: str) -> str:
        return posixpath.join(self.base, rel_path) if rel_path else self.base

    def identity(self) -> DeviceIdentity:
        return DeviceIdentity(
            root_path=self.root_path,
            device_id=f"adb:{self.serial_number}",
            fs_type="Android",
            identity_certain=bool(self.serial_number),
        )

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(read_only=True, supports_file_id=False, fs_type="Android")

    @staticmethod
    def _parse(line: str, rel_path: str) -> FileMetadata:
        match = _STAT_LINE.match(line)
        if not match:
            raise AdbError(f"휴대폰의 파일 정보를 해석할 수 없습니다: {line!r}")
        mode = int(match.group(1), 16)
        if stat.S_ISLNK(mode):
            kind = EntryKind.REPARSE
        elif stat.S_ISDIR(mode):
            kind = EntryKind.DIR
        elif stat.S_ISREG(mode):
            kind = EntryKind.FILE
        else:
            kind = EntryKind.OTHER
        return FileMetadata(
            rel_path=rel_path,
            kind=kind,
            size=int(match.group(2)) if kind == EntryKind.FILE else 0,
            mtime_ns=int(match.group(3)) * 1_000_000_000,
            ctime_ns=int(match.group(4)) * 1_000_000_000,
        )

    def list(self, rel_dir: str = "") -> Iterator[tuple[str, FileMetadata]]:
        if self.scan_progress:
            self.scan_progress.emit(self.scan_side + " 스캔", rel_dir or ".")
        folder = self._full(rel_dir)
        # 끝의 '/' 는 /sdcard 처럼 시작 경로가 링크여도 안으로 들어가게 한다.
        out = self._shell(
            f"find {shlex.quote(folder + '/')} -mindepth 1 -maxdepth 1 "
            f"-exec stat -c {shlex.quote(_STAT_FORMAT)} {{}} +"
        )
        for line in out.split("\n"):
            line = line.rstrip("\r")
            if not line:
                continue
            match = _STAT_LINE.match(line)
            name = posixpath.basename(match.group(5)) if match else ""
            rel = f"{rel_dir}/{name}" if rel_dir else name
            yield name, self._parse(line, rel)

    def stat(self, rel_path: str) -> FileMetadata:
        out = self._shell(f"stat -c {shlex.quote(_STAT_FORMAT)} {shlex.quote(self._full(rel_path))}")
        return self._parse(out.strip("\r\n"), rel_path)

    def hash(self, rel_path: str) -> tuple[str, FileMetadata]:
        before = self.stat(rel_path)
        if before.kind != EntryKind.FILE:
            raise ValueError(f"일반 파일이 아니므로 해시를 계산할 수 없습니다: {rel_path}")
        if self.scan_progress:
            self.scan_progress.emit(self.scan_side + " SHA-256", rel_path, 0, before.size, force=True)
        digest = self._shell(f"sha256sum {shlex.quote(self._full(rel_path))}").split(" ", 1)[0].lstrip("\\")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise AdbError(f"휴대폰에서 해시를 계산하지 못했습니다: {rel_path}")
        after = self.stat(rel_path)
        if (before.size, before.mtime_ns) != (after.size, after.mtime_ns):
            raise FileChangedDuringReadError(f"해시 계산 중 파일이 변경되었습니다: {rel_path}")
        return digest, after

    def free_space(self) -> Optional[int]:
        try:
            last = self._shell(f"df -k {shlex.quote(self.base + '/')}").strip().splitlines()[-1]
            return int(last.split()[-3]) * 1024
        except (AdbError, ValueError, IndexError):
            return None

    def copy(self, src_rel: str, dst_rel: str) -> None:
        raise ReadOnlyBackendError("비교 백엔드는 읽기 전용입니다.")

    def move(self, src_rel: str, dst_rel: str) -> None:
        raise ReadOnlyBackendError("비교 백엔드는 읽기 전용입니다.")
