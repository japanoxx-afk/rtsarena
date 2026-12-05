"""천년의신화 (MMyth V1.070KR) — NAS 서버(rts-arena-launcher deploy/mmyth-live mmyth_nas_server.py) 전적.

경기·승패는 NAS 서버(HQnet 로비)가 쓰는 data/matches.json 에서 온다
(라크무 로비 서버·태조왕건 더미서버·임팩트 오브 파워 서버와 같은 형식 — arena/rakmu_server.py ServerRecord 로 그대로 읽는다):

  [{"id": "<경기 id>", "time": "YYYY-MM-DD HH:MM:SS"(첫 결과 시각), "started": "방 생성 시각", "room": "방 제목", "map": "",
    "players": ["계정", ...], "results": {"계정": {"code": 1|2, "at": "...", "score": 0~15, "dis"?: true}}}]

결과코드: 1 승 / 2 패. 게임은 경기가 끝나면 각자 자기 결과를 서버에 보낸다 (HQnet type 0x23). 짧은 경기(승리는 1700틱,
패배는 1500틱 — 50 ms 틱으로 약 1분 25초·1분 15초 — 이하)·기권·관전은 게임이 '무효'로 보내고 서버가 적지 않는다.
"dis" = 결과를 보내지 않고 나간 사람 (1:1 에서 상대 결과의 반대). 맵·종족은 서버가 알 수 없다.

리플레이: 통합런처(RTS-Arena 1.0.40+)가 경기 후 .mythreplay 를 POST /api/mmyth/replays 로 올린다 (parse_replay).
형식 (천년의신화 런처 japanoxx-afk/1000year ReplayArchive):
  b"MYTHPK01", [i32 길이][UTF-8 JSON 정보], [i32 길이][시작 세이브], [i32 길이][명령 기록 b"MYTHRP01"…]
  정보: Frames·FirstTick·LastTick·TickMilliseconds, RecordedAt(기록 시작, UTC), Players(명령을 낸 자리), PlayerNames(8칸,
        컴퓨터 자리는 "컴퓨터"), InitialSHA256·CommandsSHA256 (두 덩어리의 SHA-256)
  맵 이름 = 시작 세이브 0x4E 부터 64바이트 (CP949)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import struct
from dataclasses import dataclass, field

KEY = "mmyth"
TITLE = "천년의신화"
EXT = ".mythreplay"
HAS_REPLAYS = True
MAX_REPLAY_BYTES = 32 * 1024 * 1024
RULE_NOTE = "천년의신화 인터넷 대전 승·패 보고 기준 (무효 처리된 짧은 경기·관전 제외)"

RACES: tuple = ()
RACE_COLORS: tuple = ()
RACE_LETTERS: tuple = ()
UNKNOWN_MAP = "맵 정보 없음"


class ReplayError(ValueError):
    """리플레이를 받을 수 없음 (메시지는 런처에 그대로 보여 준다)."""


MAGIC, COMMANDS_MAGIC = b"MYTHPK01", b"MYTHRP01"
MAP_AT, MAP_LEN = 0x46 + 8, 0x40
COMPUTER = "컴퓨터"
KST = dt.timezone(dt.timedelta(hours=9))


@dataclass
class PlayerInfo:
    index: int
    name: str
    race: int | None = None


@dataclass
class ReplayInfo:
    start: dt.datetime
    end: dt.datetime
    map_path: str
    duration: float
    players: list = field(default_factory=list)

    @property
    def map_name(self) -> str:
        return map_display(self.map_path)

    @property
    def date(self) -> str:
        return self.start.isoformat(timespec="seconds")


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


def _chunks(data: bytes) -> list[bytes]:
    out, pos = [], len(MAGIC)
    for limit in (65536, 32 * 1024 * 1024, MAX_REPLAY_BYTES):
        if pos + 4 > len(data):
            raise ReplayError("리플레이 파일이 잘렸습니다")
        (n,) = struct.unpack_from("<i", data, pos)
        pos += 4
        if n < 1 or n > limit or pos + n > len(data):
            raise ReplayError("리플레이 데이터 크기가 올바르지 않습니다")
        out.append(data[pos:pos + n])
        pos += n
    if pos != len(data):
        raise ReplayError("리플레이 파일 끝에 알 수 없는 자료가 있습니다")
    return out


def _cstr(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("cp949", "replace").strip()


def parse_replay(data: bytes, filename: str = "") -> ReplayInfo:
    if len(data) > MAX_REPLAY_BYTES:
        raise ReplayError("리플레이 파일이 너무 큽니다")
    if not data.startswith(MAGIC):
        raise ReplayError("천년의신화 리플레이(.mythreplay) 형식이 아닙니다")
    head, initial, commands = _chunks(data)
    try:
        info = json.loads(head.decode("utf-8"))
    except ValueError:
        raise ReplayError("리플레이 정보를 읽을 수 없습니다") from None
    if not isinstance(info, dict) or info.get("Format") != 1:
        raise ReplayError("지원하지 않는 리플레이 형식입니다")
    if hashlib.sha256(initial).hexdigest() != str(info.get("InitialSHA256", "")).lower() \
            or hashlib.sha256(commands).hexdigest() != str(info.get("CommandsSHA256", "")).lower():
        raise ReplayError("리플레이 내용이 손상되었습니다 (체크섬 불일치)")
    if not commands.startswith(COMMANDS_MAGIC):
        raise ReplayError("리플레이 명령 기록 형식이 아닙니다")
    try:
        first, last, tick_ms = int(info["FirstTick"]), int(info["LastTick"]), int(info["TickMilliseconds"])
        when = str(info["RecordedAt"]).strip()
        start = dt.datetime.fromisoformat(when[:26].rstrip("Z") if "." in when else when.rstrip("Z"))
    except (KeyError, TypeError, ValueError):
        raise ReplayError("리플레이 정보가 올바르지 않습니다") from None
    if start.tzinfo is None:                     # RecordedAt 은 UTC (…Z) — 전적은 서버 시각(KST) 으로 맞춘다
        start = start.replace(tzinfo=dt.timezone.utc)
    start = start.astimezone(KST).replace(tzinfo=None)
    tick_ms = tick_ms if 10 <= tick_ms <= 1000 else 50
    duration = max(0, last - first) * tick_ms / 1000
    if duration > 48 * 3600:
        duration = 0.0
    names = info.get("PlayerNames") or []
    players, seen = [], set()
    for slot in info.get("Players") or []:
        if not isinstance(slot, int) or not 0 <= slot < min(8, len(names)):
            continue
        name = str(names[slot] or "").strip()[:40]
        if not name or name == COMPUTER or name.lower() in seen or any(ord(c) < 32 for c in name):
            continue
        seen.add(name.lower())
        players.append(PlayerInfo(slot, name))
    game_map = _cstr(initial[MAP_AT:MAP_AT + MAP_LEN]) if len(initial) > MAP_AT else ""
    return ReplayInfo(start=start, end=start + dt.timedelta(seconds=int(duration)), map_path=game_map,
                      duration=duration, players=players)


def is_multiplayer(info: ReplayInfo) -> bool:
    """명령을 낸 사람이 둘 이상 (혼자·컴퓨터와 한 경기는 저장하지 않는다)."""
    return len(info.players) >= 2
