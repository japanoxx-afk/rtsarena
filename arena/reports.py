"""통합런처(RTS-Arena) 에러리포트 수신·보관.

- 런처가 POST /api/reports 로 JSON 리포트를 보낸다 (헤더 X-Arena-Token = 업로드 토큰, 리플레이 업로드와 같은 값).
- data/reports/<YYYY-MM>/<id>.json.gz 로 저장한다. 오래된 것부터 지워 개수·용량 한도를 지킨다.
- 같은 IP 에서 너무 자주 보내면 거절한다 (런처 버그로 반복 전송될 때 NAS 디스크 보호).
- /admin/reports 에서 목록·내용을 본다 (ARENA_ADMIN_TOKEN 으로 HTTP Basic 인증, 비우면 관리 화면 꺼짐).
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path

MAX_REPORT_BYTES = 3 * 1024 * 1024          # 요청 본문 한도
MAX_FIELD_CHARS = 2_000_000                 # 텍스트 필드 하나 한도
REQUIRED = ("app", "app_version", "created")
ID_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")


class ReportError(ValueError):
    pass


class ReportStore:
    def __init__(self, root: Path, max_files: int = 2000, max_bytes: int = 500 * 1024 * 1024,
                 per_ip_hour: int = 20):
        self.root = Path(root)
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.per_ip_hour = per_ip_hour
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    # ── 받기 ─────────────────────────────────────────
    def allow(self, ip: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            q = self._hits.setdefault(ip, deque())
            while q and now - q[0] > 3600:
                q.popleft()
            if len(q) >= self.per_ip_hour:
                return False
            q.append(now)
            return True

    @staticmethod
    def parse(body: bytes) -> dict:
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ReportError("JSON 형식이 아닙니다")
        if not isinstance(data, dict):
            raise ReportError("JSON 객체가 아닙니다")
        missing = [k for k in REQUIRED if not data.get(k)]
        if missing:
            raise ReportError("필수 항목 없음: " + ", ".join(missing))

        def check(v, depth=0):
            if depth > 6:
                raise ReportError("구조가 너무 깊습니다")
            if isinstance(v, str) and len(v) > MAX_FIELD_CHARS:
                raise ReportError("항목이 너무 깁니다")
            if isinstance(v, dict):
                for x in v.values():
                    check(x, depth + 1)
            if isinstance(v, list):
                for x in v:
                    check(x, depth + 1)
        check(data)
        return data

    def save(self, data: dict, ip: str, now: dt.datetime | None = None) -> str:
        now = now or dt.datetime.now()
        rid = f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        record = {"id": rid, "received": now.isoformat(timespec="seconds"), "ip": ip, "report": data}
        folder = self.root / f"{now:%Y-%m}"
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f".{rid}.tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False)
        tmp.replace(folder / f"{rid}.json.gz")
        self.prune()
        return rid

    def prune(self):
        files = sorted(self.root.glob("*/*.json.gz"))            # 이름이 시간순
        total = sum(p.stat().st_size for p in files)
        while files and (len(files) > self.max_files or total > self.max_bytes):
            old = files.pop(0)
            total -= old.stat().st_size
            old.unlink(missing_ok=True)

    # ── 보기 ─────────────────────────────────────────
    def path(self, rid: str) -> Path | None:
        if not ID_RE.fullmatch(rid or ""):
            return None
        p = self.root / f"{rid[:4]}-{rid[4:6]}" / f"{rid}.json.gz"
        return p if p.is_file() else None

    def load(self, rid: str) -> dict | None:
        p = self.path(rid)
        if not p:
            return None
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return json.load(f)

    def recent(self, limit: int = 200) -> list[dict]:
        out = []
        for p in sorted(self.root.glob("*/*.json.gz"), reverse=True)[:limit]:
            try:
                rec = json.load(gzip.open(p, "rt", encoding="utf-8"))
            except (OSError, ValueError, EOFError):
                continue
            r = rec.get("report", {})
            out.append({"id": rec.get("id"), "received": rec.get("received"), "ip": rec.get("ip"),
                        "app_version": r.get("app_version"), "game": r.get("game", ""),
                        "kind": r.get("kind", ""), "title": (r.get("error") or {}).get("title", ""),
                        "description": (r.get("description") or "").strip().splitlines()[0][:120]
                        if (r.get("description") or "").strip() else ""})
        return out
