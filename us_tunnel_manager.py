#!/usr/bin/env python3
"""US Alpha Radar — 포트 8788 전용 외부 HTTPS 보안 터널 매니저 (Cloudflare Quick Tunnel + 텔레그램 봇 명령어).

한국판(`news-alpha-radar`, 포트 8787)과의 완전 격리 설계:
1. 기본 대시보드 포트 `8788` 고정 (`8787` 절대 접근 금지)
2. `cloudflared` 바이너리를 `~/us-alpha-radar/data/bin/cloudflared` 전용 공간에 격리 보관하여
   한국판 `~/.local/bin/cloudflared` 실행 파일과 쓰기 경합 원천 차단
3. `--metrics 127.0.0.1:0` 명시로 로컬 메트릭 포트(`20241`) 충돌 원천 차단
4. 로컬 무응답 자가치유 시 오직 `us-alpha-dashboard.service`만 재기동
5. 미국 전용 텔레그램 봇(`TELEGRAM_BOT_TOKEN`)으로 `/link`(`대시보드`), `/report`(`성적표`), `/pw`(`비밀번호`), `/reconnect` 즉시 응답
"""

from __future__ import annotations

import argparse
import contextlib
import html
import json
import logging
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import us_market_calendar as mcal
import us_radar
import us_report_sync

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("us_alpha_tunnel")

REPO_DIR = Path(__file__).resolve().parent
DEFAULT_DASHBOARD_PORT = 8788
CLOUDFLARED_RELEASE_BASE = "https://github.com/cloudflare/cloudflared/releases/latest/download"
TRYCLOUDFLARE_URL_RE = re.compile(
    r"https://([a-z0-9][a-z0-9-]{2,})\.trycloudflare\.com\b",
    re.IGNORECASE,
)
PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"

LINK_COMMANDS = frozenset({"/link", "/url", "/dashboard", "/대시보드", "대시보드", "링크", "접속주소"})
RECONNECT_COMMANDS = frozenset({"/reconnect", "/reissue", "재연결", "새링크", "링크재발급"})
REPORT_COMMANDS = frozenset({"/report", "/stats", "리포트", "내역", "매매내역", "성적표"})
PW_COMMANDS = frozenset({"/pw", "/password", "비밀번호"})
STATUS_COMMANDS = frozenset({"/status", "상태"})


def extract_trycloudflare_url(text: str) -> str | None:
    """cloudflared 표준출력에서 발급된 trycloudflare.com URL 추출."""
    if not text:
        return None
    for match in TRYCLOUDFLARE_URL_RE.finditer(text):
        sub = match.group(1).lower()
        if sub in ("api", "www", "try"):
            continue
        return f"https://{sub}.trycloudflare.com"
    return None


def generate_strong_password(length: int = 12) -> str:
    """모바일 오타 유발 문자(0/O/1/I/l)를 제외한 12자리 보안 비밀번호 생성."""
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(max(10, length)))


def ensure_dashboard_password(env_path: Path) -> tuple[str, bool]:
    """`.env`에 `DASHBOARD_PASSWORD`가 없으면 자동 생성해 저장(0600)하고 `(비밀번호, 신규생성여부)` 반환."""
    existing = (os.getenv("DASHBOARD_PASSWORD") or us_radar.read_dotenv_value(env_path, "DASHBOARD_PASSWORD")).strip()
    if existing:
        return existing, False

    pw = generate_strong_password(12)
    lines: list[str] = []
    replaced = False
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw.strip()
            if s and not s.startswith("#") and "=" in s and s.split("=", 1)[0].strip() == "DASHBOARD_PASSWORD":
                lines.append(f"DASHBOARD_PASSWORD={pw}")
                replaced = True
            else:
                lines.append(raw)
    if not replaced:
        lines.append(f"DASHBOARD_PASSWORD={pw}")

    us_radar.atomic_write_text(env_path, "\n".join(lines) + "\n", mode=0o600)
    os.environ["DASHBOARD_PASSWORD"] = pw
    return pw, True


