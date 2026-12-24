# Disa Sync (V2.0)

Windows PC 기준 원본을 외장 드라이브(및 추후 V1.1 Android 저장장치)에 안전하게 단방향 동기화하기 위한 **Disa Sync V2.0** 구현입니다.  
(V0.1 읽기 전용 스캔/비교/캐시 + V0.2 실행·저널·복구·등록 + V1.0 `tkinter` GUI + V2.0 다중 대상 관리·이력 관리·EXE 패키징 설정)

> - 원본 폴더는 읽기 전용으로만 취급하며 수정·이동·삭제하지 않습니다.  
> - `scan` / `plan` 명령은 대상 폴더에도 아무 것도 쓰지 않습니다.  
> - `execute` 및 GUI 실행은 **등록된 대상 + 명시적으로 승인된 계획(`plan_digest` 검증 통과)**만 수행하며, 사용자 파일을 영구 삭제하지 않습니다.

## 모듈 구조

```text
launcher.py           # EXE 진입점 (인자 없으면 GUI 실행, 인자 있으면 CLI 실행)
disa_sync.spec        # PyInstaller 패키징 설정 (DisaSync.exe)
disa_sync/
├── __init__.py       # 패키지 버전 (2.0.0)
├── __main__.py       # python -m disa_sync 진입점
├── models.py         # 데이터 모델 및 열거형 (상태, 비교 모드, 스캔/계획/타이밍)
├── fs_info.py        # Win32 볼륨 UUID·시리얼·파일시스템 감지 및 수정일 허용오차
├── path_safety.py    # 경로 중첩/탈출/예약어/긴 경로/관리영역 충돌 및 NFC·NFD/대소문자 충돌 검출
├── storage.py        # StorageBackend ABC 및 읽기 전용 LocalBackend (os.scandir, 청크 SHA-256)
├── cache.py          # 외부 SQLite 해시 캐시 (WAL, 배치 커밋, device_id+root_key 분리)
├── scanner.py        # 읽기 전용 재귀 스캐너 (빈 폴더, 제외 패턴, 재분석 지점, 오류 분리)
├── comparator.py     # fast/accurate 비교, 크기 그룹 기반 유일 MOVE 제안, 중복 해시 보호
├── planner.py        # 계획 생성, 빈 원본 차단, 대량 변경(50%) 경고, 단계별 시간 집계
├── report.py         # CLI 텍스트 보고서, AI 요약(최대 5건 샘플), 외부 JSON 내보내기
├── registry.py       # 대상 초기 등록(target.json), 동일 볼륨 관리 영역, 장치 식별 검증, 배타 잠금
├── approval.py       # 승인 계획 직렬화 및 무결성 해시(plan_digest), 변경 탐지
├── journal.py        # 외부 SQLite 내구성 저널 (WAL + synchronous=FULL) 및 복구 매니페스트
├── executor.py       # 스트리밍 해시·fsync 재읽기 검증·비덮어쓰기 이동·아카이브 격리/복원·중단/장애 주입
├── recovery.py       # 미완료 저널과 디스크 상태 대조 복구 (점검/적용, 모순 시 자동 변경 차단)
├── profiles.py       # 외부 profiles.json 프로필 저장소 (원자적 저장, CRUD, 경로 안전 검사)
├── targets.py        # 외부 targets.json 다중 대상 카탈로그 및 실시간 연결/장치 일치 점검
├── history.py        # SQLite 저널 기반 작업 이력 조회 및 보호 경로 검사 JSON 내보내기
├── gui_logic.py      # 선택 토글 상태 관리, 아카이브 목록 조회, 속도/ETA(추정치) 포맷터
├── gui.py            # tkinter GUI (동기화 / 복구 점검·적용 / 아카이브 복원 / 대상 관리 / 작업 이력)
└── cli.py            # argparse CLI (gui, scan, plan, register, approve, execute, recover, restore, targets, history)
scripts/
├── benchmark_v01.py  # 임시 데이터 기반 V0.1 단계별 성능 측정 스크립트
└── build_exe.py      # PyInstaller 확인 및 EXE 빌드 스크립트
tests/
├── test_v01.py       # V0.1 단위 테스트 (16건)
├── test_v02.py       # V0.2 실행/등록/잠금/장애 주입 복구 테스트 (10건)
├── test_v10.py       # V1.0 프로필/UI 로직/tkinter 스모크/통합 테스트 (4건)
└── test_v20.py       # V2.0 다중 대상/이력/패키징/5탭 GUI 스모크 테스트 (4건)
```

## 요구 사항

