"""임진록2+ 조선의반격 ESL ([ESL]Syw2plus.exe) — ESL NAS 서버(HQnet 로비, esl-live esl_nas_server.py 1.1+) 전적.

경기·승패는 NAS 서버가 쓰는 data/matches.json 에서 온다 (천년의신화 서버와 같은 형식, arena/rakmu_server.py ServerRecord):

  [{"id": "<HQnet match_id>", "time": "첫 결과 시각(KST)", "started": "방 생성 시각", "room": "방 제목", "map": "",
    "game": "syw2plus_esl", "players": ["계정", ...], "results": {"계정": {"code": 1|2, "at": "...", "score": 0~15, "dis"?: true}}}]

서버는 HQnet 판정이 끝난 판 가운데 승자와 패자가 모두 있는 경기만 적는다 (무효·혼자 한 판·승리 보고만 있는 판은 빠진다).
"dis" = 결과를 보내지 않고 나가 서버가 패배로 적은 사람. 맵·진영은 서버가 모른다 → 리플레이가 붙으면 채운다.

리플레이: ESL 런처(japanoxx-afk/esl 0.5.8+)가 인터넷 대전 뒤 .eslreplay 를 POST /api/esl/replays 로 올린다 (parse_replay).
형식 (esl docs/REPLAY.md, native/esl_replay.c writeReplay):
  b"ESLRPL01", uint32 메타 길이(≤64KiB), 메타 JSON(UTF-8),
  섹션 반복 [uint32 태그, uint32 길이, 데이터] (1 시작 세이브, 2 명령, 3 해시, 4 기록 정보 텍스트 "net=1" 등),
  uint32 0xFFFFFFFF (끝 표시 — 없으면 비정상 종료 기록)
  메타: FormatVersion 1, Recorded(기록 시작, 게임 PC 의 현지 시각), Map, DurationSeconds,
        Players[{Slot, Name, Nation "조선"|"일본"|"명", Human}]

승패 보고: 런처 0.5.19+ 는 HQNET 대전이면 기록 정보(섹션 4)에 게임이 로비 서버에 보고하는 것과 같은 결과를 적는다.
  server=chungmugong|rtsarena, me=<내 슬롯>, result=win|lose|void, teams=<슬롯 0~7 의 동맹 번호, 빈 자리·관전자 -1>
충무공넷(원래 HQNET 서버) 경기는 NAS 서버 전적이 없으므로 이 보고로 승패를 정한다 (reported_results, Store._settle_reports).

맵 이름: 런처 0.5.12 까지는 메타 Map 에 "네트워크 WxH" 처럼 모드와 크기만 적었다. 사용자 지도(cusmap\*.map)로 한 경기는
시작 세이브에 게임의 전투 설정(0x632C9C)이 들어 있고, 그 안의 word 1(지도 파일 사용) 바로 뒤가 CP949 파일 이름
("(2인,100X100)[ESL] 태극(太極).map")이다 → 그 이름을 쓴다 (save_map_name). 런처 0.5.13+ 는 메타 Map 에 직접 적는다.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

KEY = "esl"
TITLE = "임진록2+ ESL"
EXT = ".eslreplay"
HAS_REPLAYS = True
MAX_REPLAY_BYTES = 32 * 1024 * 1024
RULE_NOTE = "임진록2+ ESL 인터넷 대전 승·패 보고 기준, 충무공넷 경기 포함 (무효·관전·상대 없는 경기 제외)"
RELEASES_URL = "https://github.com/japanoxx-afk/esl/releases/latest"

RACES = ("조선", "일본", "명")
RACE_COLORS = ("#4a90e2", "#d9534f", "#e0b040")
RACE_LETTERS = ("조", "일", "명")
UNKNOWN_MAP = "맵 정보 없음"

MAGIC = b"ESLRPL01"
TAG_END = 0xFFFFFFFF
TAG_START, TAG_CMDS, TAG_HASHES, TAG_INFO = 1, 2, 3, 4


class ReplayError(ValueError):
    """리플레이를 받을 수 없음 (메시지는 런처에 그대로 보여 준다)."""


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
    net: bool | None = None
    server: str = ""                # 대전 서버 (런처 0.5.19+): chungmugong | rtsarena
    me: int | None = None           # 올린 사람의 슬롯
    result: str = ""                # win | lose | void
    teams: list = field(default_factory=list)

    @property
    def map_name(self) -> str:
        return map_display(self.map_path)

    @property
    def date(self) -> str:
        return self.start.isoformat(timespec="seconds")


def race_name(race) -> str:
    return RACES[race] if isinstance(race, int) and 0 <= race < len(RACES) else "기타"


def map_display(path: str) -> str:
    return (path or "").strip() or UNKNOWN_MAP


# 맵 미리보기: tools/render_esl_map_previews.py 가 게임 폴더 cusmap\*.map 에서 그린 그림과 목록.
_CATALOG_FILE = Path(__file__).with_name("esl_maps.json")
_catalog = None


def map_catalog() -> list[dict]:
    """[{name, file, image, width, height, players, size}] — name = 지도 파일 이름(확장자 뺌), 경기 기록의 맵 이름과 같다."""
    global _catalog
    if _catalog is None:
        try:
            _catalog = json.loads(_CATALOG_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _catalog = []
    return _catalog


def map_info(name: str) -> dict | None:
    for m in map_catalog():
        if m["name"] == name:
            return m
    low = (name or "").strip().lower()
    for m in map_catalog():
        if m["name"].lower() == low:
            return m
    return None


def map_image(name: str) -> str:
    """미리보기 그림 주소 (없으면 빈 문자열)."""
    m = map_info(name)
    return f"/static/maps/esl/{m['image']}" if m else ""


# 예전 런처가 메타 Map 에 적던 '모드 + 크기' 이름. 이런 경기는 시작 세이브의 지도 파일 이름으로 바꾼다 (Store.backfill_maps).
GENERIC_MAP_PREFIXES = ("네트워크 ", "혼자하기 ", "랜덤맵 ")
_SAVE_MAP = re.compile(rb"\x01\x00([^\x00-\x1f]{1,59}?\.[mM][aA][pP])\x00")


def save_map_name(start: bytes) -> str:
    """시작 세이브의 사용자 지도 파일 이름 (확장자 뺌). 없으면 ""."""
    m = _SAVE_MAP.search(start)
    if not m:
        return ""
    name = m.group(1).decode("cp949", "replace")[:-4].strip()
    return "" if "\ufffd" in name or "\\" in name or "/" in name else name[:64]


def _sections(data: bytes, pos: int) -> dict:
    out = {}
    while True:
        if pos + 4 > len(data):
            raise ReplayError("리플레이 파일이 잘렸습니다 (게임이 비정상 종료된 기록)")
        (tag,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if tag == TAG_END:
            break
        if pos + 4 > len(data):
            raise ReplayError("리플레이 파일이 잘렸습니다")
        (n,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if pos + n > len(data):
            raise ReplayError("리플레이 데이터 크기가 올바르지 않습니다")
        out.setdefault(tag, data[pos:pos + n])
        pos += n
    if pos != len(data):
        raise ReplayError("리플레이 파일 끝에 알 수 없는 자료가 있습니다")
    return out


def parse_replay(data: bytes, filename: str = "") -> ReplayInfo:
    if len(data) > MAX_REPLAY_BYTES:
        raise ReplayError("리플레이 파일이 너무 큽니다")
    if not data.startswith(MAGIC) or len(data) < 12:
        raise ReplayError("임진록2+ ESL 리플레이(.eslreplay) 형식이 아닙니다")
    (n,) = struct.unpack_from("<I", data, 8)
    if n < 2 or n > 65536 or 12 + n > len(data):
        raise ReplayError("리플레이 정보 크기가 올바르지 않습니다")
    try:
        meta = json.loads(data[12:12 + n].decode("utf-8"))
    except ValueError:
        raise ReplayError("리플레이 정보를 읽을 수 없습니다") from None
    if not isinstance(meta, dict) or meta.get("FormatVersion") != 1:
        raise ReplayError("지원하지 않는 리플레이 형식입니다")
    sections = _sections(data, 12 + n)
    if not sections.get(TAG_START):
        raise ReplayError("리플레이에 시작 상태가 없습니다")
    try:
        start = dt.datetime.fromisoformat(str(meta["Recorded"]).strip()[:19])
        duration = float(meta.get("DurationSeconds") or 0)
    except (KeyError, TypeError, ValueError):
        raise ReplayError("리플레이 정보가 올바르지 않습니다") from None
    if start.tzinfo is not None:                # 런처는 현지 시각(KST)을 쓴다 — 혹시 시간대가 붙어 오면 KST 로
        start = start.astimezone(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None)
    if not 0 <= duration <= 48 * 3600:
        duration = 0.0
    net, extra = None, {}
    for line in sections.get(TAG_INFO, b"").decode("ascii", "replace").splitlines():
        k, _, v = line.partition("=")
        if k.strip() == "net":
            net = v.strip() == "1"
        else:
            extra[k.strip()] = v.strip()
    me, result, teams = None, "", []
    if extra.get("result") in ("win", "lose", "void"):
        try:
            me, teams = int(extra["me"]), [int(t) for t in extra["teams"].split(",")]
            result = extra["result"] if 0 <= me < 8 and len(teams) == 8 else ""
        except (KeyError, ValueError):
            result = ""
    players, seen = [], set()
    for p in meta.get("Players") or []:
        if not isinstance(p, dict) or p.get("Human") is not True:
            continue
        slot, name = p.get("Slot"), str(p.get("Name") or "").strip()[:40]
        if not isinstance(slot, int) or not 0 <= slot < 8:
            continue
        if not name or name.lower() in seen or any(ord(c) < 32 for c in name):
            continue
        seen.add(name.lower())
        nation = str(p.get("Nation") or "")
        players.append(PlayerInfo(slot, name, RACES.index(nation) if nation in RACES else None))
    game_map = str(meta.get("Map") or "").strip()[:64]
    if not game_map or game_map.startswith(GENERIC_MAP_PREFIXES):
        game_map = save_map_name(sections[TAG_START]) or game_map
    return ReplayInfo(start=start, end=start + dt.timedelta(seconds=int(duration)),
                      map_path=game_map, duration=duration, players=players, net=net,
                      server=extra.get("server", "")[:32], me=me, result=result, teams=teams)


def is_multiplayer(info: ReplayInfo) -> bool:
    """네트워크 경기이고 사람이 둘 이상 (혼자하기·시나리오·컴퓨터전은 저장하지 않는다)."""
    return info.net is not False and len(info.players) >= 2


def reported_results(info: ReplayInfo) -> dict:
    """리플레이에 적힌 승패 → {"own": {이름: 결과}, "rest": {이름: 결과}} (보고가 없거나 무효·관전이면 {}).

    own = 올린 사람 자신의 결과, rest = 거기서 따라 나오는 다른 사람의 결과:
    이겼으면 같은 편은 승, 나머지는 패. 졌을 때는 1:1 일 때만 상대가 승 (여럿이면 누가 이겼는지 이 기록으로는 모른다).
    """
    mine = next((p for p in info.players if p.index == info.me), None)
    if mine is None or info.result not in ("win", "lose"):
        return {}
    others = [p for p in info.players if p is not mine]
    duel = len(others) == 1 and sum(t >= 0 for t in info.teams) == 2
    rest = {}
    if duel:
        rest = {others[0].name: "lose" if info.result == "win" else "win"}
    elif info.result == "win":
        rest = {p.name: "win" if info.teams[p.index] == info.teams[info.me] else "lose" for p in others}
    return {"own": {mine.name: info.result}, "rest": rest}
