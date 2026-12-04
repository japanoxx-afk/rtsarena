"""임팩트 오브 파워 — NAS 서버(rts-arena-launcher deploy/iop-live iop_nas_server.py 1.3+) 전적 + 통합런처 리플레이(.ioprep).

경기·승패는 NAS 서버가 쓰는 data/matches.json 에서 온다
(라크무 로비 서버·태조왕건 더미서버와 같은 형식 — arena/rakmu_server.py ServerRecord 로 그대로 읽는다):

  [{"id": "<경기 id>", "time": "YYYY-MM-DD HH:MM:SS"(첫 결과 시각), "started": "경기 시작 시각",
    "room": "방 제목", "map": "", "players": ["계정", ...],
    "results": {"계정": {"code": 1|2, "at": "...", "dis"?: true}}}]

결과코드: 1 승 / 2 패. 게임(iop.exe)은 경기가 끝나면 브레인넷 로비에 승리·패배를 보낸다 — 사람끼리 한 경기이고
3분쯤(2700틱) 넘었을 때만. 그보다 짧은 경기·컴퓨터가 낀 경기는 서버 기록이 없다 (리플레이만 올라오면 '결과 미확인').
"dis" = 결과를 보내지 않고 나간 사람 (1:1 에서 상대 결과의 반대).
종족은 리플레이에 숫자로만 있고 이름 대응을 확인하지 못해 아직 보여 주지 않는다 (RACES 가 비어 있으면 종족 칸·통계를 숨긴다).
리플레이: 통합런처(RTS-Arena)가 경기 후 .ioprep 을 POST /api/iop/replays 로 올린다 (parse_replay).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import struct
import zlib
from dataclasses import dataclass, field

KEY = "iop"
TITLE = "임팩트 오브 파워"
EXT = ".ioprep"
HAS_REPLAYS = True
MAX_REPLAY_BYTES = 16 * 1024 * 1024     # 실제 대전은 1시간에 1MB 안팎 + 동봉 맵
RULE_NOTE = "임팩트 오브 파워 브레인넷 승·패 보고 기준 (3분 넘은 사람 대 사람 경기)"

RACES: tuple = ()
RACE_COLORS: tuple = ()
RACE_LETTERS: tuple = ()
UNKNOWN_MAP = "맵 정보 없음"


def race_name(race) -> str:
    return "-"


def map_display(path: str) -> str:
    name = (path or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if name.lower().endswith(".map"):
        name = name[:-4]
    return name or UNKNOWN_MAP


def map_catalog() -> list[dict]:
    return []


def map_info(name: str):
    return None


def map_image(name: str) -> str:
    return ""


# ---------------------------------------------------------------- 리플레이 (.ioprep)
# iop 런처 iop_replay.py:
#   b"IOPREP1\0", u32 정보 길이, UTF-8 JSON 정보, u32 길이 + zlib(기록), u32 길이 + zlib(맵 파일, 없을 수 있음)
#   정보: {"format": 1, "recorded_at": 경기 끝난 시각(올린 PC 시간), "mode": 1 싱글 | 2 멀티, "raw_sha256", ...}
#   기록: 'IOPR', u32 버전 1, 방식, rand×2, DirectPlay id, 초당 틱, 내 번호, 시작 틱 … 0x40 부터 경기 설정 0x1B0 바이트,
#         0x200 부터 기록 (01 틱 13바이트 | 02 명령 2+0x6F | 03 나감 14 | 04 끝 5)
#   경기 설정: +0x25 자리 종류×8 (1 컴퓨터, 4 사람, 6 관전), +0x8D 종족×8, +0x95 이름 21바이트×8 (cp949 = 브레인넷 계정),
#             +0x169 맵 경로
MAGIC = b"IOPREP1\0"
RAW_LIMIT = 64 * 1024 * 1024
HEADER, BLOCK, BLOCK_LEN = 0x200, 0x40, 0x1B0
B_TYPES, B_RACES, B_NAMES, B_MAP, NAME_LEN, MAP_LEN = 0x25, 0x8D, 0x95, 0x169, 21, 0x47
RECORD_SIZES = {1: 13, 2: 2 + 0x6F, 3: 14, 4: 5}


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
    multiplayer: bool
    computers: int = 0
    players: list = field(default_factory=list)

    @property
    def map_name(self) -> str:
        return map_display(self.map_path)

    @property
    def date(self) -> str:
        return self.start.isoformat(timespec="seconds")


def _cstr(raw: bytes) -> str:
    raw = raw.split(b"\0", 1)[0]
    try:
        return raw.decode("cp949").strip()
    except UnicodeDecodeError:
        return raw.decode("latin-1", "replace").strip()


def parse_replay(data: bytes, filename: str = "") -> ReplayInfo:
    if len(data) > MAX_REPLAY_BYTES:
        raise ReplayError("리플레이 파일이 너무 큽니다")
    if not data.startswith(MAGIC) or len(data) < len(MAGIC) + 8:
        raise ReplayError("임팩트 오브 파워 리플레이(.ioprep) 형식이 아닙니다")
    try:
        pos = len(MAGIC)
        size = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if size > 1 << 20 or pos + size + 4 > len(data):
            raise ReplayError("리플레이 머리 정보가 올바르지 않습니다")
        meta = json.loads(data[pos:pos + size].decode("utf-8"))
        pos += size
        size = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if pos + size > len(data):
            raise ReplayError("리플레이 파일이 잘렸습니다")
        z = zlib.decompressobj()
        raw = z.decompress(data[pos:pos + size], RAW_LIMIT)
        if z.unconsumed_tail:
            raise ReplayError("리플레이 기록이 너무 큽니다")
    except ReplayError:
        raise
    except (struct.error, zlib.error, ValueError, UnicodeDecodeError) as e:
        raise ReplayError(f"리플레이를 읽을 수 없습니다: {type(e).__name__}") from None
    if not isinstance(meta, dict) or meta.get("format") != 1:
        raise ReplayError("지원하지 않는 리플레이 형식입니다")
    if meta.get("raw_sha256") and hashlib.sha256(raw).hexdigest() != meta["raw_sha256"]:
        raise ReplayError("리플레이 내용이 손상되었습니다 (체크섬 불일치)")
    if len(raw) < HEADER or raw[:4] != b"IOPR":
        raise ReplayError("리플레이 기록 형식이 아닙니다")
    version, mode, _r1, _r2, _dp, tps, _me, start_tick = struct.unpack_from("<8I", raw, 4)
    if version != 1 or mode not in (1, 2):
        raise ReplayError("지원하지 않는 리플레이 기록 버전입니다")
    pos, end_tick = HEADER, start_tick
    while pos < len(raw):
        size = RECORD_SIZES.get(raw[pos])
        if size is None or pos + size > len(raw):
            break
        if raw[pos] == 1:
            end_tick = struct.unpack_from("<I", raw, pos + 1)[0]
        elif raw[pos] == 4:
            break
        pos += size
    tps = tps if 1 <= tps <= 240 else 15
    duration = max(0, end_tick - start_tick) / tps
    if duration > 48 * 3600:
        duration = 0.0
    block = raw[BLOCK:BLOCK + BLOCK_LEN]
    players, seen, computers = [], set(), 0
    for slot in range(8):
        kind = block[B_TYPES + slot]
        if kind == 1:
            computers += 1
        if kind != 4:                       # 4 = 사람 (6 = 관전은 참가자가 아니다)
            continue
        name = _cstr(block[B_NAMES + slot * NAME_LEN:B_NAMES + (slot + 1) * NAME_LEN])[:40]
        if not name or name.lower() in seen or any(ord(c) < 32 for c in name):
            continue
        seen.add(name.lower())
        players.append(PlayerInfo(slot, name, block[B_RACES + slot]))
    try:
        end = dt.datetime.fromisoformat(str(meta.get("recorded_at") or "")[:19])
    except ValueError:
        raise ReplayError("리플레이 날짜를 읽을 수 없습니다") from None
    return ReplayInfo(start=end - dt.timedelta(seconds=int(duration)), end=end,
                      map_path=_cstr(block[B_MAP:B_MAP + MAP_LEN]), duration=duration,
                      multiplayer=mode == 2, computers=computers, players=players)


def is_multiplayer(info: ReplayInfo) -> bool:
    """브레인넷·네트워크 경기이고 이름 있는 사람이 2명 이상. 싱글(나 + 컴퓨터)은 저장하지 않는다."""
    return info.multiplayer and len(info.players) >= 2
