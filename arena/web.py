"""HTTP 서버: 전적 페이지(서버에서 HTML 생성) + 런처 업로드 API + 리플레이 다운로드 + 통합런처 에러리포트."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import re
import threading
import time
import urllib.parse
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import chat as chatmod
from . import usage as usage_mod
from . import games, online
from .config import Config
from .db import Database
from .games import esl, kuf, rakmu, wanggun
from .launcher_info import LauncherInfo
from .rakmu_server import RakmuServerSource
from . import mirror as mirror_mod
from .reports import (MAX_REPORT_BYTES, ReportError, ReportStore, attachment, compare_rkr, first_rkr, match_key,
                      report_text)
from .store import Store

log = logging.getLogger("arena.web")
SYNC_STATUS: dict = {"enabled": False}   # /healthz 에 보여 줌 (NAS 로그를 못 볼 때 원인 확인용)
STATIC = Path(__file__).resolve().parent / "static"
PER_PAGE = 20
# 배포마다 바뀌는 CSS 주소 (브라우저가 예전 CSS 를 1시간 동안 쓰지 않게)
CSS_VER = hashlib.sha1((STATIC / "app.css").read_bytes()).hexdigest()[:10]


def e(s) -> str:
    return escape("" if s is None else str(s), quote=True)


def q(s) -> str:
    return urllib.parse.quote(str(s), safe="")


def fmt_dur(sec) -> str:
    sec = int(sec or 0)
    return f"{sec // 60}분 {sec % 60}초"


# ---------------------------------------------------------------- 공통 틀
NAV = [("", "리더보드"), ("matches", "전적기록"), ("stats", "게임통계"), ("maps", "맵통계"), ("download", "다운로드")]


DISCORD_ICON = ('<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="currentColor" d="'
                'M19.3 5.3A17 17 0 0 0 15 4l-.5 1.1a15.6 15.6 0 0 0-5 0L9 4a17 17 0 0 0-4.3 1.3C2 9.4 1.3 13.4 1.6 17.3'
                'A17.2 17.2 0 0 0 6.9 20l1.1-1.8c-.6-.2-1.2-.5-1.7-.9l.4-.3a12.2 12.2 0 0 0 10.6 0l.4.3c-.5.4-1.1.7-1.7.9'
                'l1.1 1.8a17.1 17.1 0 0 0 5.3-2.7c.4-4.5-.7-8.5-3.1-12zM8.7 14.9c-1 0-1.9-1-1.9-2.1s.8-2.1 1.9-2.1'
                ' 1.9.9 1.9 2.1-.8 2.1-1.9 2.1zm6.6 0c-1 0-1.9-1-1.9-2.1s.8-2.1 1.9-2.1 1.9.9 1.9 2.1-.8 2.1-1.9 2.1z"/></svg>')


def discord_link(cfg: Config) -> str:
    url = getattr(cfg, "discord_url", "")   # 설정 파일이 예전 것이어도 페이지는 뜨게
    if not re.fullmatch(r"https://(discord\.gg|discord\.com/invite)/[A-Za-z0-9-]{2,40}", url or ""):
        return ""
    return (f'<a class="discord" href="{e(url)}" target="_blank" rel="noopener" title="디스코드 참여">'
            f'{DISCORD_ICON}<span>디스코드</span></a>')


def layout(cfg: Config, game: games.Game, active: str, body: str, title: str = "") -> str:
    opts = "".join(
        f'<option value="{g.key}"{" selected" if g.key == game.key else ""}{"" if g.ready else " disabled"}>'
        f'{e(g.title)}{"" if g.ready else " (준비 중)"}</option>' for g in games.GAMES)
    nav = "".join(
        f'<a href="/{game.key}/{p}"{" class=active" if p == active else ""}>{e(t)}</a>' for p, t in NAV)
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title or cfg.site_name)} · {e(game.title)}</title>
<link rel="stylesheet" href="/static/app.css?v={CSS_VER}"></head><body>
<div class="topbar"><div class="topin">
<a href="/{game.key}/" class="brand">{e(cfg.site_name)}</a>
<select class="gamesel" aria-label="게임 선택" onchange="location.href='/'+this.value+'/{active}'">{opts}</select>
<nav class="nav">{nav}</nav>{discord_link(cfg)}</div></div>
<div class="wrap">{body}</div>
<div class="sitefoot">{e(cfg.site_name)} · RTS 전적 기록 · 리플레이는 각 게임 런처가 경기 후 자동으로 올립니다</div>
</body></html>"""


def gmod(game_key: str):
    """게임별 해석 모듈 (RACES·맵 그림 등). 모듈이 없는 게임은 라크무 기본값."""
    g = games.get(game_key)
    return g.module if g and g.module else rakmu


def race_badge(game_key: str, race) -> str:
    mod = gmod(game_key)
    if not mod.RACES:
        return ""
    if isinstance(race, int) and 0 <= race < len(mod.RACES):
        return (f'<span class="rbadge" style="background:{mod.RACE_COLORS[race]}" '
                f'title="{e(mod.RACES[race])}">{e(mod.RACE_LETTERS[race])}</span>')
    return '<span class="rbadge rb-none" title="랜덤/기타">?</span>'


def race_name(game_key: str, race) -> str:
    return gmod(game_key).race_name(race)


def res_tag(r) -> str:
    return {"win": '<span class="res-w">W</span>', "lose": '<span class="res-l">L</span>',
            "draw": '<span class="res-d">D</span>'}.get(r, '<span class="res-u">-</span>')


def plink(game_key: str, name: str) -> str:
    return f'<a class="plink" href="/{game_key}/player/{q(name)}">{e(name)}</a>'


def pager(total: int, page: int, base: str, params: dict) -> str:
    pages = max(1, math.ceil(total / PER_PAGE))
    if pages <= 1:
        return ""

    def link(p, label=None, cls="pg"):
        qs = urllib.parse.urlencode({**{k: v for k, v in params.items() if v != ""}, "page": p})
        return f'<a class="{cls}" href="{base}?{qs}">{label or p}</a>'

    out = [link(page - 1, "‹") if page > 1 else '<span class="pg dis">‹</span>']
    for p in range(max(1, page - 3), min(pages, page + 3) + 1):
        out.append(f'<span class="pg on">{p}</span>' if p == page else link(p))
    out.append(link(page + 1, "›") if page < pages else '<span class="pg dis">›</span>')
    return f'<div class="pager">{"".join(out)}</div>'


def match_card(game_key: str, m: dict) -> str:
    ps = m["players"]
    if len(ps) == 2:
        a, b = ps
        if b.get("result") == "win" and a.get("result") != "win":
            a, b = b, a                    # 승자를 왼쪽에
        left = (f'<div class="mvside mvL {e(a.get("result") or "")}">{race_badge(game_key, a["race"])}'
                f'<span class="mvnm">{plink(game_key, a["name"])}</span>{res_tag(a.get("result"))}</div>')
        right = (f'<div class="mvside mvR {e(b.get("result") or "")}">{res_tag(b.get("result"))}'
                 f'<span class="mvnm">{plink(game_key, b["name"])}</span>{race_badge(game_key, b["race"])}</div>')
        vs = f'<div class="mvrow">{left}<div class="mvsep">vs</div>{right}</div>'
    else:
        items = "".join(
            f'<div class="mvside {e(p.get("result") or "")}">{race_badge(game_key, p["race"])}'
            f'<span class="mvnm">{plink(game_key, p["name"])}</span>{res_tag(p.get("result"))}</div>' for p in ps)
        vs = f'<div class="mvlist">{items}</div>'
    tag = '<span class="rktag rktag-rank">랭크게임</span>' if m["gametype"] == "rank" else \
        '<span class="rktag rktag-normal">일반게임</span>'
    src = {"server": "로비 서버 결과 (랭킹 반영)", "replay": "리플레이로 추정 (랭킹 미반영)"}.get(
        m.get("result_source"), "결과 미확인 (랭킹 미반영)")
    mod = gmod(game_key)
    if m["replays"]:
        dl = (f'<a class="rbtn" href="/download/{e(m["hash"])}" title="리플레이 다운로드">리플레이 ⬇</a>'
              f'<span class="dlbox" title="다운로드 수">{m["downloads"]}</span>')
    elif not getattr(mod, "HAS_REPLAYS", True):
        dl = '<span class="rbtn rbtn-off" title="이 게임은 아직 런처 리플레이 업로드를 지원하지 않습니다">리플레이 미지원</span>'
    else:
        dl = '<span class="rbtn rbtn-off" title="이 경기를 한 플레이어의 런처가 리플레이를 올리지 않았습니다">리플레이 없음</span>'
    dur = fmt_dur(m["duration"]) if m["duration"] else "시간 정보 없음"
    reps = "".join(
        f'<li><a href="/download/{e(m["hash"])}?r={r["id"]}">{e(r["filename"])}</a> '
        f'<span class="dim">{r["size"] // 1024}KB · {fmt_dur(r["duration"])} · 올린 사람 {e(r["uploader"] or "-")}</span></li>'
        for r in m["replays"])
    race_td = (lambda p: f'<td>{race_badge(game_key, p["race"])} {e(race_name(game_key, p["race"]))}</td>') if mod.RACES \
        else (lambda p: "")
    detail_players = "".join(
        f'<tr>{race_td(p)}<td>{plink(game_key, p["name"])}</td>'
        f'<td>{res_tag(p.get("result"))}</td><td class="dim">슬롯 {p["slot"] + 1}</td></tr>' for p in ps)
    played = m["played_at"][:16]
    rplist = (f'<div class="rplist">리플레이 ({len(m["replays"])}개, 같은 경기를 여러 플레이어가 올리면 모두 보관)<ul>{reps}</ul></div>'
              if getattr(mod, "HAS_REPLAYS", True) or m["replays"] else "")
    room = f' · 방 {e(m["room"])}' if m.get("room") else ""
    img = mod.map_image(m["map_name"])
    thumb = (f'<a class="mthumb" href="/{game_key}/maps#map={q(m["map_name"])}" title="맵 정보"><img src="{img}" alt="" loading="lazy"></a>'
             if img else "")
    return f"""<div class="mcard"><div class="mbody">
<div class="mmap">{thumb}<a class="mapnm" href="/{game_key}/matches?map={q(m['map_name'])}">{e(m['map_name'])}</a>
<div class="mapdur">{dur}</div></div>
<div class="mright">{vs}
<div class="mfoot"><span class="fdt">{e(played)}</span><div class="fbtns">{tag}{dl}</div></div></div></div>
<details class="mdet"><summary>상세보기</summary><div class="detin">
<table class="dtab"><tbody>{detail_players}</tbody></table>
<div class="dim">승패: {e(src)} · 경기 ID {e(m['hash'][:12])}{room}</div>
{rplist}
</div></details></div>"""


