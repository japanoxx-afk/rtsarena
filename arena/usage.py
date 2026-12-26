"""이용 통계 — 하루에 몇 명이 통합런처를 켰고, 어떤 게임을 했고, 게임 서버에 몇 명이 붙었고, 방이 몇 번 만들어졌는지.

관리 화면 /admin/stats 가 보여 준다 (web.page_usage). 0.9.5 부터 쌓인다 — 그 전 날짜는 경기 기록(DB)만 있다.

어디서 오는 숫자인가
    통합런처   online.Presence 가 받은 하트비트 (POST /api/presence): 익명 설치 ID · 보고 있는 게임 · 실행 중인 게임.
               하루의 '고유 접속자' = 그날 하트비트를 보낸 설치 ID 수. ID 는 그대로 두지 않고 해시 앞 12자만 세는 데 쓴다.
    게임 서버  online.ServerStatus 가 15초마다 읽는 상태 JSON (online · rooms · in_game).
               '방 생성' = 방 수가 늘어난 만큼의 합 (채팅의 '방이 열렸습니다' 알림과 같은 기준). 확인 사이에 열렸다 닫힌 방,
               같은 순간에 하나 닫히고 하나 열린 방은 못 센다 → 추정값.
    경기       DB 의 matches (web 쪽에서 날짜별로 센다 — 이 모듈 밖).

저장: data/usage.json. 오늘 것은 ID 해시 집합째로(다시 시작해도 이어 세게), 지난 날은 숫자만 남긴다. KEEP_DAYS 일.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("arena.usage")

KEEP_DAYS = 400
SAVE_EVERY = 60.0
MAX_GAMES = 40               # 하루에 기록하는 게임 키 수 (꾸민 하트비트로 파일이 커지지 않게)
MAX_IDS_PER_DAY = 50000

# 통합런처 게임 ID → 사이트 게임 키 (게임 서버·경기 기록과 같은 줄에 보이게)
LAUNCHER_KEYS = {"rhakmu": "rakmu", "wanggeon": "wanggun", "cheonmyeong2": "samchun"}


def site_key(game: str) -> str:
    return LAUNCHER_KEYS.get(game, game)      # "*" = 어느 게임이든 실행한 사람


def _hash(cid: str) -> str:
    return hashlib.sha256(cid.encode("utf-8")).hexdigest()[:12]


def _today(now: float | None = None) -> str:
    return dt.datetime.fromtimestamp(time.time() if now is None else now).strftime("%Y-%m-%d")


def _blank_day() -> dict:
    return {"ids": set(), "peak": 0, "view": {}, "play": {}, "servers": {}}


def _blank_server() -> dict:
    return {"peak": 0, "sum": 0, "n": 0, "rooms_peak": 0, "rooms_made": 0, "in_game_peak": 0, "down": 0}


def _count(v) -> int:
    return len(v) if isinstance(v, (set, list)) else int(v or 0)


class Usage:
    def __init__(self, path: Path | None, keep_days: int = KEEP_DAYS):
        self.path = Path(path) if path else None
        self.keep_days = keep_days
        self._lock = threading.Lock()
        self._days: dict[str, dict] = {}
        self._dirty = False
        self._saved = 0.0
        self.started = _today()
        self._load()

    # ------------------------------------------------------------ 저장
    def _load(self):
        if not self.path or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.started = str(data.get("started") or self.started)[:10]
            today = _today()
            for day, d in (data.get("days") or {}).items():
                if not isinstance(d, dict):
                    continue
                live = day == today                       # 오늘 것만 집합으로 되살린다
                out = _blank_day()
                out["ids"] = set(d.get("ids") or []) if live and isinstance(d.get("ids"), list) else _count(d.get("ids"))
                out["peak"] = int(d.get("peak") or 0)
                for kind in ("view", "play"):
                    for g, v in (d.get(kind) or {}).items():
                        out[kind][g] = set(v) if live and isinstance(v, list) else _count(v)
                for k, s in (d.get("servers") or {}).items():
                    if isinstance(s, dict):
                        out["servers"][k] = {**_blank_server(), **{n: int(s.get(n) or 0) for n in _blank_server()}}
                self._days[day] = out
        except (OSError, ValueError, TypeError) as exc:
            log.warning("이용 통계를 읽지 못함 (%s): 새로 센다", exc)
            self._days = {}

    def _dump(self, today: str) -> dict:

        def pack(day, v):
            if isinstance(v, set):
                return sorted(v) if day == today else len(v)
            return v
        days = {}
        for day, d in self._days.items():
            days[day] = {"ids": pack(day, d["ids"]), "peak": d["peak"],
                         "view": {g: pack(day, v) for g, v in d["view"].items()},
                         "play": {g: pack(day, v) for g, v in d["play"].items()},
                         "servers": d["servers"]}
        return {"version": 1, "started": self.started, "days": days}

    def save(self, force: bool = False, now: float | None = None):
        if not self.path:
            return
        now = time.time() if now is None else now
        with self._lock:
            if not self._dirty or (not force and now - self._saved < SAVE_EVERY):
                return
            self._trim(_today(now))
            body = json.dumps(self._dump(_today(now)), ensure_ascii=False, separators=(",", ":"))
            self._dirty, self._saved = False, now
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("이용 통계를 저장하지 못함: %s", exc)

    def _trim(self, today: str):
        for day, d in self._days.items():                 # 지난 날의 집합은 숫자로 줄인다
            if day != today:
                if isinstance(d["ids"], set):
                    d["ids"] = len(d["ids"])
                for kind in ("view", "play"):
                    d[kind] = {g: _count(v) for g, v in d[kind].items()}
        for day in sorted(self._days)[:-self.keep_days]:
            del self._days[day]

    def _day(self, now: float | None) -> dict:
        return self._days.setdefault(_today(now), _blank_day())

    # ------------------------------------------------------------ 받기
    def beat(self, cid: str, game: str, playing, concurrent: int, now: float | None = None):
        """통합런처 하트비트 하나 (Presence.beat 가 받아들인 것만)."""
        h = _hash(str(cid).lower())
        with self._lock:
            d = self._day(now)
            if not isinstance(d["ids"], set):             # 지난 날로 접힌 뒤 같은 날짜가 다시 온 드문 경우
                return
            if len(d["ids"]) < MAX_IDS_PER_DAY:
                d["ids"].add(h)
            d["peak"] = max(d["peak"], int(concurrent or 0))
            playing = [g for g in (playing or []) if isinstance(g, str)]
            for kind, names in (("view", [game] if game else []), ("play", playing + (["*"] if playing else []))):
                for g in names:
                    g = site_key(g)
                    if g not in d[kind] and len(d[kind]) >= MAX_GAMES:
                        continue
                    s = d[kind].setdefault(g, set())
                    if isinstance(s, set) and len(s) < MAX_IDS_PER_DAY:
                        s.add(h)
            self._dirty = True
        self.save(now=now)

    def server(self, key: str, st: dict, before: dict | None, now: float | None = None):
        """게임 서버 상태 확인 하나 (ServerStatus.check)."""
        before = before or {}
        with self._lock:
            d = self._day(now)
            s = d["servers"].setdefault(key, _blank_server())
            if not st.get("ok"):
                s["down"] += 1
            else:
                n = int(st.get("online") or 0)
                s["peak"] = max(s["peak"], n)
                s["sum"] += n
                s["n"] += 1
                if st.get("in_game") is not None:
                    s["in_game_peak"] = max(s["in_game_peak"], int(st["in_game"]))
                if st.get("rooms") is not None:
                    rooms = int(st["rooms"])
                    s["rooms_peak"] = max(s["rooms_peak"], rooms)
                    if before.get("ok") and before.get("rooms") is not None and rooms > before["rooms"]:
                        s["rooms_made"] += rooms - int(before["rooms"])
            self._dirty = True
        self.save(now=now)

    # ------------------------------------------------------------ 보여 주기
    def days(self, limit: int = 30, now: float | None = None) -> list:
        """최근 limit 일 (오늘부터 거꾸로, 기록이 없는 날도 빈 줄로):
        [{"day", "launcher": n, "peak": n, "players": n, "view": {game: n}, "play": {game: n},
          "servers": {key: {"peak", "avg", "rooms_made", "rooms_peak", "in_game_peak", "down", "n"}}}]"""
        base = dt.datetime.fromtimestamp(time.time() if now is None else now).date()
        out = []
        with self._lock:
            for i in range(max(1, limit)):
                day = (base - dt.timedelta(days=i)).isoformat()
                d = self._days.get(day)
                if not d:
                    out.append({"day": day, "launcher": 0, "peak": 0, "view": {}, "play": {}, "servers": {},
                                "counted": day >= self.started})
                    continue
                servers = {}
                for k, s in d["servers"].items():
                    servers[k] = {**s, "avg": round(s["sum"] / s["n"], 1) if s["n"] else 0.0}
                out.append({"day": day, "launcher": _count(d["ids"]), "peak": d["peak"],
                            "view": {g: _count(v) for g, v in d["view"].items()},
                            "play": {g: _count(v) for g, v in d["play"].items()},
                            "servers": servers, "counted": True})
        return out
