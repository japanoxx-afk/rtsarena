"""통합런처 설치 프로그램 사본: arena.json 이 가리키는 파일을 받아 두고 /download/arena/v<버전>/ 로 내준다."""
import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from arena import mirror as M
from arena.config import Config
from arena.web import make_server

BODY = b"installer-bytes" * 1000


class Fake:
    def __init__(self, ver="1.0.34", body=BODY, sha=None):
        self.ver, self.body = ver, body
        self.sha = sha or hashlib.sha256(body).hexdigest()
        self.calls = []

    def __call__(self, url, timeout=60):
        self.calls.append(url)
        if url == M.CATALOG_URL:
            return io.BytesIO(json.dumps({"arena_version": self.ver, "arena_size": len(self.body),
                                          "arena_sha256": self.sha}).encode())
        if url == M.ASSET_URL.format(ver=self.ver):
            return io.BytesIO(self.body)
        raise urllib.error.URLError("no")


class MirrorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_refresh_downloads_and_checks_hash(self):
        m = M.Mirror(Path(self.tmp), fetch=Fake())
        self.assertTrue(m.refresh())
        self.assertEqual(m.path("1.0.34").read_bytes(), BODY)
        self.assertEqual(m.request("1.0.34"), m.path("1.0.34"))
        self.assertIsNone(m.request("../../etc"))

    def test_wrong_hash_is_not_kept(self):
        m = M.Mirror(Path(self.tmp), fetch=Fake(sha="0" * 64))
        self.assertFalse(m.refresh())
        self.assertFalse(m.path("1.0.34").exists())
        self.assertIn("SHA-256", m.status["error"])

    def test_served_over_http_with_resume(self):
        os.environ.update({"ARENA_DATA_DIR": self.tmp, "ARENA_PORT": "0", "ARENA_HOST": "127.0.0.1"})
        httpd, _ = make_server(Config())
        m = M.Mirror(Path(self.tmp) / "mirror", fetch=Fake())
        m.refresh()
        httpd.RequestHandlerClass.mirror = m
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{httpd.server_address[1]}/download/arena/v1.0.34/RTS-Arena-Setup.exe"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                self.assertEqual(r.read(), BODY)
            req = urllib.request.Request(url, headers={"Range": "bytes=100-"})
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(r.read(), BODY[100:])
            with self.assertRaises(urllib.error.HTTPError) as cm:              # arena.json 에 없는 버전
                urllib.request.urlopen(url.replace("1.0.34", "1.0.99"), timeout=5)
            self.assertEqual(cm.exception.code, 503)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
