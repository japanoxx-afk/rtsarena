"""태조왕건 — 더미서버(japanoxx-afk/wanggun dummyserver.py 2.0+) 전적.

경기·승패는 더미서버가 쓰는 data/matches.json 에서 온다
(라크무 로비 서버·삼국지천명2 호환 서버와 같은 형식 — arena/rakmu_server.py ServerRecord 로 그대로 읽는다):

  [{"id": "<경기 id>", "time": "YYYY-MM-DD HH:MM:SS"(첫 결과 시각), "started": "방 생성 시각",
    "room": "방 제목", "map": "방 정보의 맵 이름 또는 빈 값",
    "players": ["계정", ...], "results": {"계정": {"code": 1|2|3, "at": "...", "dis"?: true}}}]

결과코드: 1 승 / 2 패 / 3 무. Dis(접속 종료 등)는 게임 안 전적처럼 패(2)로 내보내고 "dis": true 가 붙는다.
players = 결과를 처음 보고할 때 그 방에 있던 계정 → 혼자 만든 방은 사람 1명이라 사이트가 가져오지 않는다
(서버 2.0 도 사람 2명 이상 경기만 게임 안 순위에 넣는다).
종족(왕건/견훤/궁예)은 서버가 알 수 없어 없다 (RACES 가 비어 있으면 화면에서 종족 칸·필터·통계를 숨긴다).
리플레이: 통합런처(RTS-Arena)가 경기 후 .wgr 을 POST /api/wanggun/replays 로 올린다 (parse_replay).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import struct
import zipfile
from dataclasses import dataclass, field

KEY = "wanggun"
TITLE = "태조왕건"
EXT = ".wgr"
HAS_REPLAYS = True
MAX_REPLAY_BYTES = 32 * 1024 * 1024     # 실제 대전 .wgr 은 수백 KB~수 MB (명령 기록 + 시작 저장 + 맵)
RULE_NOTE = "태조왕건 게임 안 순위와 같은 규칙 (Dis 는 패)"

RACES: tuple = ()
RACE_COLORS: tuple = ()
RACE_LETTERS: tuple = ()
UNKNOWN_MAP = "맵 정보 없음"
RELEASES_URL = "https://github.com/japanoxx-afk/wanggun/releases"


def race_name(race) -> str:
    return "-"


def map_display(path: str) -> str:
    """서버가 방 정보에서 읽은 맵 파일 이름(확장자 없음). 못 읽었으면 빈 값 → '맵 정보 없음'."""
    name = (path or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if name.lower().endswith((".map", ".wgm")):
        name = name[:-4]
    return name or UNKNOWN_MAP


def map_catalog() -> list[dict]:
    return []


def map_info(name: str):
    return None


def map_image(name: str) -> str:
    return ""


# ---------------------------------------------------------------- 리플레이 (.wgr)
# 태조왕건 런처 replay_store.py: ZIP
#   manifest.json {"format": 1, "complete": true, "kind": "commands"|"video", "id": uuid, "finished_at": UTC ISO,
#                  "duration_seconds", "map": "Maps\\Multi\\(4)x.wgm", "payload": {이름: {size, sha256}}, ...}
#   000001.initial.sav (게임 저장 = 시작 상태, 참가자 표), 000001.events.bin, 000001.state.bin, 000001.map.wgm
# 참가자 표 (replay_details.py): initial.sav 2+0x1d53ec 부터 0x640 바이트 × 9,
#   [4] 세력 0 왕건 1 견훤 2 궁예, [5] 상태 0x10 컴퓨터 / 0x20 사람 / 0x80 관전, [7:27] 이름(cp949) = 로비 계정.
PLAYER_OFFSET = 2 + 0x1D53EC
PLAYER_SIZE = 0x640
FACTIONS = ("왕건군", "견훤군", "궁예군")


class ReplayError(ValueError):
    """리플레이를 받을 수 없음 (메시지는 런처에 그대로 보여 준다)."""


@dataclass
class PlayerInfo:
    index: int
    name: str
    race: int | None = None


@dataclass
class ReplayInfo:
    start: dt.datetime            # 경기 시작 (끝 시각 - 길이), 한국 시간
    end: dt.datetime
    map_path: str
    duration: float
    multiplayer: bool
    completion: str
    players: list = field(default_factory=list)
    computers: int = 0            # 컴퓨터 참가자 수 (자리 상태 0x10)

    @property
    def map_name(self) -> str:
        return map_display(self.map_path)

    @property
    def date(self) -> str:
        return self.start.isoformat(timespec="seconds")


def decode_players(table: bytes) -> list[PlayerInfo]:
    if len(table) != 9 * PLAYER_SIZE:
        raise ReplayError("참가자 정보가 잘렸습니다")
    out, seen = [], set()
    for slot in range(8):
        row = table[slot * PLAYER_SIZE:(slot + 1) * PLAYER_SIZE]
        if not row[5] & 0x20 or row[5] & 0x80:          # 사람만 (컴퓨터·관전 제외)
            continue
        name = row[7:27].split(b"\0", 1)[0].decode("cp949", errors="replace")
        name = "".join(c for c in name if c.isprintable()).strip()[:40]
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(PlayerInfo(slot, name, row[4] if row[4] < len(FACTIONS) else None))
    return out


def count_computers(table: bytes) -> int:
    """참가자 표에서 컴퓨터 자리 수 (상태 0x10, 사람·관전 아님)."""
    n = 0
    for slot in range(8):
        state = table[slot * PLAYER_SIZE + 5] if len(table) >= (slot + 1) * PLAYER_SIZE else 0
        if state & 0x10 and not state & 0xA0:
            n += 1
    return n


def parse_replay(data: bytes, filename: str = "") -> ReplayInfo:
    if len(data) > MAX_REPLAY_BYTES:
        raise ReplayError("리플레이 파일이 너무 큽니다")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = {i.filename: i for i in z.infolist()}
        if "manifest.json" not in names or "000001.initial.sav" not in names or len(names) > 32:
            raise ReplayError("태조왕건 리플레이(.wgr) 형식이 아닙니다")
        if names["manifest.json"].file_size > 65536 or names["000001.initial.sav"].file_size > 64 * 1024 * 1024:
            raise ReplayError("리플레이 머리 정보가 올바르지 않습니다")
        meta = json.loads(z.read("manifest.json").decode("utf-8"))
        if not isinstance(meta, dict) or meta.get("format") != 1 or meta.get("complete") is not True:
            raise ReplayError("지원하지 않거나 저장이 끝나지 않은 리플레이입니다")
        payload = meta.get("payload")
        if not isinstance(payload, dict) or set(payload) != set(names) - {"manifest.json"}:
            raise ReplayError("리플레이 데이터 목록이 일치하지 않습니다")
        for n, v in payload.items():
            if hashlib.sha256(z.read(n)).hexdigest() != v.get("sha256"):
                raise ReplayError("리플레이 내용이 손상되었습니다 (체크섬 불일치)")
        with z.open("000001.initial.sav") as f:
            if f.read(2) != struct.pack("<H", 0x65):
                raise ReplayError("지원하지 않는 초기 저장 형식입니다")
            f.seek(PLAYER_OFFSET)
            table = f.read(9 * PLAYER_SIZE)
            players = decode_players(table)
            computers = count_computers(table)
        end = dt.datetime.fromisoformat(str(meta["finished_at"]))
    except ReplayError:
        raise
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError, UnicodeDecodeError, OSError, AttributeError) as e:
        raise ReplayError(f"리플레이를 읽을 수 없습니다: {type(e).__name__}") from None
    if end.tzinfo is not None:                                  # UTC → 한국 시간 (사이트·서버 기록 기준)
        end = end.astimezone(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None)
    try:
        duration = max(0.0, float(meta.get("duration_seconds") or 0))
    except (TypeError, ValueError):
        duration = 0.0
    return ReplayInfo(start=end - dt.timedelta(seconds=int(duration)), end=end,
                      map_path=str(meta.get("map") or ""), duration=duration,
                      multiplayer=len(players) >= 2, completion="completed", players=players, computers=computers)


def is_multiplayer(info: ReplayInfo) -> bool:
    """사람 2명 이상. 싱글(나 + 컴퓨터)은 저장하지 않는다."""
    return info.multiplayer and len(info.players) >= 2
