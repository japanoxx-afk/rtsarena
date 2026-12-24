"""게임(타이틀) 목록. 상단 드롭박스가 이 순서대로 보여 준다.

새 RTS 를 붙일 때: 이 폴더에 <key>.py (rakmu.py 와 같은 함수들) 를 만들고 GAMES 에 등록, ready=True.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import ModuleType

from . import esl, iop, kuf, mmyth, rakmu, samchun, wanggun


@dataclass(frozen=True)
class Game:
    key: str
    title: str
    ready: bool
    module: ModuleType | None = None


GAMES = [
    Game("rakmu", rakmu.TITLE, True, rakmu),
    Game("samchun", samchun.TITLE, True, samchun),   # 호환 서버 matches.json 만 (리플레이 업로드 없음)
    Game("wanggun", wanggun.TITLE, True, wanggun),   # 더미서버 matches.json + 통합런처 .wgr 업로드
    Game("iop", iop.TITLE, True, iop),               # NAS 서버 1.3 matches.json + 통합런처 .ioprep 업로드
    Game("mmyth", mmyth.TITLE, True, mmyth),         # NAS 서버(HQnet 로비) matches.json + 통합런처 .mythreplay 업로드 (진영은 리플레이에서)
    Game("esl", esl.TITLE, True, esl),               # ESL NAS 서버(HQnet 로비) matches.json + ESL 런처 .eslreplay 업로드 (진영은 리플레이에서)
    Game("kuf", kuf.TITLE, True, kuf),               # 게임 서버 없음 — KUF 리플레이 런처 .kufreplay 업로드만 (컴퓨터 있는 경기 제외, 승패 미확인)
]
BY_KEY = {g.key: g for g in GAMES}
DEFAULT = "rakmu"


def get(key: str) -> Game | None:
    return BY_KEY.get(key)
