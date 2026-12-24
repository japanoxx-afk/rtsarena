"""킹덤언더파이어 (Kingdom Under Fire: War of Heroes, Steam) — KUF 리플레이 런처(japanoxx-afk/kufreplay)가 올리는 리플레이 전적.

이 게임은 우리 게임 서버(matches.json)가 없다 → 경기는 리플레이로만 만들고 승패는 '미확인'으로 둔다 (리플레이에 승패가 없다).

리플레이: 런처 0.3.0+ 가 멀티플레이 뒤 .kufreplay 를 POST /api/kuf/replays 로 올린다 (parse_replay).
형식 (kufreplay src/replay_store.py · src/engine.py · native/protocol.h):
  ZIP = manifest.json, initial.bin, commands.bin, rng.bin, checksums.bin, map.bin
  manifest: format_version 1, complete, recorded_at(경기 끝 = 기록 파일이 닫힌 시각, 시간대 포함), map_id, ticks, tick_interval_ms,
            network_mode(1 = 멀티), hashes{파일: SHA-256}
  commands.bin: b"KUFTRC01", 레코드 반복 [uint32 종류, uint32 길이, 데이터]
    1 = 시작 상태 664바이트, 9 = 플레이어 이름 (uint32 1, CP949 64바이트 × 8),
    8 = 멀티 초기화 224바이트: uint32 버전·시나리오·RTS·참가 자리 수·내 자리·시드·난수 횟수·틱 간격(ms), 자리 11칸 × uint32 4개
        (조종 0 빈자리 · 1 이 PC 의 사람 · 2 컴퓨터 · 3 다른 PC 의 사람, 진영 1000 휴먼 · 2000 데빌 · 3000 관전 · 4000 랜덤, …)

64비트 게임(2026-12 업데이트)의 공식 리플레이 .kufrpl (parse_official) — 게임 1.5 의 실제 싱글·멀티(관전) 파일로 확인한 형식 2:
  헤더 93바이트 (b"KUFRPL01", uint32 형식 2, …, 게임 빌드·버전), 레코드 반복 [uint32 종류, uint32 길이, 데이터]
    1 = 시작 1694바이트: +16 시작 시각(uint64 유닉스 초), +24 멀티 여부(uint32), +30 참가 자리 수(uint16, 빈자리 하나 포함),
        +544 지도 이름(256), +812 틱 간격(ms), +839 자리 11칸 × 14바이트(조종·진영 uint32,
        준비 uint16, int32), +1122 이름(CP949 64바이트 × 8). 멀티의 빈자리는 조종 3 + 이름 PlayerN, 관전자는 진영 3000.
    2 = 지도 파일, 3·4·5 = 명령 배치, 6 = 끝 24바이트(+0 마지막 틱)

컴퓨터가 한 자리라도 있으면 받지 않는다 (런처도 만들지도 올리지도 않는다 — 여기서 한 번 더 막는다).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import struct
import zipfile
import zlib
from dataclasses import dataclass, field

KEY = "kuf"
TITLE = "킹덤언더파이어"
EXT = ".kufreplay"
HAS_REPLAYS = True
MAX_REPLAY_BYTES = 32 * 1024 * 1024
MAX_UNPACKED = 192 * 1024 * 1024
RULE_NOTE = "킹덤언더파이어 멀티플레이 리플레이 기준 (컴퓨터가 있는 경기 제외 · 승패는 리플레이에 없어 집계하지 않음)"
RELEASES_URL = "https://github.com/japanoxx-afk/kufreplay/releases/latest"

RACES = ("휴먼", "데빌")
RACE_COLORS = ("#4a90e2", "#d9534f")
RACE_LETTERS = ("휴", "데")
UNKNOWN_MAP = "맵 정보 없음"

FILES = {"manifest.json", "initial.bin", "commands.bin", "rng.bin", "checksums.bin", "map.bin"}
MAGIC = b"KUFTRC01"
OFFICIAL_MAGIC, OFFICIAL_EXT = b"KUFRPL01", ".kufrpl"
OFFICIAL_HEADER, OFFICIAL_START = 93, 1694
INITIAL, NAMES, BOOTSTRAP = 1, 9, 8
SIZES = {INITIAL: 664, NAMES: 516, BOOTSTRAP: 224}
HUMANS, COMPUTER = (1, 3), 2
OBSERVER = 3000
KST = dt.timezone(dt.timedelta(hours=9))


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
    computers: int = 0

    @property
    def map_name(self) -> str:
        return map_display(self.map_path)

    @property
    def date(self) -> str:
        return self.start.isoformat(timespec="seconds")


def race_name(race) -> str:
    return RACES[race] if isinstance(race, int) and 0 <= race < len(RACES) else "랜덤/기타"


def map_display(path: str) -> str:
    name = (path or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if name.lower().endswith(".kfm"):
        name = name[:-4]
    return name or UNKNOWN_MAP


def map_catalog() -> list[dict]:
    return []


def map_info(name: str):
    return None


def map_image(name: str) -> str:
    return ""


def _open(data: bytes) -> tuple[dict, bytes]:
    """(manifest, commands.bin). 압축 폭탄·빠진 파일·손상을 거른다."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            entries = z.infolist()
            if len(entries) != len(FILES) or {i.filename for i in entries} != FILES:
                raise ReplayError("킹덤언더파이어 리플레이(.kufreplay) 형식이 아닙니다")
            if sum(i.file_size for i in entries) > MAX_UNPACKED or z.getinfo("manifest.json").file_size > 65536:
                raise ReplayError("리플레이 데이터가 너무 큽니다")
            if any(i.flag_bits & 1 or i.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for i in entries):
                raise ReplayError("지원하지 않는 압축 방식입니다")
            meta = json.loads(z.read("manifest.json").decode("utf-8"))
            if not isinstance(meta, dict) or meta.get("format_version") != 1 or meta.get("complete") is not True:
                raise ReplayError("지원하지 않는 리플레이 형식입니다")
            hashes = meta.get("hashes") if isinstance(meta.get("hashes"), dict) else {}
            commands = b""
            for name in sorted(FILES - {"manifest.json"}):
                raw = z.read(name)
                if hashlib.sha256(raw).hexdigest() != hashes.get(name):
                    raise ReplayError("리플레이 내용이 손상되었습니다 (체크섬 불일치)")
                if name == "commands.bin":
                    commands = raw
            return meta, commands
    except ReplayError:
        raise
    except (zipfile.BadZipFile, zlib.error, KeyError, ValueError, EOFError, RuntimeError, NotImplementedError, OSError):
        raise ReplayError("리플레이 파일을 읽을 수 없습니다") from None


