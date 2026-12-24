"""원본과 대상의 수정일 차이 점검 (읽기 전용: 파일 내용은 읽지 않고 크기·수정일만 봅니다).

사용법: python check_mtime.py "C:\\원본폴더" "Z:\\대상폴더"
"""
import os
import sys


def listing(root):
    out = {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".DisaSync"]
        for name in files:
            path = os.path.join(folder, name)
            st = os.stat(path)
            out[os.path.relpath(path, root)] = (st.st_size, st.st_mtime_ns)
    return out


def main():
    if len(sys.argv) != 3 or not all(os.path.isdir(p) for p in sys.argv[1:]):
        sys.exit(__doc__)
    src, dst = listing(sys.argv[1]), listing(sys.argv[2])
    groups = {}
    for rel in sorted(set(src) & set(dst)):
        if src[rel][0] != dst[rel][0]:
            key = "크기 다름 (내용 안 읽고 '업데이트')"
            diff = None
        else:
            diff = (dst[rel][1] - src[rel][1]) / 1e9
            if diff == 0:
                key = "수정일 같음 (빠른 비교에서 안 읽음)"
            elif abs(diff) <= 2:
                key = "차이 2초 이하 (허용오차 2000000000 으로 해결 가능)"
            elif abs(diff - round(diff / 3600) * 3600) <= 2:
                key = "차이가 시간 단위 (시간대 처리 문제 의심)"
            else:
                key = "차이 큼 (복사할 때 수정일이 보존되지 않음)"
        groups.setdefault(key, []).append((rel, diff))
    print(f"원본 {len(src)}개, 대상 {len(dst)}개, 같은 경로 {len(set(src) & set(dst))}개\n")
    for key, items in groups.items():
        print(f"[{key}] {len(items)}개")
        for rel, diff in items[:3]:
            print(f"    {rel}" + ("" if diff is None else f"  (대상 - 원본 = {diff:+.7f}초)"))


if __name__ == "__main__":
    main()
