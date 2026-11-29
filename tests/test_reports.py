"""통합런처 에러리포트: POST /api/reports 와 /admin/reports."""
import base64
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from arena.config import Config  # noqa: E402
from arena.reports import ReportStore  # noqa: E402
from arena.web import make_server  # noqa: E402

REPORT = {"app": "RTS-Arena", "app_version": "1.0.4", "created": "2026-11-29T11:00:00+09:00",
          "game": "rhakmu", "engine_version": "0.9115", "kind": "error", "description": "멀티 누르면 멈춰요",
          "error": {"title": "게임 실행 중단", "message": "Rhakmu.exe 가 실행 중입니다", "traceback": "Traceback ..."},
          "sections": [{"name": "라크무 진단 리포트", "text": "PC: Windows 11\n<script>x</script>"}]}


class ReportApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ.update({"ARENA_DATA_DIR": self.tmp, "ARENA_PORT": "0", "ARENA_HOST": "127.0.0.1",
                           "ARENA_UPLOAD_TOKEN": "test-token", "ARENA_ADMIN_TOKEN": "admin-pw",
                           "ARENA_REPORTS_PER_IP_HOUR": "3", "RAKMU_MATCHES_FILE": "", "RAKMU_MATCHES_URL": "",
                           "RAKMU_LAUNCHER_VERSION_URL": ""})
        self.httpd, _ = make_server(Config())
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k in ("ARENA_ADMIN_TOKEN", "ARENA_REPORTS_PER_IP_HOUR"):
            os.environ.pop(k, None)

    def post(self, body: bytes, token="test-token"):
        req = urllib.request.Request(self.url + "/api/reports", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "X-Arena-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def get(self, path, password=None):
        headers = {}
        if password is not None:
            headers["Authorization"] = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()
        req = urllib.request.Request(self.url + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, ""

    def test_receive_store_and_view(self):
        code, res = self.post(json.dumps(REPORT, ensure_ascii=False).encode("utf-8"))
        self.assertEqual((code, res["ok"]), (200, True))
        rid = res["id"]
        self.assertEqual(len(list(Path(self.tmp, "reports").glob("*/*.json.gz"))), 1)

        self.assertEqual(self.get("/admin/reports")[0], 401)                      # 비밀번호 없음
        self.assertEqual(self.get("/admin/reports", "wrong")[0], 401)
        code, html = self.get("/admin/reports", "admin-pw")
        self.assertEqual(code, 200)
        self.assertIn(rid, html)
        self.assertIn("멀티 누르면 멈춰요", html)
        code, html = self.get(f"/admin/reports/{rid}", "admin-pw")
        self.assertEqual(code, 200)
        self.assertIn("게임 실행 중단", html)
        self.assertIn("&lt;script&gt;", html)                                     # 내용은 이스케이프
        self.assertNotIn("<script>x", html)
        code, raw = self.get(f"/admin/reports/{rid}.json", "admin-pw")
        self.assertEqual(json.loads(raw)["report"]["engine_version"], "0.9115")
        self.assertEqual(self.get("/admin/reports/../../etc", "admin-pw")[0], 404)

    def test_rejections(self):
        self.assertEqual(self.post(json.dumps(REPORT).encode(), token="bad")[0], 401)
        self.assertEqual(self.post(b"not json")[0], 422)
        self.assertEqual(self.post(json.dumps({"app": "x"}).encode())[0], 422)      # 필수 항목 없음
        self.assertEqual(self.post(json.dumps(REPORT).encode())[0], 200)
        self.assertEqual(self.post(json.dumps(REPORT).encode())[0], 429)            # IP 당 시간 한도(3, 실패 포함)

    def test_forwarded_ip_behind_nas_proxy(self):
        """역방향 프록시 뒤: 사용자마다 따로 한도를 센다 (127.0.0.1 = 프록시 → X-Forwarded-For 사용)."""
        body = json.dumps(REPORT).encode()
        for user in ("1.1.1.1", "2.2.2.2"):
            for _ in range(3):
                req = urllib.request.Request(self.url + "/api/reports", data=body, method="POST",
                                             headers={"X-Arena-Token": "test-token", "X-Forwarded-For": user})
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(r.status, 200)
        req = urllib.request.Request(self.url + "/api/reports", data=body, method="POST",
                                     headers={"X-Arena-Token": "test-token", "X-Forwarded-For": "1.1.1.1"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 429)
        code, html = self.get("/admin/reports", "admin-pw")
        self.assertIn("2.2.2.2", html)

    def test_admin_disabled_without_token(self):
        self.tearDown()
        os.environ["ARENA_ADMIN_TOKEN"] = ""
        os.environ.update({"ARENA_DATA_DIR": self.tmp, "ARENA_ADMIN_TOKEN": ""})
        self.httpd, _ = make_server(Config())
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.assertEqual(self.get("/admin/reports", "anything")[0], 404)


class ReportStoreTests(unittest.TestCase):
    def test_prune_by_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ReportStore(Path(tmp), max_files=3)
            import datetime as dt
            base = dt.datetime(2026, 11, 29, 11, 0, 0)
            ids = [store.save(dict(REPORT), "1.2.3.4", base + dt.timedelta(seconds=i)) for i in range(5)]
            left = sorted(p.name.split(".")[0] for p in Path(tmp).glob("*/*.json.gz"))
            self.assertEqual(len(left), 3)
            self.assertIsNotNone(store.load(ids[-1]))          # 최신은 남고
            self.assertIsNone(store.load(ids[0]))              # 가장 오래된 것부터 지움


if __name__ == "__main__":
    unittest.main()