def _heads(commands: bytes) -> dict:
    """commands.bin 에서 시작 상태·이름·멀티 초기화 레코드."""
    if not commands.startswith(MAGIC):
        raise ReplayError("리플레이 명령 기록 형식이 아닙니다")
    out, pos = {}, len(MAGIC)
    while pos < len(commands) and len(out) < len(SIZES):
        if pos + 8 > len(commands):
            raise ReplayError("리플레이 명령 기록이 잘렸습니다")
        kind, n = struct.unpack_from("<2I", commands, pos)
        pos += 8
        if n > 4096 or pos + n > len(commands):
            raise ReplayError("리플레이 명령 기록이 잘렸습니다")
        if kind in SIZES:
            if n != SIZES[kind]:
                raise ReplayError("리플레이 명령 기록 형식이 올바르지 않습니다")
            out.setdefault(kind, commands[pos:pos + n])
        pos += n
    return out


def _name(raw: bytes) -> str:
    name = raw.split(b"\0", 1)[0].decode("cp949", "replace").strip()
    return "" if any(ord(c) < 32 or ord(c) == 127 for c in name) else name[:40]


def replay_ext(data: bytes) -> str:
    """저장할 확장자 (내용으로 정한다)."""
    return OFFICIAL_EXT if data.startswith(OFFICIAL_MAGIC) else EXT


