"""Incremental Android media import. Copy by default, optional verified move."""
import os
import posixpath
import re
import shlex
import sqlite3
import tempfile
import uuid
from datetime import datetime
from pathlib import Path

from . import adb
from .adb_sync import _Phone
from .file_digest import local_digest
from .models import EntryKind, ExclusionConfig
from .safe_fs import guard, safe_makedirs, assert_safe

GROUPS = {
    "사진": "jpg jpeg jpe heic heif avif png webp bmp tif tiff",
    "동영상": "mp4 mov avi mkv webm m4v 3gp 3gpp mts m2ts mpg mpeg wmv",
    "GIF": "gif",
    "RAW": "dng arw cr2 cr3 nef rw2 raf orf",
}
LAYOUTS = ("한 폴더", "연도", "연도 / 월", "원래 폴더")


def _folder_filter(folders, exclusions):
    """Compile once. Overlapping scan roots cannot reintroduce an excluded subtree."""
    names = {".disasync", ".git", "build", "dist", "__pycache__"}
    paths = set()
    for entry in exclusions.normalized_dirs():
        if "/" not in entry:
            names.add(entry)
        else:
            paths.add("/" + entry)
            paths.add("/sdcard/" + entry)
            for root in folders:
                paths.add(posixpath.join(root.casefold(), entry))

    def excluded(path):
        current = posixpath.normpath(path).casefold()
        while current not in ("/", "", "//"):
            if current in paths or posixpath.basename(current) in names:
                return True
            current = posixpath.dirname(current)
        return False
    return excluded


def inventory(folders, groups, cancel, emit, exclusions=ExclusionConfig()):
    allowed = {ext for g in groups for ext in GROUPS[g].split()}
    allowed.difference_update(ext.lstrip(".") for ext in exclusions.normalized_extensions())
    if not allowed:
        return {}
    folders = tuple(adb.parse_adb_target("adb:" + f) for f in folders)
    excluded = _folder_filter(folders, exclusions)
    rows = {}
    device = None
    for folder in folders:
        if excluded(folder):
            continue
        backend = adb.AdbBackend("adb:" + folder)
        if device and device != backend.serial_number:
            raise ValueError("연결된 기기가 변경되었습니다.")
        device = backend.serial_number
        _Phone(backend).refuse_links(backend.base)
        stack = [""]
        while stack:
            rel = stack.pop()
            if cancel.is_set():
                raise InterruptedError("수집 중단")
            emit(f"{len(rows)}개 발견 · {folder}/{rel}")
            for name, meta in backend.list(rel):
                if name in (".", ".."):
                    continue
                if meta.kind == EntryKind.DIR:
                    if not excluded(backend._full(meta.rel_path)):
                        stack.append(meta.rel_path)
                elif meta.kind == EntryKind.FILE and name.lower().split(".")[-1] in allowed and "." in name:
                    rows[backend._full(meta.rel_path)] = (backend, meta)
    return rows


def relative(path, meta, layout):
    if layout == 3:
        return path.lstrip("/")
    date = datetime.fromtimestamp(meta.mtime_ns / 1e9)
    return date.strftime(("", "%Y/", "%Y/%m/")[layout]) + posixpath.basename(path)


