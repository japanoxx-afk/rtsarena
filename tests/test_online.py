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

from arena import chat as chatmod  # noqa: E402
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


class ChatTests(unittest.TestCase):
    def test_post_limits_and_since(self):
        c = chatmod.Chat(keep=5)
        self.assertIsNone(c.post(ID1, "1.1.1.1", "  용감한\n호랑이  ", "안녕\x00하세요\n", now=100))
        self.assertTrue(c.post(ID1, "1.1.1.1", "n", "   ", now=105))              # 빈 글
        self.assertIsNone(c.post(ID2, "1.1.1.1", "", "x" * 500, now=101))
        rows = c.since(0)["messages"]
        self.assertEqual([(m["nick"], m["text"]) for m in rows], [("용감한 호랑이", "안녕 하세요"), ("손님", "x" * 200)])
        self.assertEqual(c.since(1)["messages"], rows[1:])
        self.assertEqual(len(c.since(None)["messages"]), 2)
        self.assertEqual(len(c.since(99)["messages"]), 2)                         # 서버가 다시 시작한 경우
        for i in range(50):                                                      # 도배 제한 없음 (0.8.1)
            self.assertIsNone(c.post("c" * 32, "9.9.9.9", "n", f"m{i}", now=200))
        self.assertEqual(len(c.since(0)["messages"]), 5)                          # 최근 것만
        self.assertEqual(c.last, 2 + 50)

    def test_enter_and_room_notices(self):
        c = chatmod.Chat()
        self.assertTrue(c.enter(ID1, "빠른 매", "iop", now=0))
        self.assertFalse(c.enter(ID1, "빠른 매", "iop", now=10))                  # 같은 사람·같은 게임은 한 번
        self.assertTrue(c.enter(ID1, "빠른 매", "rhakmu", now=10))
        self.assertFalse(c.enter(ID1, "x", "<b>", now=10))
        self.assertTrue(c.enter(ID1, "빠른 매", "iop", now=chatmod.ENTER_GAP + 1))
        c.room_created("wanggun", 2, now=20)
        rows = c.since(0)["messages"]
        self.assertEqual(rows[0]["text"], "빠른 매 님이 임팩트 오브 파워 배틀넷에 접속했습니다")
        self.assertEqual((rows[0]["kind"], rows[0]["game"]), ("enter", "iop"))
        self.assertEqual(rows[-1]["text"], "태조왕건 배틀넷에 새 방이 만들어졌습니다 (지금 방 2개)")

    def test_room_increase_callback(self):
        s = online.ServerStatus({"iop": "http://127.0.0.1:9/"})
        seen, answers = [], []
        s.on_room = lambda key, rooms: seen.append((key, rooms))
        real = online.urllib.request.urlopen

        class R:
            def __init__(self, body): self.body = body
            def read(self, n): return self.body
            def __enter__(self): return self
            def __exit__(self, *a): return False
        try:
            online.urllib.request.urlopen = lambda req, timeout=0: R(json.dumps(answers.pop(0)).encode())
            for body in ({"online": 1, "rooms": 2}, {"online": 1, "rooms": 2}, {"online": 2, "rooms": 3},
                         {"online": 2, "rooms": 1}, {"version": "x"}, {"online": 1, "rooms": 4}):
                answers.append(body)
                s.check("iop")
        finally:
            online.urllib.request.urlopen = real
        self.assertEqual(seen, [("iop", 3)])              # 처음·줄어듦·확인 불가 뒤에는 알리지 않음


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

    def chat(self, body):
        req = urllib.request.Request(self.url + "/api/chat", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_chat_api(self):
        self.assertEqual(self.chat({"id": ID1, "nick": "a", "text": "hi"})[0], 403)        # 접속자가 아님
        data = self.post({"id": ID1, "game": "iop"})[1]
        self.assertEqual(data["chat"]["last"], 0)
        code, got = self.chat({"id": ID1, "nick": "용감한 곰", "event": "enter", "game": "iop", "after": 0})
        self.assertEqual(code, 200)
        self.assertEqual(got["messages"][0]["kind"], "enter")
        code, got = self.chat({"id": ID1, "nick": "용감한 곰", "text": "안녕하세요", "after": got["last"]})
        self.assertEqual((code, [m["text"] for m in got["messages"]]), (200, ["안녕하세요"]))
        self.assertEqual(self.chat({"id": ID1, "nick": "용감한 곰", "text": "바로 또"})[0], 200)       # 도배 제한 없음
        with urllib.request.urlopen(self.url + "/api/chat?after=0", timeout=5) as r:
            data = json.loads(r.read())
        self.assertEqual((data["last"], len(data["messages"]), data["room"]), (3, 3, got["room"]))
        self.assertEqual(self.post({"id": ID1})[1]["chat"], {"room": got["room"], "last": 3})

    def test_chat_lists_who_is_online(self):
        """채팅 응답의 users = 지금 통합런처를 켜 둔 사람들의 닉네임 (설치 ID·IP 는 없음)."""
        self.post({"id": ID1, "game": "mmyth", "nick": "  천년의\n신화  "})
        self.post({"id": ID2, "nick": "가" * 30})
        self.post({"id": "c" * 32})                                    # 닉네임을 보내지 않는 옛 런처
        with urllib.request.urlopen(self.url + "/api/chat", timeout=5) as r:
            data = json.loads(r.read())
        self.assertEqual(data["users"], ["가" * 16, "천년의 신화", "이름 없음 1명"])
        self.assertNotIn(ID1, json.dumps(data))
        self.post({"id": ID1, "nick": "새 이름"})                      # 닉네임을 바꾸면 다음 하트비트부터
        self.post({"id": ID2, "leave": True})
        code, got = self.chat({"id": ID1, "nick": "새 이름", "text": "안녕"})
        self.assertEqual((code, got["users"]), (200, ["새 이름", "이름 없음 1명"]))


if __name__ == "__main__":
    unittest.main()


class OnlineSourceDefaultsTest(unittest.TestCase):
    def test_games_missing_from_an_old_stack_use_the_same_host(self):
        """옛 스택에 MMYTH_ONLINE_URL 이 없어도 다른 게임과 같은 호스트의 기본 포트로 채운다 (빈 값이면 끈 것)."""
        from unittest import mock
        from arena.config import Config
        env = {"RAKMU_ONLINE_URL": "http://host.docker.internal:30011/online",
               "IOP_ONLINE_URL": "http://host.docker.internal:6308/healthz"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(Config().online_sources()["mmyth"], "http://host.docker.internal:6113/healthz")
            self.assertEqual(Config().online_sources()["esl"], "http://host.docker.internal:6119/healthz")
        with mock.patch.dict(os.environ, {**env, "MMYTH_ONLINE_URL": ""}, clear=True):
            self.assertNotIn("mmyth", Config().online_sources())
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Config().online_sources(), {})


class MatchesSourceDefaultsTest(unittest.TestCase):
    def test_games_missing_from_an_old_stack_use_the_same_volume(self):
        """옛 스택에 IOP·MMYTH_MATCHES_FILE 이 없어도 라크무 파일과 같은 볼륨의 <게임>-live 로 채운다 (2026-12-06)."""
        from unittest import mock
        from arena.config import Config
        env = {"RAKMU_MATCHES_FILE": "/mnt/game-servers/rakmu-live/data/matches.json",
               "SAMCHUN_MATCHES_FILE": "/x/samchun.json"}
        with mock.patch.dict(os.environ, env, clear=True):
            src = Config().lobby_sources()
            self.assertEqual(src["mmyth"], ("/mnt/game-servers/mmyth-live/data/matches.json", ""))
            self.assertEqual(src["iop"], ("/mnt/game-servers/iop-live/data/matches.json", ""))
            self.assertEqual(src["esl"], ("/mnt/game-servers/esl-live/data/matches.json", ""))
            self.assertEqual(src["samchun"], ("/x/samchun.json", ""))
        with mock.patch.dict(os.environ, {**env, "MMYTH_MATCHES_FILE": ""}, clear=True):
            self.assertEqual(Config().lobby_sources()["mmyth"], ("", ""))      # 빈 값 = 끔
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Config().lobby_sources()["mmyth"], ("", ""))
