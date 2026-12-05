# 통합런처(RTS-Arena) 에러리포트 — NAS 설정

통합런처에서 게임 실행 중 문제가 생기면 사용자가 **에러리포트 보내기**를 눌러 이 사이트로 보낸다.
리포트는 NAS 의 `game-servers/rtsarena/data/reports/` 에 쌓이고, 관리 화면에서 본다.

## 받는 것

| 항목 | 내용 |
|---|---|
| 주소 | `POST https://akansas.synology.me/api/reports` (NAS 역방향 프록시 → rtsarena-web, JSON, 최대 3MB) |
| 인증 | 기본은 없음 (IP 당 시간 한도·크기·보관 한도로 보호). `ARENA_REPORTS_TOKEN` 을 정하면 `X-Arena-Token` 이 그 값이어야 함 |
| 내용 | 통합런처·라크무 엔진 버전, OS, 사용자 설명, 오류(제목·메시지·traceback), 라크무 진단 리포트(PC 사양·게임 파일 상태·설정 — 비밀번호/토큰은 가림·ddraw.ini·RhakMU.ERR·Launcher.LOG·rkp2p.log), 통합런처 로그 끝부분 |
| 저장 | `data/reports/<YYYY-MM>/<번호>.json.gz` — 번호 예: `20261129-110102-a1b2c3` (사용자 화면에도 표시) |
| 한도 | 최근 2000개·500MB 를 넘으면 오래된 것부터 삭제, 같은 IP 시간당 20개 (환경변수로 조절). 프록시 뒤에서는 X-Forwarded-For 의 실제 IP 기준 |

## NAS 에서 할 일 (한 번)

1. **코드 업데이트** — 내 PC 에서 `.\deploy\Prepare-NasUpload.ps1` 실행 →
   File Station 에서 `game-servers/rtsarena/app/arena` 를 `deploy\upload\rtsarena\app\arena` 로 덮어쓰기
   (`reports.py` 가 새로 생기고 `web.py`·`config.py` 가 바뀐다). `DEPLOYED_VERSION.txt` 도 함께 올린다.
2. **관리 화면 비밀번호** — Portainer → Stacks → `rtsarena` → Editor:
   - 스택 내용을 이 저장소의 `deploy/compose.yaml` 로 바꾼다 (`ARENA_ADMIN_TOKEN` 줄이 추가됨).
   - 아래 Environment variables 에 `ARENA_ADMIN_TOKEN` = 긴 임의 문자열(비밀번호) 추가.
     비워 두면 관리 화면만 꺼지고 리포트는 계속 받는다.
   - **Update the stack** (컨테이너 재시작).
3. **확인** — 브라우저에서 `https://akansas.synology.me/admin/reports` 를 연다.
   로그인 창: 아이디는 아무거나, 비밀번호 = `ARENA_ADMIN_TOKEN`. "아직 받은 리포트가 없습니다" 가 보이면 끝.
   `https://akansas.synology.me/healthz` 는 전과 같이 `{"ok": true ...}`.

포트·공유기·역방향 프록시 설정은 바꿀 것이 없다 (전적 사이트와 같은 경로를 쓴다).
DSM 역방향 프록시가 `X-Forwarded-For` 를 넘기지 않으면 모든 사용자가 한 IP 로 보여 시간당 한도를 함께 쓴다 →
제어판 → 로그인 포털 → 고급 → 역방향 프록시 → 해당 규칙 → 사용자 지정 헤더 → 생성 → `X-Forwarded-For` / `$proxy_add_x_forwarded_for` 추가.

## 리포트 보기

- 목록: `/admin/reports` — 번호, 받은 시각, 게임, 런처 버전, 오류 제목, 사용자 설명, IP
- 상세: 번호를 누르면 오류·진단 리포트·로그가 펼쳐진다. **원본 JSON 받기** 로 파일 저장.
- 사용자가 디스코드에 리포트 번호를 알려 주면 바로 찾을 수 있다.
- **분석 링크** (0.7.0): `/r/<번호>/<열쇠>` — 로그인 없이 리포트를 글(text/plain)로 본다. 열쇠는 리포트마다 따로 만든
  추측할 수 없는 값이고 3일 뒤 막힌다. 런처는 보낸 뒤 창에서 이 링크를 복사해 주고([분석 링크 복사]), 관리 화면 상세에도 보인다
  (열쇠가 없던 옛 리포트는 관리자가 열 때 만든다). Claude 같은 분석 도구에 이 링크를 건네면 관리자 비밀번호 없이 읽는다.
  보낸 PC 의 IP 와 첨부 원본은 빼지만, 진단 글(설치 경로·게임 접속 주소 등)은 그대로라 **링크를 공개된 곳에 올리지 않는다.**

## 주의

- 관리 화면은 `https://akansas.synology.me/admin/reports` (암호화) 로 연다. `http://<IP>:30013` 으로 열면 비밀번호가 암호화 없이 오간다.
  비밀번호는 다른 곳에 쓰지 않는 값으로 하고, 공용 PC 에서는 브라우저 로그인을 저장하지 않는다.
- 리포트에는 사용자 PC 의 설치 경로·윈도우 사용자 이름이 들어갈 수 있다. 외부에 그대로 공유하지 않는다.
- 백업: `data/reports/` 는 지워도 사이트 동작과 무관하다 (전적·리플레이와 별개).

## 환경변수 (선택)

| 이름 | 기본 | 뜻 |
|---|---|---|
| `ARENA_ADMIN_TOKEN` | (없음) | 관리 화면 비밀번호. 없으면 관리 화면 404 |
| `ARENA_REPORTS_MAX_FILES` | 2000 | 보관 개수 |
| `ARENA_REPORTS_MAX_MB` | 500 | 보관 용량(MB) |
| `ARENA_REPORTS_PER_IP_HOUR` | 20 | 같은 IP 시간당 최대 리포트 |

## 통합런처 설치 프로그램 사본 (0.7.1)

`/download/arena/v<버전>/RTS-Arena-Setup.exe` — 옛 통합런처(1.0.31 까지)는 일부 PC 에서 GitHub 내려받기 인증서를 확인하지 못해
자체 업데이트가 `CERTIFICATE_VERIFY_FAILED` 로 멈춘다. 같은 PC 에서 이 사이트는 붙으므로 NAS 가 arena.json 의 최신 설치 프로그램을
10분마다 확인해 GitHub 에서 받아 두고(크기·SHA-256 확인) 같은 파일을 내준다 (`arena/mirror.py`, 이어받기 지원, 최근 3개 보관 = `data/mirror/`).
`/healthz` 의 `mirror` 에 상태. 끄기: `ARENA_MIRROR=0`. 통합런처 arena.json 의 `arena_url` 이 이 주소를 가리키게 하는 것은 런처 저장소에서 한다.
