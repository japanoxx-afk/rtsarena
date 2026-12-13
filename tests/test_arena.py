"""python -m unittest discover -s tests -v   (표준 라이브러리만, 네트워크는 127.0.0.1 만 사용)"""
import gzip
import io
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "launcher" / "rakmu"))

from arena.config import Config  # noqa: E402
from arena.db import Database  # noqa: E402
from arena.games import rakmu  # noqa: E402
from arena.rakmu_server import RakmuServerSource  # noqa: E402
from arena.store import Store  # noqa: E402
from arena.web import make_server  # noqa: E402
import arena_upload  # noqa: E402


def make_rkr(players, slots, races=None, date="2026-11-21T20:00:00", seed=1234, mapname="DATA\\MAPS\\[2]Distant.rkm",
             final_buildings=None, duration=300.0, truncated=False) -> bytes:
    """players: [(index, name)]; final_buildings: {owner: count} 마지막 장면 건물 수."""
    head = {"format": 3, "date": date, "map": mapname, "map_rkm": "",
            "players": [{"index": i, "name": n, "race": (races or [0] * 8)[i]} for i, n in players],
            "types": {}, "local": players[0][0], "seed": seed, "options": "", "frame0": 1, "commands": True,
            "races": races or [0, 1, 3, 3, 3, 3, 3, 3], "slots": slots}
    units, uid = [], 1
    for owner, n in (final_buildings or {}).items():
        for _ in range(n):
            units.append([uid, 10, owner, 100, 100, 500, 1])
            uid += 1
    lines = [json.dumps(head), json.dumps({"t": 0.0, "k": [[900, 5, 0, 1, 1, 50, 0], [901, 5, 1, 1, 1, 50, 0]]}),
             json.dumps({"t": duration, "k": units})]
    raw = ("\n".join(lines) + "\n").encode()
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as g:
        g.write(raw)
    data = buf.getvalue()
    return data[:-10] if truncated else data


class FakeSource(RakmuServerSource):
    def __init__(self, raw):
        super().__init__(file="x")
        self.raw = raw

    def records(self, force=False):
        from arena.rakmu_server import ServerRecord
        return [ServerRecord(r) for r in self.raw]


def new_store(tmp, raw=None):
    db = Database(Path(tmp) / "a.sqlite3")
    return Store(db, Path(tmp) / "replays", FakeSource(raw) if raw is not None else None, 15)


class ParseTests(unittest.TestCase):
    def test_single_vs_computer_is_not_multiplayer(self):
        info = rakmu.parse_replay(make_rkr([(0, "aa")], [32, 16, 0, 0, 0, 0, 0, 0]))
        self.assertEqual(info.human_slots, 1)
        self.assertEqual(info.computers, 1)
        self.assertFalse(rakmu.is_multiplayer(info))

    def test_two_humans_and_inferred_result(self):
        info = rakmu.parse_replay(make_rkr([(0, "aa"), (1, "bb")], [32, 32, 0, 0, 0, 0, 0, 0],
                                           final_buildings={0: 3, 1: 0}, duration=512.5))
        self.assertTrue(rakmu.is_multiplayer(info))
        self.assertEqual(info.duration, 512.5)
        self.assertEqual(info.map_name, "(2) Distant")
        self.assertEqual(info.inferred_results(), {0: "win", 1: "lose"})

    def test_garbage_rejected(self):
        with self.assertRaises(rakmu.ReplayError):
            rakmu.parse_replay(b"not a replay")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_single_player_rejected_and_not_stored(self):
        st = new_store(self.tmp)
        r = st.ingest("rakmu", make_rkr([(0, "aa")], [32, 16, 0, 0, 0, 0, 0, 0]), "x.rkr", "aa")
        self.assertFalse(r.ok)
        self.assertEqual(st.db.one("SELECT COUNT(*) n FROM matches")["n"], 0)
        self.assertEqual(list(Path(self.tmp, "replays").rglob("*.rkr")), [])

    def test_two_povs_merge_and_duplicate(self):
        st = new_store(self.tmp)
        a = make_rkr([(0, "aa"), (1, "bb")], [32, 32, 0, 0, 0, 0, 0, 0], final_buildings={0: 2, 1: 0})
        b = make_rkr([(0, "aa"), (1, "bb")], [32, 32, 0, 0, 0, 0, 0, 0], date="2026-11-21T20:00:01",
                     final_buildings={0: 2, 1: 0}, duration=301)
        r1 = st.ingest("rakmu", a, "a.rkr", "aa")
        r2 = st.ingest("rakmu", b, "b.rkr", "bb")
        r3 = st.ingest("rakmu", a, "a.rkr", "aa")
        self.assertEqual((r1.status, r2.status, r3.status), ("created", "merged", "duplicate"))
        self.assertEqual(r1.match_hash, r2.match_hash)
        total, rows = st.match_rows("rakmu")
        self.assertEqual(total, 1)
        self.assertEqual(len(rows[0]["replays"]), 2)
        self.assertEqual({p["name"]: p["result"] for p in rows[0]["players"]}, {"aa": "win", "bb": "lose"})
        self.assertEqual(rows[0]["result_source"], "replay")

    def test_server_record_fills_missing_name_and_results(self):
        raw = [{"time": "2026-11-21 19:59:50", "map": "[2]Distant", "players": ["aa", "상대"], "room": "r",
                "results": {"aa": {"code": 0x82, "score": -10}, "상대": {"code": 0x81, "score": 10}}}]
        st = new_store(self.tmp, raw)
        data = make_rkr([(0, "aa")], [32, 32, 0, 0, 0, 0, 0, 0], races=[1, 2, 3, 3, 3, 3, 3, 3])
        r = st.ingest("rakmu", data, "c.rkr", "aa")
        self.assertTrue(r.ok, r.message)
        m = st.match("rakmu", r.match_hash)
        self.assertEqual(m["gametype"], "rank")
        self.assertEqual(m["result_source"], "server")
        self.assertEqual({p["name"]: (p["race"], p["result"]) for p in m["players"]},
                         {"aa": (1, "lose"), "상대": (2, "win")})

    def test_missing_opponent_without_server_record_rejected(self):
        st = new_store(self.tmp, [])
        r = st.ingest("rakmu", make_rkr([(0, "aa")], [32, 32, 0, 0, 0, 0, 0, 0]), "d.rkr", "aa")
        self.assertFalse(r.ok)

    def test_sync_applies_late_server_results(self):
        raw = [{"time": "2026-11-21 20:00:05", "map": "m", "players": ["aa", "bb"], "results": {}}]
        st = new_store(self.tmp, raw)
        import datetime as dt
        now = dt.datetime.now().replace(microsecond=0)
        raw[0]["time"] = now.strftime("%Y-%m-%d %H:%M:%S")
        r = st.ingest("rakmu", make_rkr([(0, "aa"), (1, "bb")], [32, 32, 0, 0, 0, 0, 0, 0], date=now.isoformat()), "e.rkr")
        self.assertIsNone(st.match("rakmu", r.match_hash)["result_source"])
        raw[0]["results"] = {"aa": {"code": 2}, "bb": {"code": 1}}
        s = st.import_rakmu_records()
        self.assertEqual((s["created"], s["results"], s["mismatch"]), (0, 1, []))
        m = st.match("rakmu", r.match_hash)
        self.assertEqual({p["name"]: p["result"] for p in m["players"]}, {"aa": "lose", "bb": "win"})
        lb = st.leaderboard("rakmu")
        self.assertEqual([(x["name"], x["points"]) for x in lb], [("bb", 1010), ("aa", 990)])