def parse_official(data: bytes) -> ReplayInfo:
    pos, records = OFFICIAL_HEADER, {}
    if len(data) < pos or struct.unpack_from("<I", data, 8)[0] != 2:
        raise ReplayError("지원하지 않는 공식 리플레이 형식입니다")
    while pos < len(data):
        if pos + 8 > len(data) or 6 in records:
            raise ReplayError("리플레이 파일이 잘렸거나 손상되었습니다")
        kind, n = struct.unpack_from("<2I", data, pos)
        pos += 8
        if pos + n > len(data):
            raise ReplayError("리플레이 파일이 잘렸거나 손상되었습니다")
        if kind in (1, 2, 6):
            records.setdefault(kind, data[pos:pos + n])
        pos += n
    start, game_map, end = records.get(1, b""), records.get(2, b""), records.get(6, b"")
    if len(start) != OFFICIAL_START or not game_map.startswith(b"KUF Map File") or len(end) != 24:
        raise ReplayError("리플레이 파일이 잘렸거나 손상되었습니다")
    network, _, last = struct.unpack_from("<I2H", start, 24)
    interval = struct.unpack_from("<I", start, 812)[0]
    if network == 0:
        raise ReplayError("싱글플레이 경기는 저장하지 않습니다")
    if network != 1 or not 1 <= last <= 9 or not 1 <= interval <= 1000:
        raise ReplayError("지원하지 않는 공식 리플레이 형식입니다")
    players, seen = [], set()
    for i in range(8):
        controller, race = struct.unpack_from("<2I", start, 839 + i * 14)
        name = _name(start[1122 + i * 64:1122 + (i + 1) * 64])
        named = bool(name) and name != f"Player{i + 1}"
        if controller == COMPUTER and race != OBSERVER:
            raise ReplayError("컴퓨터가 있는 경기는 저장하지 않습니다")
        if race == OBSERVER or controller == 0 or (controller == 3 and not named and i >= last - 1):
            continue
        if controller not in HUMANS or not named or name.lower() in seen:
            raise ReplayError("참가자 이름을 모두 확인할 수 없어 저장하지 않습니다")
        seen.add(name.lower())
        players.append(PlayerInfo(i, name, {1000: 0, 2000: 1}.get(race)))
    if len(players) < 2:
        raise ReplayError("상대 플레이어 이름을 확인할 수 없어 저장하지 않습니다")
    duration = struct.unpack_from("<I", end)[0] * interval / 1000
    if duration > 48 * 3600:
        duration = 0.0
    try:
        began = dt.datetime.fromtimestamp(struct.unpack_from("<Q", start, 16)[0], KST).replace(tzinfo=None)
        finished = began + dt.timedelta(seconds=int(duration))
    except (OverflowError, OSError, ValueError):
        raise ReplayError("리플레이 정보가 올바르지 않습니다") from None
    name = start[544:800].split(b"\0", 1)[0].decode("cp949", "replace").strip()[:200]
    return ReplayInfo(start=began, end=finished, map_path=name, duration=duration, players=players)


def parse_replay(data: bytes, filename: str = "") -> ReplayInfo:
    if len(data) > MAX_REPLAY_BYTES:
        raise ReplayError("리플레이 파일이 너무 큽니다")
    if data.startswith(OFFICIAL_MAGIC):
        return parse_official(data)
    meta, commands = _open(data)
    heads = _heads(commands)
    initial, boot = heads.get(INITIAL), heads.get(BOOTSTRAP)
    if initial is None:
        raise ReplayError("리플레이에 시작 상태가 없습니다")
    if struct.unpack_from("<I", initial, 16)[0] != 1:
        raise ReplayError("싱글플레이 경기는 저장하지 않습니다")
    if boot is None:
        raise ReplayError("참가자 정보가 없는 예전 기록이라 저장하지 않습니다")
    values = struct.unpack_from("<52I", boot)
    interval = values[7]
    try:
        end = dt.datetime.fromisoformat(str(meta["recorded_at"]).strip())
        ticks = int(meta["ticks"])
        if not 1 <= interval <= 1000:
            raise ValueError
        end = (end if end.tzinfo else end.replace(tzinfo=KST)).astimezone(KST).replace(tzinfo=None, microsecond=0)
        duration = max(0, ticks) * interval / 1000
        if duration > 48 * 3600:
            duration = 0.0
        start = end - dt.timedelta(seconds=int(duration))
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ReplayError("리플레이 정보가 올바르지 않습니다") from None
    names = heads.get(NAMES, bytes(516))
    players, seen, computers = [], set(), 0
    for i in range(min(values[3], 8)):
        controller, race = values[8 + i * 4], values[9 + i * 4]
        if race == OBSERVER:
            continue
        if controller == COMPUTER:
            computers += 1
        if controller not in HUMANS:
            continue
        name = _name(names[4 + i * 64:4 + (i + 1) * 64])
        if not name or name == f"Player{i + 1}" or name.lower() in seen:     # PlayerN = 게임이 넣는 빈 이름
            continue
        seen.add(name.lower())
        players.append(PlayerInfo(i, name, {1000: 0, 2000: 1}.get(race)))
    if computers:
        raise ReplayError("컴퓨터가 있는 경기는 저장하지 않습니다")
    if len(players) < 2:
        raise ReplayError("상대 플레이어 이름을 확인할 수 없어 저장하지 않습니다")
    game_map = initial[276:532].split(b"\0", 1)[0].decode("cp949", "replace").strip()[:200]
    return ReplayInfo(start=start, end=end, map_path=game_map, duration=duration, players=players)


def is_multiplayer(info: ReplayInfo) -> bool:
    """사람이 둘 이상이고 컴퓨터가 없는 경기."""
    return info.computers == 0 and len(info.players) >= 2
