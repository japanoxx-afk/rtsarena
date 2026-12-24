"""임진록2+ ESL 맵 미리보기 PNG + 맵 목록(esl_maps.json) 만들기 — 게임 폴더의 cusmap\\*.map 을 읽어 한 번 그리고 결과를 커밋한다.

    python tools/render_esl_map_previews.py "C:\\...\\[ESL]Syw2plus\\cusmap"

지도 파일(.map, 1,132,876바이트 고정)에서 쓰는 곳 (실측, 2026-12-12):
  +136  int32  인원
  +140  u16    가로 칸 수 (게임 맵 구조체 +0x8C 와 같은 값)
  +142  u16    세로 칸 수 (+0x8E)
  +144676 u16[180][180]  칸 속성 비트 — [가로][세로] 순 (180칸 단위로 가로 한 줄). 2 물, 4 얕은 물, 128 땅,
                         1 맨땅, 32 성벽·장애물, 64 언덕, 256 바위, 512 자원
그림은 게임 화면처럼 마름모로 돌린다: 칸 (x, y) → 화면 (x − y, x + y). 사이트 카드가 정사각형이라 세로로 누르지 않는다.

새 맵이 생기면 다시 실행하고, arena/static/maps/esl/ 와 arena/games/esl_maps.json 을 커밋한 뒤 NAS 에 올린다.
"""
from __future__ import annotations

import hashlib
import json
import struct
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
OUT_IMG = ROOT / "arena" / "static" / "maps" / "esl"
OUT_JSON = ROOT / "arena" / "games" / "esl_maps.json"
MAP_BYTES = 1132876
GRID = 180
ATTR = 144676
OUT_W = 480                     # 마름모 가로·세로 픽셀
BG = (25, 29, 39)


def image_name(name: str) -> str:
    """주소에 한글·괄호가 안 들어가게 이름의 해시로 (arena.games.esl.map_image 와 같은 규칙)."""
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:12] + ".png"


def color(v: int) -> tuple[int, int, int]:
    if v & 2:
        return (38, 74, 128)        # 물
    if v & 4:
        return (70, 120, 160)       # 얕은 물
    if v & 512:
        return (230, 200, 60)       # 자원
    if v & 256:
        return (125, 125, 125)      # 바위
    if v & 32:
        return (58, 66, 58)         # 성벽·장애물
    if v & 64:
        return (130, 105, 70)       # 언덕
    if v & 128:
        return (150, 140, 95) if v & 1 else (95, 140, 70)
    return BG


def read(data: bytes) -> tuple[int, int, int, Image.Image]:
    """(인원, 가로, 세로, 칸 그림 — 가로 = 그림의 세로줄)."""
    if len(data) != MAP_BYTES:
        raise ValueError(f"지도 파일 크기가 다릅니다 ({len(data)})")
    players = struct.unpack_from("<i", data, 136)[0]
    w, h = struct.unpack_from("<HH", data, 140)
    if not (1 <= w <= GRID and 1 <= h <= GRID):
        raise ValueError(f"지도 크기 이상 {w}x{h}")
    tiles = Image.new("RGB", (h, w))          # 열 = 세로(y), 행 = 가로(x)
    px = tiles.load()
    for x in range(w):
        row = struct.unpack_from(f"<{h}H", data, ATTR + x * GRID * 2)
        for y, v in enumerate(row):
            px[y, x] = color(v)
    return players, w, h, tiles


def iso(tiles: Image.Image, w: int, h: int, out_w: int = OUT_W) -> Image.Image:
    """칸 (x, y) → 화면 ((x − y)·tw/2, (x + y)·th/2), th = tw (정사각형 마름모). 위 꼭짓점 = 칸 (0, 0)."""
    tw = 2 * out_w / (w + h)
    th = tw
    size = (out_w, max(1, round((w + h) * th / 2)))
    # 화면 (sx, sy) → 칸: y = (sy/th − (sx − h·tw/2)/tw ), x = (sy/th + (sx − h·tw/2)/tw)  (칸 그림: 열 y, 행 x)
    coeffs = (-1 / tw, 1 / th, h / 2, 1 / tw, 1 / th, -h / 2)
    return tiles.transform(size, Image.AFFINE, coeffs, resample=Image.NEAREST, fillcolor=BG)


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    src = Path(sys.argv[1])
    OUT_IMG.mkdir(parents=True, exist_ok=True)
    catalog = []
    for path in sorted(src.glob("*.map")):
        name = path.stem
        try:
            players, w, h, tiles = read(path.read_bytes())
        except (OSError, ValueError) as e:
            print(f"건너뜀 {path.name}: {e}")
            continue
        img = iso(tiles, w, h)
        fn = image_name(name)
        img.save(OUT_IMG / fn, optimize=True)
        catalog.append({"name": name, "file": path.name, "image": fn, "width": img.width, "height": img.height,
                        "players": players, "size": [w, h]})
        print(f"{name}: {players}인 {w}x{h}")
    OUT_JSON.write_text(json.dumps(catalog, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(catalog)}개 → {OUT_JSON}")


if __name__ == "__main__":
    main()
