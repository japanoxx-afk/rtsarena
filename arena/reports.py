"""통합런처(RTS-Arena) 에러리포트 수신·보관.

- 런처가 POST /api/reports 로 JSON 리포트를 보낸다 (헤더 X-Arena-Token = 업로드 토큰, 리플레이 업로드와 같은 값).
- data/reports/<YYYY-MM>/<id>.json.gz 로 저장한다. 오래된 것부터 지워 개수·용량 한도를 지킨다.
- 같은 IP 에서 너무 자주 보내면 거절한다 (런처 버그로 반복 전송될 때 NAS 디스크 보호).
- /admin/reports 에서 목록·내용을 본다 (ARENA_ADMIN_TOKEN 으로 HTTP Basic 인증, 비우면 관리 화면 꺼짐).
- 리포트에 최근 경기 리플레이가 첨부(attachments: name·size·sha256·data=base64)되고 경기 키(match.key)가 있으면
  같은 경기를 한 다른 사람의 리포트와 묶고, 라크무 .rkr 둘의 동기화 검사값(chk)을 비교해 처음 어긋난 프레임을 보여 준다.
- **분석 링크** /r/<번호>/<열쇠>: 리포트마다 추측할 수 없는 열쇠(share)를 만들어, 로그인 없이 리포트 글(text/plain)을 볼 수 있게 한다.
  보낸 사람·관리자가 그 링크를 Claude 같은 분석 도구에 건네면 관리자 비밀번호를 주지 않고도 읽힌다. SHARE_DAYS 일 뒤 막힌다.
  보낸 PC 의 IP(레코드 ip)·첨부 원본은 넣지 않는다 (진단 글 안의 게임 접속 주소는 분석에 필요해 그대로).
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import gzip
import io
import json
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path

MAX_REPORT_BYTES = 4 * 1024 * 1024          # 요청 본문 한도
MAX_FIELD_CHARS = 2_000_000                 # 텍스트 필드 하나 한도
REQUIRED = ("app", "app_version", "created")
ID_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
SHARE_RE = re.compile(r"[A-Za-z0-9_-]{20,64}")
SHARE_DAYS = 30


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
        atts = data.get("attachments")
        if atts is not None:
            if not isinstance(atts, list) or len(atts) > 4:
                raise ReportError("첨부 형식이 올바르지 않습니다")
            for a in atts:
                if not isinstance(a, dict) or not isinstance(a.get("data", ""), str):
                    raise ReportError("첨부 형식이 올바르지 않습니다")
        return data

    def save(self, data: dict, ip: str, now: dt.datetime | None = None) -> str:
        now = now or dt.datetime.now()
        rid = f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        record = {"id": rid, "received": now.isoformat(timespec="seconds"), "ip": ip, "report": data,
                  "share": secrets.token_urlsafe(18)}
        self._write(record)
        self.prune()
        return rid

    def _write(self, record: dict):
        rid = record["id"]
        folder = self.root / f"{rid[:4]}-{rid[4:6]}"
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f".{rid}.tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False)
        tmp.replace(folder / f"{rid}.json.gz")

    def share_key(self, rid: str) -> str | None:
        """분석 링크 열쇠. 열쇠가 없던 옛 리포트는 관리자가 볼 때 만들어 넣는다."""
        rec = self.load(rid)
        if not rec:
            return None
        if not rec.get("share"):
            rec["share"] = secrets.token_urlsafe(18)
            self._write(rec)
        return rec["share"]

    def load_shared(self, rid: str, key: str, now: dt.datetime | None = None) -> dict | None:
        """열쇠가 맞고 SHARE_DAYS 일이 지나지 않은 리포트 (아니면 None — 있는지 없는지도 알려 주지 않는다)."""
        if not SHARE_RE.fullmatch(key or ""):
            return None
        rec = self.load(rid)
        if not rec or not rec.get("share") or not secrets.compare_digest(str(rec["share"]), key):
            return None
        try:
            received = dt.datetime.fromisoformat(rec.get("received", ""))
        except ValueError:
            return None
        if (now or dt.datetime.now()) - received > dt.timedelta(days=SHARE_DAYS):
            return None
        return rec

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
                        "match": match_key(r), "files": len(r.get("attachments") or []),
                        "description": (r.get("description") or "").strip().splitlines()[0][:120]
                        if (r.get("description") or "").strip() else ""})
        return out

    def same_match(self, rid: str, key: str, limit: int = 500) -> list[dict]:
        """경기 키가 같은 다른 리포트 (최근 limit 개 안에서)."""
        if not key:
            return []
        return [r for r in self.recent(limit) if r["match"] == key and r["id"] != rid]


def report_text(rec: dict, peers: list | None = None) -> str:
    """분석 링크로 주는 리포트 글 — 관리 화면과 같은 내용을 평문으로 (보낸 PC 의 IP·첨부 원본은 뺀다)."""
    r = rec.get("report", {}) if isinstance(rec.get("report"), dict) else {}
    m = r.get("match") if isinstance(r.get("match"), dict) else {}
    out = [f"# RTS-Arena 에러리포트 {rec.get('id')}",
           f"받은 시각(서버): {rec.get('received', '')}",
           f"보낸 시각(PC): {r.get('created', '')}",
           f"런처: {r.get('app', '')} {r.get('app_version', '')} (exe: {r.get('frozen', '')})",
           f"게임: {r.get('game', '')}  엔진: {r.get('engine_version', '')}",
           f"종류: {r.get('kind', '')}",
           f"OS: {r.get('os', '')}"]
    if m:
        out.append(f"경기: {m.get('label', '')} (키 {m.get('key', '')})")
    out += ["", "## 사용자 설명", (r.get("description") or "").strip() or "(없음)"]
    err = r.get("error") if isinstance(r.get("error"), dict) else None
    if err:
        out += ["", f"## 오류: {err.get('title', '')}", str(err.get("message", ""))]
        if err.get("traceback"):
            out += ["", str(err["traceback"])]
    atts = [a for a in (r.get("attachments") or []) if isinstance(a, dict)]
    if atts:
        out += ["", "## 첨부 (원본은 관리 화면에서)"] + [
            f"- {a.get('name', '')} ({int(a.get('size', 0) or 0):,} 바이트, sha256 {a.get('sha256', '')})" for a in atts]
    if peers:
        out += ["", "## 같은 경기 다른 리포트"] + [f"- {p.get('id')} · {p.get('received')}" for p in peers]
    for sec in r.get("sections", []):
        if isinstance(sec, dict):
            out += ["", f"## {sec.get('name', '')}", str(sec.get("text", ""))]
    return "\n".join(out) + "\n"


# ── 첨부·경기 비교 ─────────────────────────────────────
def match_key(report: dict) -> str:
    m = report.get("match")
    return str(m.get("key", ""))[:64] if isinstance(m, dict) else ""


def attachment(report: dict, n: int) -> tuple[str, bytes] | None:
    atts = report.get("attachments") or []
    if not (0 <= n < len(atts)) or not isinstance(atts[n], dict):
        return None
    a = atts[n]
    try:
        raw = base64.b64decode(a.get("data", ""), validate=True)
    except (binascii.Error, ValueError):
        return None
    name = re.sub(r"[^\w.\-()\[\] ]", "_", str(a.get("name") or f"file{n}"))[:120] or f"file{n}"
    return name, raw


def rkr_checks(raw: bytes) -> dict:
    """라크무 .rkr → {"players", "local", "seed", "checks": {프레임: (rand, LCG, 유닛 해시, 유닛 수)},
    "times": [(프레임, 경기 초)], "last_frame"}"""
    out = {"checks": {}, "times": [], "last_frame": 0, "players": [], "local": None, "seed": None}
    with gzip.open(io.BytesIO(raw), "rt", encoding="utf-8") as f:
        head = json.loads(f.readline())
        out.update(players=[p.get("name", "?") for p in head.get("players", []) if isinstance(p, dict)],
                   local=head.get("local"), seed=head.get("seed"))
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                break                                         # 튕겨서 마지막 줄이 잘린 경우
            if isinstance(d.get("f"), int):
                out["last_frame"] = max(out["last_frame"], d["f"])
                if not out["times"] or out["times"][-1][0] != d["f"]:
                    out["times"].append((d["f"], d.get("t", 0)))
            for c in d.get("chk") or []:
                if isinstance(c, list) and len(c) >= 5:
                    out["checks"][c[0]] = tuple(c[1:5])
    return out


def _clock(times, frame) -> str:
    for f, t in times:
        if f >= frame:
            return f"{int(t) // 60:02}:{int(t) % 60:02}"
    return "?"


CHECK_FIELDS = ("rand", "LCG", "유닛 해시", "유닛 수")
SYNCED = (0, 2, 3)          # LCG 는 PC 마다 따로 도는 값(화면·소리용)이라 경기 첫 프레임부터 달라도 정상 → 판정에서 뺀다


def _synced(v):
    return tuple(v[i] for i in SYNCED)


def compare_rkr(a: bytes, b: bytes) -> dict:
    """두 사람의 .rkr 검사값 비교. {"common", "first_diff": 프레임|None, "last_same", "rows": 비교 표(어긋난 곳 앞뒤)}
    판정 = rand·유닛 해시·유닛 수 (모든 PC 에서 같아야 하는 값)."""
    A, B = rkr_checks(a), rkr_checks(b)
    common = sorted(set(A["checks"]) & set(B["checks"]))
    first = next((f for f in common if _synced(A["checks"][f]) != _synced(B["checks"][f])), None)
    last_same = max((f for f in common if first is None or f < first), default=None)
    rows = []
    if first is not None:
        i = common.index(first)
        for f in common[max(0, i - 3): i + 4]:
            rows.append({"frame": f, "clock": _clock(A["times"], f), "a": A["checks"][f], "b": B["checks"][f],
                         "same": _synced(A["checks"][f]) == _synced(B["checks"][f]),
                         "fields": [CHECK_FIELDS[i] for i in SYNCED if A["checks"][f][i] != B["checks"][f][i]]})
    first_of = {CHECK_FIELDS[i]: next((f for f in common if A["checks"][f][i] != B["checks"][f][i]), None)
                for i in SYNCED}
    return {"first_by_field": first_of, "a": {k: A[k] for k in ("players", "local", "seed", "last_frame")} | {"checks": len(A["checks"])},
            "b": {k: B[k] for k in ("players", "local", "seed", "last_frame")} | {"checks": len(B["checks"])},
            "common": len(common), "first_diff": first, "last_same": last_same,
            "first_clock": _clock(A["times"], first) if first is not None else "", "rows": rows}


def first_rkr(report: dict) -> bytes | None:
    for n, a in enumerate(report.get("attachments") or []):
        if isinstance(a, dict) and str(a.get("name", "")).lower().endswith(".rkr"):
            got = attachment(report, n)
            if got:
                return got[1]
    return None
