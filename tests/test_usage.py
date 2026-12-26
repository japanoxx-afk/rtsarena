"""이용 통계: 하루 접속자·게임별 이용·방 생성 (arena/usage.py) 과 관리 화면 /admin/stats."""
import base64
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from arena import usage  # noqa: E402
from arena.config import Config  # noqa: E402
from arena.web import make_server  # noqa: E402

DAY = 86400
T0 = time.mktime((2026, 12, 20, 12, 0, 0, 0, 0, -1))        # 그 지역 시간으로 12월 20일 낮
ID1, ID2, ID3 = "a" * 32, "b" * 32, "c" * 32


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "usage.json"

    def test_unique_ids_games_and_peak(self):
        u = usage.Usage(self.path)
        u.beat(ID1, "rhakmu", ["rhakmu"], 1, now=T0)
        u.beat(ID1, "rhakmu", ["rhakmu"], 2, now=T0 + 30)         # 같은 사람은 한 번
        u.beat(ID2, "esl", [], 2, now=T0 + 40)
        u.beat(ID3, "wanggeon", ["wanggeon", "esl"], 3, now=T0 + 50)
        d = u.days(1, now=T0 + 60)[0]
        self.assertEqual((d["day"], d["launcher"], d["peak"]), ("2026-12-20", 3, 3))
        self.assertEqual(d["play"], {"rakmu": 1, "wanggun": 1, "esl": 1, "*": 2})     # 사이트 게임 키로
        self.assertEqual(d["view"], {"rakmu": 1, "esl": 1, "wanggun": 1})

    def test_rooms_made_is_the_sum_of_increases(self):
        u = usage.Usage(self.path)
        ok = lambda online, rooms, in_game=None: {"ok": True, "online": online, "rooms": rooms, "in_game": in_game}  # noqa: E731
        prev = {}
        for st in (ok(2, 0), ok(4, 1), ok(4, 3, 2), ok(5, 2), {"ok": False}, ok(3, 4), ok(3, 5)):
            u.server("mmyth", st, prev, now=T0)
            prev = st
        s = u.days(1, now=T0)[0]["servers"]["mmyth"]
        # 0→1, 1→3, (2 로 줄어듦), 확인 실패 뒤 첫 값은 세지 않음, 4→5
        self.assertEqual(s["rooms_made"], 1 + 2 + 1)
        self.assertEqual((s["peak"], s["rooms_peak"], s["in_game_peak"], s["down"], s["n"]), (5, 5, 2, 1, 6))
        self.assertEqual(s["avg"], round((2 + 4 + 4 + 5 + 3 + 3) / 6, 1))

    def test_survives_restart_and_folds_past_days(self):
        u = usage.Usage(self.path)
        u.beat(ID1, "esl", ["esl"], 1, now=time.time())
        u.save(force=True)
        self.assertNotIn(ID1, self.path.read_text(encoding="utf-8"))            # 설치 ID 를 그대로 두지 않는다
        u2 = usage.Usage(self.path)
        u2.beat(ID1, "esl", ["esl"], 1, now=time.time())                        # 다시 시작해도 같은 사람은 한 번
        u2.beat(ID2, "esl", [], 2, now=time.time())
        self.assertEqual(u2.days(1)[0]["launcher"], 2)
        # 지난 날은 숫자만 남는다
        self.path.unlink()
        u3 = usage.Usage(self.path)
        u3.beat(ID1, "esl", [], 1, now=time.time() - 3 * DAY)
        u3.beat(ID3, "esl", [], 1, now=time.time())
        u3.save(force=True)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        old = min(data["days"])
        self.assertEqual(data["days"][old]["ids"], 1)
        rows = usage.Usage(self.path).days(5)
        self.assertEqual([r["launcher"] for r in rows], [1, 0, 0, 1, 0])

    def test_broken_file_starts_over(self):
        self.path.write_text("{", encoding="utf-8")
        u = usage.Usage(self.path)
        u.beat(ID1, "", [], 1)
        self.assertEqual(u.days(1)[0]["launcher"], 1)


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        os.environ.update({"ARENA_DATA_DIR": cls.tmp, "ARENA_PORT": "0", "ARENA_HOST": "127.0.0.1",
                           "ARENA_ADMIN_TOKEN": "pw-for-test"})
        for k in [k for k in os.environ if k.endswith("_ONLINE_URL")]:
            os.environ[k] = ""
        import threading
        cls.httpd, cls.store = make_server(Config())
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        os.environ.pop("ARENA_ADMIN_TOKEN", None)

    def get(self, path, auth=True):
        req = urllib.request.Request(self.base + path)
        if auth:
            req.add_header("Authorization", "Basic " + base64.b64encode(b"admin:pw-for-test").decode())
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode("utf-8")

    def post(self, body):
        req = urllib.request.Request(self.base + "/api/presence", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def test_needs_the_admin_password(self):
        for path in ("/admin", "/admin/stats"):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.get(path, auth=False)
            self.assertEqual(cm.exception.code, 401)

    def test_page_shows_heartbeats_servers_and_matches(self):
        self.post({"id": ID1, "game": "esl", "playing": ["esl"]})
        self.post({"id": ID2, "game": "samguk", "playing": []})
        self.post({"id": ID2, "leave": True})
        handler = self.httpd.RequestHandlerClass
        handler.usage.server("samguk", {"ok": True, "online": 3, "rooms": 2, "in_game": None},
                             {"ok": True, "rooms": 0})
        today = time.strftime("%Y-%m-%d")
        with self.store.db.tx() as c:
            c.execute("INSERT INTO matches (game, hash, map_path, map_name, played_at) VALUES ('esl','h1','m','m',?)",
                      (today + " 10:00:00",))
            mid = c.execute("SELECT id FROM matches WHERE hash='h1'").fetchone()[0]
            c.executemany("INSERT INTO match_players (match_id, slot, name) VALUES (?,?,?)",
                          [(mid, 0, "kim"), (mid, 1, "LEE")])
        page = self.get("/admin/stats?days=7")
        self.assertIn("이용 통계", page)
        self.assertIn(today, page)
        self.assertIn('id="g-esl"', page)
        self.assertIn('id="g-samguk"', page)                     # 전적이 없는 게임도 서버·런처 기록으로 나온다
        self.assertIn("삼국통일", page)
        self.assertIn("방 생성 2", page)
        self.assertIn("기록된 경기 1", page)
        self.assertNotIn(ID1, page)
        self.assertIn("/admin/stats", self.get("/admin"))
        self.assertIn('href="/admin/stats"', self.get("/admin/reports"))   # 에러리포트 화면에서도 통계로 갈 수 있다


if __name__ == "__main__":
    unittest.main()