# ---------------------------------------------------------------- 페이지
def page_matches(cfg, store: Store, game, params) -> str:
    page = int(params.get("page") or 1) if str(params.get("page") or "1").isdigit() else 1
    f = {k: params.get(k, "") for k in ("player", "race", "map", "gametype")}
    if f["race"] and not f["race"].isdigit():
        f["race"] = ""
    total, rows = store.match_rows(game.key, f["player"], f["race"], f["map"], f["gametype"], page, PER_PAGE)
    mod = gmod(game.key)
    race_opts = "".join(f'<option value="{i}"{" selected" if f["race"] == str(i) else ""} style="color:{c}">■ {e(n)}</option>'
                        for i, (n, c) in enumerate(zip(mod.RACES, mod.RACE_COLORS)))
    race_field = (f'<div><label>종족</label><select name="race"><option value="">전체</option>{race_opts}</select></div>'
                  if mod.RACES else "")
    map_opts = "".join(f'<option value="{e(mp["map_name"])}"{" selected" if f["map"] == mp["map_name"] else ""}>'
                       f'{e(mp["map_name"])} ({mp["n"]})</option>' for mp in store.maps(game.key))
    gt = f["gametype"]
    form = f"""<form class="msearch" method="get" action="/{game.key}/matches">
<div><label>플레이어 닉네임</label><input name="player" value="{e(f['player'])}" placeholder="닉네임" autocomplete="off"></div>
{race_field}
<div><label>게임유형</label><select name="gametype"><option value="">전체</option>
<option value="rank"{" selected" if gt == "rank" else ""}>랭크게임</option>
<option value="normal"{" selected" if gt == "normal" else ""}>일반게임</option></select></div>
<div><label>맵</label><select name="map"><option value="">전체</option>{map_opts}</select></div>
<div class="fbtn"><button type="submit">검색</button><a class="reset" href="/{game.key}/matches">초기화</a></div></form>"""
    empty = ('아직 기록된 경기가 없습니다. 런처로 대전(사람 2명 이상) 리플레이가 올라오면 여기에 표시됩니다.'
             if getattr(mod, "HAS_REPLAYS", True) else
             '아직 기록된 경기가 없습니다. 인터넷 서버에서 대전(사람 2명 이상)을 마치면 1분 안에 여기에 표시됩니다.')
    cards = "".join(match_card(game.key, m) for m in rows) or f'<div class="empty">{e(empty)}</div>'
    body = (f'<div class="today">오늘 총 경기수: {store.today_count(game.key)} · 전체 {total}경기</div>{form}'
            f'{pager(total, page, f"/{game.key}/matches", f)}<div id="mlist">{cards}</div>'
            f'{pager(total, page, f"/{game.key}/matches", f)}')
    return layout(cfg, game, "matches", body, "전적기록")


def _rate(v) -> str:
    return "-" if v is None else f"{v:.1f}%"


def page_leaderboard(cfg, store, game, params) -> str:
    rows = store.leaderboard(game.key)
    trs = "".join(
        f'<tr><td class="rk">{r["rank"]}</td><td>{race_badge(game.key, r["main_race"])} {plink(game.key, r["name"])}</td>'
        f'<td class="num pts">{r["points"]}</td><td class="num">{r["w"]}</td><td class="num">{r["l"]}</td>'
        f'<td class="num">{r["d"]}</td><td class="num">{_rate(r["rate"])}</td>'
        f'<td class="dim">{e((r["last"] or "")[:16])}</td></tr>' for r in rows)
    note = getattr(gmod(game.key), "RULE_NOTE", "게임 내 랭킹과 같은 규칙")
    body = f"""<h1>리더보드</h1><p class="dim">점수 = 1000 + 승×10 − 패×10 ({e(note)}). 사람 2명 이상 경기만 집계합니다.</p>
<div class="tblwrap"><table class="tbl"><thead><tr><th>#</th><th>플레이어</th><th>점수</th><th>승</th><th>패</th><th>무</th><th>승률</th><th>최근 경기</th></tr></thead>
<tbody>{trs or '<tr><td colspan=8 class="empty">기록 없음</td></tr>'}</tbody></table></div>"""
    return layout(cfg, game, "", body, "리더보드")


def page_player(cfg, store, game, name, params) -> str:
    r = store.player(game.key, name)
    total, rows = store.match_rows(game.key, player="", page=1, per_page=10_000)
    mine = [m for m in rows if any(p["name"].lower() == name.lower() for p in m["players"])][:50]
    if r is None:
        head = f'<h1>{e(name)}</h1><div class="empty">랭킹에 들어간 경기(로비 서버 결과)가 아직 없습니다.</div>'
    else:
        rate = "-" if r["rate"] is None else f'{r["rate"]:.1f}%'
        head = (f'<h1>{race_badge(game.key, r["main_race"])} {e(r["name"])}</h1>'
                f'<div class="pstats"><div><b>{r["rank"]}</b>위</div><div><b>{r["points"]}</b>점</div>'
                f'<div><b>{r["w"]}</b>승 <b>{r["l"]}</b>패 <b>{r["d"]}</b>무</div><div>승률 <b>{rate}</b></div></div>')
    cards = "".join(match_card(game.key, m) for m in mine)
    return layout(cfg, game, "", head + f'<h2>최근 경기</h2><div id="mlist">{cards}</div>', name)


def page_stats_basic(cfg, store, game) -> str:
    """종족 정보가 없는 게임: 경기·플레이어 수, 무승부 비율, 경기 많은 플레이어, 요일·시간대."""
    st = store.basic_stats(game.key)
    h = st["head"]
    top = "".join(
        f'<tr><td>{plink(game.key, r["name"])}</td><td class="num">{r["n"]}</td><td class="num">{r["w"] or 0}</td>'
        f'<td class="num">{r["l"] or 0}</td><td class="num">{r["d"] or 0}</td></tr>' for r in st["top"])
    hours = "".join(f'<td class="num">{st["hours"].get(f"{hh:02d}", 0)}</td>' for hh in range(0, 24, 1))
    hhead = "".join(f"<th>{hh}</th>" for hh in range(24))
    body = f"""<h1>게임통계</h1>
<div class="pstats"><div><b>{h["n"] or 0}</b>경기</div><div><b>{h["players"] or 0}</b>명 참가</div>
<div>무승부 <b>{h["draws"] or 0}</b>경기</div><div>결과 미확인 <b>{h["unknown"] or 0}</b>경기</div></div>
<h2>경기를 많이 한 플레이어</h2><div class="tblwrap"><table class="tbl"><thead><tr><th>플레이어</th><th>경기</th><th>승</th><th>패</th><th>무</th></tr></thead>
<tbody>{top or '<tr><td colspan=5 class="empty">기록 없음</td></tr>'}</tbody></table></div>
<h2>시간대별 경기 수</h2><div class="tblwrap"><table class="tbl"><thead><tr>{hhead}</tr></thead><tbody><tr>{hours}</tr></tbody></table></div>
<p class="dim">이 게임은 서버가 종족을 알 수 없어 종족별 승률·상성은 없습니다.</p>"""
    return layout(cfg, game, "stats", body, "게임통계")


def page_stats(cfg, store, game, params) -> str:
    mod = gmod(game.key)
    if not mod.RACES:
        return page_stats_basic(cfg, store, game)
    st = store.race_stats(game.key)
    rows = ""
    for i, n in enumerate(mod.RACES):
        p = st["per"].get(i) or {"n": 0, "w": 0, "l": 0}
        w, l = p["w"] or 0, p["l"] or 0
        rate = f"{100 * w / (w + l):.1f}%" if w + l else "-"
        rows += f'<tr><td>{race_badge(game.key, i)} {e(n)}</td><td class="num">{p["n"]}</td><td class="num">{w}</td><td class="num">{l}</td><td class="num">{rate}</td></tr>'
    head = "".join(f"<th>vs {race_badge(game.key, j)}</th>" for j in range(len(mod.RACES)))
    grid = ""
    for i in range(len(mod.RACES)):
        cells = ""
        for j in range(len(mod.RACES)):
            w, l = st["vs"].get((i, j), (0, 0))
            cells += f'<td class="num">{f"{100 * w / (w + l):.0f}% <span class=dim>({w}-{l})</span>" if w + l else "-"}</td>'
        grid += f"<tr><th>{race_badge(game.key, i)} {e(mod.RACES[i])}</th>{cells}</tr>"
    body = f"""<h1>게임통계</h1><h2>종족별 승률</h2><div class="tblwrap"><table class="tbl"><thead><tr><th>종족</th><th>출전</th><th>승</th><th>패</th><th>승률</th></tr></thead>
<tbody>{rows}</tbody></table></div><h2>종족 상성 (1:1, 행 종족 기준 승률)</h2>
<div class="tblwrap"><table class="tbl"><thead><tr><th></th>{head}</tr></thead><tbody>{grid}</tbody></table></div>"""
    return layout(cfg, game, "stats", body, "게임통계")


def _map_list(store, game) -> list[dict]:
    """맵 카드 목록: 경기가 있는 맵(많은 순) 다음에 아직 경기가 없는 맵(맵 목록 순)."""
    mod = gmod(game.key)
    out, seen = [], set()
    for m in store.maps(game.key):
        out.append({**(mod.map_info(m["map_name"]) or {}), **m, "name": m["map_name"]})
        seen.add(m["map_name"])
    for c in mod.map_catalog():
        if c["name"] not in seen:
            out.append({**c, "n": 0, "avg_dur": None, "last": None, "ranked": 0})
    return out


