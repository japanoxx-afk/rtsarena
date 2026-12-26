# 실시간 접속자 (통합런처 RTS-Arena)

통합런처 상단에 **지금 통합런처를 켜 둔 사람 수**, 게임 아이콘·게임 화면에 **게임별 프리서버 접속자 수**를 보여 준다.
이 사이트(rtsarena-web)가 두 가지를 모아 한 번에 알려 준다.

| 경로 | 하는 일 |
|---|---|
| `POST /api/presence` | 통합런처가 30초마다 보내는 하트비트 `{id(익명 설치 ID), game, playing, version, nick(채팅 닉네임 — 0.6.0, `/api/chat` 응답 `users` = 접속자 닉네임 목록)}` → 바로 아래 접속자 JSON 을 돌려줌. 토큰 필요 없음 (저장하지 않는 익명 숫자, IP 하나당 20명까지만 셈). 종료할 때 `{"id", "leave": true}` |
| `GET /api/online` | 접속자 JSON (토큰 없이 읽기 가능) |

```json
{"ok": true, "time": "2026-11-29T15:00:00+09:00",
 "launcher": {"online": 12, "games": {"rhakmu": 7, "wanggeon": 5}, "playing": {"rhakmu": 3}},
 "servers": {"rakmu":   {"online": 9, "in_game": 4, "rooms": 2, "ok": true, "checked": "..."},
             "samchun": {"online": 0, "in_game": null, "rooms": 0, "ok": true, "checked": "..."},
             "wanggun": {"online": null, "ok": false, ...}}}
```

- 통합런처 접속자: 최근 150초(`ARENA_PRESENCE_TTL`) 안에 하트비트를 보낸 설치 수. **메모리에만** 두며 저장하지 않는다.
  IP 하나에서 최대 20명. 이름·계정은 받지 않는다.
- 게임 서버 접속자: `<KEY>_ONLINE_URL` 환경변수의 JSON 을 15초(`ARENA_ONLINE_POLL_SECONDS`)마다 읽는다.
  `online` (없으면 `sessions`/`users`) 숫자를 접속자로 쓴다. 서버가 꺼져 있으면 `online: null` → 통합런처는 '확인 불가'.

## 게임 서버 규약 (새 게임도 같음)

게임 서버가 HTTP 로 JSON `{"online": <로그인한 사람 수>, "rooms": <방 수>}` 를 주면 된다.

| 게임 | 키 | 주소 (compose 기본값) | 비고 |
|---|---|---|---|
| 라크무 | `rakmu` | `http://host.docker.internal:30011/online` | **server 0.9025 이상** (new-rakum PR #37). 그 전 서버는 '확인 불가' |
| 삼국지천명2 | `samchun` | `http://host.docker.internal:4902/healthz` | 이미 지원 |
| 태조왕건 | `wanggun` | `http://host.docker.internal:9010/healthz` | 이미 지원 (`sessions`) |
| 임팩트 오브 파워 | `iop` | `http://host.docker.internal:6308/healthz` | iop 스택(rts-arena-launcher `deploy/iop-live`). **스택에 `IOP_ONLINE_URL` 이 없으면 통합런처에 접속자가 안 보인다** |

새 게임: 서버에 위 JSON 을 주는 주소를 만들고, Portainer 스택 환경변수에 `<KEY>_ONLINE_URL` 한 줄을 더한다.
통합런처 쪽은 게임 모듈의 `server_key` 를 그 키로 맞춘다.

## NAS 반영

1. compose.yaml 의 `*_ONLINE_URL` 과 `extra_hosts` 를 Portainer 의 rtsarena 스택에 반영 (Update the stack).
2. 확인: `https://akansas.synology.me/api/online` → 각 서버 `ok: true`.
   `ok: false` 면 Portainer 로그 또는 VM 에서 `curl http://127.0.0.1:9010/healthz` 처럼 서버를 직접 확인.

## 채팅 (통합런처 상단 `● 접속 중 N명` 을 누르면 열림) — arena 0.3.0

| 경로 | 하는 일 |
|---|---|
| `GET /api/chat?after=N` | N 번 뒤의 글 (`after` 없으면 최근 50개). `{"ok", "room", "last", "messages": [{"n","t","kind","nick","text","game"}]}` |
| `POST /api/chat` | `{id, nick, text, after}` 글 쓰기 / `{id, nick, event: "enter", game, after}` 배틀넷 접속 알림. 응답은 GET 과 같음 |

- 글은 **메모리에만** 최근 200개. 사이트를 다시 시작하면 비워지고 `room` 값이 바뀐다 (런처가 처음부터 다시 읽음).
- 쓰려면 접속자(`/api/presence` 하트비트를 보낸 익명 설치 ID)여야 한다. 닉네임은 런처가 무작위로 만든 것 (계정 아님, 16자까지).
  한 사람 1초에 한 번·1분 15개, 한 IP 1분 40개, 글 200자까지. 제어 문자는 지운다.
- 알림 글: `enter` = 통합런처에서 게임을 멀티로 실행 (같은 사람·같은 게임 5분에 한 번),
  `room` = 게임 서버 상태 JSON 의 `rooms` 가 늘어남 (15초마다 확인 — 게임 서버는 고칠 것 없음).
- `/api/presence`·`/api/online` 응답에 `"chat": {"room", "last"}` 가 들어간다 (런처의 새 글 표시).


## 이용 통계 (0.9.5) — 관리 화면 `/admin/stats`

- 주소: `https://<사이트>/admin/stats` (에러리포트와 같은 관리 비밀번호 `ARENA_ADMIN_TOKEN`). `/admin` 에 두 화면의 링크가 있다.
- 날짜별: 통합런처 접속자(고유 PC 수)·최고 동시접속·게임을 실행한 사람·방 생성·기록된 경기.
  게임별: 런처로 실행한 사람·게임 화면을 본 사람·서버 최고/평균 접속·방 생성·최고 동시 방·기록된 경기·경기한 사람.
- 어디서 오나: 통합런처 하트비트(`/api/presence`), 게임 서버 상태 JSON(15초마다), DB 의 경기 기록. `arena/usage.py` 머리말 참고.
- 저장: `data/usage.json` (400일). 설치 ID 는 해시 앞 12자만, 그것도 그날 하루만 두고 지난 날은 숫자만 남긴다.
- 0.9.5 를 올린 날부터 쌓인다 (그 전 날짜는 경기 기록만). 방 생성은 방 수가 늘어난 만큼의 합이라 추정값이다.