class RankingSyncTests(unittest.TestCase):
    """사이트 리더보드 = 게임 안 랭킹 (라크무 서버 matches.json 기준)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_all_server_games_imported_and_ranking_equals_server(self):
        raw = [
            {"id": "m1", "time": "2026-11-20 20:00:00", "map": "[2]Distant", "players": ["Aa", "bb"],
             "results": {"Aa": {"code": 1, "wl": "win"}, "bb": {"code": 2, "wl": "lose"}}},
            {"time": "2026-11-20 21:00:00", "map": "[2]Distant", "players": ["Aa", "cc"],          # id 없는 옛 기록
             "results": {"Aa": {"code": 0x82, "wl": "lose"}, "cc": {"code": 0x81, "wl": "win"}}},
            {"id": "m3", "time": "2026-11-20 22:00:00", "map": "m", "players": ["bb", "cc"],
             "results": {"bb": {"code": 3, "wl": "draw"}, "cc": {"code": 3, "wl": "draw"}}},
            {"id": "m4", "time": "2026-11-20 23:00:00", "map": "m", "players": ["solo"], "results": {}},  # 혼자: 제외
            {"id": "m5", "time": "2026-11-20 23:30:00", "map": "m", "players": ["bb", "cc"], "results": {}},  # 결과 없음
        ]
        st = new_store(self.tmp, raw)
        s = st.import_rakmu_records()
        self.assertEqual((s["created"], s["results"], s["mismatch"]), (4, 3, []))
        self.assertEqual(st.import_rakmu_records()["created"], 0)                          # 두 번 가져와도 그대로
        # 리플레이로만 추정한 경기는 랭킹에 안 들어간다
        st.ingest("rakmu", make_rkr([(0, "dd"), (1, "ee")], [32, 32] + [0] * 6, date="2026-11-19T10:00:00",
                                    final_buildings={0: 1, 1: 0}), "x.rkr")
        lb = {r["name"]: (r["points"], r["w"], r["l"], r["d"]) for r in st.leaderboard("rakmu")}
        self.assertEqual(lb, {"Aa": (1000, 1, 1, 0), "cc": (1010, 1, 0, 1), "bb": (990, 0, 1, 1)})
        self.assertEqual(st.ranking_mismatch(st.rakmu.records()), [])
        total, rows = st.match_rows("rakmu")
        self.assertEqual(total, 5)                                                         # 서버 4 + 리플레이 1
        self.assertTrue(all(not m["replays"] for m in rows if m["server_ref"]))
        rank = st.match_rows("rakmu", player="cc")[1]
        self.assertTrue(any(m["gametype"] == "rank" for m in rank))

    def test_replay_uploaded_after_server_import_joins_same_match(self):
        raw = [{"id": "g1", "time": "2026-11-21 20:00:03", "map": "[2]Distant", "players": ["aa", "bb"],
                "results": {"aa": {"code": 1, "wl": "win"}, "bb": {"code": 2, "wl": "lose"}}}]
        st = new_store(self.tmp, raw)
        st.import_rakmu_records()
        before = st.match_rows("rakmu")[1][0]
        # 리플레이 쪽 추정(bb 승)은 서버 결과를 덮지 않는다
        r = st.ingest("rakmu", make_rkr([(0, "bb"), (1, "aa")], [32, 32] + [0] * 6, races=[2, 1] + [3] * 6,
                                        final_buildings={0: 3, 1: 0}, duration=420), "g1.rkr", "bb")
        self.assertEqual((r.status, r.match_hash), ("merged", before["hash"]))
        m = st.match("rakmu", r.match_hash)
        self.assertEqual(st.match_rows("rakmu")[0], 1)
        self.assertEqual({p["name"]: (p["race"], p["result"]) for p in m["players"]},
                         {"aa": (1, "win"), "bb": (2, "lose")})
        self.assertEqual((m["duration"], m["map_name"], len(m["replays"])), (420, "(2) Distant", 1))

    def test_result_uses_code_not_stored_wl(self):
        """2026-11-22 NAS: 예전 서버가 점수로 매긴 "wl": "draw" 가 파일에 남아 있었다. 서버 랭킹은 코드로 다시 판정한다."""
        raw = [{"time": "2026-11-21 03:08:46", "map": "[2]Distant.rkm", "players": ["aa", "zz"],
                "results": {"aa": {"code": 1, "score": 0, "wl": "draw"}, "zz": {"code": 2, "score": 0, "wl": "draw"}}},
               {"id": "s1", "time": "2026-11-21 04:00:00", "map": "m", "players": ["aa", "zz"],      # 코드 없음 → 점수
                "results": {"aa": {"score": 5}, "zz": {"score": 2}}}]
        st = new_store(self.tmp, raw)
        st.import_rakmu_records()
        lb = {r["name"]: (r["w"], r["l"], r["d"]) for r in st.leaderboard("rakmu")}
        self.assertEqual(lb, {"aa": (2, 0, 0), "zz": (0, 2, 0)})

    def test_playback_recordings_are_not_new_matches(self):
        """런처가 다시보기를 녹화해 올린다: 같은 시드, 늦은 녹화 시각 → 새 경기가 아니다 (지금 받을 때와 예전 데이터 정리 둘 다)."""
        raw = [{"id": "g1", "time": "2026-11-21 20:00:00", "map": "[2]Distant", "players": ["aa", "bb"],
                "results": {"aa": {"code": 1}, "bb": {"code": 2}}}]
        real = make_rkr([(0, "aa"), (1, "bb")], [32, 32] + [0] * 6, seed=777, date="2026-11-21T20:00:04", duration=600)
        other = make_rkr([(1, "bb"), (0, "aa")], [32, 32] + [0] * 6, seed=777, date="2026-11-21T20:00:05", duration=590)
        plays = [make_rkr([(0, "aa"), (1, "bb")], [32, 32] + [0] * 6, seed=777, date=f"2026-11-21T{h}:00", duration=d)
                 for h, d in (("20:40", 120), ("21:10", 600), ("22:30", 30))]
        st = new_store(self.tmp, raw)
        st.import_rakmu_records()
        self.assertEqual(st.ingest("rakmu", real, "a.rkr", "aa").status, "merged")
        self.assertEqual(st.ingest("rakmu", other, "b.rkr", "bb").status, "merged")      # 상대 리플레이는 합친다
        for i, data in enumerate(plays):
            self.assertEqual(st.ingest("rakmu", data, f"p{i}.rkr", "aa").status, "duplicate")
        self.assertEqual(st.match_rows("rakmu")[0], 1)
        self.assertEqual(len(st.match_rows("rakmu")[1][0]["replays"]), 2)

        # 예전 코드로 이미 받아 둔 다시보기: 서버 경기에 끼어든 것 + 따로 생긴 경기 → 정리
        st2 = new_store(tempfile.mkdtemp(), raw)
        st2._original_of_playback = lambda *a: None
        st2.ingest("rakmu", plays[0], "p0.rkr", "aa")          # 진짜보다 먼저 와서 서버 경기(20:00)에 붙음
        st2.ingest("rakmu", real, "a.rkr", "aa")
        st2.ingest("rakmu", plays[2], "p2.rkr", "aa")          # 22:30 → 새 경기
        del st2._original_of_playback
        st2.db.run("UPDATE replays SET seed=NULL, rec_date=NULL")   # 열이 생기기 전 DB
        self.assertEqual(st2.import_rakmu_records()["playbacks_removed"], 2)   # 동기화할 때 정리된다
        total, rows = st2.match_rows("rakmu")
        self.assertEqual(total, 1)
        m = rows[0]
        self.assertEqual((m["server_ref"], m["duration"], len(m["replays"])), ("id:g1", 600, 1))
        self.assertEqual({p["name"]: p["result"] for p in m["players"]}, {"aa": "win", "bb": "lose"})
        self.assertEqual(len(list((Path(st2.replay_dir)).rglob("*.rkr"))), 1)      # 파일도 지움
        self.assertEqual(st2.cleanup_playbacks(), 0)


def make_screplay(names, multiplayer=True, end="2026-11-25_20-25-00", ticks=30 * 600, mapname="MAP\\Duel.map",
                  diagnostic=False):
    """samchun tools/replay_archive.py create() 와 같은 모양의 .screplay (내용물은 가짜)."""
    import hashlib
    import zipfile
    save, journal = b"\x53\x02\x00\x00\x53\x02\x00\x00" + b"s" * 64, b"journal" * 50
    meta = {"format": 3, "kind": "samchun-replay", "auto_saved": True, "multiplayer": multiplayer,
            "participants": [{"slot": i, "id": n} for i, n in enumerate(names)], "slot_ids": list(range(len(names))),
            "first_tick": 2, "last_tick": 2 + ticks, "tick_rate": 30, "command_count": 10,
            "completion": "diagnostic" if diagnostic else "completed", "diagnostic_only": diagnostic,
            "checkpoint_sha256": hashlib.sha256(save).hexdigest(), "journal_sha256": hashlib.sha256(journal).hexdigest(),
            "maps": [{"path": mapname, "member": "maps/0.map", "sha256": "", "size": 4}]}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("metadata.json", json.dumps(meta, ensure_ascii=False))
        z.writestr("checkpoint.sav", save)
        z.writestr("record.journal", journal)
        z.writestr("maps/0.map", b"map!")
    return buf.getvalue(), f"{end}_auto.screplay"


# 삼국지천명2 호환 서버(samchun server/compat_server.py 1.3.58) data/matches.json 과 같은 모양
SAMCHUN_RAW = [
    {"id": "a1", "time": "2026-11-25 20:00:00", "room": "한판", "map": "Duel", "players": ["Alpha", "Bravo"],
     "results": {"Alpha": {"code": 1, "at": "2026-11-25 20:20:00"}, "Bravo": {"code": 2, "at": "2026-11-25 20:20:01"}}},
    {"id": "a2", "time": "2026-11-25 21:00:00", "room": "두판", "map": "", "players": ["Alpha", "Bravo"],
     "results": {"Alpha": {"code": 1, "at": "x"}, "Bravo": {"code": 2, "at": "x"}}},
    {"id": "a3", "time": "2026-11-25 22:00:00", "room": "", "map": "", "players": ["Bravo", "Delta"],
     "results": {"Bravo": {"code": 1, "at": "x"}, "Delta": {"code": 2, "at": "x"}}},
    {"id": "a4", "time": "2026-11-25 23:00:00", "room": "", "map": "", "players": ["Delta", "Alpha"],
     "results": {"Delta": {"code": 3, "at": "x"}, "Alpha": {"code": 3, "at": "x"}}},
    {"id": "a5", "time": "2026-11-25 23:10:00", "room": "혼자", "map": "", "players": ["Solo"],
     "results": {"Solo": {"code": 1, "at": "x"}}},                                   # 혼자: 제외
    {"id": "a6", "time": "2026-11-25 23:30:00", "room": "진행 중", "map": "", "players": ["Alpha", "Delta"], "results": {}},
]
# 같은 기록으로 호환 서버 ranking.json 이 내는 순서 (점수, 승, 패, 무)
SAMCHUN_SERVER_RANKING = [("Alpha", 1020, 2, 0, 1), ("Bravo", 990, 1, 2, 0), ("Delta", 990, 0, 1, 1)]


class SamchunTests(unittest.TestCase):
    """드롭박스 삼국지천명2: 호환 서버 matches.json → 리더보드(= 게임 안 랭킹)·전적기록."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_import_and_leaderboard_equals_in_game_ranking(self):
        db = Database(Path(self.tmp) / "a.sqlite3")
        st = Store(db, Path(self.tmp) / "replays", None, 15, {"samchun": FakeSource(SAMCHUN_RAW)})
        self.assertEqual(st.import_rakmu_records()["created"], 0)          # 라크무는 설정 안 됨 → 아무것도 안 함
        s = st.import_server_records("samchun")
        self.assertEqual((s["created"], s["results"], s["mismatch"]), (5, 4, []))
        self.assertEqual(st.import_server_records("samchun")["created"], 0)
        lb = [(r["name"], r["points"], r["w"], r["l"], r["d"]) for r in st.leaderboard("samchun")]
        self.assertEqual(lb, SAMCHUN_SERVER_RANKING)
        self.assertEqual(st.leaderboard("rakmu"), [])                     # 게임끼리 섞이지 않는다
        total, rows = st.match_rows("samchun")
        self.assertEqual(total, 5)
        self.assertEqual(rows[-1]["map_name"], "Duel")
        self.assertEqual(rows[-1]["room"], "한판")
        self.assertEqual(rows[-2]["map_name"], "맵 정보 없음")
        self.assertIsNone(rows[0]["result_source"])                        # 결과 대기 중인 경기
        self.assertEqual(st.basic_stats("samchun")["head"]["draws"], 1)
        db.conn.close()

    def test_replay_upload_links_to_server_match(self):
        db = Database(Path(self.tmp) / "a.sqlite3")
        st = Store(db, Path(self.tmp) / "replays", None, 15, {"samchun": FakeSource(SAMCHUN_RAW)})
        st.import_server_records("samchun")
        # 20:00 에 시작해 10분 한 Alpha vs Bravo (서버 기록 a1) — 두 사람이 각자 올린다
        a = make_screplay(["Alpha", "Bravo"], end="2026-11-25_20-10-30")
        b = make_screplay(["Bravo", "Alpha"], end="2026-11-25_20-10-31")
        r1, r2 = st.ingest("samchun", *a), st.ingest("samchun", *b)
        self.assertEqual((r1.status, r2.status), ("merged", "merged"))
        self.assertEqual(r1.match_hash, r2.match_hash)
        self.assertEqual(st.ingest("samchun", *a).status, "duplicate")
        m = st.match("samchun", r1.match_hash)
        self.assertEqual(m["server_ref"], "id:a1")
        self.assertEqual(len(m["replays"]), 2)
        self.assertEqual({p["name"]: p["result"] for p in m["players"]}, {"Alpha": "win", "Bravo": "lose"})
        self.assertEqual(m["map_name"], "Duel")
        self.assertEqual(int(m["duration"]), 600)
        # 싱글·진단·손상 파일은 거절
        self.assertEqual(st.ingest("samchun", *make_screplay(["Alpha"], multiplayer=False)).status, "rejected")
        self.assertEqual(st.ingest("samchun", *make_screplay(["Alpha", "Bravo"], diagnostic=True)).status, "rejected")
        self.assertEqual(st.ingest("samchun", b"PK\x03\x04junk", "x.screplay").status, "rejected")
        # 서버 기록이 아직 없는 경기 → 리플레이로 먼저 생기고, 나중 서버 기록이 같은 경기에 붙는다
        late = make_screplay(["Echo", "Fox"], end="2026-11-26_01-10-00")
        r3 = st.ingest("samchun", *late)
        self.assertEqual(r3.status, "created")
        st.sources["samchun"].raw = SAMCHUN_RAW + [
            {"id": "z9", "time": "2026-11-26 01:00:05", "room": "", "map": "", "players": ["Fox", "Echo"],
             "results": {"Fox": {"code": 1}, "Echo": {"code": 2}}}]
        s = st.import_server_records("samchun")
        self.assertEqual((s["created"], s["linked"]), (0, 1))
        m = st.match("samchun", r3.match_hash)
        self.assertEqual({p["name"]: p["result"] for p in m["players"]}, {"Echo": "lose", "Fox": "win"})
        self.assertEqual([r["name"] for r in st.leaderboard("samchun")][-1], "Echo")
        db.conn.close()

    def test_pages(self):
        path = Path(self.tmp) / "matches.json"
        path.write_text(json.dumps(SAMCHUN_RAW, ensure_ascii=False), encoding="utf-8")
        os.environ.update({"ARENA_DATA_DIR": self.tmp, "ARENA_PORT": "0", "ARENA_HOST": "127.0.0.1",
                           "RAKMU_MATCHES_FILE": "", "RAKMU_MATCHES_URL": "",
                           "SAMCHUN_MATCHES_FILE": str(path), "SAMCHUN_MATCHES_URL": ""})
        try:
            httpd, store = make_server(Config())
        finally:
            os.environ["SAMCHUN_MATCHES_FILE"] = ""
        self.assertIsNone(store.source("rakmu"))
        store.import_server_records("samchun")
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            def get(p):
                with urllib.request.urlopen(url + p, timeout=5) as r:
                    return r.status, r.read().decode()
            code, html = get("/samchun/")
            self.assertEqual(code, 200)
            self.assertIn('<option value="samchun" selected>삼국지천명2</option>', html)
            self.assertLess(html.index("Alpha"), html.index("Bravo"))
            self.assertIn("1020", html)
            self.assertIn('href="/samchun/matches"', html)                 # 메뉴가 삼국지천명2 주소로 바뀜
            code, html = get("/samchun/matches")
            self.assertIn("리플레이 없음", html)
            self.assertNotIn('name="race"', html)                          # 종족 정보 없음 → 종족 필터 없음
            self.assertIn("방 한판", html)
            self.assertNotIn("Solo", html)
            for p in ("/samchun/stats", "/samchun/maps", "/samchun/player/Alpha", "/samchun/map/Duel",
                      "/samchun/matches?player=Delta", "/api/samchun/matches.json", "/rakmu/", "/rakmu/stats"):
                self.assertEqual(get(p)[0], 200, p)
            self.assertIn("시간대별 경기 수", get("/samchun/stats")[1])
            self.assertIn('<option value="rakmu">라크무</option>', get("/samchun/stats")[1])
        finally:
            httpd.shutdown()
            httpd.server_close()


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ.update({"ARENA_DATA_DIR": self.tmp, "ARENA_PORT": "0", "ARENA_HOST": "127.0.0.1",
                           "ARENA_UPLOAD_TOKEN": "test-token", "RAKMU_MATCHES_FILE": "", "RAKMU_MATCHES_URL": "",
                           "RAKMU_LAUNCHER_VERSION_URL": ""})   # 테스트에서는 GitHub 에 접속하지 않는다
        self.httpd, self.store = make_server(Config())
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=5) as r:
            return r.status, r.read(), r.headers

    def test_launcher_upload_pages_and_download(self):
        rdir = Path(self.tmp, "launcher_replays")
        rdir.mkdir()
        multi = make_rkr([(0, "용사"), (1, "bb")], [32, 32, 0, 0, 0, 0, 0, 0], final_buildings={0: 0, 1: 4})
        (rdir / "20261121_200000_[2]Distant.rkr").write_bytes(multi)
        (rdir / "20261121_210000_[2]Distant.rkr").write_bytes(make_rkr([(0, "용사")], [32, 16, 0, 0, 0, 0, 0, 0]))
        (rdir / "20261121_220000_[2]Distant.rkr").write_bytes(make_rkr([(0, "a"), (1, "b")], [32, 32] + [0] * 6,
                                                                        truncated=True))
        bad = arena_upload.ArenaUploader(self.tmp, rdir, self.url, "wrong")
        self.assertEqual(bad.scan_once(now=time.time() + 60)[0][1], "auth")
        up = arena_upload.ArenaUploader(self.tmp, rdir, self.url, "test-token", account_fn=lambda: "용사")
        rows = {name: status for name, status, _ in up.scan_once(now=time.time() + 60)}
        self.assertEqual(rows, {"20261121_200000_[2]Distant.rkr": "uploaded",
                                "20261121_210000_[2]Distant.rkr": "skipped"})   # 잘린 파일은 기록 중으로 보고 대기
        self.assertEqual(up.scan_once(now=time.time() + 60), [])               # 다시 올리지 않음

        code, body, _ = self.get("/rakmu/matches")
        html = body.decode()
        self.assertEqual(code, 200)
        self.assertIn("용사", html)
        self.assertIn("(2) Distant", html)
        self.assertIn("리플레이 ⬇", html)
        h = self.store.match_rows("rakmu")[1][0]["hash"]
        code, data, headers = self.get(f"/download/{h}")
        self.assertEqual(data, multi)
        self.assertIn("attachment", headers["Content-Disposition"])
        for p in ("/rakmu/", "/rakmu/stats", "/rakmu/maps", "/rakmu/player/%EC%9A%A9%EC%82%AC", "/iop/",
                  "/rakmu/matches?player=bb&race=1&gametype=normal", "/api/rakmu/matches.json"):
            self.assertEqual(self.get(p)[0], 200, p)
        self.assertEqual(self.store.match_rows("rakmu")[1][0]["downloads"], 1)

        # 맵통계: 미리보기 카드(경기 없는 맵 포함) + 맵별 통계 조각 + 그림 파일
        from arena.games import rakmu as rk
        html = self.get("/rakmu/maps")[1].decode()
        self.assertIn('data-nm="(2) Distant"', html)
        self.assertIn('data-nm="(8) X-ice"', html)               # 아직 경기가 없는 맵도 보인다
        img = rk.map_image("(2) Distant")
        self.assertTrue(img.startswith("/static/maps/rakmu/"))
        code, data, headers = self.get(img)
        self.assertEqual((code, headers["Content-Type"], data[:4]), (200, "image/png", b"\x89PNG"))
        frag = self.get("/rakmu/map/" + urllib.parse.quote("(2) Distant") + "?frag=1")[1].decode()
        self.assertIn("종족별 승률", frag)
        self.assertIn("총 진행게임 수", frag)
        self.assertIn("통계 지표", frag)
        self.assertIn("\"peak_army\": ", frag)          # 리플레이에서 뽑은 지표
        self.assertIn("용사", frag)
        self.assertIn("금광", frag)
        self.assertIsNotNone(self.store.db.one("SELECT peak_army FROM match_players WHERE name=?", ("용사",))[0])
        self.store.db.run("UPDATE match_players SET peak_army=NULL, units_made=NULL, buildings_made=NULL")
        self.assertEqual(self.store.backfill_player_stats(), 1)                  # 예전 리플레이 다시 읽기
        self.assertIsNotNone(self.store.db.one("SELECT units_made FROM match_players WHERE name=?", ("용사",))[0])
        self.assertEqual(self.get("/rakmu/map/" + urllib.parse.quote("(8) X-ice"))[0], 200)
        self.assertIn('class="mthumb"', self.get("/rakmu/matches")[1].decode())

    def test_install_download_tab(self):
        code, body, _ = self.get("/rakmu/download")
        html = body.decode()
        self.assertEqual(code, 200)
        self.assertIn('href="https://akansas.synology.me:5001/sharing/1AywKfMKA"', html)
        self.assertIn('href="/rakmu/download" class=active', html)
        self.assertNotIn("최신 런처", html)                                         # 버전 주소를 비우면 숨김
        self.assertIn('href="/rakmu/download"', self.get("/rakmu/")[1].decode())   # 모든 페이지 상단 탭

    def test_discord_button_on_every_page(self):
        for p in ("/rakmu/", "/rakmu/matches", "/rakmu/download", "/iop/"):
            html = self.get(p)[1].decode()
            self.assertIn('class="discord" href="https://discord.gg/YsYpTuHCh" target="_blank" rel="noopener"', html, p)
        from arena.web import discord_link
        cfg = self.httpd.RequestHandlerClass.cfg
        for bad in ("", "https://evil.example/x", "http://discord.gg/abc", 'https://discord.gg/a"><script>'):
            with mock.patch.object(cfg, "discord_url", bad):
                self.assertEqual(discord_link(cfg), "", bad)

    def test_latest_launcher_button_and_redirect(self):
        from arena.launcher_info import LauncherInfo
        ver = {"launcher_version": "0.9097",
               "launcher_url": "https://raw.githubusercontent.com/japanoxx-afk/new-rakum/main/RhakMuLauncher_v0.9097.exe",
               "launcher_size": 39356221, "launcher_sha256": "28" * 32}
        li = LauncherInfo("https://example/version.json", Path(self.tmp, "launcher_latest.json"),
                          fetch=lambda u: json.dumps(ver).encode())
        self.assertTrue(li.refresh())
        self.httpd.RequestHandlerClass.launcher = li
        self.httpd.RequestHandlerClass.cfg.rakmu_launcher_version_url = "https://example/version.json"
        html = self.get("/rakmu/download")[1].decode()
        self.assertIn("최신 런처 받기", html)
        self.assertIn("v0.9097 · 37.5 MB", html)
        self.assertIn("28" * 32, html)
        opener = urllib.request.build_opener(type("NoRedir", (urllib.request.HTTPRedirectHandler,),
                                                  {"redirect_request": lambda *a, **k: None}))
        with self.assertRaises(urllib.error.HTTPError) as cm:
            opener.open(self.url + "/rakmu/download/launcher", timeout=5)
        self.assertEqual((cm.exception.code, cm.exception.headers["Location"]), (302, ver["launcher_url"]))
        # 새 버전이 나오면 따라간다
        ver.update(launcher_version="0.9098", launcher_url=ver["launcher_url"].replace("9097", "9098"))
        self.assertTrue(li.refresh())
        self.assertIn("v0.9098", self.get("/rakmu/download")[1].decode())
        # 재시작해도 마지막 값 유지, 받기 실패 시 기존 값 유지
        def boom(u):
            raise OSError("offline")
        li2 = LauncherInfo("https://example/version.json", Path(self.tmp, "launcher_latest.json"), fetch=boom)
        self.assertFalse(li2.refresh())
        self.assertEqual(li2.get()["version"], "0.9098")

    def test_launcher_info_rejects_foreign_urls(self):
        from arena.launcher_info import validate
        good = {"launcher_version": "0.9097",
                "launcher_url": "https://raw.githubusercontent.com/japanoxx-afk/new-rakum/main/a.exe"}
        self.assertIsNotNone(validate(good))
        for bad_url in ("https://evil.example/a.exe", "http://raw.githubusercontent.com/japanoxx-afk/new-rakum/main/a.exe",
                        "https://raw.githubusercontent.com/japanoxx-afk/new-rakum/../x/a.exe",
                        "https://raw.githubusercontent.com/japanoxx-afk/new-rakum/main/a.exe\"><script>"):
            self.assertIsNone(validate(dict(good, launcher_url=bad_url)), bad_url)
        self.assertIsNone(validate(dict(good, launcher_version="<b>")))

    def test_404(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/nope/x")
        self.assertEqual(cm.exception.code, 404)


class DbRecoveryTests(unittest.TestCase):
    """2026-11-21 NAS: 트랜잭션이 열린 채 남아 동기화가 매번 실패하고, 잠금이 안 풀려 요청 스레드가 쌓였다."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = Database(Path(self.tmp) / "a.sqlite3")

    def tearDown(self):
        self.db.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_leftover_transaction_is_rolled_back(self):
        self.db.conn.execute("BEGIN")          # 실패한 COMMIT 뒤처럼 열린 채 남김
        with self.db.tx() as c:
            c.execute("INSERT INTO matches(game,hash,map_path,map_name,played_at) VALUES('rakmu','h1','m','m','2026-01-01 00:00:00')")
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM matches")[0], 1)
        self.assertFalse(self.db.conn.in_transaction)

    def test_failed_begin_releases_lock(self):
        import threading
        class Boom:
            in_transaction = False
            def execute(self, sql, *a):
                raise sqlite3.OperationalError("boom")
        real = self.db.conn
        self.db.conn = Boom()
        with self.assertRaises(sqlite3.OperationalError):
            with self.db.tx():
                pass
        self.db.conn = real
        got = []
        t = threading.Thread(target=lambda: got.append(self.db.lock.acquire(timeout=1)))
        t.start(); t.join()
        self.assertEqual(got, [True])          # 다른 스레드가 잠금을 잡을 수 있어야 한다

    def test_error_in_body_rolls_back(self):
        with self.assertRaises(ValueError):
            with self.db.tx() as c:
                c.execute("INSERT INTO matches(game,hash,map_path,map_name,played_at) VALUES('rakmu','h2','m','m','2026-01-01 00:00:00')")
                raise ValueError
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM matches")[0], 0)
        self.assertFalse(self.db.conn.in_transaction)

    def test_commit_locked_reopens_without_locks(self):
        real = self.db.conn
        class Locked:
            @property
            def in_transaction(self):
                return real.in_transaction
            def execute(self, sql, *a):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("database is locked")
                return real.execute(sql, *a)
            def close(self):
                real.close()
        self.db.conn = Locked()
        with self.assertRaises(sqlite3.OperationalError):
            with self.db.tx():
                pass
        self.assertTrue(self.db.nolock)
        with self.db.tx() as c:
            c.execute("INSERT INTO matches(game,hash,map_path,map_name,played_at) VALUES('rakmu','h3','m','m','2026-01-01 00:00:00')")
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM matches")[0], 1)

    def test_missing_matches_file_is_reported(self):
        from arena.rakmu_server import RakmuServerSource
        src = RakmuServerSource(Path(self.tmp) / "nope.json", None)
        self.assertEqual(src.records(force=True), [])
        self.assertIn("nope.json", src.last_error)

if __name__ == "__main__":
    unittest.main()


# 태조왕건 더미서버(wanggun dummyserver.py 2.0) data/matches.json 과 같은 모양
WANGGUN_RAW = [
    {"id": "w1", "time": "2026-11-27 20:30:00", "started": "2026-11-27 20:00:00", "room": "즐겜방", "map": "고려벌판.map",
     "players": ["왕건", "견훤"],
     "results": {"견훤": {"code": 2, "at": "2026-11-27 20:30:00"}, "왕건": {"code": 1, "at": "2026-11-27 20:30:01"}}},
    {"id": "w2", "time": "2026-11-27 21:30:00", "started": "2026-11-27 21:00:00", "room": "2판", "map": "",
     "players": ["왕건", "궁예"],
     "results": {"왕건": {"code": 2, "at": "x", "dis": True}, "궁예": {"code": 1, "at": "x"}}},     # Dis = 패
    {"id": "w3", "time": "2026-11-27 22:00:00", "started": "2026-11-27 21:50:00", "room": "혼자", "map": "",
     "players": ["궁예"], "results": {"궁예": {"code": 1, "at": "x"}}},                            # 혼자: 제외
]
# 같은 기록으로 더미서버 ranking.json(게임 안 순위)이 내는 값 (이름, 점수, 승, 패, 무)
WANGGUN_SERVER_RANKING = [("궁예", 1010, 1, 0, 0), ("왕건", 1000, 1, 1, 0), ("견훤", 990, 0, 1, 0)]


def make_wgr(names, finished_at, duration, mapname, salt=b""):
    """태조왕건 런처 replay_store 형식의 작은 .wgr (참가자 표만 채운 initial.sav)."""
    import hashlib
    import io
    import struct
    import zipfile
    from arena.games import wanggun as W
    sav = bytearray(struct.pack("<H", 0x65) + bytes(W.PLAYER_OFFSET - 2 + 9 * W.PLAYER_SIZE))
    for i, n in enumerate(names):
        row = W.PLAYER_OFFSET + i * W.PLAYER_SIZE
        sav[row + 4], sav[row + 5] = i % 3, 0x20
        raw = n.encode("cp949")
        sav[row + 7:row + 7 + len(raw)] = raw
    for i in range(len(names), len(names) + 2):                       # 컴퓨터 2
        sav[W.PLAYER_OFFSET + i * W.PLAYER_SIZE + 5] = 0x10
    payload = {"000001.initial.sav": bytes(sav), "000001.events.bin": b"ev" + salt}
    meta = {"format": 1, "complete": True, "kind": "commands", "id": "a6cbfef0-2882-4dbf-b81c-c8782072d9f8",
            "finished_at": finished_at, "duration_seconds": duration, "map": mapname,
            "payload": {k: {"size": len(v), "sha256": hashlib.sha256(v).hexdigest()} for k, v in payload.items()}}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in payload.items():
            z.writestr(k, v)
        z.writestr("manifest.json", json.dumps(meta, ensure_ascii=False))
    return buf.getvalue()


class WanggunTests(unittest.TestCase):
    """드롭박스 태조왕건: 더미서버 matches.json → 리더보드(= 게임 안 순위)·전적기록."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_import_and_leaderboard(self):
        db = Database(Path(self.tmp) / "a.sqlite3")
        st = Store(db, Path(self.tmp) / "replays", None, 15, {"wanggun": FakeSource(WANGGUN_RAW)})
        s = st.import_server_records("wanggun")
        self.assertEqual((s["created"], s["results"], s["mismatch"]), (2, 2, []))
        lb = {r["name"]: (r["points"], r["w"], r["l"], r["d"]) for r in st.leaderboard("wanggun")}
        self.assertEqual(lb, {n: (p, w, l, d) for n, p, w, l, d in WANGGUN_SERVER_RANKING})
        self.assertEqual([r["name"] for r in st.leaderboard("wanggun")], ["궁예", "왕건", "견훤"])
        total, rows = st.match_rows("wanggun")
        self.assertEqual(total, 2)
        self.assertEqual(rows[-1]["map_name"], "고려벌판")
        self.assertEqual(rows[0]["map_name"], "맵 정보 없음")
        self.assertEqual(st.leaderboard("samchun"), [])
        db.conn.close()

    def test_pages_render_and_upload_rejected(self):
        from arena import web
        from arena.games import get
        db = Database(Path(self.tmp) / "a.sqlite3")
        st = Store(db, Path(self.tmp) / "replays", None, 15, {"wanggun": FakeSource(WANGGUN_RAW)})
        st.import_server_records("wanggun")
        cfg = Config()
        game = get("wanggun")
        self.assertTrue(game.ready)
        html = web.page_matches(cfg, st, game, {})
        self.assertIn("리플레이 없음", html)
        self.assertIn("고려벌판", html)
        self.assertIn("github.com/japanoxx-afk/wanggun/releases", web.page_download(cfg, game))
        self.assertEqual(st.ingest("wanggun", b"junk", "x.bin").status, "rejected")
        db.conn.close()

    def test_replay_upload_attaches_to_server_match(self):
        """통합런처가 올린 .wgr: 더미서버 경기(같은 사람, 끝 시각)에 붙고, 두 사람이 올리면 리플레이 2개."""
        db = Database(Path(self.tmp) / "a.sqlite3")
        st = Store(db, Path(self.tmp) / "replays", None, 15, {"wanggun": FakeSource(WANGGUN_RAW)})
        st.import_server_records("wanggun")
        # 20:00 시작 ~ 20:29:50 끝 (30분 경기, 서버 결과 20:30) — 끝 시각은 UTC 로 저장된다
        a = make_wgr(["왕건", "견훤"], "2026-11-27T11:29:50+00:00", 1790, "Maps\\Multi\\고려벌판.wgm")
        b = make_wgr(["왕건", "견훤"], "2026-11-27T11:29:52+00:00", 1792, "Maps\\Multi\\고려벌판.wgm", salt=b"2")
        r1 = st.ingest("wanggun", a, "2026-11-27_20-29-50.wgr", "왕건")
        self.assertEqual((r1.ok, r1.status), (True, "merged"), r1.message)
        r2 = st.ingest("wanggun", b, "2026-11-27_20-29-52.wgr", "견훤")
        self.assertEqual((r2.status, r2.match_hash), ("merged", r1.match_hash))
        self.assertEqual(st.ingest("wanggun", a, "again.wgr").status, "duplicate")
        m = st.match("wanggun", r1.match_hash)
        self.assertEqual(len(m["replays"]), 2)
        self.assertEqual({p["name"]: p["result"] for p in m["players"]}, {"왕건": "win", "견훤": "lose"})
        self.assertEqual(st.match_rows("wanggun")[0], 2)                      # 새 경기를 만들지 않음
        solo = make_wgr(["왕건"], "2026-11-27T12:00:00+00:00", 300, "x.wgm")
        self.assertEqual(st.ingest("wanggun", solo, "s.wgr").status, "rejected")   # 혼자(나 + 컴퓨터)
        db.conn.close()

    @unittest.skipUnless(Path("/mnt/user-data/uploads/wanggun/Replays/2026-10-18_14-22-01.wgr").is_file(), "실제 .wgr 없음")
    def test_real_wgr_parses(self):
        from arena.games import wanggun
        info = wanggun.parse_replay(Path("/mnt/user-data/uploads/wanggun/Replays/2026-10-18_14-22-01.wgr").read_bytes())
        self.assertEqual([p.name for p in info.players], ["WangGun"])     # 나 + 컴퓨터 3
        self.assertEqual(info.map_name, "(4)다리와 다리")
        self.assertEqual(info.end.strftime("%H:%M"), "14:22")
        self.assertFalse(wanggun.is_multiplayer(info))


# 임팩트 오브 파워 NAS 서버(iop_nas_server.py 1.3) data/matches.json 과 같은 모양
IOP_RAW = [
    {"id": "1796300000-3", "time": "2026-12-04 21:30:00", "started": "2026-12-04 21:00:00", "room": "1:1 초보", "map": "",
     "players": ["alpha", "bravo"],
     "results": {"alpha": {"code": 1, "at": "2026-12-04 21:30:00"}, "bravo": {"code": 2, "at": "2026-12-04 21:30:01", "dis": True}}},
]


def make_ioprep(names, recorded_at, ticks, map_path="map\\multi\\Bladdera4.map", mode=2, computers=0, salt=0, watcher=""):
    """iop 런처 iop_replay.pack 형식의 작은 .ioprep."""
    import hashlib
    import struct
    import zlib
    from arena.games import iop as I
    raw = bytearray(I.HEADER)
    raw[:4] = b"IOPR"
    struct.pack_into("<8I", raw, 4, 1, mode, 11, 22, 33, 15, 0, 100)
    kinds = [4] * len(names) + [1] * computers + ([6] if watcher else [])
    for slot, name in enumerate(list(names) + [""] * computers + ([watcher] if watcher else [])):
        raw[I.BLOCK + I.B_TYPES + slot] = kinds[slot]
        raw[I.BLOCK + I.B_RACES + slot] = slot % 3
        enc = name.encode("cp949")
        raw[I.BLOCK + I.B_NAMES + slot * I.NAME_LEN:I.BLOCK + I.B_NAMES + slot * I.NAME_LEN + len(enc)] = enc
    enc = map_path.encode("cp949")
    raw[I.BLOCK + I.B_MAP:I.BLOCK + I.B_MAP + len(enc)] = enc
    raw += b"\x02" + bytes([salt]) + bytes(0x6F)
    raw += b"\x01" + struct.pack("<III", 100 + ticks, 1, 2) + b"\x04" + struct.pack("<I", 100 + ticks)
    meta = json.dumps({"format": 1, "recorded_at": recorded_at, "mode": mode,
                       "raw_sha256": hashlib.sha256(raw).hexdigest()}, ensure_ascii=False).encode()
    z = zlib.compress(bytes(raw))
    return I.MAGIC + struct.pack("<I", len(meta)) + meta + struct.pack("<I", len(z)) + z + struct.pack("<I", 0)


class IopTests(unittest.TestCase):
    """드롭박스 임팩트 오브 파워: NAS 서버 matches.json → 리더보드·전적기록, 통합런처 .ioprep 업로드."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def store(self, raw=IOP_RAW):
        db = Database(Path(self.tmp) / "a.sqlite3")
        self.addCleanup(db.conn.close)
        return Store(db, Path(self.tmp) / "replays", None, 15, {"iop": FakeSource(raw)})

    def test_registered_and_configured(self):
        from arena.games import get, iop
        self.assertTrue(get("iop").ready)
        self.assertIs(get("iop").module, iop)
        with mock.patch.dict(os.environ, {"IOP_MATCHES_FILE": "/x/matches.json"}):
            self.assertEqual(Config().lobby_sources()["iop"], ("/x/matches.json", ""))

    def test_import_and_leaderboard(self):
        st = self.store()
        s = st.import_server_records("iop")
        self.assertEqual((s["created"], s["results"]), (1, 1))
        lb = {r["name"]: (r["w"], r["l"]) for r in st.leaderboard("iop")}
        self.assertEqual(lb, {"alpha": (1, 0), "bravo": (0, 1)})
        from arena import web
        from arena.games import get
        html = web.page_matches(Config(), st, get("iop"), {})
        self.assertIn("1:1 초보", html)
        self.assertIn("리플레이 없음", html)
        self.assertIn("자동으로 올립니다", web.page_download(Config(), get("iop")))

    def test_replay_upload_attaches_to_server_match(self):
        st = self.store()
        st.import_server_records("iop")
        a = make_ioprep(["alpha", "bravo"], "2026-12-04T21:29:58", 15 * 1790, watcher="구경꾼")
        b = make_ioprep(["alpha", "bravo"], "2026-12-04T21:30:03", 15 * 1790, salt=1)
        r1 = st.ingest("iop", a, "LastReplay.ioprep", "alpha")
        self.assertEqual((r1.ok, r1.status), (True, "merged"), r1.message)
        r2 = st.ingest("iop", b, "b.ioprep", "bravo")
        self.assertEqual((r2.status, r2.match_hash), ("merged", r1.match_hash))
        self.assertEqual(st.ingest("iop", a, "again.ioprep").status, "duplicate")
        m = st.match("iop", r1.match_hash)
        self.assertEqual(len(m["replays"]), 2)
        self.assertEqual({p["name"]: p["result"] for p in m["players"]}, {"alpha": "win", "bravo": "lose"})   # 관전자는 참가자가 아님
        self.assertEqual(m["map_name"], "Bladdera4")
        self.assertEqual(int(m["duration"]), 1790)
        self.assertEqual(st.match_rows("iop")[0], 1)

    def test_short_match_without_server_result(self):
        """3분 안 된 경기는 게임이 결과를 보내지 않는다 → 리플레이만으로 새 경기 (결과 미확인)."""
        st = self.store([])
        r = st.ingest("iop", make_ioprep(["alpha", "bravo"], "2026-12-04T22:00:00", 15 * 60), "x.ioprep")
        self.assertEqual(r.status, "created", r.message)
        self.assertEqual([p["result"] for p in st.match("iop", r.match_hash)["players"]], [None, None])

    def test_rejected(self):
        st = self.store([])
        self.assertEqual(st.ingest("iop", b"junk", "x.ioprep").status, "rejected")
        solo = make_ioprep(["alpha"], "2026-12-04T22:00:00", 900, mode=1, computers=1)
        self.assertEqual(st.ingest("iop", solo, "s.ioprep").status, "rejected")
        lan_vs_ai = make_ioprep(["alpha"], "2026-12-04T22:00:00", 900, computers=2)
        self.assertEqual(st.ingest("iop", lan_vs_ai, "s.ioprep").status, "rejected")
        broken = bytearray(make_ioprep(["alpha", "bravo"], "2026-12-04T22:00:00", 900))
        broken[-12] ^= 0xFF
        self.assertEqual(st.ingest("iop", bytes(broken), "b.ioprep").status, "rejected")
        from arena.games import iop
        with self.assertRaises(iop.ReplayError):
            iop.parse_replay(iop.MAGIC + b"\xff\xff\xff\x7f" + b"{}")

    @unittest.skipUnless(Path("/mnt/user-data/uploads/IOP/Replays/LastReplay.ioprep").is_file(), "실제 .ioprep 없음")
    def test_real_ioprep_parses(self):
        from arena.games import iop
        info = iop.parse_replay(Path("/mnt/user-data/uploads/IOP/Replays/LastReplay.ioprep").read_bytes())
        self.assertEqual((info.map_name, info.multiplayer, int(info.duration)), ("Bladdera4", False, 32))
        self.assertFalse(iop.is_multiplayer(info))


def make_mythreplay(names, players, recorded_at, ticks, game_map="[HQ]태극무궁0.1", salt=0, sides=None, units=()):
    """천년의신화 런처 ReplayArchive 형식의 작은 .mythreplay (정보 JSON · 시작 세이브 · 명령 기록).
    sides = 자리별 진영 코드(1 고구려·2 백제·3 신라·4 랜덤) → 상태 블록·플레이어 표·유닛(종류, 주인)을 넣는다."""
    import hashlib
    import struct
    from arena.games import mmyth as M
    initial = bytearray(0x200)
    enc = game_map.encode("cp949")
    initial[0x4E:0x4E + len(enc)] = enc
    initial[-1] = salt
    if sides:
        state = len(initial)
        initial += bytearray(M.STATE_SIZE + M.AFTER_STATE + len(units) * M.UNIT_SIZE)
        for i in range(8):
            at = state + M.PLAYERS_AT + i * M.PLAYER_SIZE
            initial[at:at + 4] = bytes([sides[i] if i < len(sides) else 0, i, 0 if i < len(names) else 1, 1 << i])
        for n, (kind, owner) in enumerate(units):
            at = state + M.STATE_SIZE + M.AFTER_STATE + n * M.UNIT_SIZE
            initial[at + 0x75], initial[at + 0x76] = kind, owner
    commands = b"MYTHRP01" + struct.pack("<I", 0xFFFFFFFF)
    info = {"Format": 1, "Rules": 1, "Mode": 3, "Frames": ticks, "FirstTick": 0, "LastTick": ticks, "TickMilliseconds": 50,
            "RecordedAt": recorded_at, "Players": players, "PlayerNames": names + ["컴퓨터"] * (8 - len(names)),
            "InitialSHA256": hashlib.sha256(initial).hexdigest(), "CommandsSHA256": hashlib.sha256(commands).hexdigest()}
    head = json.dumps(info, ensure_ascii=False).encode("utf-8")
    return b"MYTHPK01" + b"".join(struct.pack("<i", len(x)) + bytes(x) for x in (head, initial, commands))


class MmythTests(unittest.TestCase):
    """드롭박스 천년의신화: NAS 서버(HQnet 로비) matches.json → 리더보드·전적기록, 통합런처 .mythreplay 업로드."""
    RAW = [{"id": "1796400000000", "time": "2026-12-05 02:30:00", "started": "2026-12-05 02:00:00", "room": "신라 vs 백제",
            "map": "", "players": ["화랑", "계백"],
            "results": {"화랑": {"code": 1, "at": "x", "score": 12}, "계백": {"code": 2, "at": "x", "score": 4, "dis": True}}}]

    def store(self, raw=None):
        tmp = tempfile.mkdtemp()
        db = Database(Path(tmp) / "a.sqlite3")
        self.addCleanup(db.conn.close)
        return Store(db, Path(tmp) / "replays", None, 15, {"mmyth": FakeSource(self.RAW if raw is None else raw)})

    def test_import_and_pages(self):
        from arena import web
        from arena.games import get, mmyth
        st = self.store()
        self.assertIs(get("mmyth").module, mmyth)
        s = st.import_server_records("mmyth")
        self.assertEqual((s["created"], s["results"]), (1, 1))
        self.assertEqual({r["name"]: (r["w"], r["l"]) for r in st.leaderboard("mmyth")}, {"화랑": (1, 0), "계백": (0, 1)})
        html = web.page_matches(Config(), st, get("mmyth"), {})
        self.assertIn("신라 vs 백제", html)
        self.assertIn("리플레이 없음", html)
        self.assertIn("자동으로 올립니다", web.page_download(Config(), get("mmyth")))
        with mock.patch.dict(os.environ, {"MMYTH_MATCHES_FILE": "/x/m.json"}):
            self.assertEqual(Config().lobby_sources()["mmyth"], ("/x/m.json", ""))

    def test_replay_upload_attaches_to_server_match(self):
        """RecordedAt 은 기록 시작(UTC) → KST 로 바꾸고 + 경기 시간 = 끝. 서버 경기(결과 시각 KST)에 붙는다."""
        st = self.store()
        st.import_server_records("mmyth")
        a = make_mythreplay(["화랑", "계백"], [0, 1], "2026-12-04T17:00:10.1234567Z", 20 * 60 * 29)
        b = make_mythreplay(["화랑", "계백"], [0, 1], "2026-12-04T17:00:12.0000000Z", 20 * 60 * 29, salt=1)
        r1 = st.ingest("mmyth", a, "20261205-020010-aa.mythreplay", "화랑")
        self.assertEqual((r1.ok, r1.status), (True, "merged"), r1.message)
        self.assertEqual(st.ingest("mmyth", b, "b.mythreplay", "계백").match_hash, r1.match_hash)
        self.assertEqual(st.ingest("mmyth", a, "again.mythreplay").status, "duplicate")
        m = st.match("mmyth", r1.match_hash)
        self.assertEqual(len(m["replays"]), 2)
        self.assertEqual({p["name"]: p["result"] for p in m["players"]}, {"화랑": "win", "계백": "lose"})
        self.assertEqual((m["map_name"], int(m["duration"])), ("[HQ]태극무궁0.1", 29 * 60))

    def test_nations_from_the_start_save(self):
        """진영 = 플레이어 표 코드, '랜덤'(4) 은 시작 유닛 종류로 (2026-12-06: 사이트에 진영이 안 나옴)."""
        from arena import web
        from arena.games import get, mmyth
        data = make_mythreplay(["화랑", "계백", "을지"], [0, 1, 2], "2026-12-04T17:00:10Z", 20 * 60 * 29,
                               sides=[3, 2, 4], units=[(4, 0), (20, 1), (7, 2), (49, 2)])
        info = mmyth.parse_replay(data)
        self.assertEqual([(p.name, mmyth.race_name(p.race)) for p in info.players],
                         [("화랑", "신라"), ("계백", "백제"), ("을지", "고구려")])
        self.assertEqual([p.race for p in mmyth.parse_replay(make_mythreplay(["a", "b"], [0, 1], "2026-12-04T17:00:10Z", 900)).players],
                         [None, None])                                    # 상태 블록을 못 찾으면 진영 없음
        st = self.store()
        st.import_server_records("mmyth")
        r = st.ingest("mmyth", make_mythreplay(["화랑", "계백"], [0, 1], "2026-12-04T17:00:10Z", 20 * 60 * 29,
                                               sides=[3, 2], units=[(4, 0), (20, 1)]), "a.mythreplay")
        m = st.match("mmyth", r.match_hash)
        self.assertEqual({p["name"]: p["race"] for p in m["players"]}, {"화랑": 2, "계백": 1})
        self.assertIn("신라", web.page_matches(Config(), st, get("mmyth"), {}))
        # 진영을 읽기 전에 올라온 리플레이 → 시작할 때 채운다
        with st.db.tx() as c:
            c.execute("UPDATE match_players SET race=NULL")
        self.assertEqual(st.backfill_races(), 2)
        self.assertEqual({p["name"]: p["race"] for p in st.match("mmyth", r.match_hash)["players"]}, {"화랑": 2, "계백": 1})
        self.assertEqual(st.backfill_races(), 0)

    def test_short_match_and_rejected(self):
        from arena.games import mmyth
        st = self.store([])
        r = st.ingest("mmyth", make_mythreplay(["Nyai", "aa"], [0, 1], "2026-12-05T18:57:26.6842920Z", 1530), "x.mythreplay")
        self.assertEqual(r.status, "created", r.message)                       # 짧은 경기 = 서버 결과 없음 → 결과 미확인
        m = st.match("mmyth", r.match_hash)
        self.assertEqual(([p["result"] for p in m["players"]], m["played_at"][:16]), ([None, None], "2026-12-06 03:57"))
        self.assertEqual(st.ingest("mmyth", b"x", "a.mythreplay").status, "rejected")
        solo = make_mythreplay(["alpha"], [0], "2026-12-05T18:57:26Z", 900)
        self.assertEqual(st.ingest("mmyth", solo, "s.mythreplay").status, "rejected")
        broken = bytearray(make_mythreplay(["alpha", "bravo"], [0, 1], "2026-12-05T18:57:26Z", 900))
        broken[-1] ^= 1
        with self.assertRaises(mmyth.ReplayError):
            mmyth.parse_replay(bytes(broken))


def make_eslreplay(players, recorded="2026-12-12T21:00:10", seconds=20 * 60, game_map="네트워크 128x128", net=1, salt=0, end=True,
                   save=b"", report=""):
    """ESL 런처 native/esl_replay.c writeReplay 형식의 작은 .eslreplay. players = [(이름, 진영, 사람?)]."""
    import struct
    meta = {"FormatVersion": 1, "LauncherVersion": "0.5.8", "GameExeSha256": "ab" * 32, "Recorded": recorded,
            "Map": game_map, "DurationSeconds": seconds, "Ticks": seconds * 1000 // 60,
            "Players": [{"Slot": i, "Name": n, "Nation": nation, "Human": human} for i, (n, nation, human) in enumerate(players)]}
    head = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    info = f"engine=2\nhashv=6\nstartTick=0\nlastTick=100\nnet={net}\ntickMs=60\nend=menu\n{report}".encode()
    body = b"".join(struct.pack("<II", tag, len(d)) + d for tag, d in ((1, b"save" + bytes([salt]) + save), (2, b""), (3, b""), (4, info)))
    return b"ESLRPL01" + struct.pack("<I", len(head)) + head + body + (struct.pack("<I", 0xFFFFFFFF) if end else b"")


class EslTests(unittest.TestCase):
    """드롭박스 임진록2+ ESL: ESL NAS 서버(HQnet 로비) matches.json → 리더보드·전적기록, ESL 런처 .eslreplay 업로드."""
    RAW = [{"id": "8f2c", "time": "2026-12-12 21:20:30", "started": "2026-12-12 20:58:00", "room": "조선 vs 일본",
            "map": "", "game": "syw2plus_esl", "players": ["이순신", "가토"],
            "results": {"이순신": {"code": 1, "at": "x", "score": 15}, "가토": {"code": 2, "at": "x", "score": 6, "dis": True}}}]

    def store(self, raw=None):
        tmp = tempfile.mkdtemp()
        db = Database(Path(tmp) / "a.sqlite3")
        self.addCleanup(db.conn.close)
        return Store(db, Path(tmp) / "replays", None, 15, {"esl": FakeSource(self.RAW if raw is None else raw)})

    def test_import_and_pages(self):
        from arena import web
        from arena.games import esl, get
        st = self.store()
        self.assertIs(get("esl").module, esl)
        s = st.import_server_records("esl")
        self.assertEqual((s["created"], s["results"]), (1, 1))
        self.assertEqual({r["name"]: (r["w"], r["l"]) for r in st.leaderboard("esl")}, {"이순신": (1, 0), "가토": (0, 1)})
        self.assertIn("조선 vs 일본", web.page_matches(Config(), st, get("esl"), {}))
        page = web.page_download(Config(), get("esl"))
        self.assertIn("자동으로 올립니다", page)
        self.assertIn(esl.RELEASES_URL, page)
        with mock.patch.dict(os.environ, {"ESL_MATCHES_FILE": "/x/e.json"}):
            self.assertEqual(Config().lobby_sources()["esl"], ("/x/e.json", ""))

    def test_hqnet_rank_badges(self):
        """ESL NAS 서버의 ranks.json → 리더보드·전적·프로필에 HQnet 계급 배지 (게임 화면과 같은 값)."""
        from arena import hqrank, web
        from arena.games import get
        st = self.store()
        st.import_server_records("esl")
        tmp = Path(tempfile.mkdtemp())
        rf = tmp / "ranks.json"
        rf.write_text(json.dumps({"season": 2026, "players": {
            "이순신": {"rank": 19, "title": "원수", "score": 10500}, "가토": {"rank": 3, "title": "병장", "score": 700},
            "<b>": {"rank": 99, "title": "x"}}}, ensure_ascii=False), encoding="utf-8")
        self.addCleanup(web.RANKS.clear)
        web.RANKS.clear()
        web.RANKS["esl"] = hqrank.RankFile(rf)
        board = web.page_leaderboard(Config(), st, get("esl"), {})
        self.assertIn('class="hqrk hqrk-mar"', board)
        self.assertIn("병장", board)
        self.assertIn("HQnet 계급", board)
        self.assertIn('hqrk-enl', web.page_matches(Config(), st, get("esl"), {}))
        prof = web.page_player(Config(), st, get("esl"), "가토", {})
        self.assertIn("종합승점 <b>700</b>", prof)
        self.assertIsNone(web.hq_rank("esl", "<b>"))              # 범위 밖 계급은 버린다
        self.assertEqual(web.hq_rank("esl", "이순신".upper())["title"], "원수")
        # 파일이 바뀌면 다시 읽는다, 없어지면 배지를 뗀다
        rf.write_text(json.dumps({"season": 2026, "players": {"가토": {"rank": 4, "title": "하사", "score": 930}}},
                                 ensure_ascii=False), encoding="utf-8")
        os.utime(rf, ns=(1, 2_000_000_000))
        self.assertEqual(web.hq_rank("esl", "가토")["title"], "하사")
        self.assertIsNone(web.hq_rank("esl", "이순신"))
        rf.unlink()
        self.assertEqual(web.rank_badge("esl", "가토"), "")
        # 다른 게임에는 계급이 없다
        self.assertEqual(web.rank_badge("rakmu", "가토"), "")
        self.assertEqual([hqrank.tier(i)[0] for i in (0, 3, 4, 8, 9, 12, 15, 19)],
                         ["enl", "enl", "nco", "nco", "co", "fo", "gen", "mar"])

    def test_map_previews(self):
        """cusmap 지도 파일에서 그린 미리보기: 경기 맵 이름(지도 파일 이름) → 그림·인원·크기, 맵통계에 표시."""
        from arena import web
        from arena.games import esl, get
        info = esl.map_info("(2인,100X100)[ESL] 태극(太極)")
        self.assertEqual((info["players"], info["size"]), (2, [100, 100]))
        self.assertIs(esl.map_info("(2인,100x100)[esl] 태극(太極)"), info)     # 대소문자만 다르면 같은 맵
        img = esl.map_image(info["name"])
        self.assertTrue(img.startswith("/static/maps/esl/"))
        self.assertTrue((web.STATIC / img[len("/static/"):]).is_file())
        self.assertEqual(esl.map_image("없는 맵"), "")
        for m in esl.map_catalog():                                         # 목록의 그림이 모두 있다
            self.assertTrue((web.STATIC / "maps" / "esl" / m["image"]).is_file(), m["name"])
        raw = [dict(self.RAW[0], map=info["name"])]
        st = self.store(raw)
        st.import_server_records("esl")
        frag = web.map_detail(st, get("esl"), info["name"])
        self.assertIn(img, frag)
        self.assertIn("2인 · 100×100", frag)
        self.assertIn(img, web.page_maps(Config(), st, get("esl"), {}))

    def test_map_preview_renderer(self):
        """지도 파일 형식: +136 인원, +140/+142 크기, +144676 칸 속성 [가로][세로] → 마름모 그림."""
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
        import render_esl_map_previews as r
        data = bytearray(r.MAP_BYTES)
        struct.pack_into("<iHH", data, 136, 3, 4, 2)
        struct.pack_into("<H", data, r.ATTR + (3 * r.GRID + 0) * 2, 2)    # 칸 (x=3, y=0) = 물
        players, w, h, tiles = r.read(bytes(data))
        self.assertEqual((players, w, h, tiles.size), (3, 4, 2, (2, 4)))
        self.assertEqual(tiles.getpixel((0, 3)), r.color(2))
        img = r.iso(tiles, w, h, out_w=60)
        self.assertEqual(img.size, (60, 60))
        # (x=3, y=0) 은 오른쪽 꼭짓점 쪽: 화면 ((3−0+h)·tw/2 …) — 오른쪽 절반에 물 색이 있다
        right = [img.getpixel((x, y)) for x in range(30, 60) for y in range(60)]
        self.assertIn(r.color(2), right)
        with self.assertRaises(ValueError):
            r.read(b"x")

    def test_rank_sources(self):
        with mock.patch.dict(os.environ, {"ESL_MATCHES_FILE": "/x/esl-live/data/matches.json"}):
            os.environ.pop("ESL_RANKS_FILE", None)
            self.assertEqual(Config().rank_sources(), {"esl": "/x/esl-live/data/ranks.json"})
        with mock.patch.dict(os.environ, {"ESL_MATCHES_FILE": "/x/m.json", "ESL_RANKS_FILE": "/y/r.json"}):
            self.assertEqual(Config().rank_sources(), {"esl": "/y/r.json"})
        with mock.patch.dict(os.environ, {"ESL_MATCHES_FILE": "/x/m.json", "ESL_RANKS_FILE": ""}):
            self.assertEqual(Config().rank_sources(), {})

    def test_replay_upload_attaches_to_server_match(self):
        """Recorded = 기록 시작(현지 KST) + 경기 시간 = 끝 → 서버 경기(첫 결과 시각)에 붙고 진영·맵을 채운다."""
        from arena import web
        from arena.games import get
        st = self.store()
        st.import_server_records("esl")
        players = [("이순신", "조선", True), ("가토", "일본", True), ("컴퓨터", "명", False)]
        a = make_eslreplay(players)
        b = make_eslreplay(players, recorded="2026-12-12T21:00:12", salt=1)
        r1 = st.ingest("esl", a, "20261212-210010.eslreplay", "이순신")
        self.assertEqual((r1.ok, r1.status), (True, "merged"), r1.message)
        self.assertEqual(st.ingest("esl", b, "b.eslreplay", "가토").match_hash, r1.match_hash)
        self.assertEqual(st.ingest("esl", a, "again.eslreplay").status, "duplicate")
        m = st.match("esl", r1.match_hash)
        self.assertEqual(len(m["replays"]), 2)
        self.assertEqual({p["name"]: (p["result"], p["race"]) for p in m["players"]},
                         {"이순신": ("win", 0), "가토": ("lose", 1)})
        self.assertEqual((m["map_name"], int(m["duration"])), ("네트워크 128x128", 20 * 60))
        self.assertIn("일본", web.page_matches(Config(), st, get("esl"), {}))

    def test_single_player_and_broken_files_are_rejected(self):
        from arena.games import esl
        st = self.store([])
        two = [("이순신", "조선", True), ("가토", "일본", True)]
        self.assertEqual(st.ingest("esl", make_eslreplay(two, net=0, game_map="혼자하기 64x64"), "s.eslreplay").status,
                         "rejected")                                           # 혼자하기
        self.assertEqual(st.ingest("esl", make_eslreplay([("이순신", "조선", True), ("컴퓨터", "일본", False)]),
                                   "c.eslreplay").status, "rejected")         # 컴퓨터전
        self.assertEqual(st.ingest("esl", b"x", "a.eslreplay").status, "rejected")
        with self.assertRaises(esl.ReplayError):
            esl.parse_replay(make_eslreplay(two, end=False))                   # 끝 표시 없음 = 비정상 종료
        r = st.ingest("esl", make_eslreplay(two), "x.eslreplay")
        self.assertEqual(r.status, "created", r.message)                        # 서버 기록 없음 → 결과 미확인
        self.assertEqual([p["result"] for p in st.match("esl", r.match_hash)["players"]], [None, None])


class EslReportTests(unittest.TestCase):
    """충무공넷 경기: NAS 서버 전적이 없으므로 리플레이에 적힌 승패 보고(런처 0.5.19+)로 정한다 (2026-12-14 요청)."""
    TWO = [("이순신", "조선", True), ("가토", "일본", True)]

    def store(self, raw=None):
        tmp = tempfile.mkdtemp()
        db = Database(Path(tmp) / "a.sqlite3")
        self.addCleanup(db.conn.close)
        return Store(db, Path(tmp) / "replays", None, 15, {"esl": FakeSource(raw or [])})

    def up(self, st, me, result, players=None, at="2026-12-14T21:00:10", teams=None, server="chungmugong", **kw):
        players = players or self.TWO
        teams = teams or list(range(len(players)))
        text = f"server={server}\nme={me}\nresult={result}\nteams={','.join(map(str, teams + [-1] * (8 - len(teams))))}\n"
        r = st.ingest("esl", make_eslreplay(players, recorded=at, salt=me, report=text, game_map="독도", **kw), "x.eslreplay")
        self.assertTrue(r.ok, r.message)
        return r

    def results(self, st, r):
        m = st.match("esl", r.match_hash)
        return m["result_source"], {p["name"]: p["result"] for p in m["players"]}

    def test_one_upload_is_enough_in_a_duel(self):
        from arena import web
        from arena.games import get
        want = ("report", {"이순신": "win", "가토": "lose"})
        for me, res in ((0, "win"), (1, "lose")):
            st = self.store()
            r = self.up(st, me, res)
            self.assertEqual(self.results(st, r), want)
            self.assertEqual(st.match("esl", r.match_hash)["map_name"], "독도")
        self.assertEqual({r["name"]: (r["w"], r["l"]) for r in st.leaderboard("esl")}, {"이순신": (1, 0), "가토": (0, 1)})
        self.assertIn("플레이어 런처가 보고한 결과", web.page_matches(Config(), st, get("esl"), {}))

    def test_both_upload_and_contradictions(self):
        st = self.store()
        a = self.up(st, 0, "win")
        b = self.up(st, 1, "lose", at="2026-12-14T21:00:14")
        self.assertEqual((a.match_hash, b.status), (b.match_hash, "merged"))
        self.assertEqual(self.results(st, a), ("report", {"이순신": "win", "가토": "lose"}))
        self.assertEqual(len(st.leaderboard("esl")), 2)
        self.assertEqual(st.leaderboard("esl")[0]["games"], 1)
        st = self.store()                                                       # 둘 다 졌다고 함 → 결과 미확인
        self.up(st, 0, "lose")
        self.assertEqual(self.results(st, self.up(st, 1, "lose")), (None, {"이순신": None, "가토": None}))
        self.assertEqual(st.leaderboard("esl"), [])
        st = self.store()                                                       # 진 쪽 연결이 끊김(무효) + 이긴 쪽 보고
        self.up(st, 1, "void")
        self.assertEqual(self.results(st, self.up(st, 0, "win"))[0], "report")
        st = self.store()
        self.assertEqual(self.results(st, self.up(st, 0, "void"))[0], None)

    def test_rematch_is_another_match(self):
        st = self.store()
        a = self.up(st, 0, "win", seconds=300)
        b = self.up(st, 0, "lose", at="2026-12-14T21:07:00", seconds=300)
        self.assertNotEqual(a.match_hash, b.match_hash)
        self.assertEqual({r["name"]: (r["w"], r["l"]) for r in st.leaderboard("esl")}, {"이순신": (1, 1), "가토": (1, 1)})

    def test_teams(self):
        four = self.TWO + [("권율", "조선", True), ("고니시", "일본", True)]
        st = self.store()
        r = self.up(st, 1, "lose", four, teams=[0, 1, 0, 1])                     # 여럿이면 진 사람 것만으로는 모른다
        self.assertEqual(self.results(st, r)[0], None)
        r = self.up(st, 0, "win", four, teams=[0, 1, 0, 1])
        self.assertEqual(self.results(st, r), ("report", {"이순신": "win", "권율": "win", "가토": "lose", "고니시": "lose"}))

    def test_nas_server_result_wins(self):
        raw = [{"id": "r1", "time": "2026-12-14 21:20:30", "started": "x", "room": "", "map": "", "game": "syw2plus_esl",
                "players": ["이순신", "가토"],
                "results": {"이순신": {"code": 2, "at": "x", "score": 1}, "가토": {"code": 1, "at": "x", "score": 1}}}]
        st = self.store(raw)
        r = self.up(st, 0, "win", server="rtsarena")
        self.assertEqual(self.results(st, r), ("server", {"이순신": "lose", "가토": "win"}))
        st = self.store(raw)                                                    # 충무공넷 경기는 NAS 기록에 붙지 않는다
        self.assertEqual(self.results(st, self.up(st, 0, "win"))[0], "report")

    def test_replays_uploaded_before_the_update(self):
        st = self.store()
        r = self.up(st, 0, "win")
        st.db.run("UPDATE replays SET report=NULL")
        st.db.run("UPDATE matches SET result_source=NULL")
        st.db.run("UPDATE match_players SET result=NULL")
        self.assertEqual((st.backfill_reports(), st.backfill_reports()), (1, 0))
        self.assertEqual(self.results(st, r), ("report", {"이순신": "win", "가토": "lose"}))

    def test_bad_report_is_ignored(self):
        from arena.games import esl
        for text in ("me=9\nresult=win\nteams=0,1\n", "result=win\n", "me=a\nresult=win\nteams=0,1,-1,-1,-1,-1,-1,-1\n"):
            self.assertEqual(esl.reported_results(esl.parse_replay(make_eslreplay(self.TWO, report=text))), {})


# 실제 경기(2026-12-12 23:36, 런처 0.5.10) 시작 세이브의 전투 설정 일부: … c8 00 00 00 | word 1(지도 파일 사용) | 파일 이름 | 0 …
ESL_SAVE_WITH_MAP = (bytes.fromhex("05000000c80000000100") + "(2인,100X100)[ESL] 태극(太極).map".encode("cp949")
                     + bytes(27) + b"@Gaa" + bytes(13) + b"Nyai")


class EslMapNameTests(unittest.TestCase):
    """맵 이름: 예전 런처의 '네트워크 100x100' 대신 시작 세이브의 사용자 지도 파일 이름 (2026-12-12 요청)."""

    def test_map_name_from_the_start_save(self):
        from arena.games import esl
        two = [("Nyai", "명", True), ("aa", "명", True)]
        info = esl.parse_replay(make_eslreplay(two, game_map="네트워크 100x100", save=ESL_SAVE_WITH_MAP))
        self.assertEqual(info.map_name, "(2인,100X100)[ESL] 태극(太極)")
        # 새 런처가 메타에 적은 이름은 그대로, 지도 파일 없이 한 경기(랜덤맵)는 메타 그대로
        self.assertEqual(esl.parse_replay(make_eslreplay(two, game_map="독도", save=ESL_SAVE_WITH_MAP)).map_name, "독도")
        self.assertEqual(esl.parse_replay(make_eslreplay(two, game_map="랜덤맵 100x100")).map_name, "랜덤맵 100x100")
        self.assertEqual(esl.save_map_name(b"\x01\x00abc\x00"), "")

    def test_backfill_old_matches(self):
        from arena.games import esl
        tmp = tempfile.mkdtemp()
        db = Database(Path(tmp) / "a.sqlite3")
        self.addCleanup(db.conn.close)
        st = Store(db, Path(tmp) / "replays", None, 15, {"esl": FakeSource([])})
        two = [("Nyai", "명", True), ("aa", "명", True)]
        r = st.ingest("esl", make_eslreplay(two, game_map="네트워크 100x100", save=ESL_SAVE_WITH_MAP), "x.eslreplay")
        with st.db.tx() as c:                      # 예전 사이트(0.8.4)가 저장한 모습으로 되돌린다
            c.execute("UPDATE matches SET map_path='네트워크 100x100', map_name='네트워크 100x100'")
        self.assertEqual(st.backfill_maps(), 1)
        self.assertEqual(st.match("esl", r.match_hash)["map_name"], "(2인,100X100)[ESL] 태극(太極)")
        self.assertEqual(st.backfill_maps(), 0)