def page_maps(cfg, store, game, params) -> str:
    cards = ""
    mod = gmod(game.key)
    for m in _map_list(store, game):
        img = mod.map_image(m["name"])
        thumb = f'<img src="{img}" alt="" loading="lazy">' if img else '<span class="mxnoimg">미리보기 없음</span>'
        badge = '<span class="mxrkbadge">랭크맵</span>' if m.get("ranked") else ""
        cnt = f'<b>{m["n"]}</b>경기' if m["n"] else "0경기"
        cards += (f'<div class="mxcard{"" if m["n"] else " mxempty"}" data-nm="{e(m["name"])}" tabindex="0" role="button">'
                  f'<div class="mxthumbwrap">{thumb}{badge}</div>'
                  f'<div class="mxti"><div class="mxnm" title="{e(m["name"])}">{e(m["name"])}</div>'
                  f'<div class="mxmeta">{cnt}</div></div></div>')
    body = f"""<div class="mxgrid">{cards or '<div class="empty">맵 정보 없음</div>'}</div>
<div id="mxmodal" class="mxmodal" hidden><button class="mxnav prev" title="이전 맵 (←)">‹</button>
<div class="mxbox" role="dialog" aria-modal="true"><div class="mxhd"><span id="mxtitle"></span>
<button class="mxx" title="닫기 (Esc)">✕</button></div><div class="mxbody" id="mxbody"></div></div>
<button class="mxnav next" title="다음 맵 (→)">›</button></div>
<script>{MAP_STATS_JS}{MAPS_JS.replace("__GAME__", game.key)}</script>"""
    return layout(cfg, game, "maps", body, "맵통계")


MAPS_JS = r"""
(function(){
var modal=document.getElementById('mxmodal'),body=document.getElementById('mxbody'),title=document.getElementById('mxtitle'),cur=null;
function cards(){return Array.prototype.slice.call(document.querySelectorAll('.mxcard'));}
function open(c){cur=c;var nm=c.getAttribute('data-nm');title.textContent=nm;modal.hidden=false;document.body.classList.add('mxlock');
 body.innerHTML='<div class="empty">불러오는 중…</div>';
 history.replaceState(null,'','#map='+encodeURIComponent(nm));
 fetch('/__GAME__/map/'+encodeURIComponent(nm)+'?frag=1').then(function(r){return r.text();})
  .then(function(t){if(cur!==c)return;body.innerHTML=t;body.scrollTop=0;mstatsInit(body);})
  .catch(function(){body.innerHTML='<div class="empty">불러오기 실패</div>';});}
function close(){modal.hidden=true;cur=null;document.body.classList.remove('mxlock');history.replaceState(null,'',location.pathname+location.search);}
function nav(d){var l=cards(),i=l.indexOf(cur);if(i<0)return;open(l[(i+d+l.length)%l.length]);}
var grid=document.querySelector('.mxgrid');
grid.addEventListener('click',function(ev){var c=ev.target.closest('.mxcard');if(c)open(c);});
grid.addEventListener('keydown',function(ev){var c=ev.target.closest('.mxcard');if(c&&(ev.key==='Enter'||ev.key===' ')){ev.preventDefault();open(c);}});
modal.addEventListener('click',function(ev){if(ev.target===modal||ev.target.closest('.mxx'))close();else if(ev.target.closest('.mxnav.prev'))nav(-1);else if(ev.target.closest('.mxnav.next'))nav(1);});
document.addEventListener('keydown',function(ev){if(modal.hidden)return;if(ev.key==='Escape')close();
 else if(ev.target.tagName!=='SELECT'&&ev.key==='ArrowLeft')nav(-1);else if(ev.target.tagName!=='SELECT'&&ev.key==='ArrowRight')nav(1);});
var h=decodeURIComponent((location.hash.match(/^#map=(.+)$/)||[])[1]||'');
if(h){var c=cards().filter(function(x){return x.getAttribute('data-nm')===h;})[0];if(c)open(c);}
})();
"""

# 통계 지표: 맵 조각 안의 JSON(참가자별 원자료)을 종족·상대 종족으로 걸러 승리 시/패배 시/전체 평균을 낸다.
MAP_STATS_JS = r"""
function mstatsInit(root){
 root.querySelectorAll('.mstats').forEach(function(m){
  if(m.__init)return;m.__init=1;
  var data=JSON.parse(m.querySelector('.mstats-data').textContent);
  var st={race:'all',opp:'all',view:'table'};
  function fmt(k,v){if(v==null)return '-';if(k==='dur'){v=Math.round(v);return Math.floor(v/60)+':'+('0'+v%60).slice(-2);}
   return v.toLocaleString('ko-KR',{maximumFractionDigits:1});}
  function avg(rows,k){var s=0,n=0;rows.forEach(function(r){var v=r[k];if(v!=null&&!(k==='dur'&&!v)){s+=v;n++;}});return n?s/n:null;}
  function draw(){
   var rows=data.entries.filter(function(r){return (st.race==='all'||String(r.race)===st.race)&&(st.opp==='all'||String(r.opp)===st.opp);});
   var groups={win:rows.filter(function(r){return r.result==='win';}),lose:rows.filter(function(r){return r.result==='lose';}),all:rows};
   var out='';
   if(st.view==='table'){
    out='<table class="mstbl"><thead><tr><th></th><th class="cw">승리 시</th><th class="cl">패배 시</th><th class="ca">전체</th></tr></thead><tbody>';
    data.metrics.forEach(function(mt){out+='<tr><th>'+mt[1]+'</th>'+['win','lose','all'].map(function(g){
      return '<td'+(g==='all'?' class="ca"':'')+'>'+fmt(mt[0],avg(groups[g],mt[0]))+'</td>';}).join('')+'</tr>';});
    out+='</tbody></table>';
   }else{
    out='<div class="msgraph">';
    data.metrics.forEach(function(mt){var v={win:avg(groups.win,mt[0]),lose:avg(groups.lose,mt[0]),all:avg(groups.all,mt[0])};
     var mx=Math.max(v.win||0,v.lose||0,v.all||0)||1;
     out+='<div class="msg"><div class="msgt">'+mt[1]+'</div>'+[['win','승리 시'],['lose','패배 시'],['all','전체']].map(function(g){
      return '<div class="msgr"><span class="msgl '+g[0]+'">'+g[1]+'</span><div class="msgb"><span class="'+g[0]+'" style="width:'+(100*(v[g[0]]||0)/mx)+'%"></span></div><span class="msgv">'+fmt(mt[0],v[g[0]])+'</span></div>';}).join('')+'</div>';});
    out+='</div>';
   }
   var nrep=rows.filter(function(r){return r.peak_army!=null;}).length;
   out+='<div class="msnote">대상 '+rows.length+'명 (승 '+groups.win.length+' · 패 '+groups.lose.length+')'+
     ' · 병력·유닛·건물은 리플레이가 있는 '+nrep+'명 기준'+(st.opp!=='all'?' · 상대 종족은 1:1 경기만':'')+'</div>';
   m.querySelector('.mstats-out').innerHTML=out;
  }
  m.addEventListener('click',function(ev){
   var b=ev.target.closest('[data-race]');if(b){st.race=b.getAttribute('data-race');
    m.querySelectorAll('[data-race]').forEach(function(x){x.classList.toggle('on',x===b);});draw();return;}
   var v=ev.target.closest('[data-view]');if(v){st.view=v.getAttribute('data-view');
    m.querySelectorAll('[data-view]').forEach(function(x){x.classList.toggle('on',x===v);});draw();}});
  m.querySelector('.msopp').addEventListener('change',function(ev){st.opp=ev.target.value;draw();});
  draw();
 });
}
"""

METRICS = [("dur", "평균 게임시간"), ("peak_army", "평균 최대 병력"), ("units_made", "평균 유닛 수 (누적)"),
           ("buildings_made", "평균 건물 수 (누적)")]


def _rate_cell(w: int, l: int) -> tuple[str, str]:
    """(배경 스타일, 글자) — 50% 보다 높으면 초록, 낮으면 빨강, 차이가 클수록 진하게."""
    rate = 100 * w / (w + l)
    a = min(abs(rate - 50) / 50, 1) * 0.55 + 0.12
    bg = (f"rgba(46,160,80,{a:.2f})" if rate > 50 else f"rgba(200,55,55,{a:.2f})" if rate < 50
          else "rgba(120,125,140,.22)")
    return f"background:{bg}", f'<b>{rate:.1f}%</b><span>{w}승 {l}패</span>'