- Python 3.9+ (표준 라이브러리 + `tkinter`)
- EXE 패키징 시: `pyinstaller` (별도 설치 필요)

## 실행 방법

```powershell
# GUI 실행 (5탭: 동기화 / 복구 점검·적용 / 아카이브 복원 / 대상 관리 / 작업 이력)
python -m disa_sync gui

# 다중 대상 관리
python -m disa_sync targets add --target "Z:\path\to\dst" --label "외장SSD-1"
python -m disa_sync targets list
python -m disa_sync targets remove --target-id "<target-id>"

# 작업 이력 조회 및 외부 JSON 내보내기
python -m disa_sync history list --target-id "<target-id>" --json-out "C:\temp\history.json"
python -m disa_sync history show --job-id "<job-id>"

# EXE 빌드 사전 확인 / 실제 빌드 (PyInstaller 설치 후)
python scripts\build_exe.py --check
python -m pip install pyinstaller
python scripts\build_exe.py
```

## 테스트

```powershell
python -m unittest discover -s tests -v
python scripts\benchmark_v01.py
```

## 검증 현황 및 한계

- **검증 환경**: Windows Python 3.14.11 (`tkinter` 9.0)
- **테스트 결과**: 총 34건 — **33건 통과 (`ok`), 1건 건너뜀 (`skip`: 심볼릭 링크 생성 권한 없음)** (`2.810s`)
- **EXE 빌드 상태**: Windows Python 3.14.11 + `PyInstaller 6.22.3`로 [DisaSync.exe](file:///c:/Disa/200_Engineering/300_연구/Agent/dist/DisaSync.exe) (`13,823,279 B`, ~13.2 MiB) 빌드 완료. 임시 폴더 기준 `plan` → `register` → `approve` → `execute` → `recover` 및 무인자 GUI 기동(2.5초 유지) 스모크 테스트 통과. 참고: `disa_sync.spec`은 `console=False`(GUI 창 모드)이므로 콘솔 출력이 필요한 CLI 전용 빌드가 필요하면 `console=True`로 변경하세요.
- **OS 파일 캐시 우회 미적용 안내**: 복사 후 `flush/fsync` 및 임시 파일 재읽기 SHA-256 검증을 수행하지만, OS 페이지 캐시를 우회(`FILE_FLAG_NO_BUFFERING`)하지 않으므로 물리 매체에서의 직접 재읽기는 보장하지 않습니다.
- **미구현 단계**: **V1.1 (`AndroidBackend` ADB)**는 명세 원칙상 실제 Galaxy S24 USB 연결 및 `adb` 실기기 검증 환경이 준비되면 진행합니다.

## 안전성 보완과 복구 범위

- 링크·정션 검사는 원본 루트, 대상 루트, 관리 폴더와 그 하위에 적용합니다. 루트보다 상위 경로는 검사하지 않습니다.
- Windows에서는 파일 작업 중 상위 디렉터리를 삭제 공유 없이 열어 교체를 막습니다. 빈 디렉터리를 그 자리에서 정션으로 바꾸는 경우처럼 모든 경쟁 조건을 배제하지는 못합니다.
- 자동 복구(`recover`)는 PC의 SQLite 저널이 있어야 합니다. 저널이 유실되면 자동 복구를 지원하지 않습니다.
- 대상 볼륨의 `logs/job-<ID>/item-*.json`과 `logs/manifest-<ID>.json`은 수동 확인용입니다. 항목 기록은 이동 직전 의도(INTENT)와 완료 시점에 갱신되며, 실제 파일 상태와 대조해야 합니다. 원본이던 대상 파일은 `archive/<ID>/`에서 찾을 수 있습니다.

## 휴대폰 비교·동기화 (ADB)

대상 저장소에 `adb:/sdcard/폴더` 를 적거나 "휴대폰 연결"로 고릅니다. 비교 후 "실행 승인 및 시작"으로 동기화합니다(GUI만 지원).

- 새 파일은 `.DisaSync/<작업ID>/temp` 에 올리고 휴대폰의 SHA-256 이 PC와 같을 때만 제자리에 놓습니다.
- 덮어쓰기·삭제는 하지 않습니다. 이전 파일은 `/sdcard/.DisaSync/<작업ID>/archive/` 에 남습니다. 복원은 휴대폰 파일 앱에서 직접 옮깁니다(숨김 파일 표시 필요).
- 작업 기록은 PC의 `DisaSync/phone_logs/` 에 남습니다. 작업 이력 탭·자동 복구는 지원하지 않습니다. 중단되면 다시 비교해 실행하세요.

1. "휴대폰 연결" 버튼을 누르면 `adb`가 없을 때 Google 공식 Platform-Tools를 프로그램 폴더에 내려받습니다(직접 `platform-tools/` 에 넣어도 됩니다).
2. 휴대폰에서 개발자 옵션 → USB 디버깅(무선은 "무선 디버깅", Android 11 이상)을 켭니다.
3. GUI의 "휴대폰 연결" 버튼 또는 `python launcher.py phone pair/connect/devices`.

비교 방식은 "빠른"을 권장합니다. 실제 기기 검증 전입니다.

## 사진·영상은 크기만 비교 (`--media-by-size`, 기본 꺼짐)

같은 경로의 사진·영상은 크기가 같으면 내용과 수정일을 보지 않고 동일 처리합니다. 다르다고 이미 확인됐거나 업로드가 끝나지 않은 파일은 제외합니다. 크기를 바꾸지 않는 편집은 찾지 못합니다. 정밀 비교에는 적용되지 않습니다.

## 원격 드라이브 속도 개선

- **동기화 기록**: 내용이 같다고 확인된 파일(비교에서 SHA-256 일치, 또는 실행에서 COPY/UPDATE/MOVE 완료)의 원본·대상 크기와 수정일을 PC 캐시 DB에 저장합니다. 양쪽이 그대로면 대상을 다시 읽지 않습니다(`sync_record`). 크기와 수정일을 그대로 둔 채 내용만 바뀐 파일은 빠른 비교에서 찾지 못하므로, 가끔 정밀 비교를 하세요.
- **캐시 저장 수정**: 조회와 같은 스캔 메타데이터로 해시를 저장합니다.
- **이동 찾기** (`--move-detection smart|full|off`): `smart`는 이름·크기·수정일이 같은 유일한 쌍은 읽지 않고 이동을 제안하고(실행 직전 재해시), 그 밖에는 이름이나 수정일이 같거나 대상 해시를 이미 아는 후보만 읽습니다. 이름과 수정일이 모두 다르고 기록도 없는 파일은 이동으로 찾지 않고 COPY+ARCHIVE로 표시합니다. 정밀 비교의 `smart`는 `full`과 같습니다.
- **동시 처리** (`--workers`, 기본 4): 파일 읽기와 폴더 목록 조회를 동시에 요청합니다. 외장 HDD는 1을 권장합니다.
- GUI 요약에 단계별 시간, 읽은 파일 수와 용량, 재사용 건수를 표시합니다.

### 비교 방식 (GUI에서 택1)

| 방식 | CLI | 이동 찾기 선택지 |
|---|---|---|
| 원격 | `--remote` | 켬 / 끔 |
| 빠른 | `--mode fast` | 빠르게 / 내용 전부 읽기 / 끔 |
| 정밀 | `--mode accurate` | 켬 / 끔 |

`--remote`와 `--mode accurate`는 함께 쓸 수 없습니다.

### 원격 비교 (`--remote`)

빠른 비교에서 **대상 파일 내용을 읽지 않습니다.** 크기가 다르면 올리고, 크기가 같으면 PC 파일과 지난 기록을 비교합니다.

- 기록이 없는 첫 비교에서 크기가 같으면 같다고 간주합니다. 단, PC 파일이 대상보다 2초 넘게 최근에 수정됐으면 올립니다.
- 이후에는 PC 파일이 바뀐 것을 해시로 찾습니다. 업로드가 실패·중단된 항목은 다시 올립니다.
- **한계:** PC를 거치지 않고 대상에서 직접 고친 파일이 크기가 같으면 찾지 못합니다. 첫 비교 전에 이미 내용이 달랐던 파일도 마찬가지입니다. 정밀 비교로 확인하면 기록도 함께 바로잡힙니다.
- 실행 단계의 업로드 검증 재읽기와 MOVE 직전 재해시는 그대로 수행합니다(대상을 내려받음).

## 원격 드라이브 비교 진단 패치

GUI 비교 중 현재 단계, 경로, 해시 파일별 진행률, 읽기 속도, 누적 해시 읽기량 및 경과 시간을 표시합니다. 진행률은 전체 작업 비율이 아니라 현재 파일 또는 비교 단계의 비율입니다. 중단은 다음 읽기/검사 경계에서 처리되며 OS의 네트워크 I/O가 막혀 있으면 즉시 중단되지 않을 수 있습니다. 비교 정책, 캐시 유효성, 전송 검증 및 실행 엔진은 변경하지 않았습니다. Windows/ipDISK 실측은 필요합니다.

압축 해제 후 `python launcher.py`로 GUI 실행. 기존 EXE 대신 새 소스를 실행하거나 `python scripts/build_exe.py`로 재빌드하세요.
