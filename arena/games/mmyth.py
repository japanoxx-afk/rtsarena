"""천년의신화 (MMyth V1.070KR) — NAS 서버(rts-arena-launcher deploy/mmyth-live mmyth_nas_server.py) 전적.

경기·승패는 NAS 서버(HQnet 로비)가 쓰는 data/matches.json 에서 온다
(라크무 로비 서버·태조왕건 더미서버·임팩트 오브 파워 서버와 같은 형식 — arena/rakmu_server.py ServerRecord 로 그대로 읽는다):

  [{"id": "<경기 id>", "time": "YYYY-MM-DD HH:MM:SS"(첫 결과 시각), "started": "방 생성 시각", "room": "방 제목", "map": "",
    "players": ["계정", ...], "results": {"계정": {"code": 1|2, "at": "...", "score": 0~15, "dis"?: true}}}]

결과코드: 1 승 / 2 패. 게임은 경기가 끝나면 각자 자기 결과를 서버에 보낸다 (HQnet type 0x23). 짧은 경기·관전은 게임이
'무효'로 보내고 서버가 적지 않는다. "dis" = 결과를 보내지 않고 나간 사람 (1:1 에서 상대 결과의 반대).
맵·종족은 서버가 알 수 없다. 리플레이 업로드는 아직 없다 (통합런처에 천년의신화 런처 기능을 넣은 뒤).
"""
from __future__ import annotations

KEY = "mmyth"
TITLE = "천년의신화"
EXT = ".mythreplay"
HAS_REPLAYS = False
MAX_REPLAY_BYTES = 32 * 1024 * 1024
RULE_NOTE = "천년의신화 인터넷 대전 승·패 보고 기준 (무효 처리된 짧은 경기·관전 제외)"

RACES: tuple = ()
RACE_COLORS: tuple = ()
RACE_LETTERS: tuple = ()
UNKNOWN_MAP = "맵 정보 없음"


class ReplayError(ValueError):
    pass


def race_name(race) -> str:
    return "-"


def map_display(path: str) -> str:
    name = (path or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name or UNKNOWN_MAP


def map_catalog() -> list[dict]:
    return []


def map_info(name: str):
    return None


def map_image(name: str) -> str:
    return ""


def parse_replay(data: bytes, filename: str = ""):
    raise ReplayError("천년의신화 리플레이 업로드는 아직 지원하지 않습니다")


def is_multiplayer(info) -> bool:
    return False
