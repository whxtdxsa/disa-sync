"""Durable transfer intents for interrupted Android uploads."""
import json
import os
import posixpath
import re
import shlex
from pathlib import Path


def begin(directory, backend, job, index, rel, update, digest):
    path = Path(directory) / f"{job}-{index:06d}.pending"
    with path.open("x", encoding="utf8") as stream:
        json.dump([backend.serial_number, backend.base, job, index, rel, update, digest], stream)
        stream.flush()
        os.fsync(stream.fileno())
    return path


def inspect_pending(directory, backend):
    for path in Path(directory).glob("*.pending"):
        serial, base, job, index, rel, update, digest = json.loads(path.read_text(encoding="utf8"))
        if serial != backend.serial_number or base != backend.base:
            continue
        if (not re.fullmatch(r"v01-[0-9a-f]{12}", job) or type(index) is not int or index < 0
                or not all(p not in ("", ".", "..") for p in rel.split("/"))
                or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError("잘못된 휴대폰 작업 기록입니다.")
        yield path, job, index, rel, update, digest


def repair(phone, pending):
    from .adb_sync import management_root
    base = phone.backend.base
    for path, job, index, rel, update, digest in pending:
        root = f"{management_root(base)}/{job}"
        temp = f"{root}/temp/{index:06d}.tmp"
        archive = f"{root}/archive/{rel}"
        dst = posixpath.join(base, rel)
        for candidate in (temp, archive, dst):
            phone.refuse_links(candidate)
        if update and phone.exists(archive):
            if not phone.exists(dst):
                phone.move(archive, dst)
            elif phone.sha256(dst) != digest:
                raise RuntimeError(f"대상과 보관본을 모두 유지합니다. 직접 확인하세요. {dst} · {archive}")
        if phone.exists(temp):
            q = shlex.quote(temp)
            phone.sh(f"test -f {q} && rm -f {q}")
        path.unlink()

