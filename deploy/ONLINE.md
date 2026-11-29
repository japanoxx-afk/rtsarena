# 실시간 접속자 (통합런처 RTS-Arena)

통합런처 상단에 **지금 통합런처를 켜 둔 사람 수**, 게임 아이콘·게임 화면에 **게임별 프리서버 접속자 수**를 보여 준다.
이 사이트(rtsarena-web)가 두 가지를 모아 한 번에 알려 준다.

| 경로 | 하는 일 |
|---|---|
| `POST /api/presence` | 통합런처가 30초마다 보내는 하트비트 `{id(익명 설치 ID), game, playing, version}` → 바로 아래 접속자 JSON 을 돌려줌. 토큰 필요 없음 (저장하지 않는 익명 숫자, IP 하나당 20명까지만 셈). 종료할 때 `{"id", "leave": true}` |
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

새 게임: 서버에 위 JSON 을 주는 주소를 만들고, Portainer 스택 환경변수에 `<KEY>_ONLINE_URL` 한 줄을 더한다.
통합런처 쪽은 게임 모듈의 `server_key` 를 그 키로 맞춘다.

## NAS 반영

1. compose.yaml 의 `*_ONLINE_URL` 과 `extra_hosts` 를 Portainer 의 rtsarena 스택에 반영 (Update the stack).
2. 확인: `https://akansas.synology.me/api/online` → 각 서버 `ok: true`.
   `ok: false` 면 Portainer 로그 또는 VM 에서 `curl http://127.0.0.1:9010/healthz` 처럼 서버를 직접 확인.