def map_detail(store, game, name: str) -> str:
    """맵 하나의 통계 (맵통계 창 안에 들어가는 조각, /<game>/map/<이름>?frag=1)."""
    mod = gmod(game.key)
    info = mod.map_info(name) or {}
    st = store.map_stats(game.key, name)
    h = st["head"]
    races = range(len(mod.RACES))
    img = mod.map_image(name)
    pic = f'<img src="{img}" alt="{e(name)} 미리보기">' if img else '<span class="mxnoimg">미리보기 없음</span>'
    facts = ""
    if info:
        facts = " · ".join([f'{info["players"]}인', e(info["tileset"]), f'{info["size"][0]}×{info["size"][1]}',
                            f'금광 {info["gold"]}', f'우물 {info["wells"]}'])
        if not info.get("official"):
            facts += " · 추가 맵"

    # ---- 종족별 승률 (행 = 내 종족, 열 = 상대 종족)
    head_cells = "".join(f'<th class="mrh">{race_badge(game.key, j)}</th>' for j in races)
    body_rows = ""
    for i in races:
        p = st["per"].get(i) or {"n": 0, "w": 0, "l": 0, "d": 0}
        w, l, n = p["w"] or 0, p["l"] or 0, p["n"] or 0
        if w + l:
            rate = 100 * w / (w + l)
            cls = "up" if rate > 50 else "down" if rate < 50 else ""
            tot = f'<b class="{cls}">{rate:.1f}%</b>'
        else:
            tot = '<b class="dim">-</b>'
        cells = ""
        for j in races:
            if i == j:
                mir = st["mirror"].get(i, 0)
                cells += f'<td class="mrc mir" title="같은 종족 경기 수">{mir or "–"}</td>'
                continue
            cw, cl = st["vs"].get((i, j), (0, 0))
            if cw + cl:
                style, txt = _rate_cell(cw, cl)
                cells += f'<td class="mrc" style="{style}">{txt}</td>'
            else:
                cells += '<td class="mrc none">–</td>'
        body_rows += (f'<tr><th class="mrr">{race_badge(game.key, i)}</th>'
                      f'<td class="mrt">{tot}<span>{n}전 {w}승 {l}패</span></td>{cells}</tr>')
    unk = (st["per"].get(None) or {}).get("n")
    unk_note = f'<div class="msnote">종족을 모르는 참가 {unk}명은 빠져 있습니다 (리플레이가 없는 경기).</div>' if unk else ""
    matrix = f"""<table class="mrtbl"><thead><tr><th colspan="2" class="mrtot">총 진행게임 수<b>{h["n"] or 0}전</b></th>{head_cells}</tr></thead>
<tbody>{body_rows}</tbody></table>{unk_note}"""
    if not mod.RACES:
        matrix = f'<div class="pstats"><div><b>{h["n"] or 0}</b>경기</div></div>'
    sec1 = f"""<section class="msec"><h3>{"종족별 승률" if mod.RACES else "경기 수"}</h3><div class="mrwrap">
<div class="mrpic"><div class="mrimg">{pic}</div><div class="mrfacts">{facts}</div></div>
<div class="mrright">{matrix}</div></div></section>"""

    # ---- 통계 지표
    data = {"metrics": METRICS, "entries": st["entries"]}
    rbtns = '<button class="msrb on" data-race="all">전체</button>' + "".join(
        f'<button class="msrb" data-race="{i}"><span style="background:{mod.RACE_COLORS[i]}">{e(mod.RACES[i])}</span></button>'
        for i in races)
    opps = '<option value="all">전체</option>' + "".join(f'<option value="{i}">{e(mod.RACES[i])}</option>' for i in races)
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    sec2 = f"""<section class="msec mstats"><h3>통계 지표</h3>
<div class="msbar"><div class="msraces">{rbtns}</div><div class="msright"><label>상대 <select class="msopp">{opps}</select></label>
<div class="msview"><button class="on" data-view="table">표</button><button data-view="graph">그래프</button></div></div></div>
<div class="mstats-out"></div><script type="application/json" class="mstats-data">{blob}</script></section>"""

    # ---- 최근 경기 · 많이 이긴 플레이어
    recent = ""
    for m in st["recent"]:
        ps = '<span class="dim"> vs </span>'.join(
            f'{race_badge(game.key, p["race"])} {plink(game.key, p["name"])} {res_tag(p.get("result"))}' for p in m["players"])
        dur = fmt_dur(m["duration"]) if m["duration"] else ""
        recent += f'<tr><td class="dim">{e(m["played_at"][5:16])}</td><td>{ps}</td><td class="dim num">{dur}</td></tr>'
    top = "".join(
        f'<tr><td>{plink(game.key, t["name"])}</td><td class="num">{t["n"]}전</td>'
        f'<td class="num">{t["w"] or 0}승 {t["l"] or 0}패</td></tr>' for t in st["top"][:5])
    sec3 = ""
    if h["n"]:
        sec3 = f"""<section class="msec"><h3>최근 경기</h3><div class="mdcols">
<table class="mstbl small"><tbody>{recent}</tbody></table>
<table class="mstbl small"><thead><tr><th colspan="3">이 맵에서 많이 이긴 플레이어</th></tr></thead><tbody>{top}</tbody></table></div>
<a class="rbtn mdmore" href="/{game.key}/matches?map={q(name)}">이 맵 전적 모두 보기 →</a></section>"""
    return sec1 + sec2 + sec3


def page_map(cfg, store, game, name: str) -> str:
    body = (f'<p class="today"><a class="plink" href="/{game.key}/maps#map={q(name)}">← 맵통계</a></p><h1>{e(name)}</h1>'
            f'<div class="mxbody static">{map_detail(store, game, name)}</div>'
            f'<script>{MAP_STATS_JS}mstatsInit(document);</script>')
    return layout(cfg, game, "maps", body, name)


def _fmt_size(n) -> str:
    return f"{n / 1048576:.1f} MB" if n else ""


def page_download(cfg, game, launcher: dict | None = None) -> str:
    sections = ""
    if game.key == "rakmu" and cfg.rakmu_launcher_version_url:
        if launcher:
            meta = " · ".join(x for x in (f"v{launcher['version']}", _fmt_size(launcher.get("size"))) if x)
            sha = (f'<div class="dlurl">SHA256 <code>{e(launcher["sha256"])}</code></div>'
                   if launcher.get("sha256") else "")
            sections += f"""<div class="dlbox"><h2 class="dlh">최신 런처</h2>
<a class="dlbtn" href="/{game.key}/download/launcher">⬇ 최신 런처 받기 <span class="dlver">{e(meta)}</span></a>{sha}
<ul class="dlnote">
<li>항상 GitHub 의 최신 버전으로 연결됩니다. 이미 설치했다면 런처를 그냥 켜기만 해도 자동으로 업데이트됩니다.</li>
<li>이 주소를 공유해도 늘 최신 런처가 받아집니다: <code>/{game.key}/download/launcher</code></li>
</ul></div>"""
        else:
            sections += ('<div class="dlbox"><h2 class="dlh">최신 런처</h2>'
                         '<div class="empty">최신 런처 정보를 확인하는 중입니다. 잠시 뒤 새로고침하세요.</div></div>')
    if game.key == "samchun":
        rel = "https://github.com/japanoxx-afk/samchun/releases"
        sections += f"""<div class="dlbox"><h2 class="dlh">최신 런처</h2>
<a class="dlbtn" href="{rel}" target="_blank" rel="noopener">⬇ 삼국지천명2 런처 (GitHub 릴리스)</a>
<ul class="dlnote">
<li>맨 위 버전의 <code>launcher.exe</code> 를 받습니다. 이미 설치했다면 런처를 켜기만 해도 자동으로 업데이트됩니다.</li>
<li>런처 1.3.58 부터 인터넷 대전 리플레이가 이 사이트에 자동으로 올라옵니다.</li>
</ul></div>"""
    if game.key == "iop":
        sections += """<div class="dlbox"><h2 class="dlh">통합런처 (RTS-Arena)</h2>
<a class="dlbtn" href="https://github.com/japanoxx-afk/rts-arena-launcher/releases/latest" target="_blank" rel="noopener">⬇ RTS-Arena 통합런처 (GitHub 릴리스)</a>
<ul class="dlnote">
<li>통합런처에서 임팩트 오브 파워를 설치·실행하면 브레인넷(인터넷 대전) 서버에 바로 접속합니다.</li>
<li>사람끼리 3분 넘게 한 대전은 게임이 끝나면 1분 안에 이 사이트 전적에 올라옵니다.</li>
</ul></div>"""
    if game.key == "wanggun":
        sections += f"""<div class="dlbox"><h2 class="dlh">최신 런처</h2>
<a class="dlbtn" href="{wanggun.RELEASES_URL}" target="_blank" rel="noopener">⬇ 태조왕건 런처 (GitHub 릴리스)</a>
<ul class="dlnote">
<li>맨 위 버전의 런처 exe 를 받습니다. 런처의 IP 칸에 서버 주소를 넣고 <b>IP 적용</b> 을 누르면 인터넷 서버로 접속합니다.</li>
<li>사람끼리 한 대전은 게임이 끝나면 1분 안에 이 사이트 전적에 올라옵니다 (리플레이는 아직 미지원).</li>
</ul></div>"""
    if game.key == "esl":
        sections += f"""<div class="dlbox"><h2 class="dlh">최신 런처</h2>
<a class="dlbtn" href="{esl.RELEASES_URL}" target="_blank" rel="noopener">⬇ 임진록2+ ESL 런처 (GitHub 릴리스)</a>
<ul class="dlnote">
<li><code>ESLLauncher.exe</code> 를 게임 폴더에 두고 실행합니다. 이미 설치했다면 런처를 켜기만 해도 자동으로 업데이트됩니다.</li>
<li>HQNET 인터넷 대전의 승패는 게임이 끝나면 1~2분 안에 이 사이트 전적에 올라오고, 리플레이는 런처가 자동으로 올립니다.</li>
</ul></div>"""
    if game.key == "kuf":
        sections += f"""<div class="dlbox"><h2 class="dlh">최신 런처</h2>
<a class="dlbtn" href="{kuf.RELEASES_URL}" target="_blank" rel="noopener">⬇ 킹덤언더파이어 리플레이 런처 (GitHub 릴리스)</a>
<ul class="dlnote">
<li><code>KUFReplayLauncher.exe</code> 를 받아 실행하고, 런처의 <b>게임 실행</b> 으로 Steam 판 게임을 켭니다.</li>
<li>사람끼리 한 멀티플레이는 경기가 끝나면 런처가 리플레이를 자동으로 올립니다. 컴퓨터가 있는 경기는 올리지 않습니다.</li>
<li>리플레이에 승패가 없어 리더보드 점수에는 들어가지 않습니다.</li>
</ul></div>"""
    url = cfg.install_url(game.key)
    if url and urllib.parse.urlsplit(url).scheme in ("http", "https"):
        btn = (f'<a class="dlbtn" href="{e(url)}" target="_blank" rel="noopener">⬇ {e(game.title)} 설치파일 받기</a>'
               f'<div class="dlurl">{e(url)}</div>')
    else:
        btn = '<div class="empty">설치파일 링크를 준비 중입니다.</div>'
    sections += f"""<div class="dlbox"><h2 class="dlh">게임 설치파일</h2>{btn}
<ul class="dlnote">
<li>링크를 누르면 NAS 공유 페이지가 새 창으로 열립니다. 거기서 파일을 골라 다운로드하세요.</li>
{"<li>사람끼리 한 대전은 경기가 끝나면 런처가 리플레이를 이 사이트에 자동으로 올립니다.</li>" if getattr(gmod(game.key), "HAS_REPLAYS", True) else ""}
</ul></div>"""
    return layout(cfg, game, "download", f"<h1>{e(game.title)} 다운로드</h1>{sections}", title="다운로드")