def resolve_dashboard_port(env_path: Path | None = None, env: Mapping[str, str] | None = None) -> int:
    """대시보드 포트 조회 — 기본 8788이며, 실수로 한국판 포트(8787)가 지정되어도 8788로 강제 보호."""
    src = env if env is not None else os.environ
    raw = str(src.get("DASHBOARD_PORT") or "").strip()
    if not raw and env_path is not None:
        raw = us_radar.read_dotenv_value(env_path, "DASHBOARD_PORT")
    try:
        port = int(raw) if raw else DEFAULT_DASHBOARD_PORT
    except ValueError:
        port = DEFAULT_DASHBOARD_PORT
    if port == 8787 or port <= 0 or port > 65535:
        logger.warning("포트 %d는 한국판(news-alpha-radar) 예약 포트이거나 유효하지 않아 8788로 보호 전환합니다.", port)
        return DEFAULT_DASHBOARD_PORT
    return port


def is_tunnel_enabled(data_dir: Path, env: Mapping[str, str] | None = None) -> bool:
    cfg = us_radar.load_runtime_config(data_dir)
    if cfg.get("tunnel_enabled") is not None:
        return bool(cfg["tunnel_enabled"])
    src = env if env is not None else os.environ
    raw = str(src.get("DASHBOARD_TUNNEL_ENABLED") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def detect_cloudflared_asset() -> str:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "cloudflared-linux-amd64"
    if machine in ("aarch64", "arm64"):
        return "cloudflared-linux-arm64"
    if machine.startswith("arm"):
        return "cloudflared-linux-arm"
    raise RuntimeError(f"지원하지 않는 CPU 아키텍처입니다: {machine}")


def _is_working_cloudflared(bin_path: Path) -> bool:
    if not bin_path.exists() or not os.access(bin_path, os.X_OK):
        return False
    try:
        res = subprocess.run(
            [str(bin_path), "--version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def ensure_isolated_cloudflared(data_dir: Path) -> Path:
    """미국판 전용 경로(`data/bin/cloudflared`)에 실행 파일을 준비 (한국판 `~/.local/bin/cloudflared` 무간섭)."""
    bin_dir = data_dir / "bin"
    target = bin_dir / "cloudflared"
    if _is_working_cloudflared(target):
        return target

    bin_dir.mkdir(parents=True, exist_ok=True)
    # 시스템이나 ~/.local/bin에 이미 검증된 바이너리가 있으면 읽기 전용으로 복사해 다운로드 생략
    for existing_cand in (
        Path(shutil.which("cloudflared") or ""),
        Path.home() / ".local" / "bin" / "cloudflared",
    ):
        if existing_cand.name == "cloudflared" and _is_working_cloudflared(existing_cand):
            tmp_copy = bin_dir / f".cloudflared.{os.getpid()}.copy"
            shutil.copy2(existing_cand, tmp_copy)
            os.chmod(tmp_copy, 0o755)
            os.replace(tmp_copy, target)
            return target

    if sys.platform != "linux":
        raise RuntimeError("cloudflared 실행 파일이 없습니다. 설치 후 다시 시도하세요.")

    asset = detect_cloudflared_asset()
    url = f"{CLOUDFLARED_RELEASE_BASE}/{asset}"
    tmp_dl = bin_dir / f".cloudflared.{os.getpid()}.tmp"
    logger.info("미국판 전용 cloudflared 다운로드 시작: %s -> %s", url, target)
    req = urllib.request.Request(url, headers={"User-Agent": us_radar.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp, tmp_dl.open("wb") as fp:
            shutil.copyfileobj(resp, fp)
        os.chmod(tmp_dl, 0o755)
        if not _is_working_cloudflared(tmp_dl):
            raise RuntimeError("다운로드된 cloudflared 실행 검증 실패")
        os.replace(tmp_dl, target)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_dl.unlink(missing_ok=True)
        raise
    return target


def build_cloudflared_command(cf_bin: Path, target_url: str, protocol: str = "http2") -> list[str]:
    """메트릭 포트 충돌을 원천 차단(`--metrics 127.0.0.1:0`)한 cloudflared 실행 인자 생성."""
    proto = protocol.strip().lower() if protocol else "http2"
    if proto not in ("http2", "quic", "auto"):
        proto = "http2"
    return [
        str(cf_bin),
        "tunnel",
        "--no-autoupdate",
        "--protocol",
        proto,
        "--metrics",
        "127.0.0.1:0",
        "--url",
        target_url,
    ]


def detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    return "127.0.0.1"


def write_tunnel_status(data_dir: Path, payload: Mapping[str, Any]) -> None:
    with contextlib.suppress(Exception):
        us_radar.atomic_write_text(
            data_dir / "tunnel_status.json",
            json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n",
        )


def read_tunnel_status(data_dir: Path, now: datetime | None = None) -> dict[str, Any]:
    path = data_dir / "tunnel_status.json"
    if not path.exists():
        return {"state": "offline", "alive": False, "url": None}
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(st, dict):
            return {"state": "offline", "alive": False, "url": None}
    except Exception:
        return {"state": "offline", "alive": False, "url": None}

    ref = mcal.now_et(now)
    hb = mcal.parse_iso_dt(st.get("heartbeat_at"), mcal.ET)
    age_sec = int((ref - hb).total_seconds()) if hb is not None else 999999
    state_val = str(st.get("state") or "offline")
    alive = state_val in ("running", "starting") and age_sec <= 90
    st["alive"] = alive
    st["heartbeat_age_sec"] = age_sec if hb is not None else None
    if not alive and state_val not in ("disabled", "stopped"):
        st["state"] = "offline"
        st["url"] = None
    return st


def probe_local_dashboard(port: int = DEFAULT_DASHBOARD_PORT, *, timeout: float = 3.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", headers={"User-Agent": us_radar.USER_AGENT})
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)) < 500
    except urllib.error.HTTPError as exc:
        return int(exc.code) in (401, 403)
    except Exception:
        return False


def format_tunnel_telegram_html(
    url: str,
    *,
    port: int = DEFAULT_DASHBOARD_PORT,
    lan_ip: str = "",
    password: str | None = None,
) -> str:
    lines = [
        "🇺🇸 <b>US Alpha Radar 웹 대시보드 접속 안내</b>",
        f"• 외부 보안링크: <a href=\"{html.escape(url, quote=True)}\">{html.escape(url)}</a>",
        f"• 내부 와이파이: <code>http://{html.escape(lan_ip or '127.0.0.1')}:{port}</code>",
    ]
    if password:
        lines.append(f"• 접속 비밀번호: <code>{html.escape(password)}</code>")
    lines.append("\n💡 <i>명령어: /link (주소), /report (성적표), /pw (암호), /reconnect (새링크)</i>")
    return "\n".join(lines)


class TelegramCommandPoller(threading.Thread):
    """미국 전용 텔레그램 봇 채팅창의 감독 명령(`/link`, `/report`, `/pw`, `/reconnect`) 응답 스레드."""

    def __init__(
        self,
        *,
        data_dir: Path,
        repo_dir: Path,
        port: int,
        stop_event: threading.Event,
        reconnect_event: threading.Event,
    ) -> None:
        super().__init__(daemon=True, name="us-tg-cmd-poller")
        self.data_dir = data_dir
        self.repo_dir = repo_dir
        self.port = port
        self.stop_event = stop_event
        self.reconnect_event = reconnect_event
        self.notifier = us_radar.TelegramNotifier(repo_dir=repo_dir)
        self._offset = 0

    def run(self) -> None:
        while not self.stop_event.is_set():
            token, allowed_chat_id = self.notifier.credentials()
            if not token or not allowed_chat_id:
                self.stop_event.wait(15.0)
                continue

            url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=20&offset={self._offset}"
            req = urllib.request.Request(url, headers={"User-Agent": us_radar.USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=26.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                for upd in payload.get("result") or []:
                    upd_id = int(upd.get("update_id") or 0)
                    if upd_id >= self._offset:
                        self._offset = upd_id + 1
                    msg = upd.get("message") or {}
                    chat_id = str((msg.get("chat") or {}).get("id") or "")
                    if chat_id != str(allowed_chat_id).strip():
                        continue
                    text = str(msg.get("text") or "").strip()
                    if text:
                        self._handle_command(text)
            except Exception:
                self.stop_event.wait(8.0)

    def _handle_command(self, raw_text: str) -> None:
        cmd = raw_text.split()[0].split("@")[0].strip().lower()
        env_path = self.repo_dir / ".env"

        if cmd in LINK_COMMANDS:
            st = read_tunnel_status(self.data_dir)
            t_url = str(st.get("url") or "")
            if t_url:
                html_msg = format_tunnel_telegram_html(t_url, port=self.port, lan_ip=detect_lan_ip())
            else:
                html_msg = f"⏳ 현재 외부 터널 연결 준비 중입니다. (로컬 포트 <code>{self.port}</code>)"
            self.notifier.send_html(html_msg, force_silent=False)
        elif cmd in PW_COMMANDS:
            pw, _ = ensure_dashboard_password(env_path)
            self.notifier.send_html(
                f"🔐 <b>US Alpha Radar 대시보드 비밀번호</b>: <code>{html.escape(pw)}</code>",
                force_silent=False,
            )
        elif cmd in RECONNECT_COMMANDS:
            self.reconnect_event.set()
            self.notifier.send_html("🔄 외부 접속 터널 재발급을 시작합니다. 잠시 후 새 링크가 도착합니다.", force_silent=False)
        elif cmd in REPORT_COMMANDS or cmd in STATUS_COMMANDS:
            bundle = us_report_sync.build_analytics_bundle(self.data_dir, self.repo_dir)
            msg = us_report_sync.format_morning_telegram_html(bundle)
            self.notifier.send_html(msg, force_silent=False)


def run_tunnel_supervisor(
    *,
    data_dir: Path,
    repo_dir: Path = REPO_DIR,
    port: int | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """포트 8788 Cloudflare 보안 터널 상시 유지 및 자가치유 루프."""
    stop_evt = stop_event or threading.Event()
    reconnect_evt = threading.Event()
    proc_box: dict[str, subprocess.Popen[str] | None] = {"proc": None}

    if stop_event is None and threading.current_thread() is threading.main_thread():
        def _sig_handler(signum: int, _frame: Any) -> None:
            logger.info("터널 종료 시그널(%d) 수신", signum)
            stop_evt.set()
            p = proc_box.get("proc")
            if p is not None and p.poll() is None:
                with contextlib.suppress(Exception):
                    p.terminate()

        signal.signal(signal.SIGTERM, _sig_handler)
        signal.signal(signal.SIGINT, _sig_handler)

    env_path = repo_dir / ".env"
    us_radar.load_dotenv_into_environ(env_path, override=False)
    eff_port = port or resolve_dashboard_port(env_path)
    pw, created_pw = ensure_dashboard_password(env_path)
    notifier = us_radar.TelegramNotifier(repo_dir=repo_dir)

    poller = TelegramCommandPoller(
        data_dir=data_dir,
        repo_dir=repo_dir,
        port=eff_port,
        stop_event=stop_evt,
        reconnect_event=reconnect_evt,
    )
    poller.start()

    target_url = f"http://127.0.0.1:{eff_port}"
    while not stop_evt.is_set():
        if not is_tunnel_enabled(data_dir):
            write_tunnel_status(
                data_dir,
                {"state": "disabled", "port": eff_port, "url": None, "heartbeat_at": mcal.now_et().isoformat()},
            )
            stop_evt.wait(15.0)
            continue

        try:
            cf_bin = ensure_isolated_cloudflared(data_dir)
        except Exception as exc:
            logger.error("cloudflared 준비 실패: %s", exc)
            write_tunnel_status(
                data_dir,
                {"state": "error", "error": str(exc)[:180], "heartbeat_at": mcal.now_et().isoformat()},
            )
            stop_evt.wait(20.0)
            continue

        proto = (os.getenv("CLOUDFLARED_PROTOCOL") or us_radar.read_dotenv_value(env_path, "CLOUDFLARED_PROTOCOL") or "http2").strip()
        cmd = build_cloudflared_command(cf_bin, target_url, protocol=proto)
        write_tunnel_status(
            data_dir,
            {"state": "starting", "port": eff_port, "url": None, "heartbeat_at": mcal.now_et().isoformat()},
        )

        url_holder: dict[str, str | None] = {"url": None}

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            proc_box["proc"] = proc
        except Exception as exc:
            logger.error("cloudflared 기동 실패: %s", exc)
            stop_evt.wait(15.0)
            continue

        def _reader(p: subprocess.Popen[str]) -> None:
            if p.stdout is None:
                return
            for line in p.stdout:
                found = extract_trycloudflare_url(line)
                if found and not url_holder["url"]:
                    url_holder["url"] = found
                    logger.info("US Alpha Radar 터널 발급 완료: %s -> %s", found, target_url)
                    write_tunnel_status(
                        data_dir,
                        {
                            "pid": p.pid,
                            "state": "running",
                            "port": eff_port,
                            "url": found,
                            "heartbeat_at": mcal.now_et().isoformat(),
                        },
                    )
                    notifier.send_html(
                        format_tunnel_telegram_html(
                            found,
                            port=eff_port,
                            lan_ip=detect_lan_ip(),
                            password=pw if created_pw else None,
                        )
                    )

        threading.Thread(target=_reader, args=(proc,), daemon=True).start()
        created_pw = False

        hb_ticks = 0
        while not stop_evt.is_set() and not reconnect_evt.is_set():
            if proc.poll() is not None:
                break
            stop_evt.wait(20.0)
            hb_ticks += 1
            cur_url = url_holder["url"]
            write_tunnel_status(
                data_dir,
                {
                    "pid": proc.pid,
                    "state": "running" if cur_url else "starting",
                    "port": eff_port,
                    "url": cur_url,
                    "heartbeat_at": mcal.now_et().isoformat(),
                },
            )
            # 로컬 대시보드(8788) 무응답 시 오직 us-alpha-dashboard.service만 자가치유 재기동!
            if hb_ticks % 3 == 0 and not probe_local_dashboard(eff_port):
                logger.warning("로컬 대시보드(:%d) 무응답 — us-alpha-dashboard.service 자동 재기동 시도", eff_port)
                with contextlib.suppress(Exception):
                    subprocess.run(
                        ["systemctl", "--user", "restart", "us-alpha-dashboard.service"],
                        timeout=8,
                        check=False,
                    )

        reconnect_evt.clear()
        if proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=5)
        if not stop_evt.is_set():
            stop_evt.wait(3.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="US Alpha Radar Port 8788 Cloudflare Tunnel Manager")
    parser.add_argument("--data-dir", default=str(REPO_DIR / "data"))
    parser.add_argument("--ensure-password", action="store_true", help="비밀번호 미설정 시 12자리 자동 생성 후 종료")
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    env_path = REPO_DIR / ".env"

    if args.ensure_password:
        pw, created = ensure_dashboard_password(env_path)
        print(json.dumps({"password_ready": True, "created": created, "length": len(pw)}))
        return 0

    run_tunnel_supervisor(data_dir=data_dir, repo_dir=REPO_DIR)
    return 0


if __name__ == "__main__":
    sys.exit(main())
