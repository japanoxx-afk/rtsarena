"""HQnet 계급 — 로비 서버가 내보내는 ranks.json 을 읽어 플레이어 이름 옆에 계급 배지를 단다.

HQnet 게임(임진록2+ ESL)은 화면의 계급을 그 시즌 종합승점으로 정한다 (이병 … 원수, 20계급).
값은 게임 서버가 계산해 ranks.json 에 적는다 — 사이트는 그대로 옮겨 그리기만 한다 (게임 화면과 어긋나지 않게).

  {"season": 2026, "players": {계정: {"rank": 0~19, "title": "병장", "score": 700, ...}}}

배지는 이 사이트가 직접 그린 글자 배지다 (게임 그림을 쓰지 않는다). 색은 계급 무리로 나눈다.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

# (마지막 계급 번호, CSS 무리 이름, 무리 이름)
TIERS = ((3, "enl", "병"), (8, "nco", "부사관"), (11, "co", "위관"), (14, "fo", "영관"), (18, "gen", "장성"),
         (19, "mar", "원수"))


def tier(rank: int) -> tuple[str, str]:
    for last, css, label in TIERS:
        if rank <= last:
            return css, label
    return TIERS[-1][1], TIERS[-1][2]


class RankFile:
    """ranks.json — 파일이 바뀔 때만 다시 읽는다. 파일이 없거나 깨졌으면 아무 계급도 없다 (배지를 안 단다)."""

    def __init__(self, path: str | os.PathLike | None):
        self.path = Path(path) if path else None
        self._key = None
        self._season = None
        self._players: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            st = self.path.stat()
        except OSError:
            self._key, self._season, self._players = None, None, {}
            return
        key = (st.st_mtime_ns, st.st_size)
        if key == self._key:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            players = {}
            for name, p in (raw.get("players") or {}).items():
                rank = p.get("rank")
                if isinstance(rank, int) and 0 <= rank <= 19 and str(p.get("title") or ""):
                    players[str(name).lower()] = {"rank": rank, "title": str(p["title"]),
                                                  "score": int(p.get("score") or 0)}
            self._season, self._players = raw.get("season"), players
        except (OSError, ValueError, AttributeError, TypeError):
            return                          # 쓰는 도중에 읽었으면 다음에 다시
        self._key = key

    def get(self, name: str) -> dict | None:
        with self._lock:
            self._load()
            p = self._players.get(str(name).lower())
            return dict(p, season=self._season) if p else None
