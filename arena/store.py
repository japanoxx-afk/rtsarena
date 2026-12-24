"""리플레이 접수 → 경기(전적) 만들기, 로비 서버 결과 반영, 페이지용 조회."""
from __future__ import annotations

import datetime as dt
import gzip
import json
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from . import games
from .db import Database
from .games import rakmu, samchun
from .rakmu_server import RakmuServerSource

POINTS_BASE, POINTS_WIN, POINTS_LOSE = 1000, 10, 10   # 라크무 서버 게임 내 랭킹과 같은 규칙


@dataclass
class UploadResult:
    ok: bool
    status: str        # created | merged | duplicate | rejected
    message: str
    match_hash: str = ""


log = logging.getLogger("arena.store")

# 같은 경기의 리플레이끼리는 시작 시각이 이 안에 있다 (넘으면 다시보기 녹화로 본다)
PLAYBACK_GAP = dt.timedelta(minutes=3)


def _safe_filename(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", s).strip(" ._")
    return (s or "replay")[:100]


def _iso_to_local(s: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(s[:19])
    except ValueError:
        return None


COMPUTER_MSG = "컴퓨터가 낀 경기는 전적에 기록하지 않습니다"


class Store:
    def __init__(self, db: Database, replay_dir: Path, rakmu_source: RakmuServerSource | None = None,
                 window_minutes: int = 15, sources: dict | None = None):
        self.db = db
        self.replay_dir = replay_dir
        self.replay_dir.mkdir(parents=True, exist_ok=True)
        self.rakmu = rakmu_source or RakmuServerSource()
        # 게임 키 -> 로비(호환) 서버 전적 matches.json. 라크무 외 게임(삼국지천명2 등)도 같은 형식.
        self.sources = {"rakmu": self.rakmu, **(sources or {})}
        self.window = window_minutes

    def source(self, game_key: str) -> RakmuServerSource | None:
        src = self.sources.get(game_key)
        return src if src is not None and src.configured else None

    # ------------------------------------------------------------------ 업로드
    def ingest(self, game_key: str, data: bytes, filename: str = "", uploader: str = "") -> UploadResult:
        game = games.get(game_key)
        if not game or not game.ready:
            return UploadResult(False, "rejected", f"지원하지 않는 게임: {game_key}")
        if game_key in ("samchun", "wanggun", "iop", "mmyth", "esl", "kuf"):
            return self._ingest_by_players(game_key, data, filename, uploader)
        if game_key != "rakmu":
            return UploadResult(False, "rejected", "아직 해석기가 없는 게임입니다")
        sha = hashlib.sha256(data).hexdigest()
        row = self.db.one("SELECT m.hash FROM replays r JOIN matches m ON m.id=r.match_id WHERE r.sha256=?", (sha,))
        if row:
            return UploadResult(True, "duplicate", "이미 올라간 리플레이입니다", row["hash"])
        try:
            info = rakmu.parse_replay(data)
        except rakmu.ReplayError as e:
            return UploadResult(False, "rejected", str(e))
        if not rakmu.is_multiplayer(info):
            return UploadResult(False, "rejected", "상대 플레이어가 없는 경기(나 + 컴퓨터)는 저장하지 않습니다")
        played = _iso_to_local(info.date)
        if played is None:
            return UploadResult(False, "rejected", "리플레이 날짜를 읽을 수 없습니다")
        if info.computers:
            self._drop_computer_match(game_key, info, played, played)
            return UploadResult(False, "rejected", COMPUTER_MSG)
        orig = self._original_of_playback(game_key, info, played)
        if orig:
            return UploadResult(True, "duplicate",
                                "이미 기록된 경기를 다시보기한 녹화라서 저장하지 않습니다", orig["hash"])

        # 로비 서버 기록으로 이름이 빠진 상대를 채우고 승패를 가져온다
        known = [p.name for p in info.players if p.name]
        rec = None
        if self.rakmu.configured:
            rec = self.rakmu.find(played, known, info.human_slots, self.window)
        if rec:
            missing = [p for p in info.players if not p.name]
            rest = [n for n in rec.players if n.lower() not in {k.lower() for k in known}]
            for p, n in zip(missing, rest):
                p.name = n
        if sum(1 for p in info.players if p.name) < 2:
            return UploadResult(False, "rejected",
                                "상대 플레이어 이름을 확인할 수 없어 저장하지 않습니다 (로비 서버 기록 없음)")
        info.players = [p for p in info.players if p.name]

        results, source, gametype = {}, None, "normal"
        if rec and rec.results:
            by_name = {k.lower(): v for k, v in rec.results.items()}
            results = {p.index: by_name.get(p.name.lower()) for p in info.players}
            source = "server"
            gametype = "rank" if rec.ladder else "normal"
        if not any(results.values()):
            inferred = info.inferred_results()
            if inferred:
                results, source = inferred, "replay"

        fname = _safe_filename(filename or f"{played:%Y%m%d_%H%M%S}_{info.map_name}{rakmu.EXT}")
        if not fname.lower().endswith(rakmu.EXT):
            fname += rakmu.EXT
        with self.db.tx() as c:
            m = None
            if rec:   # 로비 서버 기록으로 이미 만들어 둔 경기가 있으면 거기에 붙인다
                m = c.execute("SELECT * FROM matches WHERE game=? AND server_ref=?", (game_key, rec.ref)).fetchone()
            if m is None:
                m = self._find_same_match(c, game_key, info, played)
            status = "merged" if m else "created"
            if m is None:
                mhash = hashlib.sha256(f"{game_key}|{info.seed}|{info.map_path}|{played.isoformat()}|{sha}".encode()).hexdigest()
                cur = c.execute(
                    "INSERT INTO matches(game,hash,seed,map_path,map_name,played_at,duration,gametype,result_source,server_ref)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (game_key, mhash, info.seed, info.map_path, info.map_name, played.strftime("%Y-%m-%d %H:%M:%S"),
                     info.duration, gametype, source, rec.ref if rec else None))
                mid = cur.lastrowid
                for p in info.players:
                    c.execute("INSERT INTO match_players(match_id,slot,name,race,result) VALUES(?,?,?,?,?)",
                              (mid, p.index, p.name, p.race, results.get(p.index)))
            else:
                mid, mhash = m["id"], m["hash"]
                # 같은 경기의 다른 시점 리플레이 또는 로비 서버 기록으로 먼저 만든 경기: 비어 있던 정보만 채움
                has_replay = c.execute("SELECT 1 FROM replays WHERE match_id=? LIMIT 1", (mid,)).fetchone()
                if not has_replay:      # 서버 기록만 있던 경기: 맵·시드는 리플레이 쪽이 정확하다
                    c.execute("UPDATE matches SET map_path=?, map_name=?, seed=COALESCE(seed, ?) WHERE id=?",
                              (info.map_path, info.map_name, info.seed, mid))
                if info.duration > (m["duration"] or 0):
                    c.execute("UPDATE matches SET duration=? WHERE id=?", (info.duration, mid))
                # 승패: 서버 결과는 언제나 우선, 추정은 아무 결과도 없을 때만 (서버 결과를 추정으로 덮지 않음)
                set_results = source == "server" or (source == "replay" and not m["result_source"])
                if set_results:
                    c.execute("UPDATE matches SET result_source=?, gametype=? WHERE id=?", (source, gametype, mid))
                if rec and not m["server_ref"]:
                    c.execute("UPDATE matches SET server_ref=? WHERE id=?", (rec.ref, mid))
                self._merge_players(c, mid, info.players, results, set_results)
            rel = Path(game_key) / played.strftime("%Y%m") / f"{sha[:16]}{rakmu.EXT}"
            dest = self.replay_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            self._save_player_stats(c, mid, info, prefer=info.duration >= (m["duration"] or 0) if m else True)
            c.execute("INSERT INTO replays(match_id,sha256,filename,stored_path,size,duration,uploader,seed,rec_date)"
                      " VALUES(?,?,?,?,?,?,?,?,?)",
                      (mid, sha, fname, rel.as_posix(), len(data), info.duration, (uploader or "")[:32] or None,
                       info.seed, played.strftime("%Y-%m-%d %H:%M:%S")))
        msg = "새 경기로 저장했습니다" if status == "created" else "같은 경기에 리플레이를 추가했습니다"
        return UploadResult(True, status, msg, mhash)

    def _ingest_by_players(self, game_key: str, data: bytes, filename: str, uploader: str) -> UploadResult:
        """삼국지천명2 .screplay · 태조왕건 .wgr · 임팩트 오브 파워 .ioprep: 게임 서버 경기(server_ref)나 같은 사람·시간의 경기에 붙이고,
        없으면 새 경기. 승패는 게임 서버 결과만 쓴다 (리플레이에는 승패가 없다).
        같은 경기를 두 사람이 올리면 리플레이 2개로 보관.
        """
        mod = games.get(game_key).module
        sha = hashlib.sha256(data).hexdigest()
        row = self.db.one("SELECT m.hash FROM replays r JOIN matches m ON m.id=r.match_id WHERE r.sha256=?", (sha,))
        if row:
            return UploadResult(True, "duplicate", "이미 올라간 리플레이입니다", row["hash"])
        try:
            info = mod.parse_replay(data, filename)
        except mod.ReplayError as e:
            return UploadResult(False, "rejected", str(e))
        if not mod.is_multiplayer(info):
            return UploadResult(False, "rejected", "상대 플레이어가 없는 경기(싱글·나 + 컴퓨터)는 저장하지 않습니다")
        if getattr(info, "computers", 0):
            self._drop_computer_match(game_key, info, info.start, info.end)
            return UploadResult(False, "rejected", COMPUTER_MSG)
        names = [p.name for p in info.players]
        src = self.source(game_key)
        # 게임 서버 기록의 time = 첫 결과 보고 시각 = 경기 끝 → 리플레이의 끝 시각으로 찾는다
        # (시작 시각으로 찾으면 창(15분)보다 긴 경기는 못 찾았다)
        rec = src.find(info.end, names, len(names), self.window) if src else None
        results, source = {}, None
        if rec and rec.results:
            by_name = {k.lower(): v for k, v in rec.results.items()}
            results = {p.index: by_name.get(p.name.lower()) for p in info.players}
            source = "server"
        played = info.start.strftime("%Y-%m-%d %H:%M:%S")
        ext = mod.replay_ext(data) if hasattr(mod, "replay_ext") else mod.EXT
        fname = _safe_filename(filename or f"{info.end:%Y-%m-%d_%H-%M-%S}{ext}")
        if not fname.lower().endswith(ext):
            fname += ext
        with self.db.tx() as c:
            m = None
            if rec:
                m = c.execute("SELECT * FROM matches WHERE game=? AND server_ref=?", (game_key, rec.ref)).fetchone()
            if m is None:
                m = self._find_same_players(c, game_key, names, info.start, info.end)
            status = "merged" if m else "created"
            if m is None:
                mhash = hashlib.sha256(f"{game_key}|replay|{played}|{sha}".encode()).hexdigest()
                cur = c.execute(
                    "INSERT INTO matches(game,hash,map_path,map_name,played_at,duration,gametype,result_source,server_ref,room)"
                    " VALUES(?,?,?,?,?,?,'normal',?,?,?)",
                    (game_key, mhash, info.map_path, info.map_name, played, info.duration, source,
                     rec.ref if rec else None, (str(rec.raw.get("room") or "")[:64] or None) if rec else None))
                mid = cur.lastrowid
                for p in info.players:
                    c.execute("INSERT INTO match_players(match_id,slot,name,race,result) VALUES(?,?,?,?,?)",
                              (mid, p.index, p.name, p.race if mod.RACES else None, results.get(p.index)))
            else:
                mid, mhash = m["id"], m["hash"]
                if info.map_path and (not m["map_path"] or m["map_name"] == mod.UNKNOWN_MAP):
                    c.execute("UPDATE matches SET map_path=?, map_name=? WHERE id=?", (info.map_path, info.map_name, mid))
                if info.duration > (m["duration"] or 0):
                    c.execute("UPDATE matches SET duration=? WHERE id=?", (info.duration, mid))
                if rec and not m["server_ref"]:
                    c.execute("UPDATE matches SET server_ref=? WHERE id=?", (rec.ref, mid))
                set_results = source == "server"
                if set_results:
                    c.execute("UPDATE matches SET result_source='server' WHERE id=?", (mid,))
                self._merge_players(c, mid, info.players, results, set_results)
            rel = Path(game_key) / info.start.strftime("%Y%m") / f"{sha[:16]}{ext}"
            dest = self.replay_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            c.execute("INSERT INTO replays(match_id,sha256,filename,stored_path,size,duration,uploader,seed,rec_date)"
                      " VALUES(?,?,?,?,?,?,?,NULL,?)",
                      (mid, sha, fname, rel.as_posix(), len(data), info.duration, (uploader or "")[:32] or None, played))
        msg = "새 경기로 저장했습니다" if status == "created" else "같은 경기에 리플레이를 추가했습니다"
        return UploadResult(True, status, msg, mhash)

    # ------------------------------------------------------------------ 컴퓨터가 낀 경기
    def _drop_computer_match(self, game_key: str, info, start: dt.datetime, end: dt.datetime) -> int:
        """컴퓨터가 낀 경기의 리플레이가 왔다: 이미 전적에 있는 그 경기(게임 서버 기록으로 만든 것·예전에 올라온 것)를 지우고,
        게임 서버 기록은 다시 가져오지 않게 적어 둔다. 지운 경기 수를 돌려준다.
        (사람 둘 + 컴퓨터 경기도 게임 서버는 사람끼리의 승패로 보고한다 — 컴퓨터가 있었는지는 리플레이만 안다.)"""
        names = [p.name for p in info.players if p.name]
        src = self.source(game_key)
        rec = None
        if src and names:
            rec = src.find(end, names, getattr(info, "human_slots", 0) or len(names), self.window)
        removed = 0
        with self.db.tx() as c:
            found = []
            if rec:
                self._exclude(c, game_key, rec.ref)
                m = c.execute("SELECT * FROM matches WHERE game=? AND server_ref=?", (game_key, rec.ref)).fetchone()
                if m:
                    found.append(m)
            if not found and len(names) >= 2:
                m = self._find_same_players(c, game_key, names, start, end)
                if m:
                    found.append(m)
            for m in found:
                self._remove_match(c, m)
                removed += 1
        if removed:
            log.info("컴퓨터가 낀 경기 삭제: %s %s %s", game_key, start, ", ".join(names))
        return removed

    @staticmethod
    def _exclude(c, game_key: str, ref: str, reason: str = "computer"):
        c.execute("INSERT OR IGNORE INTO excluded_matches(game, server_ref, reason) VALUES(?,?,?)", (game_key, ref, reason))

    def _remove_match(self, c, m):
        """경기와 그 리플레이(파일 포함)를 지운다. 게임 서버 기록에서 온 경기면 다시 가져오지 않게 적는다."""
        if m["server_ref"]:
            self._exclude(c, m["game"], m["server_ref"])
        for r in c.execute("SELECT stored_path FROM replays WHERE match_id=?", (m["id"],)).fetchall():
            try:
                (self.replay_dir / r["stored_path"]).unlink()
            except OSError:
                pass
        c.execute("DELETE FROM replays WHERE match_id=?", (m["id"],))
        c.execute("DELETE FROM match_players WHERE match_id=?", (m["id"],))
        c.execute("DELETE FROM matches WHERE id=?", (m["id"],))

    def remove_computer_matches(self) -> int:
        """이 규칙이 생기기 전에 올라온 리플레이를 다시 읽어, 컴퓨터가 낀 경기를 전적에서 뺀다 (시작할 때). 뺀 경기 수."""
        rows = self.db.q("SELECT r.match_id, r.stored_path, r.filename, m.game FROM replays r JOIN matches m ON m.id=r.match_id")
        bad = set()
        for r in rows:
            g = games.get(r["game"])
            if not g or not g.ready or r["match_id"] in bad:
                continue
            try:
                data = (self.replay_dir / r["stored_path"]).read_bytes()
                info = rakmu.parse_replay(data) if r["game"] == "rakmu" else g.module.parse_replay(data, r["filename"])
            except Exception:  # noqa: BLE001 - 못 읽는 옛 파일은 그대로 둔다
                continue
            if getattr(info, "computers", 0):
                bad.add(r["match_id"])
        with self.db.tx() as c:
            for mid in bad:
                m = c.execute("SELECT * FROM matches WHERE id=?", (mid,)).fetchone()
                if m:
                    self._remove_match(c, m)
        if bad:
            log.info("컴퓨터가 낀 경기 %d개를 전적에서 뺌", len(bad))
        return len(bad)

    def _find_same_players(self, c, game_key, names, when, end=None):
        """시간 창 안에서 참가자 이름이 같은 경기 (가장 가까운 것). 맵·시드가 없는 게임용.
        when = 경기 시작, end = 경기 끝 (서버 기록으로 만든 경기의 played_at 은 결과 시각 = 끝)."""
        end = end or when
        lo = (when - dt.timedelta(minutes=self.window)).strftime("%Y-%m-%d %H:%M:%S")
        hi = (end + dt.timedelta(minutes=self.window)).strftime("%Y-%m-%d %H:%M:%S")
        want = {n.lower() for n in names}
        best, gap = None, None
        for m in c.execute("SELECT * FROM matches WHERE game=? AND played_at BETWEEN ? AND ?", (game_key, lo, hi)).fetchall():
            have = {r[0].lower() for r in c.execute("SELECT name FROM match_players WHERE match_id=?", (m["id"],))}
            if have != want:
                continue
            t = dt.datetime.strptime(m["played_at"], "%Y-%m-%d %H:%M:%S")
            g = min(abs((t - when).total_seconds()), abs((t - end).total_seconds()))
            if gap is None or g < gap:
                best, gap = m, g
        return best

    def _original_of_playback(self, game_key, info, played):
        """이미 받은 경기를 다시보기하며 녹화한 파일이면 원래 경기를 돌려준다.

        라크무 런처는 리플레이를 게임 안에서 다시 볼 때도 녹화해서 올린다 (2026-11-21~22 실제 확인:
        같은 시드 617586081 이 14:29~15:46 에 19번). 진짜 경기는 시드가 매번 새로 정해지고,
        같은 경기의 상대 리플레이는 녹화 시작 시각이 몇 초밖에 차이 나지 않는다.
        → 같은 시드의 리플레이가 이미 있고, 이 파일이 그보다 PLAYBACK_GAP 넘게 늦게 시작했으면 다시보기.
        """
        if info.seed is None:
            return None
        first = self.db.one("SELECT MIN(rec_date) d FROM replays r JOIN matches m ON m.id=r.match_id"
                            " WHERE m.game=? AND r.seed=? AND r.rec_date > ''", (game_key, info.seed))["d"]
        if not first:
            return None
        t0 = dt.datetime.strptime(first, "%Y-%m-%d %H:%M:%S")
        if (played - t0) <= PLAYBACK_GAP:
            return None                  # 같은 경기의 다른 사람 리플레이 → 원래대로 합친다
        return self.db.one("SELECT m.* FROM replays r JOIN matches m ON m.id=r.match_id"
                           " WHERE m.game=? AND r.seed=? AND r.rec_date=? LIMIT 1", (game_key, info.seed, first))

    def _fill_replay_heads(self):
        """seed/rec_date 열이 생기기 전에 올라온 리플레이의 머리만 읽어 채운다 (한 번만)."""
        for r in self.db.q("SELECT id, stored_path FROM replays WHERE rec_date IS NULL"):
            seed, when = None, ""
            try:
                with gzip.open(self.replay_dir / r["stored_path"]) as g:
                    head = json.loads(g.readline().decode("utf-8"))
                seed = head.get("seed") if isinstance(head.get("seed"), int) else None
                t = _iso_to_local(str(head.get("date") or ""))
                when = t.strftime("%Y-%m-%d %H:%M:%S") if t else ""
            except Exception:  # noqa: BLE001 - 못 읽는 파일은 판별에서 뺀다
                pass
            self.db.run("UPDATE replays SET seed=?, rec_date=? WHERE id=?", (seed, when, r["id"]))

    def cleanup_playbacks(self) -> int:
        """이미 저장된 '다시보기 녹화' 리플레이를 지우고 경기를 바로잡는다. 지운 리플레이 수를 돌려준다.

        - 같은 시드에서 가장 먼저 녹화된 리플레이보다 PLAYBACK_GAP 넘게 늦게 시작한 리플레이 = 다시보기 → 삭제.
        - 리플레이가 하나도 안 남은 경기: 로비 서버 기록이 없으면 삭제, 있으면 맵·시드·시간을 서버 기록 기준으로 되돌림.
        - 남은 리플레이가 있으면 맵·시드·시간을 가장 긴 남은 리플레이 기준으로 다시 맞추고 플레이어 지표를 다시 계산.
        """
        self._fill_replay_heads()
        bad = self.db.q(
            "SELECT r.id, r.match_id, r.stored_path, r.rec_date FROM replays r"
            " JOIN (SELECT seed, MIN(rec_date) first FROM replays WHERE seed IS NOT NULL AND rec_date > '' GROUP BY seed) f"
            " ON f.seed=r.seed WHERE r.rec_date > datetime(f.first, ?)",
            (f"+{int(PLAYBACK_GAP.total_seconds())} seconds",))
        if not bad:
            return 0
        affected = sorted({r["match_id"] for r in bad})
        with self.db.tx() as c:
            for r in bad:
                c.execute("DELETE FROM replays WHERE id=?", (r["id"],))
        for r in bad:
            try:
                (self.replay_dir / r["stored_path"]).unlink()
            except OSError:
                pass
        recs = {}
        if self.rakmu.configured:
            recs = {rec.ref: rec for rec in self.rakmu.records()}
        for mid in affected:
            m = self.db.one("SELECT * FROM matches WHERE id=?", (mid,))
            left = self.db.q("SELECT stored_path, duration FROM replays WHERE match_id=? ORDER BY duration DESC", (mid,))
            with self.db.tx() as c:
                c.execute("UPDATE match_players SET peak_army=NULL, units_made=NULL, buildings_made=NULL WHERE match_id=?",
                          (mid,))
                if left:
                    try:
                        info = rakmu.parse_replay((self.replay_dir / left[0]["stored_path"]).read_bytes())
                        c.execute("UPDATE matches SET seed=?, map_path=?, map_name=?, duration=? WHERE id=?",
                                  (info.seed, info.map_path, info.map_name, info.duration, mid))
                    except (OSError, rakmu.ReplayError):
                        pass
                elif m["server_ref"]:
                    rec = recs.get(m["server_ref"])
                    c.execute("UPDATE matches SET seed=NULL, duration=0, map_path=?, map_name=? WHERE id=?",
                              (rec.map if rec else m["map_path"], rakmu.map_display(rec.map) if rec else m["map_name"], mid))
                    c.execute("UPDATE match_players SET race=NULL WHERE match_id=?", (mid,))
                else:
                    c.execute("DELETE FROM match_players WHERE match_id=?", (mid,))
                    c.execute("DELETE FROM matches WHERE id=?", (mid,))
                    log.info("다시보기 녹화로만 이루어진 경기 삭제: #%s %s", mid, m["played_at"])
        self.backfill_player_stats()
        log.info("다시보기 녹화 리플레이 %d개 삭제 (경기 %d개 정리)", len(bad), len(affected))
        return len(bad)

    def _find_same_match(self, c, game_key, info, played):
        lo = (played - dt.timedelta(minutes=self.window)).strftime("%Y-%m-%d %H:%M:%S")
        hi = (played + dt.timedelta(minutes=self.window)).strftime("%Y-%m-%d %H:%M:%S")
        rows = c.execute("SELECT * FROM matches WHERE game=? AND map_path=? AND played_at BETWEEN ? AND ?",
                         (game_key, info.map_path, lo, hi)).fetchall()
        names = {p.name.lower() for p in info.players}
        for m in rows:
            if info.seed is not None and m["seed"] is not None and m["seed"] != info.seed:
                continue
            theirs = {r[0].lower() for r in c.execute("SELECT name FROM match_players WHERE match_id=?", (m["id"],))}
            if names & theirs:
                return m
        return None

    @staticmethod
    def _merge_players(c, mid, players, results, set_results):
        """리플레이 참가자를 경기에 합친다: 이름이 같으면 종족·결과만 채우고, 없으면 새로 넣는다."""
        rows = {r["name"].lower(): r for r in c.execute("SELECT * FROM match_players WHERE match_id=?", (mid,))}
        used = {r["slot"] for r in rows.values()}
        for p in players:
            r = rows.get(p.name.lower())
            if r is not None:
                c.execute("UPDATE match_players SET race=COALESCE(race, ?) WHERE match_id=? AND slot=?",
                          (p.race, mid, r["slot"]))
                if set_results:
                    c.execute("UPDATE match_players SET result=? WHERE match_id=? AND slot=?",
                              (results.get(p.index), mid, r["slot"]))
            else:
                slot = p.index if p.index not in used else max(used) + 1
                used.add(slot)
                c.execute("INSERT INTO match_players(match_id,slot,name,race,result) VALUES(?,?,?,?,?)",
                          (mid, slot, p.name, p.race, results.get(p.index) if set_results else None))

    @staticmethod
    def _save_player_stats(c, mid, info, prefer=True):
        """리플레이 지표를 같은 이름의 참가자에 넣는다. 같은 경기 리플레이가 여럿이면 가장 긴 것(prefer)을 쓴다."""
        for p in info.players:
            st = info.player_stats.get(p.index)
            if not st or not p.name:
                continue
            cond = "" if prefer else " AND peak_army IS NULL"
            c.execute("UPDATE match_players SET peak_army=?, units_made=?, buildings_made=?"
                      " WHERE match_id=? AND name=? COLLATE NOCASE" + cond,
                      (st["peak_army"], st["units_made"], st["buildings_made"], mid, p.name))

    def backfill_races(self) -> int:
        """진영을 알게 되기 전에 올라온 리플레이에서 진영을 채운다 (시작할 때, 비어 있는 경기만). 채운 경기 수를 돌려준다."""
        done = 0
        for g in games.GAMES:
            key, mod = g.key, g.module
            if mod is None or not getattr(mod, "RACES", None) or not getattr(mod, "HAS_REPLAYS", False) or key == "rakmu":
                continue
            rows = self.db.q(
                "SELECT r.match_id, r.stored_path FROM replays r JOIN matches m ON m.id=r.match_id AND m.game=?"
                " WHERE EXISTS (SELECT 1 FROM match_players p WHERE p.match_id=r.match_id AND p.race IS NULL)"
                " ORDER BY r.match_id, r.duration DESC", (key,))
            for r in rows:
                try:
                    info = mod.parse_replay((self.replay_dir / r["stored_path"]).read_bytes())
                except (OSError, ValueError):
                    continue
                with self.db.tx() as c:
                    for p in info.players:
                        if p.race is not None:
                            done += c.execute("UPDATE match_players SET race=? WHERE match_id=? AND lower(name)=? AND race IS NULL",
                                              (p.race, r["match_id"], p.name.lower())).rowcount
        return done

    def backfill_maps(self) -> int:
        """맵 이름을 '모드 + 크기' 로만 적던 예전 리플레이(게임 모듈의 GENERIC_MAP_PREFIXES)를 다시 읽어 실제 맵 이름으로 바꾼다
        (시작할 때). 바꾼 경기 수를 돌려준다."""
        done = 0
        for g in games.GAMES:
            mod = g.module
            prefixes = getattr(mod, "GENERIC_MAP_PREFIXES", None) if mod else None
            if not prefixes:
                continue
            cond = " OR ".join("m.map_name LIKE ?" for _ in prefixes)
            rows = self.db.q(
                "SELECT r.match_id, r.stored_path, m.map_name FROM replays r JOIN matches m ON m.id=r.match_id AND m.game=?"
                f" WHERE ({cond}) ORDER BY r.match_id, r.duration DESC", (g.key, *(p + "%" for p in prefixes)))
            seen = set()
            for r in rows:
                if r["match_id"] in seen:
                    continue
                try:
                    info = mod.parse_replay((self.replay_dir / r["stored_path"]).read_bytes())
                except (OSError, ValueError):
                    continue
                if info.map_path and info.map_name != r["map_name"] and not info.map_path.startswith(prefixes):
                    with self.db.tx() as c:
                        c.execute("UPDATE matches SET map_path=?, map_name=? WHERE id=?", (info.map_path, info.map_name, r["match_id"]))
                    seen.add(r["match_id"])
                    done += 1
        return done

    def backfill_player_stats(self) -> int:
        """지표 열이 생기기 전에 올라온 리플레이를 다시 읽어 채운다 (시작할 때 한 번)."""
        rows = self.db.q(
            "SELECT r.match_id, r.stored_path FROM replays r JOIN matches m ON m.id=r.match_id AND m.game='rakmu'"
            " WHERE EXISTS (SELECT 1 FROM match_players p"
            " WHERE p.match_id=r.match_id AND p.peak_army IS NULL) ORDER BY r.match_id, r.duration DESC")
        done = 0
        for r in rows:
            try:
                info = rakmu.parse_replay((self.replay_dir / r["stored_path"]).read_bytes())
            except (OSError, rakmu.ReplayError):
                continue
            with self.db.tx() as c:
                self._save_player_stats(c, r["match_id"], info, prefer=False)
            done += 1
        return done

    # ------------------------------------------------------------------ 로비 서버와 동기화
    def import_rakmu_records(self) -> dict:
        return self.import_server_records("rakmu")

    def import_server_records(self, game_key: str) -> dict:
        """로비(호환) 서버 matches.json 의 모든 대전을 경기로 가져온다 (리플레이가 없어도).

        - 같은 경기 = server_ref(서버 기록 id, 옛 기록은 시간|참가자). 리플레이로 먼저 생긴 경기는 이름·시간으로 찾아 연결.
        - 승패는 서버 결과로 덮어쓴다. 리더보드는 서버 결과만 쓰므로 게임 안 랭킹(server.py ranking_rows)과 같아진다.
        """
        stats = {"created": 0, "linked": 0, "results": 0, "mismatch": []}
        src = self.source(game_key)
        if src is None:
            return stats
        mod = games.get(game_key).module
        recs = src.records(force=True)
        if game_key == "rakmu":     # 다시보기 녹화 정리는 라크무 리플레이(.rkr 시드) 기준
            stats["playbacks_removed"] = self.cleanup_playbacks()
        excluded = {r["server_ref"] for r in self.db.q("SELECT server_ref FROM excluded_matches WHERE game=?", (game_key,))}
        with self.db.tx() as c:
            for rec in recs:
                names = list(dict.fromkeys(rec.players))
                if len({n for n in names}) < 2 or rec.time is None:
                    continue
                if rec.ref in excluded:         # 컴퓨터가 낀 경기 (리플레이로 확인) — 전적에 넣지 않는다
                    continue
                m = c.execute("SELECT * FROM matches WHERE game=? AND server_ref=?", (game_key, rec.ref)).fetchone()
                if m is None:
                    m = self._find_unlinked(c, game_key, rec, names)
                    if m is not None:
                        c.execute("UPDATE matches SET server_ref=? WHERE id=?", (rec.ref, m["id"]))
                        stats["linked"] += 1
                if m is None:
                    mhash = hashlib.sha256(f"{game_key}|server|{rec.ref}".encode()).hexdigest()
                    cur = c.execute(
                        "INSERT INTO matches(game,hash,map_path,map_name,played_at,duration,gametype,server_ref)"
                        " VALUES(?,?,?,?,?,0,?,?)",
                        (game_key, mhash, rec.map, mod.map_display(rec.map), rec.time.strftime("%Y-%m-%d %H:%M:%S"),
                         "rank" if rec.ladder else "normal", rec.ref))
                    for i, n in enumerate(names):
                        c.execute("INSERT INTO match_players(match_id,slot,name) VALUES(?,?,?)", (cur.lastrowid, i, n))
                    m = c.execute("SELECT * FROM matches WHERE id=?", (cur.lastrowid,)).fetchone()
                    stats["created"] += 1
                room = str(rec.raw.get("room") or "")[:64]
                if room and m["room"] != room:
                    c.execute("UPDATE matches SET room=? WHERE id=?", (room, m["id"]))
                if rec.results:
                    rows = c.execute("SELECT slot, name, result FROM match_players WHERE match_id=?", (m["id"],)).fetchall()
                    by_name = {k.lower(): v for k, v in rec.results.items()}
                    want = {r["slot"]: by_name.get(r["name"].lower()) for r in rows}
                    if m["result_source"] != "server" or any(r["result"] != want[r["slot"]] for r in rows):
                        c.execute("UPDATE matches SET result_source='server', gametype=? WHERE id=?",
                                  ("rank" if rec.ladder else "normal", m["id"]))
                        for slot, wl in want.items():
                            c.execute("UPDATE match_players SET result=? WHERE match_id=? AND slot=?", (wl, m["id"], slot))
                        stats["results"] += 1
        stats["mismatch"] = self.ranking_mismatch([r for r in recs if r.ref not in excluded], game_key)
        return stats

    def _find_unlinked(self, c, game_key, rec, names):
        lo = (rec.time - dt.timedelta(minutes=self.window)).strftime("%Y-%m-%d %H:%M:%S")
        hi = (rec.time + dt.timedelta(minutes=self.window)).strftime("%Y-%m-%d %H:%M:%S")
        want = {n.lower() for n in names}
        for m in c.execute("SELECT * FROM matches WHERE game=? AND server_ref IS NULL AND played_at BETWEEN ? AND ?"
                           " ORDER BY played_at", (game_key, lo, hi)).fetchall():
            have = {r[0].lower() for r in c.execute("SELECT name FROM match_players WHERE match_id=?", (m["id"],))}
            if have == want:
                return m
        return None

    def ranking_mismatch(self, recs, game_key: str = "rakmu") -> list:
        """서버와 같은 방법(server.py compute_ranking)으로 센 승/패/무와 사이트 리더보드가 다른 계정 목록."""
        tally = {}
        for rec in recs:
            if len(set(rec.players)) < 2:
                continue
            for acc, wl in rec.results.items():
                if acc:
                    t = tally.setdefault(acc, {"win": 0, "lose": 0, "draw": 0})
                    t[wl] += 1
        site = {r["name"]: {"win": r["w"], "lose": r["l"], "draw": r["d"]} for r in self.leaderboard(game_key)}
        return sorted(n for n in set(tally) | set(site) if tally.get(n) != site.get(n))

    sync_rakmu_results = import_rakmu_records   # 예전 이름

    # ------------------------------------------------------------------ 조회
    def match_rows(self, game: str, player: str = "", race: str = "", map_name: str = "",
                   gametype: str = "", page: int = 1, per_page: int = 20):
        where, args = ["m.game=?"], [game]
        if player:
            where.append("EXISTS (SELECT 1 FROM match_players x WHERE x.match_id=m.id AND x.name LIKE ? COLLATE NOCASE)")
            args.append(f"%{player}%")
        if race != "":
            where.append("EXISTS (SELECT 1 FROM match_players x WHERE x.match_id=m.id AND x.race=?)")
            args.append(int(race))
        if map_name:
            where.append("m.map_name=?")
            args.append(map_name)
        if gametype:
            where.append("m.gametype=?")
            args.append(gametype)
        w = " AND ".join(where)
        total = self.db.one(f"SELECT COUNT(*) n FROM matches m WHERE {w}", args)["n"]
        rows = self.db.q(f"SELECT m.* FROM matches m WHERE {w} ORDER BY m.played_at DESC, m.id DESC LIMIT ? OFFSET ?",
                         args + [per_page, (max(1, page) - 1) * per_page])
        return total, [self._with_players(r) for r in rows]

    def _with_players(self, m) -> dict:
        d = dict(m)
        d["players"] = [dict(p) for p in self.db.q(
            "SELECT * FROM match_players WHERE match_id=? ORDER BY slot", (m["id"],))]
        d["replays"] = [dict(r) for r in self.db.q(
            "SELECT id, filename, size, duration, uploader, uploaded_at FROM replays WHERE match_id=? ORDER BY duration DESC, id",
            (m["id"],))]
        return d

    def match(self, game: str, mhash: str):
        m = self.db.one("SELECT * FROM matches WHERE game=? AND hash=?", (game, mhash))
        return self._with_players(m) if m else None

    def replay_for_download(self, mhash: str, replay_id: int | None = None):
        m = self.db.one("SELECT * FROM matches WHERE hash=?", (mhash,))
        if not m:
            return None
        if replay_id:
            r = self.db.one("SELECT * FROM replays WHERE match_id=? AND id=?", (m["id"], replay_id))
        else:
            r = self.db.one("SELECT * FROM replays WHERE match_id=? ORDER BY duration DESC, id LIMIT 1", (m["id"],))
        if not r:
            return None
        self.db.run("UPDATE matches SET downloads=downloads+1 WHERE id=?", (m["id"],))
        return self.replay_dir / r["stored_path"], r["filename"]

    def maps(self, game: str) -> list:
        return [dict(r) for r in self.db.q(
            "SELECT map_name, COUNT(*) n, AVG(NULLIF(duration,0)) avg_dur, MAX(played_at) last,"
            " SUM(gametype='rank') ranked FROM matches WHERE game=? GROUP BY map_name ORDER BY n DESC, map_name", (game,))]

    def map_stats(self, game: str, map_name: str) -> dict:
        """맵 하나의 통계: 경기 수·평균 시간, 종족별 출전/승률, 1:1 종족 상성, 많이 이긴 플레이어, 최근 경기."""
        head = self.db.one(
            "SELECT COUNT(*) n, AVG(NULLIF(duration,0)) avg_dur, MAX(duration) max_dur, MIN(NULLIF(duration,0)) min_dur,"
            " MAX(played_at) last, SUM(gametype='rank') ranked FROM matches WHERE game=? AND map_name=?", (game, map_name))
        st = self.race_stats(game, map_name)
        top = [dict(r) for r in self.db.q(
            "SELECT p.name, COUNT(*) n, SUM(p.result='win') w, SUM(p.result='lose') l FROM match_players p"
            " JOIN matches m ON m.id=p.match_id WHERE m.game=? AND m.map_name=?"
            " GROUP BY p.name ORDER BY w DESC, n DESC, p.name LIMIT 8", (game, map_name))]
        recent = [self._with_players(m) for m in self.db.q(
            "SELECT * FROM matches WHERE game=? AND map_name=? ORDER BY played_at DESC, id DESC LIMIT 5", (game, map_name))]
        # 통계 지표(화면에서 종족·상대 종족으로 거른다): 참가자 1명 = 1줄. 상대 종족은 1:1 경기만.
        entries = [dict(r) for r in self.db.q(
            "SELECT p.race, p.result, m.duration dur, p.peak_army, p.units_made, p.buildings_made,"
            " (SELECT o.race FROM match_players o WHERE o.match_id=m.id AND o.slot!=p.slot) opp,"
            " (SELECT COUNT(*) FROM match_players c WHERE c.match_id=m.id) np"
            " FROM match_players p JOIN matches m ON m.id=p.match_id WHERE m.game=? AND m.map_name=?"
            " ORDER BY m.played_at DESC LIMIT 4000", (game, map_name))]
        for x in entries:
            if x.pop("np") != 2:
                x["opp"] = None
        mirror = {r["race"]: r["n"] for r in self.db.q(
            "SELECT a.race, COUNT(*) n FROM match_players a JOIN match_players b ON a.match_id=b.match_id AND a.slot<b.slot"
            " JOIN matches m ON m.id=a.match_id WHERE m.game=? AND m.map_name=? AND a.race=b.race"
            " AND (SELECT COUNT(*) FROM match_players c WHERE c.match_id=m.id)=2 GROUP BY a.race", (game, map_name))}
        return {"head": dict(head), "per": st["per"], "vs": st["vs"], "top": top, "recent": recent,
                "entries": entries, "mirror": mirror}

    def today_count(self, game: str) -> int:
        return self.db.one("SELECT COUNT(*) n FROM matches WHERE game=? AND date(played_at)=date('now','localtime')",
                           (game,))["n"]

    def leaderboard(self, game: str) -> list:
        """게임 안 랭킹과 같은 규칙: 로비 서버 결과가 있는 경기만, 계정 이름 그대로(대소문자 구분),
        점수 = 1000 + 승×10 − 패×10. 리플레이로 추정한 승패는 넣지 않는다."""
        rows = self.db.q(
            "SELECT p.name, SUM(p.result='win') w, SUM(p.result='lose') l, SUM(p.result='draw') d, COUNT(*) games,"
            " MAX(m.played_at) last FROM match_players p JOIN matches m ON m.id=p.match_id"
            " WHERE m.game=? AND m.result_source='server' AND p.result IN ('win','lose','draw') AND p.name!=''"
            " GROUP BY p.name", (game,))
        out = []
        for r in rows:
            d = dict(r)
            d["w"], d["l"], d["d"] = d["w"] or 0, d["l"] or 0, d["d"] or 0
            d["points"] = max(0, POINTS_BASE + POINTS_WIN * d["w"] - POINTS_LOSE * d["l"])
            decided = d["w"] + d["l"]
            d["rate"] = (100.0 * d["w"] / decided) if decided else None
            races = self.db.q("SELECT p.race, COUNT(*) n FROM match_players p JOIN matches m ON m.id=p.match_id"
                              " WHERE m.game=? AND p.name=? AND p.race IS NOT NULL GROUP BY p.race ORDER BY n DESC",
                              (game, d["name"]))
            d["main_race"] = races[0]["race"] if races else None
            out.append(d)
        out.sort(key=lambda r: (-r["points"], -r["w"], r["l"], r["name"]))   # server.py ranking_rows 와 같은 순서
        for i, r in enumerate(out, 1):
            r["rank"] = i
        return out

    def player(self, game: str, name: str):
        rows = self.leaderboard(game)
        return next((r for r in rows if r["name"] == name), None) or \
            next((r for r in rows if r["name"].lower() == name.lower()), None)

    def basic_stats(self, game: str) -> dict:
        """종족 정보가 없는 게임의 게임통계: 경기·참가자 수, 무승부·미확인, 경기 많은 플레이어, 시간대."""
        head = self.db.one(
            "SELECT COUNT(*) n,"
            " (SELECT COUNT(DISTINCT p.name) FROM match_players p JOIN matches x ON x.id=p.match_id WHERE x.game=?) players,"
            " SUM(EXISTS (SELECT 1 FROM match_players p WHERE p.match_id=m.id AND p.result='draw')) draws,"
            " SUM(m.result_source IS NULL) unknown FROM matches m WHERE m.game=?", (game, game))
        top = [dict(r) for r in self.db.q(
            "SELECT p.name, COUNT(*) n, SUM(p.result='win') w, SUM(p.result='lose') l, SUM(p.result='draw') d"
            " FROM match_players p JOIN matches m ON m.id=p.match_id WHERE m.game=?"
            " GROUP BY p.name ORDER BY n DESC, w DESC, p.name LIMIT 10", (game,))]
        hours = {r["h"]: r["n"] for r in self.db.q(
            "SELECT substr(played_at, 12, 2) h, COUNT(*) n FROM matches WHERE game=? GROUP BY h", (game,))}
        return {"head": dict(head), "top": top, "hours": hours}

    def race_stats(self, game: str, map_name: str | None = None) -> dict:
        """종족별 승률 + 종족 상성표 (1:1 경기 기준). map_name 을 주면 그 맵만."""
        mf, ma = (" AND m.map_name=?", (map_name,)) if map_name is not None else ("", ())
        per = {r["race"]: dict(r) for r in self.db.q(
            "SELECT p.race, COUNT(*) n, SUM(p.result='win') w, SUM(p.result='lose') l, SUM(p.result='draw') d"
            " FROM match_players p JOIN matches m ON m.id=p.match_id WHERE m.game=?" + mf + " GROUP BY p.race", (game, *ma))}
        vs = {}
        for r in self.db.q(
                "SELECT a.race ra, b.race rb, SUM(a.result='win') w, SUM(a.result='lose') l FROM match_players a"
                " JOIN match_players b ON a.match_id=b.match_id AND a.slot!=b.slot JOIN matches m ON m.id=a.match_id"
                " WHERE m.game=? AND (SELECT COUNT(*) FROM match_players c WHERE c.match_id=m.id)=2" + mf +
                " GROUP BY a.race, b.race", (game, *ma)):
            vs[(r["ra"], r["rb"])] = (r["w"] or 0, r["l"] or 0)
        return {"per": per, "vs": vs}