def _finish_move(backend, src, meta, digest, verify_output, cancel):
    if (not src.startswith(("/sdcard/", "/storage/")) or backend._full(meta.rel_path) != src
            or posixpath.normpath(src) != src or meta.kind != EntryKind.FILE
            or ".disasync" in src.casefold().split("/") or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError("이동할 원본 경로 또는 검증값 오류")
    if adb.select_device() != (backend.serial, backend.serial_number):
        raise ValueError("휴대폰 연결 변경")
    phone = _Phone(backend)
    phone.refuse_links(src)
    if backend.stat(meta.rel_path) != meta or not verify_output():
        raise ValueError("원본 변경 또는 저장본 검증 실패 · 원본 유지")
    if cancel.is_set():
        return False
    # Recheck content on the device in the same shell as the single-file removal.
    q = shlex.quote(src)
    result = phone.sh(f'[ -f {q} ] && [ ! -L {q} ] && h=$(sha256sum {q}) && '
                      f'[ "${{h%% *}}" = "{digest}" ] && rm {q} && echo moved')
    if result.strip() != "moved":
        raise ValueError("이동 완료 확인 불가 · 저장본 유지")
    return True


def collect(rows, dest, layout, db, cancel, emit, *, move=False):
    if not rows or not dest:
        raise ValueError("수집할 파일과 저장 폴더를 확인하세요.")
    remote = adb.is_adb_target(dest)
    out = adb.AdbBackend(dest) if remote else None
    phone = _Phone(out) if remote else None
    root = out.base if remote else os.path.abspath(dest)
    if not remote:
        if not os.path.isdir(root):
            raise ValueError("기존 PC 폴더를 선택하세요.")
        assert_safe(root, root)
    else:
        if not root.startswith("/sdcard/") or ".disasync" in root.lower().split("/"):
            raise ValueError("휴대폰의 일반 하위 폴더를 선택하세요.")
        phone.refuse_links(root)
        if any(root == b.base or root.startswith(b.base + "/") or b.base.startswith(root + "/")
               for b, _ in rows.values()):
            raise ValueError("수집 폴더와 출력 폴더는 겹칠 수 없습니다.")
    def fingerprint(rel):
        if remote:
            path = out._full(rel)
            phone.refuse_links(path)
            if not phone.exists(path):
                return None
            m = out.stat(rel)
            return str((m.size, m.mtime_ns, m.ctime_ns))
        path = os.path.join(root, rel)
        assert_safe(root, path)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        return str((st.st_size, st.st_mtime_ns, st.st_ino))

    def output_hash(rel):
        return out.hash(rel)[0] if remote else local_digest(os.path.join(root, rel))

    serial = next(iter(rows.values()))[0].serial_number
    if adb.select_device()[1] != serial or (out and out.serial_number != serial):
        raise ValueError("미리보기 이후 휴대폰이 변경되었습니다.")
    key = repr((serial, dest if remote else root, layout))
    count = skipped = moved = 0
    failures = []
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS imports(k,src,stamp,digest,rel,fp, PRIMARY KEY(k,src))")
        known = {}
        by_hash = {}
        for src, stamp, digest, rel, fp in conn.execute(
                "SELECT src,stamp,digest,rel,fp FROM imports WHERE k=?", (key,)):
            known[src] = (stamp, digest, rel, fp)
            by_hash[digest] = (rel, fp)
        for index, (src, (backend, meta)) in enumerate(rows.items(), 1):
            if cancel.is_set():
                break
            emit(f"{index}/{len(rows)} · {src}")
            try:
                created = False
                stamp = str((meta.size, meta.mtime_ns, meta.ctime_ns))
                old = known.get(src)
                if old and old[0] == stamp and fingerprint(old[2]) == old[3]:
                    skipped += 1
                    continue
                _Phone(backend).refuse_links(src)
                digest, fresh = backend.hash(meta.rel_path)
                if fresh != meta:
                    raise ValueError("미리보기 후 변경됨")
                duplicate = by_hash.get(digest)
                if duplicate and fingerprint(duplicate[0]) == duplicate[1]:
                    rel = duplicate[0]
                    skipped += 1
                else:
                    base = relative(src, meta, layout)
                    if any(not part or part in (".", "..") or os.path.isreserved(part)
                           or re.search(r'[\\:*?"<>|\x00-\x1f]', part) for part in base.split("/")):
                        raise ValueError("저장할 수 없는 파일명")
                    stem, ext = posixpath.splitext(base)
                    rel, n = base, 1
                    while fingerprint(rel) is not None:
                        if output_hash(rel) == digest:
                            skipped += 1
                            break
                        rel = f"{stem} ({n}){ext}"
                        n += 1
                    else:
                        if remote:
                            final = out._full(rel)
                            tmp = root + "/.collect-" + uuid.uuid4().hex
                            q = shlex.quote
                            try:
                                phone.sh(f"cp -pn {q(src)} {q(tmp)}")
                                if phone.sha256(tmp) != digest:
                                    raise ValueError("복사 검증 실패")
                                phone.move(tmp, final)
                            finally:
                                if phone.exists(tmp):
                                    phone.sh(f"rm -f {q(tmp)}")
                        else:
                            final = os.path.join(root, rel)
                            parent = os.path.dirname(final)
                            safe_makedirs(root, parent)
                            with guard((root, final)), tempfile.TemporaryDirectory(dir=parent) as folder:
                                tmp = os.path.join(folder, "import.tmp")
                                adb.run_adb("-s", backend.serial, "pull", src, tmp, timeout=7200)
                                if local_digest(tmp) != digest:
                                    raise ValueError("전송 검증 실패")
                                os.utime(tmp, ns=(meta.mtime_ns, meta.mtime_ns))
                                if os.name == "nt":
                                    os.rename(tmp, final)
                                else:
                                    os.link(tmp, final)
                        count += 1
                        created = True
                fp = fingerprint(rel)
                if fp is None:
                    raise ValueError("저장 파일을 찾을 수 없습니다.")
                by_hash[digest] = (rel, fp)
                conn.execute("INSERT OR REPLACE INTO imports VALUES(?,?,?,?,?,?)",
                             (key, src, stamp, digest, rel, fp))
                conn.commit()
                if move and created and not cancel.is_set():
                    def verified():
                        return fingerprint(rel) == fp and output_hash(rel) == digest and fingerprint(rel) == fp
                    if remote:
                        moved += _finish_move(backend, src, meta, digest, verified, cancel)
                    else:
                        with guard((root, final)):
                            with open(final, "rb+") as saved:
                                os.fsync(saved.fileno())
                                moved += _finish_move(backend, src, meta, digest, verified, cancel)
            except (OSError, ValueError, RuntimeError) as exc:
                failures.append(f"{src} · {exc}")
    finally:
        conn.close()
    summary = f"이동 {moved}개 · 복사만 완료/이동 미확인 {count-moved}개" if move else f"복사 {count}개"
    return ("중단 · " if cancel.is_set() else "") + summary + f" · 중복/기존 {skipped}개 · 실패 {len(failures)}개\n" + "\n".join(failures[:6])

