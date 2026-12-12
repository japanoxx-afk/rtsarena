"""설정은 모두 환경변수로 받는다 (NAS Portainer 스택의 Environment variables)."""
from __future__ import annotations

import os
import urllib.parse
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


class Config:
    def __init__(self):
        self.data_dir = Path(_env("ARENA_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")))
        self.host = _env("ARENA_HOST", "0.0.0.0")
        self.port = int(_env("ARENA_PORT", "8080"))
        # 런처 업로드 토큰. 비워 두면 토큰 없이 받는다(개발용). 실제 값은 저장소에 넣지 않는다.
        self.upload_token = _env("ARENA_UPLOAD_TOKEN")
        # 에러리포트 토큰 (비우면 검사 안 함 — 기본). 리플레이 업로드 토큰과 별개.
        self.reports_token = _env("ARENA_REPORTS_TOKEN")
        # 에러리포트 관리 화면(/admin/reports) 비밀번호. 비워 두면 관리 화면이 꺼진다(404). 리포트 받기는 계속된다.
        self.admin_token = _env("ARENA_ADMIN_TOKEN")
        # 통합런처 설치 프로그램 사본 /download/arena/v<버전>/RTS-Arena-Setup.exe (arena/mirror.py). 0 이면 끔.
        self.arena_mirror = _env("ARENA_MIRROR", "1") not in ("0", "false", "no", "")
        self.arena_mirror_seconds = int(_env("ARENA_MIRROR_SECONDS", "600"))
        # 에러리포트 보관 한도: 개수, 용량(MB), 같은 IP 에서 시간당 최대 개수
        self.reports_max_files = int(_env("ARENA_REPORTS_MAX_FILES", "2000"))
        self.reports_max_mb = int(_env("ARENA_REPORTS_MAX_MB", "500"))
        self.reports_per_ip_hour = int(_env("ARENA_REPORTS_PER_IP_HOUR", "20"))
        # 라크무 로비 서버의 전적 기록(승패 결과). 파일이 있으면 파일, 없으면 URL.
        self.rakmu_matches_file = _env("RAKMU_MATCHES_FILE")
        self.rakmu_matches_url = _env("RAKMU_MATCHES_URL")
        self.rakmu_sync_seconds = int(_env("RAKMU_SYNC_SECONDS", "60"))
        # 삼국지천명2 호환 서버(samchun compat_server.py)의 전적 기록 — 라크무와 같은 matches.json 형식
        self.samchun_matches_file = _env("SAMCHUN_MATCHES_FILE")
        self.samchun_matches_url = _env("SAMCHUN_MATCHES_URL")
        # 태조왕건 더미서버(wanggun dummyserver.py 2.0+)의 전적 기록 — 같은 matches.json 형식
        self.wanggun_matches_file = _env("WANGGUN_MATCHES_FILE")
        self.wanggun_matches_url = _env("WANGGUN_MATCHES_URL")
        # 임팩트 오브 파워 NAS 서버(rts-arena-launcher deploy/iop-live 1.3+)의 전적 기록 — 같은 matches.json 형식
        self.iop_matches_file = _env("IOP_MATCHES_FILE")
        self.iop_matches_url = _env("IOP_MATCHES_URL")
        # 천년의신화 NAS 서버(rts-arena-launcher deploy/mmyth-live)의 전적 기록 — 같은 matches.json 형식
        self.mmyth_matches_file = _env("MMYTH_MATCHES_FILE")
        self.mmyth_matches_url = _env("MMYTH_MATCHES_URL")
        # 임진록2+ ESL NAS 서버(esl-live esl_nas_server.py 1.1+)의 전적 기록 — 같은 matches.json 형식
        self.esl_matches_file = _env("ESL_MATCHES_FILE")
        self.esl_matches_url = _env("ESL_MATCHES_URL")
        # HQnet 계급표: ESL_RANKS_FILE (없으면 ESL matches.json 옆의 ranks.json — esl_nas_server.py 1.2+ 가 쓴다)
        # 접속자: 통합런처 하트비트 유효 시간(초), 게임 서버 상태 확인 주기(초)
        self.presence_ttl = int(_env("ARENA_PRESENCE_TTL", "150"))
        self.online_poll_seconds = int(_env("ARENA_ONLINE_POLL_SECONDS", "15"))
        # 리플레이 시간과 로비 서버 기록 시간의 허용 차이(분)
        self.match_window_minutes = int(_env("ARENA_MATCH_WINDOW_MINUTES", "15"))
        self.site_name = _env("ARENA_SITE_NAME", "RTS ARENA")
        # 설치파일 다운로드 탭 링크 (NAS File Station 공유 링크). 비우면 "준비 중" 으로 보인다.
        self.rakmu_install_url = _env("RAKMU_INSTALL_URL", "https://akansas.synology.me:5001/sharing/1AywKfMKA")

        # 상단 디스코드 버튼. 비우면 숨긴다. discord.gg / discord.com 주소만 쓴다.
        self.discord_url = _env("ARENA_DISCORD_URL", "https://discord.gg/YsYpTuHCh")
        # 최신 런처 정보 (런처 자동 업데이트와 같은 파일). 비우면 최신 런처 버튼을 숨긴다.
        self.rakmu_launcher_version_url = _env(
            "RAKMU_LAUNCHER_VERSION_URL",
            "https://raw.githubusercontent.com/japanoxx-afk/new-rakum/main/version.json")

    def online_sources(self) -> dict:
        """게임 키 -> 게임 서버 상태 URL (접속자 수). 환경변수 <KEY>_ONLINE_URL 을 모두 읽는다
        (RAKMU_ONLINE_URL, SAMCHUN_ONLINE_URL, WANGGUN_ONLINE_URL …). 새 게임은 변수만 더하면 된다."""
        out = {}
        for name, value in sorted(os.environ.items()):
            if name.endswith("_ONLINE_URL") and value.strip():
                key = name[:-len("_ONLINE_URL")].lower()
                if key.isidentifier():
                    out[key] = value.strip()
        # 나중에 더한 게임은 옛 스택 설정(Portainer 에 붙여 둔 compose)에 변수가 없을 수 있다 → 다른 게임 서버와 같은
        # 호스트의 기본 포트로 채운다 (2026-12-05: 스택에 MMYTH_ONLINE_URL 이 없어 천년의신화 접속자가 '?' 로 보였다).
        # 변수를 비워 두면(빈 값) 그 게임은 끈 것으로 본다.
        hosts = [urllib.parse.urlsplit(u).hostname for u in out.values()]
        host = next((h for h in hosts if h), None)
        if host:
            for key, tail in self.DEFAULT_ONLINE.items():
                if key not in out and f"{key.upper()}_ONLINE_URL" not in os.environ:
                    out[key] = f"http://{host}{tail}"
        return out

    DEFAULT_ONLINE = {"iop": ":6308/healthz", "mmyth": ":6113/healthz", "esl": ":6119/healthz"}

    def install_url(self, game_key: str) -> str:
        return self.rakmu_install_url if game_key == "rakmu" else ""

    RANK_GAMES = ("esl",)      # 로비 서버가 HQnet 계급표(ranks.json)를 내보내는 게임

    def rank_sources(self) -> dict:
        """게임 키 -> ranks.json 경로. <게임>_RANKS_FILE 이 있으면 그 값(빈 값 = 끔), 없으면 그 게임 matches.json 옆의 ranks.json."""
        out = {}
        sources = self.lobby_sources()
        for key in self.RANK_GAMES:
            env = f"{key.upper()}_RANKS_FILE"
            if env in os.environ:
                path = os.environ[env].strip()
            else:
                matches = (sources.get(key) or ("", ""))[0]
                path = str(Path(matches).with_name("ranks.json")) if matches else ""
            if path:
                out[key] = path
        return out

    def lobby_sources(self) -> dict:
        """게임 키 -> (파일, URL). 로비/호환 서버 전적을 동기화할 게임들."""
        out = {"rakmu": (self.rakmu_matches_file, self.rakmu_matches_url),
               "samchun": (self.samchun_matches_file, self.samchun_matches_url),
               "wanggun": (self.wanggun_matches_file, self.wanggun_matches_url),
               "iop": (self.iop_matches_file, self.iop_matches_url),
               "mmyth": (self.mmyth_matches_file, self.mmyth_matches_url),
               "esl": (self.esl_matches_file, self.esl_matches_url)}
        # 나중에 더한 게임은 옛 스택 설정(Portainer 에 붙여 둔 compose)에 변수가 없을 수 있다 → 라크무 파일과 같은 볼륨의
        # <게임>-live/data/matches.json 으로 채운다 (2026-12-06: 스택에 MMYTH_MATCHES_FILE 이 없어 천년의신화 경기가 사이트에 안 들어왔다).
        # 변수를 비워 두면(빈 값) 그 게임은 끈 것으로 본다.
        rakmu = Path(self.rakmu_matches_file) if self.rakmu_matches_file else None
        if rakmu is not None and rakmu.parent.name == "data" and rakmu.parent.parent.name.endswith("-live"):
            root = rakmu.parent.parent.parent
            for key in self.DEFAULT_MATCHES:
                file, url = out[key]
                if not file and not url and f"{key.upper()}_MATCHES_FILE" not in os.environ \
                        and f"{key.upper()}_MATCHES_URL" not in os.environ:
                    out[key] = (str(root / f"{key}-live" / "data" / "matches.json"), "")
        return out

    DEFAULT_MATCHES = ("samchun", "wanggun", "iop", "mmyth", "esl")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "arena.sqlite3"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def replay_dir(self) -> Path:
        return self.data_dir / "replays"