def page_not_ready(cfg, game) -> str:
    return layout(cfg, game, "", f'<h1>{e(game.title)}</h1><div class="empty">이 게임의 전적 기록은 준비 중입니다.</div>')


# ---------------------------------------------------------------- 요청 처리
class Handler(BaseHTTPRequestHandler):
    mirror = None
    server_version = "RtsArena/1.0"
    timeout = 30          # 느리거나 멈춘 연결이 스레드를 계속 붙잡지 않게
    cfg: Config
    store: Store

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def html(self, s: str, code: int = 200):
        self._send(code, s.encode("utf-8"), "text/html; charset=utf-8")

    def json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def redirect(self, to: str):
        self._send(302, b"", "text/plain", {"Location": to})

    def not_found(self):
        g = games.get(games.DEFAULT)
        self.html(layout(self.cfg, g, "", '<h1>404</h1><div class="empty">페이지를 찾을 수 없습니다.</div>'), 404)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self._route_get()
        except Exception:  # noqa: BLE001
            log.exception("GET %s 실패", self.path)
            self._send(500, "서버 오류".encode("utf-8"), "text/plain; charset=utf-8")

    def _route_get(self):
        u = urllib.parse.urlsplit(self.path)
        params = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        parts = [urllib.parse.unquote(p) for p in u.path.split("/") if p]
        if not parts:
            return self.redirect(f"/{games.DEFAULT}/matches")
        if parts[0] == "admin" and len(parts) >= 2 and parts[1] == "reports":
            return self._admin_reports(parts[2:], params)
        if parts[0] == "admin" and len(parts) <= 2 and parts[1:] in ([], ["stats"]):
            return self._admin_stats(parts[1:], params)
        if parts[0] == "download" and len(parts) == 4 and parts[1] == "arena" and parts[3] == "RTS-Arena-Setup.exe" \
                and parts[2].startswith("v"):
            return self._mirror(parts[2][1:])
        if parts[0] == "r" and len(parts) == 3:
            return self._shared_report(parts[1], parts[2])
        if parts[0] == "healthz":
            # DB 가 실제로 응답해야 healthy (멈추면 Portainer 에서 unhealthy 로 보인다)
            try:
                self.store.db.one("SELECT 1")
            except Exception as e:  # noqa: BLE001
                return self.json({"ok": False, "error": str(e)}, 503)
            return self.json({"ok": True, "sync": SYNC_STATUS,
                              "mirror": self.mirror.status if self.mirror is not None else None})
        if parts[0] == "static" and 2 <= len(parts) <= 4 and all(re.fullmatch(r"[\w-][\w.-]*", x) for x in parts[1:]):
            f = STATIC.joinpath(*parts[1:])
            if f.is_file():
                ctype = {"css": "text/css", "js": "text/javascript", "png": "image/png", "svg": "image/svg+xml"}.get(
                    f.suffix[1:], "application/octet-stream")
                return self._send(200, f.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text") else ""),
                                  {"Cache-Control": "public, max-age=3600"})
            return self.not_found()
        if parts[0] == "download" and len(parts) == 2:
            rid = int(params["r"]) if params.get("r", "").isdigit() else None
            got = self.store.replay_for_download(parts[1], rid)
            if not got or not got[0].is_file():
                return self.not_found()
            path, fname = got
            disp = f"attachment; filename=\"replay{Path(fname).suffix}\"; filename*=UTF-8''{q(fname)}"
            return self._send(200, path.read_bytes(), "application/octet-stream", {"Content-Disposition": disp})
        if parts == ["api", "chat"]:
            return self._send(200, json.dumps(self._chat_reply(params.get("after")), ensure_ascii=False).encode(),
                              "application/json; charset=utf-8", {"Cache-Control": "no-store"})
        if parts == ["api", "online"]:
            return self._send(200, json.dumps(online.snapshot(self.presence, self.servers, self.chat), ensure_ascii=False).encode(),
                              "application/json; charset=utf-8", {"Cache-Control": "no-store"})
        if parts[0] == "api" and len(parts) == 3 and parts[2] == "matches.json":
            g = games.get(parts[1])
            if not g:
                return self.json({"error": "unknown game"}, 404)
            total, rows = self.store.match_rows(g.key, page=int(params.get("page", 1) or 1) if str(params.get("page", "1")).isdigit() else 1,
                                                per_page=50)
            return self.json({"total": total, "matches": rows})
        game = games.get(parts[0])
        if not game:
            return self.not_found()
        if not game.ready:
            return self.html(page_not_ready(self.cfg, game))
        sub = parts[1] if len(parts) > 1 else ""
        if sub == "":
            return self.html(page_leaderboard(self.cfg, self.store, game, params))
        if sub == "matches":
            return self.html(page_matches(self.cfg, self.store, game, params))
        if sub == "stats":
            return self.html(page_stats(self.cfg, self.store, game, params))
        if sub == "download" and len(parts) == 3 and parts[2] == "launcher" and game.key == "rakmu":
            info = self.launcher.get()
            if not info:
                return self.not_found()
            return self._send(302, b"", "text/plain", {"Location": info["url"], "Cache-Control": "no-store"})
        if sub == "download" and len(parts) == 2:
            return self.html(page_download(self.cfg, game, self.launcher.get() if game.key == "rakmu" else None))
        if sub == "maps":
            return self.html(page_maps(self.cfg, self.store, game, params))
        if sub == "map" and len(parts) == 3:
            if params.get("frag"):
                return self.html(map_detail(self.store, game, parts[2]))
            return self.html(page_map(self.cfg, self.store, game, parts[2]))
        if sub == "player" and len(parts) == 3:
            return self.html(page_player(self.cfg, self.store, game, parts[2], params))
        return self.not_found()

    # ------------------------------------------------------------ 에러리포트
    def client_ip(self) -> str:
        """실제 접속 IP. NAS 역방향 프록시(https://akansas.synology.me/ → 이 컨테이너)를 거치면 바로 앞 주소가
        NAS(사설/루프백)이므로, 그때만 X-Forwarded-For / X-Real-IP 를 믿는다 (밖에서 꾸민 헤더는 무시)."""
        import ipaddress
        peer = self.client_address[0]
        try:
            trusted = ipaddress.ip_address(peer).is_private or ipaddress.ip_address(peer).is_loopback
        except ValueError:
            trusted = False
        if trusted:
            # X-Real-IP 는 프록시가 새로 쓰는 값이다. X-Forwarded-For 는 밖에서 보낸 값 뒤에 프록시가 덧붙이므로
            # **맨 뒤**가 실제 주소다 (맨 앞을 믿으면 꾸민 헤더로 IP 한도를 피할 수 있었다).
            fwd = (self.headers.get("X-Real-IP") or "").strip() or \
                  (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            try:
                return str(ipaddress.ip_address(fwd))
            except ValueError:
                pass
        return peer

    def _admin_ok(self) -> bool:
        """HTTP Basic 인증: 아이디는 아무거나, 비밀번호 = ARENA_ADMIN_TOKEN.
        같은 IP 가 10분에 10번 틀리면 그동안 맞는 비밀번호도 받지 않는다 (비밀번호 맞히기 막기)."""
        want = self.cfg.admin_token
        auth = self.headers.get("Authorization", "")
        if not (want and auth.startswith("Basic ")):
            return False
        ip, now = self.client_ip(), time.time()
        fails = [t for t in ADMIN_FAILS.get(ip, []) if now - t < ADMIN_FAIL_WINDOW]
        if len(fails) >= ADMIN_FAIL_LIMIT:
            ADMIN_FAILS[ip] = fails
            return False
        try:
            _, _, pw = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            pw = ""
        if hmac.compare_digest(pw.encode(), want.encode()):
            return True
        ADMIN_FAILS[ip] = fails + [now]
        if len(ADMIN_FAILS) > 10000:
            ADMIN_FAILS.clear()
        log.warning("관리 화면 비밀번호 틀림: %s (%d번째)", ip, len(fails) + 1)
        return False

    def _admin_gate(self) -> bool:
        """관리 화면 공통: 비밀번호가 설정돼 있고 맞으면 True. 아니면 응답을 보내고 False."""
        if not self.cfg.admin_token:
            self.not_found()
            return False
        if not self._admin_ok():
            self._send(401, "로그인이 필요합니다".encode("utf-8"), "text/plain; charset=utf-8",
                       {"WWW-Authenticate": 'Basic realm="RTS ARENA reports", charset="UTF-8"'})
            return False
        return True

    def _admin_stats(self, rest, params):
        """/admin = 관리 화면 첫 장, /admin/stats = 이용 통계 (날짜별·게임별)."""
        if not self._admin_gate():
            return None
        if not rest:
            return self.html(_admin_page(self.cfg, "관리", ADMIN_HOME))
        try:
            days = min(max(int(params.get("days", "30")), 1), 365)
        except ValueError:
            days = 30
        try:
            rows = self.usage.days(days)
            return self.html(page_usage(self.cfg, rows, match_days(self.store.db, rows[-1]["day"]),
                                        online.snapshot(self.presence, self.servers), self.usage.started, days))
        except Exception:  # noqa: BLE001 — 관리 화면: 빈 화면 대신 까닭을 보여 준다
            import traceback
            log.exception("이용 통계 화면 오류")
            return self.html(_admin_page(self.cfg, "이용 통계", "<h1>이용 통계</h1><p>화면을 만들다 오류가 났습니다. "
                                         "아래 글을 그대로 전해 주세요.</p><pre class=rpt>" + e(traceback.format_exc()) + "</pre>"), 500)

    def _admin_reports(self, rest, params):
        if not self._admin_gate():
            return None
        if not rest:
            return self.html(page_reports(self.cfg, self.reports.recent()))
        rid = rest[0]
        raw = rid.endswith(".json")
        rec = self.reports.load(rid[:-5] if raw else rid)
        if not rec:
            return self.not_found()
        if len(rest) == 3 and rest[1] == "file" and rest[2].isdigit():      # 첨부 받기
            got = attachment(rec.get("report", {}), int(rest[2]))
            if not got:
                return self.not_found()
            name, body = got
            disp = (f'attachment; filename="report-{rec["id"]}-{rest[2]}"; '
                    f"filename*=UTF-8''{urllib.parse.quote(name)}")
            return self._send(200, body, "application/octet-stream", {"Content-Disposition": disp})
        if len(rest) > 1:
            return self.not_found()
        if raw:
            body = json.dumps(rec, ensure_ascii=False, indent=2).encode("utf-8")
            return self._send(200, body, "application/json; charset=utf-8",
                              {"Content-Disposition": f'attachment; filename="report-{rec["id"]}.json"'})
        r = rec.get("report", {})
        peers = self.reports.same_match(rec["id"], match_key(r))
        compare = None
        mine = first_rkr(r)
        if mine and peers:
            for p in peers:
                other = self.reports.load(p["id"])
                theirs = first_rkr(other.get("report", {})) if other else None
                if theirs:
                    try:
                        compare = (p["id"], compare_rkr(mine, theirs))
                    except Exception as exc:  # noqa: BLE001 — 깨진 리플레이: 비교만 생략
                        compare = (p["id"], {"error": str(exc)})
                    break
        host = self.headers.get("Host", "")
        proto = self.headers.get("X-Forwarded-Proto") or ("http" if host.split(":")[0] in ("localhost", "127.0.0.1") else "https")
        share = f"{proto}://{host}/r/{rec['id']}/{self.reports.share_key(rec['id'])}" if host else f"/r/{rec['id']}/{self.reports.share_key(rec['id'])}"
        return self.html(page_report(self.cfg, rec, peers, compare, share))

    def _mirror(self, ver: str):
        """통합런처 설치 프로그램 사본 (옛 런처가 GitHub 인증서를 확인하지 못하는 PC 용) — arena/mirror.py."""
        if self.mirror is None:
            return self.not_found()
        path = self.mirror.request(ver)
        if path is None:
            if not mirror_mod.VERSION_RE.fullmatch(ver):
                return self.not_found()
            return self._send(503, "설치 프로그램을 준비하고 있습니다. 1~2분 뒤 다시 시도하세요.".encode("utf-8"),
                              "text/plain; charset=utf-8", {"Retry-After": "60"})
        return mirror_mod.send_file(self, path, "RTS-Arena-Setup.exe")

    def _shared_report(self, rid: str, key: str):
        """분석 링크: 열쇠가 맞으면 로그인 없이 리포트 글. 틀리면 그냥 404 (번호가 있는지도 알려 주지 않는다)."""
        rec = self.reports.load_shared(rid, key)
        if not rec:
            return self.not_found()
        peers = self.reports.same_match(rec["id"], match_key(rec.get("report", {})))
        return self._send(200, report_text(rec, peers).encode("utf-8"), "text/plain; charset=utf-8",
                          {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store",
                           "Referrer-Policy": "no-referrer"})

    def _post_report(self, n: int):
        if n <= 0 or n > MAX_REPORT_BYTES:
            self.close_connection = True
            return self.json({"ok": False, "message": "리포트 크기가 올바르지 않습니다"}, 413)
        data = self.rfile.read(n)
        # 토큰 검사는 ARENA_REPORTS_TOKEN 을 따로 정했을 때만 한다. 리포트는 배포된 exe 누구나 보내는 것이라
        # exe 에 넣는 토큰은 비밀이 될 수 없고, 토큰이 안 맞는 런처(빌드 때 Secret 없음)에서 리포트가 막히면
        # 정작 문제를 알 수 없다 → IP 당 시간 한도·크기 한도·보관 한도로 보호한다 (접속자 하트비트와 같은 방식).
        if self.cfg.reports_token:
            got = self.headers.get("X-Arena-Token", "")
            if not hmac.compare_digest(got.encode(), self.cfg.reports_token.encode()):
                return self.json({"ok": False, "message": "에러리포트 토큰이 맞지 않습니다"}, 401)
        ip = self.client_ip()
        if not self.reports.allow(ip):
            return self.json({"ok": False, "message": "잠시 후 다시 보내 주세요 (전송이 너무 잦습니다)"}, 429)
        try:
            report = ReportStore.parse(data)
            rid = self.reports.save(report, ip)
        except ReportError as exc:
            return self.json({"ok": False, "message": str(exc)}, 422)
        except Exception:  # noqa: BLE001
            log.exception("에러리포트 저장 실패")
            return self.json({"ok": False, "message": "서버 오류"}, 500)
        log.info("report %s from %s (%s %s)", rid, ip, report.get("app"), report.get("app_version"))
        key = self.reports.share_key(rid)
        return self.json({"ok": True, "id": rid, "share": f"/r/{rid}/{key}"})   # 런처가 리포트 주소에 붙인다

    def _post_presence(self, n: int):
        """통합런처 하트비트 → 지금 접속자 수를 바로 돌려준다 (런처는 이 요청 하나로 표시까지 한다)."""
        if n <= 0 or n > 4096:
            self.close_connection = True
            return self.json({"ok": False, "message": "크기가 올바르지 않습니다"}, 413)
        data = self.rfile.read(n)
        # 토큰은 요구하지 않는다: 저장하지 않는 익명 숫자뿐이고, 한 IP 당 20명까지만 센다 (Presence).
        # 토큰 없이 빌드된 통합런처도 접속자를 보이게 하기 위함.
        try:
            body = json.loads(data.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            return self.json({"ok": False, "message": "JSON 이 아닙니다"}, 422)
        err = self.presence.beat(body, self.client_ip())
        if err:
            return self.json({"ok": False, "message": err}, 429 if "제한" in err else 422)
        if not body.get("leave"):
            me = self.presence.get(str(body.get("id", "")))
            if me:
                self.usage.beat(str(body.get("id", "")), me["game"], me["playing"], self.presence.counts()["online"])
        return self.json(online.snapshot(self.presence, self.servers, self.chat))

    def _post_chat(self, n: int):
        """채팅 글 쓰기·접속 알림. 접속자(하트비트를 보낸 익명 설치 ID)만 쓸 수 있다. 응답 = after 뒤의 글."""
        if n <= 0 or n > 4096:
            self.close_connection = True
            return self.json({"ok": False, "message": "크기가 올바르지 않습니다"}, 413)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            return self.json({"ok": False, "message": "JSON 이 아닙니다"}, 422)
        cid = str(body.get("id", "")).lower()
        if not self.presence.has(cid):
            return self.json({"ok": False, "message": "접속자 확인이 아직 안 됐습니다. 잠시 뒤에 다시 보내세요"}, 403)
        if body.get("event") == "enter":
            self.chat.enter(cid, body.get("nick"), str(body.get("game", "")))
        else:
            err = self.chat.post(cid, self.client_ip(), body.get("nick"), body.get("text"))
            if err:
                return self.json({"ok": False, "message": err}, 429 if "잠시" in err else 422)
        return self.json(self._chat_reply(body.get("after")))

    def _chat_reply(self, after) -> dict:
        """after 뒤의 글 + 지금 접속 중인 사람들의 닉네임 (채팅 창의 접속자 목록)."""
        return {**self.chat.since(after), "users": self.presence.nicks()}

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        parts = [p for p in u.path.split("/") if p]
        if parts == ["api", "chat"]:
            try:
                return self._post_chat(int(self.headers.get("Content-Length", "0") or 0))
            except ValueError:
                return self.json({"ok": False, "message": "크기가 올바르지 않습니다"}, 413)
            except Exception:  # noqa: BLE001
                log.exception("POST /api/chat 실패")
                return self.json({"ok": False, "message": "서버 오류"}, 500)
        if parts == ["api", "presence"]:
            try:
                return self._post_presence(int(self.headers.get("Content-Length", "0") or 0))
            except ValueError:
                return self.json({"ok": False, "message": "크기가 올바르지 않습니다"}, 413)
            except Exception:  # noqa: BLE001
                log.exception("POST /api/presence 실패")
                return self.json({"ok": False, "message": "서버 오류"}, 500)
        if parts == ["api", "reports"]:
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            try:
                return self._post_report(n)
            except Exception:  # noqa: BLE001
                log.exception("POST /api/reports 실패")
                return self.json({"ok": False, "message": "서버 오류"}, 500)
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        limit = getattr(gmod(parts[1]) if len(parts) == 3 else rakmu, "MAX_REPLAY_BYTES", rakmu.MAX_REPLAY_BYTES)
        if n <= 0 or n > limit:
            self.close_connection = True
            return self.json({"ok": False, "status": "rejected", "message": "파일 크기가 올바르지 않습니다"}, 413)
        # 본문을 먼저 다 읽는다: 읽지 않고 401 을 보내면 런처 쪽 전송이 끊겨(연결 재설정)
        # '토큰 오류' 대신 '네트워크 오류'로 보인다 (테스트에서 확인).
        data = self.rfile.read(n)
        if len(parts) != 3 or parts[0] != "api" or parts[2] != "replays":
            return self.json({"ok": False, "message": "not found"}, 404)
        if self.cfg.upload_token:
            got = self.headers.get("X-Arena-Token", "")
            if not hmac.compare_digest(got.encode(), self.cfg.upload_token.encode()):
                return self.json({"ok": False, "status": "rejected", "message": "업로드 토큰이 맞지 않습니다"}, 401)
        fname = urllib.parse.unquote(self.headers.get("X-Filename", ""))
        uploader = urllib.parse.unquote(self.headers.get("X-Uploader", ""))
        try:
            res = self.store.ingest(parts[1], data, fname, uploader)
        except Exception:  # noqa: BLE001
            log.exception("업로드 처리 실패")
            return self.json({"ok": False, "status": "error", "message": "서버 오류"}, 500)
        log.info("upload %s by %r: %s %s", fname, uploader, res.status, res.message)
        code = 200 if res.ok else 422
        return self.json({"ok": res.ok, "status": res.status, "message": res.message, "match": res.match_hash,
                          "url": f"/{parts[1]}/matches" if res.ok else ""}, code)


ADMIN_FAILS: dict = {}                # IP -> 관리 화면 비밀번호를 틀린 시각들
ADMIN_FAIL_LIMIT, ADMIN_FAIL_WINDOW = 10, 600.0


# ---------------------------------------------------------------- 에러리포트 관리 화면
def _admin_page(cfg, title: str, body: str) -> str:
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>{e(title)} — {e(cfg.site_name)}</title><link rel="stylesheet" href="/static/app.css?v={CSS_VER}">
<style>.rep td,.rep th{{padding:6px 10px;text-align:left;vertical-align:top}} .rep tr:nth-child(even){{background:rgba(255,255,255,.03)}}
pre.rpt{{white-space:pre-wrap;word-break:break-all;background:rgba(0,0,0,.25);padding:12px;border-radius:6px;font-size:12px;max-height:600px;overflow:auto}}
.kv td{{padding:3px 12px 3px 0}} .kv td:first-child{{opacity:.7}}</style></head>
<body><main style="max-width:1200px;margin:0 auto;padding:24px">
<nav style="margin-bottom:14px;padding-bottom:10px;border-bottom:1px solid rgba(255,255,255,.15)">
<a href="/admin/stats"><b>이용 통계</b></a> &nbsp;·&nbsp; <a href="/admin/reports"><b>에러리포트</b></a> &nbsp;·&nbsp; <a href="/">사이트</a></nav>
{body}</main></body></html>"""


def page_reports(cfg, rows: list[dict]) -> str:
    if not rows:
        return _admin_page(cfg, "에러리포트", '<h1>에러리포트</h1><div class="empty">아직 받은 리포트가 없습니다.</div>')
    counts: dict = {}
    for r in rows:
        if r.get("match"):
            counts[r["match"]] = counts.get(r["match"], 0) + 1
    trs = "".join(
        f'<tr><td><a href="/admin/reports/{e(r["id"])}">{e(r["id"])}</a></td><td>{e(r["received"])}</td>'
        f'<td>{e(r["game"])}</td><td>{e(r["app_version"])}</td><td>{e(KINDS.get(r["kind"], r["kind"]))}</td>'
        f'<td>{e(r["title"])}</td><td>{e(r["description"])}</td>'
        f'<td>{"📎" + str(r["files"]) if r.get("files") else ""}'
        f'{" · 같은 경기 " + str(counts[r["match"]]) + "건" if counts.get(r.get("match"), 0) > 1 else ""}</td>'
        f'<td>{e(r["ip"])}</td></tr>' for r in rows)
    return _admin_page(cfg, "에러리포트", f"""<h1>에러리포트 <small>최근 {len(rows)}개</small></h1>
<table class="rep"><tr><th>번호</th><th>받은 시각</th><th>게임</th><th>런처</th><th>종류</th><th>오류</th><th>사용자 설명</th><th>첨부</th><th>IP</th></tr>{trs}</table>""")


ADMIN_HOME = """<h1>관리</h1><ul style="line-height:2">
<li><a href="/admin/stats">이용 통계</a> — 하루 접속자, 게임별 이용, 방 생성, 경기 수</li>
<li><a href="/admin/reports">에러리포트</a></li></ul>"""


def match_days(db, since: str) -> dict:
    """경기 기록(DB)을 날짜·게임별로: {(날짜, 게임 키): {"matches": n, "players": n}}. since = 'YYYY-MM-DD' 부터."""
    out = {}
    for r in db.q("SELECT substr(played_at,1,10) AS d, game, COUNT(*) AS n FROM matches "
                  "WHERE played_at >= ? GROUP BY d, game", (since,)):
        out[(r["d"], r["game"])] = {"matches": r["n"], "players": 0}
    for r in db.q("SELECT substr(m.played_at,1,10) AS d, m.game AS game, COUNT(DISTINCT p.name COLLATE NOCASE) AS n "
                  "FROM matches m JOIN match_players p ON p.match_id = m.id "
                  "WHERE m.played_at >= ? GROUP BY d, m.game", (since,)):
        out.setdefault((r["d"], r["game"]), {"matches": 0, "players": 0})["players"] = r["n"]
    return out


def page_usage(cfg, rows: list, matches: dict, now: dict, started: str, days: int) -> str:
    """이용 통계. rows = usage.Usage.days() (오늘부터 거꾸로), matches = match_days(), now = online.snapshot()."""
    def n(v, dash=True):
        return "<td class=num>" + (f"{v:,}" if v else ("·" if dash else "0")) + "</td>"

    keys = [g.key for g in games.GAMES]
    for r in rows:                       # 사이트에 전적은 없지만 서버·런처에 보이는 게임 (삼국통일 등)
        for k in list(r["servers"]) + list(r["play"]) + list(r["view"]):
            if k != "*" and k not in keys:
                keys.append(k)
    name = lambda k: (games.get(k).title if games.get(k) else chatmod.game_name(k))  # noqa: E731
    wd = "월화수목금토일"

    def day_label(day):
        try:
            return f"{day} ({wd[dt.date.fromisoformat(day).weekday()]})"
        except ValueError:
            return day

    # 지금
    live = now.get("launcher", {})
    srv_now = "".join(
        f"<tr><td>{e(name(k))}</td>{n(v.get('online'), False) if v.get('ok') else '<td class=num>확인 불가</td>'}"
        f"{n(v.get('rooms'))}{n(v.get('in_game'))}{n(live.get('playing', {}).get(_launcher_id(k)))}</tr>"
        for k, v in sorted(now.get("servers", {}).items(), key=lambda kv: keys.index(kv[0]) if kv[0] in keys else 99))
    # 날짜별 합계
    total_rows = ""
    for r in rows:
        m = sum(v["matches"] for (d, _), v in matches.items() if d == r["day"])
        made = sum(s["rooms_made"] for s in r["servers"].values())
        srv_peak = sum(s["peak"] for s in r["servers"].values())
        note = "" if r["counted"] else ' <small style="opacity:.6">집계 전</small>'
        total_rows += (f"<tr><td>{e(day_label(r['day']))}{note}</td>{n(r['launcher'])}{n(r['peak'])}{n(r['play'].get('*'))}"
                       f"{n(srv_peak)}{n(made)}{n(m)}</tr>")
    # 게임별
    blocks = ""
    for k in keys:
        trs, any_row = "", False
        tot = {"made": 0, "matches": 0}
        for r in rows:
            s = r["servers"].get(k) or {}
            mt = matches.get((r["day"], k)) or {}
            cells = [r["play"].get(k), r["view"].get(k), s.get("peak"), s.get("rooms_made"), s.get("rooms_peak"),
                     s.get("in_game_peak"), mt.get("matches"), mt.get("players")]
            if not any(cells):
                continue
            any_row = True
            tot["made"] += s.get("rooms_made") or 0
            tot["matches"] += mt.get("matches") or 0
            avg = f"<td class=num>{s['avg']:.1f}</td>" if s.get("n") else "<td class=num>·</td>"
            trs += (f"<tr><td>{e(day_label(r['day']))}</td>{n(cells[0])}{n(cells[1])}{n(cells[2])}{avg}"
                    f"{n(cells[3])}{n(cells[4])}{n(cells[5])}{n(cells[6])}{n(cells[7])}</tr>")
        if not any_row:
            continue
        blocks += f"""<h2 id="g-{e(k)}">{e(name(k))} <small>방 생성 {tot['made']:,} · 기록된 경기 {tot['matches']:,} (최근 {days}일)</small></h2>
<table class="rep st"><tr><th>날짜</th><th>런처로 실행한 사람</th><th>게임 화면을 본 사람</th><th>서버 최고 동시접속</th><th>서버 평균 접속</th>
<th>방 생성</th><th>최고 동시 방</th><th>최고 게임 중</th><th>기록된 경기</th><th>경기한 사람</th></tr>{trs}</table>"""
    if not blocks:
        blocks = '<div class="empty">아직 쌓인 기록이 없습니다.</div>'
    links = " · ".join(f'<a href="/admin/stats?days={d}">{d}일</a>' if d != days else f"<b>{d}일</b>" for d in (7, 30, 90, 365))
    return _admin_page(cfg, "이용 통계", f"""<style>.st td.num,.st th{{text-align:right}} .st td:first-child,.st th:first-child{{text-align:left;white-space:nowrap}}
.st{{border-collapse:collapse;margin-bottom:8px}} .note{{opacity:.75;font-size:13px;line-height:1.7}}</style>
<h1>이용 통계 <small>최근 {days}일 · {links}</small></h1>
<h2>지금</h2>
<p>통합런처를 켜 둔 사람 <b>{live.get('online', 0):,}</b>명</p>
<table class="rep st"><tr><th>게임</th><th>서버 접속자</th><th>방</th><th>게임 중</th><th>런처로 실행 중</th></tr>{srv_now}</table>
<h2>날짜별 합계</h2>
<table class="rep st"><tr><th>날짜</th><th>런처 접속자 (고유)</th><th>런처 최고 동시접속</th><th>게임을 실행한 사람</th>
<th>게임 서버 최고 접속 합</th><th>방 생성</th><th>기록된 경기</th></tr>{total_rows}</table>
{blocks}
<h2>숫자 읽는 법</h2>
<p class="note">· 런처·게임 서버 숫자는 <b>{e(started)}</b>부터 쌓였습니다. 그 전 날짜는 경기 기록만 나옵니다.<br>
· <b>런처 접속자</b> = 그날 통합런처를 켠 PC 수(설치마다 하나). 전용 런처만 쓰는 사람은 들어가지 않습니다.<br>
· <b>런처로 실행한 사람</b> = 통합런처에서 그 게임을 띄운 PC 수. <b>게임 화면을 본 사람</b> = 런처에서 그 게임 화면을 열어 둔 PC 수.<br>
· <b>서버 접속자</b>는 게임 서버(배틀넷)에 붙은 수로, 전용 런처 사용자도 들어갑니다. 15초마다 확인한 값의 최고·평균입니다.<br>
· <b>방 생성</b>은 방 수가 늘어난 만큼을 더한 추정값입니다. 15초 사이에 열렸다 닫힌 방은 빠집니다.<br>
· <b>기록된 경기</b>·<b>경기한 사람</b>은 전적에 올라온 경기 기준입니다 (컴퓨터가 낀 경기·무효 경기 제외, 삼국통일처럼 전적이 없는 게임은 비어 있음).</p>""")


def _launcher_id(key: str) -> str:
    return {v: k for k, v in usage_mod.LAUNCHER_KEYS.items()}.get(key, key)


KINDS = {"desync": "게임 중 튕김·무승부", "join": "방 입장 튕김", "error": "실행 오류", "manual": "직접 보냄", "other": "기타"}


def _compare_html(compare) -> str:
    if not compare:
        return ""
    peer, c = compare
    head = f'<h2>같은 경기 리플레이 비교 (상대 리포트 <a href="/admin/reports/{e(peer)}">{e(peer)}</a>)</h2>'
    if "error" in c:
        return head + f'<pre class="rpt">비교 실패: {e(c["error"])}</pre>'
    side = lambda x: (f'{e(", ".join(x["players"]))} · 기록한 사람 번호 {e(x["local"])} · 시드 {e(x["seed"])} · '
                      f'마지막 프레임 {e(x["last_frame"])} · 검사값 {e(x["checks"])}개')
    lines = f"<p>이 리포트: {side(c['a'])}<br>상대 리포트: {side(c['b'])}<br>겹치는 검사 프레임 {c['common']}개</p>"
    if c["first_diff"] is None:
        verdict = ("<p><b>검사값이 모두 같습니다</b> — 두 PC 게임 상태가 끝까지 같았습니다 "
                   "(튕김 원인은 동기화가 아니라 연결·프로그램 쪽).</p>") if c["common"] else "<p>겹치는 검사 프레임이 없습니다.</p>"
        return head + lines + verdict
    rows = "".join(
        f'<tr style="{"" if r["same"] else "color:#ff8a80"}"><td>{r["frame"]}</td><td>{e(r["clock"])}</td>'
        f'<td>{e(r["a"])}</td><td>{e(r["b"])}</td><td>{"같음" if r["same"] else "다름: " + e(", ".join(r["fields"]))}</td></tr>'
        for r in c["rows"])
    return head + lines + (f'<p><b>처음 어긋난 프레임 {c["first_diff"]} (경기 시간 {e(c["first_clock"])})</b> · '
                           f'마지막으로 같았던 프레임 {e(c["last_same"])} · 값별 처음 어긋난 프레임: '
                           + e(", ".join(f"{k} {v}" for k, v in c.get("first_by_field", {}).items() if v is not None))
                           + " (LCG 는 PC 마다 달라도 정상이라 판정에서 뺌)</p>"
                           '<table class="rep"><tr><th>프레임</th><th>시간</th><th>이 리포트 [rand, LCG, 해시, 유닛 수]</th>'
                           f'<th>상대</th><th>결과</th></tr>{rows}</table>')


def page_report(cfg, rec: dict, peers: list | None = None, compare=None, share: str = "") -> str:
    r = rec.get("report", {})
    m = r.get("match") if isinstance(r.get("match"), dict) else {}
    meta = {"번호": rec.get("id"), "받은 시각": rec.get("received"), "IP": rec.get("ip"),
            "런처": f'{r.get("app", "")} {r.get("app_version", "")}', "게임": r.get("game", ""),
            "엔진": r.get("engine_version", ""), "종류": KINDS.get(r.get("kind", ""), r.get("kind", "")),
            "경기": m.get("label", "") + (f' (키 {m.get("key")})' if m.get("key") else ""), "보낸 시각(PC)": r.get("created", ""),
            "OS": r.get("os", ""), "exe": r.get("frozen", "")}
    kv = "".join(f"<tr><td>{e(k)}</td><td>{e(v)}</td></tr>" for k, v in meta.items())
    err = r.get("error") or {}
    err_html = ""
    if err:
        err_html = (f'<h2>오류: {e(err.get("title", ""))}</h2><pre class="rpt">{e(err.get("message", ""))}</pre>'
                    + (f'<pre class="rpt">{e(err.get("traceback", ""))}</pre>' if err.get("traceback") else ""))
    sections = "".join(f'<h2>{e(s.get("name", ""))}</h2><pre class="rpt">{e(s.get("text", ""))}</pre>'
                       for s in r.get("sections", []) if isinstance(s, dict))
    desc = (r.get("description") or "").strip()
    rid = e(rec.get("id"))
    files = "".join(f'<li><a href="/admin/reports/{rid}/file/{n}">{e(a.get("name", ""))}</a> '
                    f'({int(a.get("size", 0) or 0):,} 바이트, sha256 {e(str(a.get("sha256", ""))[:16])}…)</li>'
                    for n, a in enumerate(r.get("attachments") or []) if isinstance(a, dict))
    files_html = f"<h2>첨부</h2><ul>{files}</ul>" if files else ""
    peer_html = ""
    if peers:
        peer_html = "<h2>같은 경기 다른 리포트</h2><ul>" + "".join(
            f'<li><a href="/admin/reports/{e(p["id"])}">{e(p["id"])}</a> · {e(p["received"])} · {e(p["ip"])} · '
            f'{e(p["description"])}</li>' for p in peers) + "</ul>"
    sections = files_html + peer_html + _compare_html(compare) + sections
    return _admin_page(cfg, f"리포트 {rec.get('id')}", f"""<p><a href="/admin/reports">← 목록</a> ·
<a href="/admin/reports/{e(rec.get('id'))}.json">원본 JSON 받기</a>
{f'· 분석 링크 (로그인 없이 글로 보기 — Claude 등에 건넬 때): <a href="{e(share)}">{e(share)}</a>' if share else ''}</p>
<h1>리포트 {e(rec.get('id'))}</h1><table class="kv">{kv}</table>
<h2>사용자 설명</h2><pre class="rpt">{e(desc) or "(없음)"}</pre>{err_html}{sections}""")


def make_server(cfg: Config) -> tuple[ThreadingHTTPServer, Store]:
    db = Database(cfg.db_path)
    srcs = {k: RakmuServerSource(f, u) for k, (f, u) in cfg.lobby_sources().items()}
    store = Store(db, cfg.replay_dir, srcs.pop("rakmu"), cfg.match_window_minutes, srcs)
    launcher = LauncherInfo(cfg.rakmu_launcher_version_url, cfg.data_dir / "launcher_latest.json")
    launcher.get()   # 시작하자마자 뒤에서 한 번 받아 둔다
    reports = ReportStore(cfg.reports_dir, cfg.reports_max_files, cfg.reports_max_mb * 1024 * 1024,
                          cfg.reports_per_ip_hour)
    presence = online.Presence(cfg.presence_ttl)
    servers = online.ServerStatus(cfg.online_sources(), cfg.online_poll_seconds)
    chat = chatmod.Chat()
    servers.on_room = chat.room_created
    usage = usage_mod.Usage(cfg.data_dir / "usage.json")
    servers.on_check = usage.server
    mirror = None
    if cfg.arena_mirror:
        mirror = mirror_mod.Mirror(cfg.data_dir / "mirror", interval=cfg.arena_mirror_seconds)
        mirror.start()
    servers.start()
    handler = type("BoundHandler", (Handler,), {"cfg": cfg, "store": store, "launcher": launcher,
                                                "reports": reports, "presence": presence, "servers": servers,
                                                "chat": chat, "mirror": mirror, "usage": usage})
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    return httpd, store


def start_sync_thread(cfg: Config, store: Store) -> threading.Thread:
    """설정된 모든 게임의 로비(호환) 서버 전적을 RAKMU_SYNC_SECONDS 마다 가져온다."""
    stop = threading.Event()
    keys = [k for k in store.sources if store.source(k)]
    SYNC_STATUS.update(enabled=True)
    for k in keys:
        src = store.sources[k]
        SYNC_STATUS[k] = {"source": str(src.file or src.url)}

    def sync_once(key):
        import datetime as _dt
        st = SYNC_STATUS[key]
        st["last_run"] = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        src = store.sources[key]
        try:
            s = store.import_server_records(key)
            st.update(error=src.last_error, server_records=len(src.records()),
                      created=s["created"], linked=s["linked"], results=s["results"],
                      playbacks_removed=st.get("playbacks_removed", 0) + s.get("playbacks_removed", 0),
                      mismatch=len(s["mismatch"]))
            if s["created"] or s["linked"] or s["results"]:
                log.info("[%s] 로비 서버 동기화: 새 경기 %d, 리플레이 경기 연결 %d, 승패 반영 %d",
                         key, s["created"], s["linked"], s["results"])
            if s.get("playbacks_removed"):
                log.info("다시보기 녹화 리플레이 %d개 정리", s["playbacks_removed"])
            if s["mismatch"]:
                log.warning("[%s] 게임 안 랭킹과 다른 계정 %d명: %s", key, len(s["mismatch"]), ", ".join(s["mismatch"][:20]))
        except Exception as e:  # noqa: BLE001
            st["error"] = f"{type(e).__name__}: {e}"
            log.exception("[%s] 로비 서버 동기화 실패", key)

    def loop():
        while True:
            for k in keys:                # 시작하자마자 한 번, 그다음 주기마다
                sync_once(k)
            if stop.wait(cfg.rakmu_sync_seconds):
                return

    t = threading.Thread(target=loop, name="lobby-sync", daemon=True)
    t.stop = stop  # type: ignore[attr-defined]
    t.start()
    return t
