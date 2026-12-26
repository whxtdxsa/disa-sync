"""Build helper for packaging Disa Sync V3.1 as a Windows EXE via PyInstaller."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = ROOT / "disa_sync.spec"


def check_only() -> int:
    missing: list[str] = []
    if not (ROOT / "launcher.py").is_file():
        missing.append("launcher.py")
    if not SPEC_PATH.is_file():
        missing.append("disa_sync.spec")
    if missing:
        print(f"필수 패키징 파일 누락: {', '.join(missing)}", file=sys.stderr)
        return 1

    has_pyinstaller = importlib.util.find_spec("PyInstaller") is not None
    print(f"Python: {sys.version.split()[0]}")
    print(f"launcher.py: OK")
    print(f"disa_sync.spec: OK")
    print(f"PyInstaller installed: {has_pyinstaller}")
    if not has_pyinstaller:
        print("\nEXE 빌드를 실행하려면 PyInstaller 설치가 필요합니다:")
        print(f"  {sys.executable} -m pip install pyinstaller")
        print(f"  {sys.executable} scripts\\build_exe.py")
        return 2
    return 0


def build() -> int:
    rc = check_only()
    if rc != 0:
        return rc
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--workpath", "packaging-work", "--distpath", "release", str(SPEC_PATH)]
    print("실행:", " ".join(cmd))
    return subprocess.run(cmd, cwd=str(ROOT)).returncode


if __name__ == "__main__":
    if "--check" in sys.argv[1:]:
        raise SystemExit(check_only())
    raise SystemExit(build())
