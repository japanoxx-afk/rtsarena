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


class _Server(unittest.TestCase):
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

    def get_bytes(self, path, password):
        req = urllib.request.Request(self.url + path, headers={
            "Authorization": "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read()


class ReportApiTests(_Server):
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

    def test_share_link_without_login(self):
        """분석 링크: 로그인 없이 글로 읽히고, 열쇠가 틀리거나 오래되면 404. 보낸 PC 의 IP 는 넣지 않는다."""
        code, res = self.post(json.dumps(REPORT, ensure_ascii=False).encode("utf-8"))
        rid, share = res["id"], res["share"]
        self.assertTrue(share.startswith(f"/r/{rid}/"))
        code, text = self.get(share)
        self.assertEqual(code, 200)
        self.assertIn(f"에러리포트 {rid}", text)
        self.assertIn("멀티 누르면 멈춰요", text)
        self.assertIn("## 라크무 진단 리포트", text)
        self.assertIn("Traceback ...", text)
        self.assertNotIn("127.0.0.1", text)
        key = share.rsplit("/", 1)[1]
        self.assertEqual(self.get(f"/r/{rid}/{'x' * len(key)}")[0], 404)          # 틀린 열쇠
        self.assertEqual(self.get(f"/r/{rid}/short")[0], 404)
        self.assertEqual(self.get(f"/r/20990101-000000-abcdef/{key}")[0], 404)   # 없는 번호
        code, html = self.get(f"/admin/reports/{rid}", "admin-pw")              # 관리 화면에도 같은 링크
        self.assertIn(share, html)
        from arena.reports import SHARE_DAYS, ReportStore
        import datetime as dt
        store = ReportStore(Path(self.tmp, "reports"))
        later = dt.datetime.now() + dt.timedelta(days=SHARE_DAYS + 1)
        self.assertIsNone(store.load_shared(rid, key, now=later))                # 기한 지남
        self.assertIsNotNone(store.load_shared(rid, key))

    def test_old_report_gets_a_key_when_admin_opens_it(self):
        from arena.reports import ReportStore
        store = ReportStore(Path(self.tmp, "reports"))
        rid = store.save(dict(REPORT), "1.2.3.4")
        rec = store.load(rid)
        rec.pop("share")
        store._write(rec)                                                         # 열쇠가 없던 옛 리포트
        code, html = self.get(f"/admin/reports/{rid}", "admin-pw")
        key = store.load(rid)["share"]
        self.assertIn(f"/r/{rid}/{key}", html)
        self.assertEqual(self.get(f"/r/{rid}/{key}")[0], 200)

    def test_rejections(self):
        self.assertEqual(self.post(json.dumps(REPORT).encode(), token="")[0], 200)   # 토큰 없는 런처도 받음
        self.assertEqual(self.post(b"not json")[0], 422)
        self.assertEqual(self.post(json.dumps({"app": "x"}).encode())[0], 422)      # 필수 항목 없음
        self.assertEqual(self.post(json.dumps(REPORT).encode())[0], 429)            # IP 당 시간 한도(3, 실패 포함)

    def test_optional_reports_token(self):
        self.tearDown()
        os.environ.update({"ARENA_DATA_DIR": self.tmp, "ARENA_REPORTS_TOKEN": "rt", "ARENA_ADMIN_TOKEN": "admin-pw"})
        try:
            self.httpd, _ = make_server(Config())
        finally:
            os.environ.pop("ARENA_REPORTS_TOKEN")
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.assertEqual(self.post(json.dumps(REPORT).encode(), token="test-token")[0], 401)
        self.assertEqual(self.post(json.dumps(REPORT).encode(), token="rt")[0], 200)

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

    def test_forged_forwarded_for_is_ignored(self):
        """밖에서 꾸민 X-Forwarded-For (앞쪽) 로 IP 한도를 피하지 못한다: 프록시가 덧붙인 맨 뒤 주소로 센다."""
        body = json.dumps(REPORT).encode()
        codes = []
        for fake in ("9.9.9.1", "9.9.9.2", "9.9.9.3", "9.9.9.4"):
            req = urllib.request.Request(self.url + "/api/reports", data=body, method="POST",
                                         headers={"X-Arena-Token": "test-token", "X-Forwarded-For": f"{fake}, 3.3.3.3"})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    codes.append(r.status)
            except urllib.error.HTTPError as e:
                codes.append(e.code)
        self.assertEqual(codes, [200, 200, 200, 429])

    def test_admin_password_guessing_is_limited(self):
        from arena import web
        web.ADMIN_FAILS.clear()
        for _ in range(web.ADMIN_FAIL_LIMIT):
            self.assertEqual(self.get("/admin/reports", "wrong")[0], 401)
        self.assertEqual(self.get("/admin/reports", "admin-pw")[0], 401)      # 잠깐 막힘 (맞는 비밀번호도)
        web.ADMIN_FAILS.clear()
        self.assertEqual(self.get("/admin/reports", "admin-pw")[0], 200)

    def test_admin_disabled_without_token(self):
        self.tearDown()
        os.environ["ARENA_ADMIN_TOKEN"] = ""
        os.environ.update({"ARENA_DATA_DIR": self.tmp, "ARENA_ADMIN_TOKEN": ""})
        self.httpd, _ = make_server(Config())
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.assertEqual(self.get("/admin/reports", "anything")[0], 404)


def fake_rkr(name_local, checks, players=("aa", "big"), seed=7, cut=False):
    import gzip
    import io
    lines = [json.dumps({"format": 3, "players": [{"name": n} for n in players], "local": name_local, "seed": seed})]
    for f, v in checks:
        lines.append(json.dumps({"t": f / 30, "f": f, "chk": [[f, *v]]}))
    body = "\n".join(lines) + ("\n{\"t\": 1, \"f" if cut else "\n")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as g:
        g.write(body.encode())
    return buf.getvalue()


def with_replay(raw: bytes, desc: str, key="k1"):
    import hashlib
    rep = dict(REPORT, kind="desync", description=desc,
               match={"key": key, "label": "For the Dawn · aa, big"},
               attachments=[{"name": "20261129_154810_For_the_Dawn.rkr", "size": len(raw),
                             "sha256": hashlib.sha256(raw).hexdigest(), "data": base64.b64encode(raw).decode()}])
    return json.dumps(rep, ensure_ascii=False).encode()


class ReportCompareTests(_Server):
    def test_pair_reports_and_find_first_desync(self):
        same = [(f, (f * 3, f * 5, f * 7, 10)) for f in range(0, 3000, 30)]
        theirs = [(f, v if f < 1500 else (v[0], v[1], v[2] + 1, 10)) for f, v in same]
        _, a = self.post(with_replay(fake_rkr(0, same, cut=True), "aa: 튕김"))
        _, b = self.post(with_replay(fake_rkr(1, theirs), "big: 무승부"))
        code, html = self.get(f"/admin/reports/{b['id']}", "admin-pw")
        self.assertEqual(code, 200)
        self.assertIn(a["id"], html)                                            # 같은 경기 리포트로 묶임
        self.assertIn("처음 어긋난 프레임 1500", html)
        self.assertIn("유닛 해시", html)
        self.assertIn("00:50", html)                                            # 프레임 1500 = 50초
        raw = self.get_bytes(f"/admin/reports/{a['id']}/file/0", "admin-pw")
        self.assertEqual(raw[:2], b"\x1f\x8b")                                  # 첨부 원본 그대로
        self.assertEqual(self.get(f"/admin/reports/{a['id']}/file/9", "admin-pw")[0], 404)
        code, html = self.get("/admin/reports", "admin-pw")
        self.assertIn("같은 경기 2건", html)

    def test_identical_replays(self):
        same = [(f, (f, f, f, 3)) for f in range(0, 900, 30)]
        _, a = self.post(with_replay(fake_rkr(0, same), "a"))
        _, b = self.post(with_replay(fake_rkr(1, same), "b"))
        _, html = self.get(f"/admin/reports/{a['id']}", "admin-pw")
        self.assertIn("검사값이 모두 같습니다", html)


class RealReplayTests(unittest.TestCase):
    """사용자가 보낸 실제 무승부 경기 리플레이 두 개 (있을 때만)."""
    A = Path("/mnt/user-data/uploads/85b6510e-20261129_154810_2N2_For_the_Dawn.rkr")
    B = Path("/mnt/user-data/uploads/9fe883ba-20261129_154806_2N2_For_the_Dawn.rkr")

    @unittest.skipUnless(A.is_file() and B.is_file(), "실제 리플레이 없음")
    def test_real_desync(self):
        from arena.reports import compare_rkr
        c = compare_rkr(self.A.read_bytes(), self.B.read_bytes())
        self.assertEqual(c["first_diff"], 22566)                 # 앞서 손으로 찾은 곳: 12:33, aa 의 마이만 맞음
        self.assertEqual(c["first_clock"], "12:33")
        self.assertEqual(c["first_by_field"]["유닛 해시"], 22566)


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
