# 사용 가이드

백엔드와 프론트엔드가 한 프로세스에서 같이 돈다. 로컬 폴더와 Synology NAS(DSM FileStation)의 JPG를 찾아 평가하고, 브라우저에서 열람한다. 원본 파일은 수정하거나 지우지 않는다.

---

## 사전 준비 (1회)

### 1. 백엔드 의존성

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m pip install --upgrade --force-reinstall torch torchvision --index-url https://download.pytorch.org/whl/cu128
.\.venv\Scripts\python.exe -m pip install git+https://github.com/discus0434/aesthetic-predictor-v2-5.git
```

> Python 3.14 + RTX 40 시리즈 검증 조합. 다른 Python/GPU는 [backend/README.md](https://github.com/hallower/PhotoArchiveEvaluator/blob/main/backend/README.md) 참고.

### 2. DB

따로 할 일이 없다. `start.bat` / `start.sh`가 실행할 때마다 DB를 만들거나 최신 구조로 올린다. uvicorn을 직접 실행한다면 먼저 `backend`에서 `python -m alembic upgrade head`를 실행한다. DB가 구버전이면 서버가 시작하지 않고 이 명령을 안내한다.

### 3. 프론트엔드 빌드

```powershell
cd frontend
npm install
npm run build
```

`frontend/dist`가 생성되면 백엔드가 자동으로 마운트한다.

---

## 일상 사용

### A. 실행

```powershell
.\start.bat              # 프론트 빌드 → DB 갱신 → NAS 로그인 점검 → 서버
.\start.bat --no-build   # 프론트 빌드 생략
.\start.bat --help       # 전체 옵션
```

브라우저에서 http://localhost:8770 접속.
- 최초 1회: 비밀번호 8자 이상 설정 (이 PC에서만 가능)
- 이후: 로그인 → 라이브러리 화면. 같은 네트워크의 다른 기기에서도 접속할 수 있다.

환경 변수는 `backend/.env`에 적어도 된다. 단 `PAE_HOST`와 `PAE_PORT`는 실행 스크립트가 읽으므로 셸에서 지정한다.

| 변수 | 기본값 | 내용 |
|---|---|---|
| `PAE_HOST`, `PAE_PORT` | `0.0.0.0`, `8770` | 바인드 주소·포트 |
| `PAE_AUTO_RESCAN_HOURS` | `24` | 전체 재스캔 간격(시간). 0이면 끔 |
| `PAE_API_DOCS` | `0` | `1`이면 `/docs`를 연다. 로그인 없이 보이므로 개발할 때만 |

### B. 프론트 개발 모드 (HMR)

백엔드는 위와 동일하게 실행하고, 별도 셸에서:

```powershell
cd frontend
npm run dev
```

http://127.0.0.1:5173 으로 접속하면 HMR로 즉시 반영. `/api/*`는 백엔드(8770)로 자동 프록시.

---

## 사진 등록·평가 절차

### CLI 경로 — 로컬 폴더

```powershell
cd backend
# 1) 폴더 스캔 — JPG 식별, photos/photo_paths upsert, 평가 큐에 enqueue
.\.venv\Scripts\python.exe -m scripts.scan_local "C:\path\to\photos"

# 2) 평가 큐 처리 — pending 잡들을 모델에 통과시켜 evaluations 행 생성
.\.venv\Scripts\python.exe -m scripts.process_eval_queue
```

### CLI 경로 — Synology NAS (DSM FileStation)

NAS에서는 (a) 1회 자격증명 설정 → (b) 절대경로로 스캔 → (c) 평가 큐 처리.

```powershell
cd backend

# 1회만: 비밀번호를 OS 키체인에 보관
.\.venv\Scripts\python.exe -c "import keyring; keyring.set_password('PhotoArchiveEvaluator-NAS', 'USERNAME', 'PASSWORD'); print('saved')"

# 1회만: 로그인 검증 + 설정 DB 저장 (2FA 활성 시 OTP prompt)
.\.venv\Scripts\python.exe -m scripts.nas_login --url http://192.168.0.222:5000 --user USERNAME

# 이후 매 회: NAS 폴더 스캔
.\.venv\Scripts\python.exe -m scripts.scan_dsm --folder "/photo/My Pictures-2023"

# 평가 큐 처리 (로컬·NAS 모두 동일 큐, 워커가 nas_id 보고 다운로드 분기)
.\.venv\Scripts\python.exe -m scripts.process_eval_queue
```

> 2FA 사용자는 [DSM 보안 정책 메모](#2fa-주의)를 참조. 헤드리스 API용 **별도 비관리자 사용자**(File Station 권한만)를 만드는 것이 표준이며 권장됩니다.

### 웹 UI 경로

1. 헤더의 **로컬 스캔** 버튼 → 절대경로 입력 → 백그라운드 스캔 시작
2. 또는 **NAS 스캔** 버튼 → DSM 절대경로(예: `/photo/My Pictures-2023`) 입력 → 백그라운드 스캔
   - NAS가 미설정이면 안내 메시지 표시 (CLI `nas_login` 먼저 실행해야 함)
3. 헤더의 **평가 처리** 버튼 → 워커 백그라운드 실행 (큐의 모든 출처 처리)
4. 큐 통계 바가 5초마다 자동 갱신. 평가가 끝나면 **새로고침**으로 라이브러리에 반영

### 2FA 주의

`photo` 같은 일반 사용자 계정에 2FA가 켜져 있으면 헤드리스 동작이 어렵습니다 — DSM이 device_token을 잘 발급하지 않거나 시스템 정책에서 강제될 수 있음.

**권장 패턴**: DSM 제어판에서 별도 비관리자 사용자(예: `photo-api`)를 만들어 사진 폴더에 **읽기 전용** + **File Station 권한만** 부여. 2FA 비활성. 이렇게 하면 OTP 없이 자동 운영 가능하고 권한도 최소화됩니다.

---

## 화면 사용

- **최소 점수**: 0–100점. 기본은 80점 이상 ([POC_REPORT](POC_REPORT) 참조)
- **시맨틱 검색**: 한국어나 영어 문장으로 검색. 카드에는 점수 대신 검색어와의 유사도가 표시된다
- **유사 사진 묶기**: 비슷한 장면을 한 카드로 묶는다. 슬라이더로 느슨하게 조절
- **카드 클릭**: 큰 사진, EXIF, 점수, 경로. 사용자 점수를 매기면 AI 점수 대신 쓴다
- **미평가 N장 / 다시 평가**: NAS나 GPU 문제로 평가되지 않은 사진을 다시 대기열에 넣는다

### 삭제와 제외

사진이나 폴더를 삭제하면 라이브러리 기록만 지우고 원본은 그대로 둔다. 다시 스캔해도 등록되지 않는다. 설정의 **제외된 사진**에서 되돌리면 다시 스캔해 새로 평가한다.

### 자동 재스캔

하루에 한 번 등록된 폴더와 설정의 **자동 재스캔 폴더**를 훑는다. 새 사진은 등록하고, 사라진 사진은 목록에서 숨긴다. NAS가 꺼져 있으면 멈췄다가 다음에 다시 시도한다.

NAS의 IP나 계정이 바뀌면 `nas_login`으로 새 주소를 저장하고 서버를 다시 시작한다. 다음 스캔에서 같은 NAS인지 확인하고 기존 사진 경로를 이어받으므로 원본을 다시 내려받지 않는다.

### 백업

설정의 **DB 백업**에서 바로 실행하거나 자동 간격(매일·매주·30일)을 고른다. 기본은 꺼져 있다. NAS 계정의 홈 폴더 `/home/.photoarchive/backups`에 저장하고, NAS를 쓸 수 없으면 `backend/data/backups`에 저장한다. 위치마다 최근 5개만 남긴다.

복원하려면 서버를 끄고 백업 파일을 `backend/data/photo_archive.sqlite`로 바꿔 넣는다. 같은 폴더에 `photo_archive.sqlite-wal`과 `-shm`이 남아 있으면 함께 치운다.

---

## 데이터 / 로그 위치

| 경로 | 내용 |
|---|---|
| `backend/data/photo_archive.sqlite` | 메인 DB |
| `backend/data/thumbs/` | 썸네일 캐시 (LRU 미적용, 무제한 누적) |
| `backend/data/logs/app.log` | 백엔드 로그 (20MB씩 최근 5개까지 보관) |
| `backend/data/backups/` | NAS에 올리지 못한 DB 백업 |
| `backend/data/session.key` | 세션 서명 키 (재시작해도 세션 유지) |

전부 `.gitignore` 처리. 다른 PC로 옮길 땐 `data/` 폴더만 같이 복사.

---

## 흔한 문제

### `.venv\Scripts\Activate.ps1`가 실행 안 됨
PowerShell ExecutionPolicy 때문. 본 가이드는 venv 활성화 없이 `.venv\Scripts\python.exe`를 직접 호출하므로 문제 없음.

### 8770 포트 충돌
다른 포트로 띄울 때:
```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8771
```
프론트 dev 모드를 쓸 거면 `frontend/vite.config.ts`의 proxy target도 같이 바꿔야 한다.

### 비밀번호를 잊어버림
비밀번호를 알고 있다면 설정의 **로그인 비밀번호**에서 바꾼다. 잊었다면:
```powershell
cd backend
.\.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect('data/photo_archive.sqlite'); c.execute(\"DELETE FROM settings WHERE key='auth.password_hash'\"); c.commit()"
```
이후 다시 접속하면 setup 화면으로 돌아간다.

### 높은 점수가 너무 적음
[POC_REPORT](POC_REPORT)에 캘리브레이션 결정과 정규화 공식 설명. 사용자 라이브러리 분포에 맞춰 조정 가능.

---

전체 로드맵은 [MVP](MVP)에서 단계별로 정리.
