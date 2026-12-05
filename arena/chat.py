"""통합런처 채팅 — 통합런처를 켜 둔 사람끼리 나누는 간단한 대화 + 알림 글.

- 메모리에만 둔다 (최근 KEEP 개). 사이트를 다시 시작하면 비워진다 → 응답의 room 값이 바뀌어 런처가 처음부터 다시 읽는다.
- 글을 쓰려면 접속자(online.Presence)에 있는 익명 설치 ID 여야 한다. 닉네임은 런처가 무작위로 만든 것(계정 아님).
- 알림 글 kind:
    enter  통합런처에서 게임을 멀티(배틀넷)로 실행함 — 런처가 알림 (같은 사람·같은 게임은 ENTER_GAP 초에 한 번)
    room   게임 서버의 방 수가 늘어남 — online.ServerStatus 가 게임 서버 상태 JSON 의 rooms 로 알아냄
- 응답: {"ok": true, "room": "<시작 시각>", "last": N, "messages": [{"n","t","kind","nick","text","game"}],
         "users": [접속 중인 사람들의 닉네임]}   (users 는 web.py 가 online.Presence.nicks() 로 붙인다 — 0.6.0)
"""
from __future__ import annotations

import re
import threading
import time
from collections import deque

KEEP = 200
MAX_TEXT = 200
MAX_NICK = 16
MIN_GAP = 1.0                # 한 사람이 연달아 쓸 수 있는 간격(초)
PER_MINUTE = 15              # 한 사람 1분 글 수
PER_MINUTE_IP = 40           # 한 IP 1분 글 수
ENTER_GAP = 300.0

# 통합런처 게임 ID · 사이트 게임 키 → 이름
GAME_NAMES = {"rhakmu": "라크무", "rakmu": "라크무", "wanggeon": "태조왕건", "wanggun": "태조왕건",
              "cheonmyeong2": "삼국지천명2", "samchun": "삼국지천명2", "iop": "임팩트 오브 파워", "mmyth": "천년의신화"}
_CTRL = re.compile(r"[\x00-\x1f\x7f​-‏ - ﻿]+")


def clean(text, limit: int) -> str:
    return re.sub(r"\s+", " ", _CTRL.sub(" ", str(text or ""))).strip()[:limit]


def game_name(key: str) -> str:
    return GAME_NAMES.get(key, key)


class Chat:
    def __init__(self, keep: int = KEEP):
        self.room = str(int(time.time()))
        self._lock = threading.Lock()
        self._messages: deque = deque(maxlen=keep)
        self._n = 0
        self._by_id: dict[str, list] = {}        # 설치 ID -> 최근 글 시각
        self._by_ip: dict[str, list] = {}
        self._entered: dict[tuple, float] = {}   # (ID, 게임) -> 마지막 접속 알림 시각

    def _add(self, kind, nick, text, game, now):
        self._n += 1
        self._messages.append({"n": self._n, "t": int(now), "kind": kind, "nick": nick, "text": text, "game": game})

    @staticmethod
    def _recent(times: list, now: float) -> list:
        return [t for t in times if now - t < 60]

    def post(self, cid: str, ip: str, nick, text, now: float | None = None) -> str | None:
        """대화 글. 문제가 있으면 오류 문구."""
        now = time.time() if now is None else now
        text, nick = clean(text, MAX_TEXT), clean(nick, MAX_NICK) or "손님"
        if not text:
            return "내용이 없습니다"
        with self._lock:
            mine = self._by_id[cid] = self._recent(self._by_id.get(cid, []), now)
            same_ip = self._by_ip[ip] = self._recent(self._by_ip.get(ip, []), now)
            if mine and now - mine[-1] < MIN_GAP:
                return "너무 빨리 보냈습니다. 잠시 뒤에 다시 보내세요"
            if len(mine) >= PER_MINUTE or len(same_ip) >= PER_MINUTE_IP:
                return "글을 너무 많이 보냈습니다. 잠시 뒤에 다시 보내세요"
            mine.append(now)
            same_ip.append(now)
            self._add("chat", nick, text, "", now)
            if len(self._by_id) > 5000:
                self._by_id = {k: v for k, v in self._by_id.items() if self._recent(v, now)}
                self._by_ip = {k: v for k, v in self._by_ip.items() if self._recent(v, now)}
        return None

    def enter(self, cid: str, nick, game: str, now: float | None = None) -> bool:
        """'○○ 님이 △△ 배틀넷에 접속했습니다'. 같은 사람·같은 게임은 ENTER_GAP 초에 한 번."""
        now = time.time() if now is None else now
        nick = clean(nick, MAX_NICK) or "손님"
        if game not in GAME_NAMES:
            return False
        with self._lock:
            before = self._entered.get((cid, game))
            if before is not None and now - before < ENTER_GAP:
                return False
            self._entered[(cid, game)] = now
            if len(self._entered) > 5000:
                self._entered = {k: t for k, t in self._entered.items() if now - t < ENTER_GAP}
            self._add("enter", nick, f"{nick} 님이 {game_name(game)} 배틀넷에 접속했습니다", game, now)
        return True

    def room_created(self, game: str, rooms: int, now: float | None = None):
        with self._lock:
            self._add("room", "", f"{game_name(game)} 배틀넷에 새 방이 만들어졌습니다 (지금 방 {rooms}개)", game,
                      time.time() if now is None else now)

    @property
    def last(self) -> int:
        return self._n

    def since(self, after=None, limit: int = 100) -> dict:
        """after 번 뒤의 글 (after 가 없거나 지금보다 크면 최근 50개)."""
        with self._lock:
            rows = list(self._messages)
            last = self._n
        try:
            after = int(after)
        except (TypeError, ValueError):
            after = None
        if after is None or after > last or after < 0:
            rows = rows[-50:]
        else:
            rows = [m for m in rows if m["n"] > after][-limit:]
        return {"ok": True, "room": self.room, "last": last, "messages": rows}
