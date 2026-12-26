"""실시간 접속자 — 통합런처(RTS-Arena)를 켜 둔 사람 수 + 게임별 프리서버 접속자 수.

통합런처 접속자 (Presence)
    통합런처가 POST /api/presence 로 30초마다 '살아 있음'을 알린다 (익명 설치 ID, 보고 있는 게임, 실행 중인 게임,
    채팅 닉네임 — 0.6.0, 채팅 창의 접속자 목록용. /api/chat 응답의 "users").
    최근 TTL 초 안에 알린 ID 수 = 지금 통합런처를 켜 둔 사람. 메모리에만 두고 저장하지 않는다.

게임 서버 접속자 (ServerStatus)
    각 게임 서버의 HTTP 상태(JSON)를 POLL 초마다 읽는다. 게임 서버 규약: JSON 에 접속자 수 'online'
    (태조왕건 더미서버는 'sessions')이 있으면 된다. 새 게임은 <KEY>_ONLINE_URL 환경변수만 더하면 된다.
    라크무 server 0.9025+ /online, 삼국지천명2 compat_server /healthz, 태조왕건 dummyserver /healthz.

응답 (GET /api/online, POST /api/presence 공통):
    {"ok": true, "time": "...", "launcher": {"online": N, "games": {"rhakmu": n, ...}, "playing": {...}},
     "servers": {"rakmu": {"online": n, "in_game": n|null, "rooms": n|null, "ok": true, "checked": "..."}, ...}}
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
import urllib.request

log = logging.getLogger("arena.online")

ID_RE = re.compile(r"[0-9a-f]{16,64}")
GAME_RE = re.compile(r"[a-z0-9_-]{1,32}")
MAX_IDS = 20000              # 메모리 보호
MAX_IDS_PER_IP = 20          # 한 IP 에서 만들 수 있는 접속자 수 (PC방·공유기 뒤 여러 명 고려)
MAX_NICK, MAX_NICKS = 16, 500
_CTRL = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u2028-\u202f\ufeff]+")


def clean_nick(text) -> str:
    return re.sub(r"\s+", " ", _CTRL.sub(" ", str(text or ""))).strip()[:MAX_NICK]


class Presence:
    def __init__(self, ttl: float = 150.0):
        self.ttl = ttl
        self._lock = threading.Lock()
        self._seen: dict[str, dict] = {}         # id -> {t, ip, game, playing}

    def _expire(self, now):
        dead = [k for k, v in self._seen.items() if now - v["t"] > self.ttl]
        for k in dead:
            del self._seen[k]

    def beat(self, body: dict, ip: str, now: float | None = None) -> str | None:
        """하트비트 반영. 문제가 있으면 오류 문구를 돌려준다."""
        now = time.time() if now is None else now
        cid = str(body.get("id", "")).lower()
        if not ID_RE.fullmatch(cid):
            return "잘못된 ID"
        with self._lock:
            self._expire(now)
            if body.get("leave"):
                self._seen.pop(cid, None)
                return None
            if cid not in self._seen:
                if len(self._seen) >= MAX_IDS or sum(1 for v in self._seen.values() if v["ip"] == ip) >= MAX_IDS_PER_IP:
                    return "접속자 수 제한"
            game = str(body.get("game", ""))
            playing = body.get("playing") or []
            self._seen[cid] = {
                "t": now, "ip": ip, "nick": clean_nick(body.get("nick")),
                "game": game if GAME_RE.fullmatch(game) else "",
                "playing": [g for g in playing if isinstance(g, str) and GAME_RE.fullmatch(g)][:8]
                if isinstance(playing, list) else [],
            }
        return None

    def get(self, cid: str) -> dict | None:
        """받아들인 하트비트의 내용 (걸러진 game·playing) — 이용 통계용."""
        with self._lock:
            v = self._seen.get(str(cid).lower())
            return {"game": v["game"], "playing": list(v["playing"])} if v else None

    def has(self, cid: str, now: float | None = None) -> bool:
        """지금 접속자에 있는 설치 ID 인가 (채팅 글쓰기 조건)."""
        now = time.time() if now is None else now
        with self._lock:
            v = self._seen.get(str(cid).lower())
            return bool(v) and now - v["t"] <= self.ttl

    def nicks(self, now: float | None = None, limit: int = MAX_NICKS) -> list:
        """지금 통합런처를 켜 둔 사람들의 채팅 닉네임 (가나다순). 닉네임을 보내지 않는 옛 런처는 '이름 없음' 으로 센다.
        닉네임은 런처가 만든 별명(계정 아님)이고, 설치 ID·IP 는 내보내지 않는다."""
        now = time.time() if now is None else now
        with self._lock:
            self._expire(now)
            rows = [v.get("nick") or "" for v in self._seen.values()]
        named = sorted(n for n in rows if n)
        unnamed = len(rows) - len(named)
        return named[:limit] + ([f"이름 없음 {unnamed}명"] if unnamed else [])

    def counts(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self._lock:
            self._expire(now)
            rows = list(self._seen.values())
        games, playing = {}, {}
        for r in rows:
            if r["game"]:
                games[r["game"]] = games.get(r["game"], 0) + 1
            for g in r["playing"]:
                playing[g] = playing.get(g, 0) + 1
        return {"online": len(rows), "games": games, "playing": playing}


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def parse_status(data: dict) -> dict:
    """게임 서버 상태 JSON → {online, in_game, rooms}. 접속자 수 키: online (또는 sessions / users)."""
    online = next((_num(data.get(k)) for k in ("online", "sessions", "users") if _num(data.get(k)) is not None), None)
    rooms = data.get("rooms")
    return {"online": online, "in_game": _num(data.get("in_game")),
            "rooms": _num(rooms) if not isinstance(rooms, list) else len(rooms)}


class ServerStatus:
    def __init__(self, sources: dict, poll: float = 15.0, timeout: float = 4.0):
        self.sources = {k: u for k, u in sources.items() if u}
        self.poll, self.timeout = poll, timeout
        self._lock = threading.Lock()
        self._state = {k: {"online": None, "in_game": None, "rooms": None, "ok": False, "checked": ""}
                       for k in self.sources}
        self._stop = threading.Event()
        self.on_room = None          # fn(key, rooms) — 방 수가 늘었을 때 (채팅 알림)
        self.on_check = None         # fn(key, 지금 상태, 앞 상태) — 확인할 때마다 (이용 통계)

    def check(self, key: str):
        url = self.sources[key]
        st = {"online": None, "in_game": None, "rooms": None, "ok": False,
              "checked": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RTS-ARENA-online"})
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read(65536).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON 객체가 아님")
            st.update(parse_status(data))
            st["ok"] = st["online"] is not None
        except Exception as e:  # noqa: BLE001 — 서버가 꺼져 있으면 '확인 불가'로 둔다
            if hasattr(e, "code") and hasattr(e, "read"):         # 503 healthz 도 본문에 접속자가 있다
                try:
                    st.update(parse_status(json.loads(e.read(65536).decode("utf-8"))))
                except Exception:  # noqa: BLE001
                    pass
            st["error"] = f"{type(e).__name__}: {e}"[:200]
        with self._lock:
            before = self._state.get(key) or {}
            self._state[key] = st
        if self.on_check:
            try:
                self.on_check(key, st, before)
            except Exception:  # noqa: BLE001
                log.exception("이용 통계 기록 실패")
        # 방이 새로 생김: 앞뒤 확인이 모두 정상이고 방 수가 늘었을 때만 (처음 확인·서버 재시작 직후는 알리지 않음)
        if self.on_room and st["ok"] and before.get("ok") and st["rooms"] is not None \
                and before.get("rooms") is not None and st["rooms"] > before["rooms"]:
            try:
                self.on_room(key, st["rooms"])
            except Exception:  # noqa: BLE001
                log.exception("방 알림 실패")

    def snapshot(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._state.items()}

    def start(self):
        if not self.sources:
            return None

        def loop():
            while True:
                for k in list(self.sources):
                    self.check(k)
                if self._stop.wait(self.poll):
                    return
        t = threading.Thread(target=loop, name="online-poll", daemon=True)
        t.start()
        log.info("게임 서버 접속자 확인: %s", ", ".join(f"{k}={u}" for k, u in self.sources.items()))
        return t

    def stop(self):
        self._stop.set()


def snapshot(presence: Presence, servers: ServerStatus, chat=None) -> dict:
    out = {"ok": True, "time": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
           "launcher": presence.counts(), "servers": servers.snapshot()}
    for v in out["servers"].values():
        v.pop("error", None)
    if chat is not None:
        out["chat"] = {"room": chat.room, "last": chat.last}      # 런처가 새 글이 있는지 아는 용도
    return out
