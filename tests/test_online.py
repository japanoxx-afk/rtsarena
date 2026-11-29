"""실시간 접속자: 통합런처 하트비트(POST /api/presence)와 게임 서버 접속자(GET /api/online)."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from arena import online  # noqa: E402
from arena.config import Config  # noqa: E402
from arena.web import make_server  # noqa: E402

ID1, ID2 = "a" * 32, "b" * 32


class PresenceTests(unittest.TestCase):
    def test_counts_expire_and_leave(self):
        p = online.Presence(ttl=100)
        self.assertIsNone(p.beat({"id": ID1, "game": "rhakmu", "playing": ["rhakmu"]}, "1.1.1.1", now=0))
        self.assertIsNone(p.beat({"id": ID2, "game": "wanggeon"}, "2.2.2.2", now=50))
        self.assertIsNone(p.beat({"id": ID1, "game": "rhakmu", "playing": ["rhakmu"]}, "1.1.1.1", now=60))
        self.assertEqual(p.counts(now=70), {"online": 2, "games": {"rhakmu": 1, "wanggeon": 1},
                                            "playing": {"rhakmu": 1}})
        self.assertEqual(p.counts(now=155)["online"], 1)          # ID2 는 시간 초과
        p.beat({"id": ID1, "leave": True}, "1.1.1.1", now=156)
        self.assertEqual(p.counts(now=157)["online"], 0)

    def test_rejects_bad_ids_and_floods(self):
        p = online.Presence()
        self.assertTrue(p.beat({"id": "x"}, "1.1.1.1"))
        self.assertTrue(p.beat({"id": ID1, "game": "<script>"}, "1.1.1.1") is None)
        self.assertEqual(p.counts()["games"], {})                 # 이상한 게임 이름은 버림
        for i in range(online.MAX_IDS_PER_IP - 1):
            self.assertIsNone(p.beat({"id": f"{i:032x}"}, "1.1.1.1"))
        self.assertTrue(p.beat({"id": "f" * 32}, "1.1.1.1"))        # 한 IP 에서 너무 많이

    def test_parse_status_variants(self):
        self.assertEqual(online.parse_status({"online": 3, "rooms": 1, "in_game": 2}),
                         {"online": 3, "in_game": 2, "rooms": 1})
        self.assertEqual(online.parse_status({"sessions": 5, "rooms": 2})["online"], 5)      # 태조왕건 healthz
        self.assertEqual(online.parse_status({"ok": True, "online": 0, "rooms": []})["online"], 0)
        self.assertIsNone(online.parse_status({"version": "1"})["online"])


class FakeGameServer(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"ok": True, "sessions": 4, "rooms": 1}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class OnlineApiTests(unittest.TestCase):
    def setUp(self):
        self.game = ThreadingHTTPServer(("127.0.0.1", 0), FakeGameServer)
        threading.Thread(target=self.game.serve_forever, daemon=True).start()
        self.tmp = tempfile.mkdtemp()
        os.environ.update({"ARENA_DATA_DIR": self.tmp, "ARENA_PORT": "0", "ARENA_HOST": "127.0.0.1",
                           "ARENA_UPLOAD_TOKEN": "test-token", "RAKMU_MATCHES_FILE": "", "RAKMU_MATCHES_URL": "",
                           "RAKMU_LAUNCHER_VERSION_URL": "",
                           "WANGGUN_ONLINE_URL": f"http://127.0.0.1:{self.game.server_address[1]}/healthz",
                           "RAKMU_ONLINE_URL": "http://127.0.0.1:9/online"})            # 꺼진 서버
        self.httpd, _ = make_server(Config())
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.httpd.RequestHandlerClass.servers.check("wanggun")
        self.httpd.RequestHandlerClass.servers.check("rakmu")

    def tearDown(self):
        self.httpd.RequestHandlerClass.servers.stop()
        for s in (self.httpd, self.game):
            s.shutdown()
            s.server_close()
        for k in ("WANGGUN_ONLINE_URL", "RAKMU_ONLINE_URL"):
            os.environ.pop(k, None)

    def post(self, body, token="test-token"):
        req = urllib.request.Request(self.url + "/api/presence", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Arena-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_presence_returns_counts(self):
        code, data = self.post({"id": ID1, "game": "wanggeon", "playing": [], "version": "1.0.6"})
        self.assertEqual(code, 200)
        self.assertEqual(data["launcher"]["online"], 1)
        self.assertEqual(data["servers"]["wanggun"]["online"], 4)
        self.assertTrue(data["servers"]["wanggun"]["ok"])
        self.assertEqual(data["servers"]["rakmu"], {**data["servers"]["rakmu"], "online": None, "ok": False})
        self.assertNotIn("error", data["servers"]["rakmu"])            # 내부 주소·오류는 내보내지 않음
        with urllib.request.urlopen(self.url + "/api/online", timeout=5) as r:
            self.assertEqual(json.loads(r.read())["launcher"]["online"], 1)
        self.assertEqual(self.post({"id": ID2}, token="")[1]["launcher"]["online"], 2)     # 토큰 없어도 됨
        self.assertEqual(self.post({"id": "zz"})[0], 422)
        self.assertEqual(self.post({"id": ID1, "leave": True})[1]["launcher"]["online"], 1)


if __name__ == "__main__":
    unittest.main()
