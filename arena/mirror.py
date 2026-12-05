"""통합런처 설치 프로그램 사본 (/download/arena/v<버전>/RTS-Arena-Setup.exe).

일부 PC 의 옛 통합런처(1.0.31 까지)는 Python 이 Windows 인증서 저장소의 루트만 읽어 GitHub 내려받기 주소
(release-assets.githubusercontent.com 등)의 인증서를 확인하지 못한다 → 자체 업데이트가
'CERTIFICATE_VERIFY_FAILED unable to get issuer certificate' 로 멈춘다 (2026-12-05). 같은 PC 에서도 이 사이트(NAS)는
붙는다 (에러리포트가 들어옴). 그래서 NAS 가 최신 설치 프로그램을 GitHub 에서 받아 두고 같은 파일을 내준다.

- 무엇을 받을지는 통합런처 저장소의 arena.json (arena_version·arena_url·arena_size·arena_sha256) 이 정한다.
  크기와 SHA-256 이 맞을 때만 내준다 → 내용은 GitHub Release 와 같다 (런처도 arena.json 의 SHA-256 으로 다시 확인).
- 뒤에서 ARENA_MIRROR_SECONDS 마다 확인해 미리 받아 둔다 (첫 요청이 89 MB 를 기다리다 시간이 지나지 않게).
- 아직 받지 못한 버전을 요청하면 받기 시작하고 503 (잠시 뒤 다시).
- 이어받기(Range: bytes=N-)를 지원한다 — 런처 다운로드가 .part 를 이어 받는다.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("arena.mirror")

CATALOG_URL = "https://raw.githubusercontent.com/japanoxx-afk/rts-arena-launcher/main/arena.json"
ASSET_URL = "https://github.com/japanoxx-afk/rts-arena-launcher/releases/download/v{ver}/RTS-Arena-Setup.exe"
VERSION_RE = re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,4}")
KEEP = 3
CHUNK = 1024 * 1024


class Mirror:
    def __init__(self, root: Path, catalog_url: str = CATALOG_URL, interval: int = 600, fetch=None):
        self.root = Path(root)
        self.catalog_url = catalog_url
        self.interval = interval
        self._fetch = fetch or self._http
        self._lock = threading.Lock()
        self._busy: set[str] = set()
        self.status: dict = {"version": None, "ready": False, "error": ""}

    # ── 받기 ─────────────────────────────────────────
    @staticmethod
    def _http(url: str, timeout=60):
        req = urllib.request.Request(url, headers={"User-Agent": "rtsarena-mirror", "Cache-Control": "no-cache"})
        return urllib.request.urlopen(req, timeout=timeout)

    def catalog(self) -> dict:
        with self._fetch(self.catalog_url, 20) as r:
            return json.loads(r.read().decode("utf-8"))

    def path(self, ver: str) -> Path:
        return self.root / f"RTS-Arena-Setup-{ver}.exe"

    def ensure(self, ver: str, size: int, sha256: str) -> bool:
        """그 버전을 받아 둔다 (이미 있으면 그대로). 크기·SHA-256 이 맞아야 남긴다."""
        if not VERSION_RE.fullmatch(ver or ""):
            return False
        target = self.path(ver)
        if target.is_file():
            return True
        with self._lock:
            if ver in self._busy:
                return False
            self._busy.add(ver)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            part = target.with_suffix(".part")
            h, n = hashlib.sha256(), 0
            with self._fetch(ASSET_URL.format(ver=ver), 120) as r, open(part, "wb") as f:
                while True:
                    block = r.read(CHUNK)
                    if not block:
                        break
                    f.write(block)
                    h.update(block)
                    n += len(block)
            if (size and n != size) or (sha256 and h.hexdigest() != sha256.lower()):
                part.unlink(missing_ok=True)
                self.status["error"] = f"v{ver}: 크기·SHA-256 이 arena.json 과 다름"
                log.warning("mirror %s", self.status["error"])
                return False
            part.replace(target)
            self._prune()
            log.info("mirror: v%s 받음 (%d bytes)", ver, n)
            return True
        except Exception as exc:  # noqa: BLE001
            self.status["error"] = f"v{ver}: {exc}"
            log.warning("mirror 받기 실패 %s", self.status["error"])
            return False
        finally:
            with self._lock:
                self._busy.discard(ver)

    def _prune(self):
        files = sorted(self.root.glob("RTS-Arena-Setup-*.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[KEEP:]:
            old.unlink(missing_ok=True)

    def refresh(self) -> bool:
        """arena.json 의 최신 버전을 받아 둔다."""
        try:
            c = self.catalog()
        except Exception as exc:  # noqa: BLE001
            self.status["error"] = f"arena.json: {exc}"
            return False
        ver = str(c.get("arena_version") or "")
        ok = self.ensure(ver, int(c.get("arena_size") or 0), str(c.get("arena_sha256") or ""))
        self.status.update(version=ver, ready=ok, checked=int(time.time()), error="" if ok else self.status["error"])
        self._wanted = {ver: (int(c.get("arena_size") or 0), str(c.get("arena_sha256") or ""))}
        return ok

    def start(self):
        def loop():
            while True:
                self.refresh()
                time.sleep(self.interval)
        threading.Thread(target=loop, name="arena-mirror", daemon=True).start()

    def request(self, ver: str) -> Path | None:
        """요청 받은 버전의 파일. 없으면 arena.json 의 그 버전이면 뒤에서 받기 시작하고 None."""
        if not VERSION_RE.fullmatch(ver or ""):
            return None
        p = self.path(ver)
        if p.is_file():
            return p
        want = getattr(self, "_wanted", {}).get(ver)
        if want:
            threading.Thread(target=self.ensure, args=(ver, *want), daemon=True).start()
        return None


def send_file(handler, path: Path, name: str):
    """파일을 내준다 (Range: bytes=N- 이어받기 지원)."""
    size = path.stat().st_size
    start = 0
    m = re.fullmatch(r"bytes=(\d+)-", handler.headers.get("Range", "").strip())
    if m:
        start = int(m.group(1))
        if start >= size:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{size}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
    handler.send_response(206 if start else 200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Length", str(size - start))
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Disposition", f'attachment; filename="{name}"')
    if start:
        handler.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
    handler.end_headers()
    if handler.command == "HEAD":
        return
    with open(path, "rb") as f:
        f.seek(start)
        shutil.copyfileobj(f, handler.wfile, CHUNK)
