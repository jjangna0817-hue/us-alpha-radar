#!/usr/bin/env python3
"""US Alpha Radar — SEC 8-K & 미국 속보 밸류체인 알파 탐지 · 3중 무료 시세 · 24/7 데몬 엔진.

핵심 특징:
1. 외부 필수 패키지 0개 (Python 3.11+ 표준 라이브러리 전용)
2. 한국판(`news-alpha-radar`)과 100% 독립된 디렉터리·포트(`8788`)·Gemini 키·텔레그램 봇 사용
3. 태평양 표준시(`00:00 PT`) 기준 Gemini 무료 RPD 예산 관리 + 다중 모델 버킷 자동 폴백
4. 3중 무료 미국 시세 체인: `Alpaca IEX(선택)` -> `Yahoo Finance v8(query1/query2)` -> `Stooq CSV`
5. 한국 심야(`23:00~06:00 KST`) `disable_notification=true` 무음 전송 + `16:20 ET` 아침 일일 성적표 자동 발송
"""

from __future__ import annotations

import argparse
import csv
import html
import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import us_market_calendar as mcal
from us_paper_trader import UsPaperTrader
from us_sec_rss import (
    MEGA_CAP_TICKERS,
    CatalystEvent,
    Sec8KAndRssCollector,
    is_excluded_non_common_ticker,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("us_alpha_radar")

REPO_DIR = Path(__file__).resolve().parent
USER_AGENT = "Mozilla/5.0 (compatible; USAlphaRadar/1.0)"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"


def atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> None:
    """임시 파일 기록 후 원자적 교체(os.replace)로 전원 차단·동시 읽기 시 파일 깨짐 방지."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(content, encoding="utf-8")
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def append_jsonl(path: Path, record: Mapping[str, Any], *, max_lines: int = 4000) -> None:
    """JSONL 파일에 레코드 추가 및 과도한 비대화 방지를 위한 자동 로테이션."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fp:
        fp.write(line)
    try:
        if path.stat().st_size > 2_500_000:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if len(lines) > max_lines:
                kept = "\n".join(lines[-max_lines:]) + "\n"
                atomic_write_text(path, kept)
    except OSError:
        pass


def read_dotenv_value(env_path: Path, key: str) -> str:
    """특정 .env 파일에서 환경변수 값을 직접 파싱해 반환."""
    if not env_path.exists():
        return ""
    found = ""
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            if k != key:
                continue
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            found = val.strip()
    except OSError:
        return ""
    return found


def load_dotenv_into_environ(env_path: Path, *, override: bool = False) -> None:
    """표준 라이브러리만으로 .env 파일을 os.environ에 로드."""
    if not env_path.exists():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            if not k:
                continue
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if override or k not in os.environ:
                os.environ[k] = val
    except OSError:
        pass


def load_runtime_config(data_dir: Path) -> dict[str, Any]:
    """웹 대시보드에서 0초 토글로 저장한 런타임 오버라이드 설정 조회."""
    path = data_dir / "runtime_config.json"
    if not path.exists():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def save_runtime_config(data_dir: Path, updates: Mapping[str, Any]) -> dict[str, Any]:
    """웹 대시보드 설정 변경값을 runtime_config.json에 원자적으로 병합 저장."""
    cur = load_runtime_config(data_dir)
    for k, v in updates.items():
        if v is None:
            cur.pop(k, None)
        else:
            cur[k] = v
    cur["updated_at"] = mcal.now_et().isoformat()
    atomic_write_text(data_dir / "runtime_config.json", json.dumps(cur, ensure_ascii=False, indent=2) + "\n")
    return cur


def resolve_git_commit(repo_dir: Path = REPO_DIR) -> str:
    """현재 실행 중인 Git 커밋 short SHA 조회 (성적표 버전별 누적 통계 집계용)."""
    env_sha = (os.getenv("GIT_COMMIT_SHA") or "").strip()
    if env_sha:
        return env_sha[:7]
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=3,
            text=True,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


class StateStore:
    """중복 알림 방지(seen_ids, 티커 쿨다운, 섹터 일일 상한) 및 +15분 수익률 추적 상태 저장소."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.path = data_dir / "state.json"
        self.returns_path = data_dir / "post_alert_returns.json"
        self._lock = threading.Lock()

    def load(self) -> dict[str, Any]:
        default = {
            "seen_event_ids": [],
            "ticker_last_alert_at": {},
            "sector_daily_counts": {},
            "pending_15m_checks": [],
            "rpd_pt_date": "",
            "rpd_stage1_count": 0,
            "rpd_stage2_count": 0,
            "last_heartbeat_at": "",
        }
        if not self.path.exists():
            return default
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return default
            for k, v in default.items():
                raw.setdefault(k, v)
            return raw
        except Exception:
            return default

    def save(self, state: Mapping[str, Any]) -> None:
        with self._lock:
            payload = dict(state)
            seen = list(payload.get("seen_event_ids") or [])
            if len(seen) > 2500:
                payload["seen_event_ids"] = seen[-2500:]
            atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def load_post_returns(self) -> dict[str, dict[str, Any]]:
        if not self.returns_path.exists():
            return {}
        try:
            raw = json.loads(self.returns_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def record_post_return(self, alert_id: str, **fields: Any) -> None:
        with self._lock:
            cur = self.load_post_returns()
            entry = dict(cur.get(alert_id) or {})
            entry.update(fields)
            cur[alert_id] = entry
            if len(cur) > 3000:
                keys = list(cur.keys())[-2500:]
                cur = {k: cur[k] for k in keys}
            atomic_write_text(self.returns_path, json.dumps(cur, ensure_ascii=False, indent=2) + "\n")


class UsQuoteService:
    """무료 다중 소스 폴백 기반 미국 주식 실시간/일봉 시세 엔진.
    폴백 순서:
    1) Alpaca Market Data v2 IEX 무료 스냅샷 (ALPACA_API_KEY 설정 시)
    2) Yahoo Finance v8 Chart (`query1` -> `query2` 자동 호스트 전환, 10일 일봉 거래대금·시가·종가 포함)
    3) Stooq US 일봉 CSV (`https://stooq.com/q/d/l/?s={sym}.us&i=d`)
    """

    def __init__(self, env: Mapping[str, str] | None = None, *, quote_ttl_sec: float = 15.0) -> None:
        self._env = env if env is not None else os.environ
        self._quote_ttl = quote_ttl_sec
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._hist_cache: dict[str, tuple[float, dict[str, float]]] = {}
        self._lock = threading.Lock()

    def get_quote(self, ticker: str) -> dict[str, Any] | None:
        sym = (ticker or "").strip().upper()
        if not sym or is_excluded_non_common_ticker(sym):
            return None

        now_mono = time.monotonic()
        with self._lock:
            cached = self._cache.get(sym)
            if cached is not None and (now_mono - cached[0]) <= self._quote_ttl:
                return dict(cached[1])

        # Yahoo v8은 5일 평균 거래대금과 시가/전일종가를 한 번에 제공하므로 기본 조회 후 Alpaca 실시간 체결가로 보강
        quote = self._fetch_yahoo_v8(sym)
        alpaca_snap = self._fetch_alpaca_iex_snapshot(sym)
        if alpaca_snap is not None:
            if quote is None:
                quote = alpaca_snap
            else:
                if alpaca_snap.get("price", 0) > 0:
                    quote["price"] = alpaca_snap["price"]
                if alpaca_snap.get("open_price", 0) > 0:
                    quote["open_price"] = alpaca_snap["open_price"]
                quote["source"] = "alpaca_iex+yahoo"

        if quote is None:
            quote = self._fetch_stooq_quote(sym)

        if quote is not None and float(quote.get("price") or 0.0) > 0:
            with self._lock:
                self._cache[sym] = (now_mono, dict(quote))
            return quote
        return None

    def get_historical_closes(self, ticker: str) -> dict[str, float]:
        """특정 티커의 최근 거래일별 종가(`YYYY-MM-DD -> close`) 반환 (성적표 종가/익일/+3일 백필용)."""
        sym = (ticker or "").strip().upper()
        if not sym:
            return {}
        now_mono = time.monotonic()
        with self._lock:
            cached = self._hist_cache.get(sym)
            if cached is not None and (now_mono - cached[0]) <= 300.0:
                return dict(cached[1])

        closes = self._fetch_yahoo_daily_closes(sym)
        if not closes:
            closes = self._fetch_stooq_daily_closes(sym)

        if closes:
            with self._lock:
                self._hist_cache[sym] = (now_mono, dict(closes))
        return closes

    def _fetch_alpaca_iex_snapshot(self, sym: str) -> dict[str, Any] | None:
        key = str(self._env.get("ALPACA_API_KEY") or "").strip()
        sec = str(self._env.get("ALPACA_SECRET_KEY") or "").strip()
        if not key or not sec:
            return None
        url = f"https://data.alpaca.markets/v2/stocks/{urllib.parse.quote(sym)}/snapshot?feed=iex"
        req = urllib.request.Request(
            url,
            headers={
                "APCA-API-KEY-ID": key,
                "APCA-API-SECRET-KEY": sec,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=6.0) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            latest_px = float((data.get("latestTrade") or {}).get("p") or 0.0)
            daily = data.get("dailyBar") or {}
            prev = data.get("prevDailyBar") or {}
            open_px = float(daily.get("o") or 0.0)
            prev_c = float(prev.get("c") or 0.0)
            px = latest_px or float(daily.get("c") or 0.0) or prev_c
            if px <= 0:
                return None
            dvol = max(float(daily.get("v") or 0.0) * px, float(prev.get("v") or 0.0) * (prev_c or px))
            return {
                "ticker": sym,
                "price": px,
                "open_price": open_px,
                "prev_close": prev_c,
                "market_cap_usd": 0.0,
                "avg_dollar_vol_usd": dvol,
                "earnings_imminent": False,
                "source": "alpaca_iex",
            }
        except Exception:
            return None

    def _fetch_yahoo_v8(self, sym: str) -> dict[str, Any] | None:
        y_sym = sym.replace(".", "-")
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            url = f"https://{host}/v8/finance/chart/{urllib.parse.quote(y_sym)}?range=10d&interval=1d"
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                res_list = ((payload.get("chart") or {}).get("result")) or []
                if not res_list:
                    continue
                res = res_list[0]
                meta = res.get("meta") or {}
                quotes = (((res.get("indicators") or {}).get("quote")) or [{}])[0]
                closes = [c for c in (quotes.get("close") or []) if c is not None and float(c) > 0]
                opens = [o for o in (quotes.get("open") or []) if o is not None and float(o) > 0]
                vols = [v for v in (quotes.get("volume") or []) if v is not None and float(v) >= 0]

                price = float(meta.get("regularMarketPrice") or (closes[-1] if closes else 0.0) or 0.0)
                if price <= 0:
                    continue
                prev_close = float(
                    meta.get("chartPreviousClose")
                    or meta.get("previousClose")
                    or (closes[-2] if len(closes) >= 2 else price)
                )
                open_px = float(meta.get("regularMarketOpen") or (opens[-1] if opens else 0.0) or 0.0)

                # 최근 최대 5거래일 평균 거래대금(USD) 계산
                dvols: list[float] = []
                pair_count = min(len(closes), len(vols))
                for i in range(max(0, pair_count - 5), pair_count):
                    c_val = float(closes[i])
                    v_val = float(vols[i])
                    if c_val > 0 and v_val > 0:
                        dvols.append(c_val * v_val)
                reg_vol = float(meta.get("regularMarketVolume") or 0.0)
                if reg_vol > 0:
                    dvols.append(price * reg_vol)
                avg_dvol = (sum(dvols) / len(dvols)) if dvols else 0.0

                # 일봉 종가 캐시 동시 적재
                ts_list = res.get("timestamp") or []
                raw_closes = quotes.get("close") or []
                hist_map: dict[str, float] = {}
                for ts_val, c_raw in zip(ts_list, raw_closes):
                    if ts_val and c_raw is not None and float(c_raw) > 0:
                        dt_et = datetime.fromtimestamp(int(ts_val), tz=mcal.ET)
                        hist_map[dt_et.date().isoformat()] = round(float(c_raw), 4)
                if hist_map:
                    with self._lock:
                        self._hist_cache[sym] = (time.monotonic(), hist_map)

                return {
                    "ticker": sym,
                    "price": round(price, 4),
                    "open_price": round(open_px, 4),
                    "prev_close": round(prev_close, 4),
                    "market_cap_usd": float(meta.get("marketCap") or 0.0),
                    "avg_dollar_vol_usd": round(avg_dvol, 2),
                    "earnings_imminent": False,
                    "source": host.split(".")[0],
                }
            except Exception:
                continue
        return None

    def _fetch_yahoo_daily_closes(self, sym: str) -> dict[str, float]:
        y_sym = sym.replace(".", "-")
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            url = f"https://{host}/v8/finance/chart/{urllib.parse.quote(y_sym)}?range=1mo&interval=1d"
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=8.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                res_list = ((payload.get("chart") or {}).get("result")) or []
                if not res_list:
                    continue
                res = res_list[0]
                ts_list = res.get("timestamp") or []
                closes = ((((res.get("indicators") or {}).get("quote")) or [{}])[0]).get("close") or []
                out: dict[str, float] = {}
                for ts_val, c_raw in zip(ts_list, closes):
                    if ts_val and c_raw is not None and float(c_raw) > 0:
                        d_iso = datetime.fromtimestamp(int(ts_val), tz=mcal.ET).date().isoformat()
                        out[d_iso] = round(float(c_raw), 4)
                if out:
                    return out
            except Exception:
                continue
        return {}

    def _fetch_stooq_daily_closes(self, sym: str) -> dict[str, float]:
        s_sym = sym.lower().replace(".", "-") + ".us"
        url = f"https://stooq.com/q/d/l/?s={urllib.parse.quote(s_sym)}&i=d"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                csv_text = resp.read(120_000).decode("utf-8", errors="replace")
            reader = csv.DictReader(io.StringIO(csv_text))
            out: dict[str, float] = {}
            rows = list(reader)[-25:]
            for r in rows:
                d_str = (r.get("Date") or "").strip()
                c_str = (r.get("Close") or "").strip()
                if d_str and c_str:
                    c_val = float(c_str)
                    if c_val > 0:
                        out[d_str] = round(c_val, 4)
            return out
        except Exception:
            return {}

    def _fetch_stooq_quote(self, sym: str) -> dict[str, Any] | None:
        s_sym = sym.lower().replace(".", "-") + ".us"
        url = f"https://stooq.com/q/d/l/?s={urllib.parse.quote(s_sym)}&i=d"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                csv_text = resp.read(120_000).decode("utf-8", errors="replace")
            rows = list(csv.DictReader(io.StringIO(csv_text)))
            if not rows:
                return None
            recent = rows[-5:]
            last = recent[-1]
            price = float(last.get("Close") or 0.0)
            if price <= 0:
                return None
            open_px = float(last.get("Open") or price)
            prev_c = float(recent[-2].get("Close") or price) if len(recent) >= 2 else price
            dvols = [
                float(r.get("Close") or 0.0) * float(r.get("Volume") or 0.0)
                for r in recent
                if float(r.get("Close") or 0.0) > 0 and float(r.get("Volume") or 0.0) > 0
            ]
            return {
                "ticker": sym,
                "price": round(price, 4),
                "open_price": round(open_px, 4),
                "prev_close": round(prev_c, 4),
                "market_cap_usd": 0.0,
                "avg_dollar_vol_usd": round(sum(dvols) / len(dvols), 2) if dvols else 0.0,
                "earnings_imminent": False,
                "source": "stooq",
            }
        except Exception:
            return None


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Gemini 응답 문자열에서 JSON 블록만 안전하게 파싱."""
    if not raw_text:
        return None
    s = raw_text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            return None
    return None


class UsGeminiAnalyzer:
    """미국판 전용 Gemini 2단계 밸류체인·공시 알파 추론기 (별도 GCP 프로젝트 키 + PT 자정 RPD 가드)."""

    def __init__(self, state_store: StateStore, env: Mapping[str, str] | None = None) -> None:
        self.state_store = state_store
        self._env = env if env is not None else os.environ

    def _api_key(self) -> str:
        return str(self._env.get("GEMINI_API_KEY") or "").strip()

    def is_configured(self) -> bool:
        return bool(self._api_key())

    def _models(self, env_key: str, default_csv: str) -> list[str]:
        raw = str(self._env.get(env_key) or default_csv)
        return [m.strip() for m in raw.split(",") if m.strip()]

    def _check_and_bump_rpd(self, stage: int, *, now: datetime | None = None) -> bool:
        st = self.state_store.load()
        pt_today = mcal.now_pt(now).date().isoformat()
        if st.get("rpd_pt_date") != pt_today:
            st["rpd_pt_date"] = pt_today
            st["rpd_stage1_count"] = 0
            st["rpd_stage2_count"] = 0
        limit = int(float(self._env.get("STAGE1_DAILY_RPD_LIMIT") or 450))
        if stage == 1 and int(st.get("rpd_stage1_count") or 0) >= limit:
            return False
        key = "rpd_stage1_count" if stage == 1 else "rpd_stage2_count"
        st[key] = int(st.get(key) or 0) + 1
        self.state_store.save(st)
        return True

    def _call_gemini_json(self, models: list[str], prompt: str, *, temperature: float = 0.15) -> dict[str, Any] | None:
        api_key = self._api_key()
        if not api_key:
            return None
        timeout_sec = float(self._env.get("GEMINI_TIMEOUT_SEC") or 25.0)
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
            },
        }
        body_bytes = json.dumps(payload).encode("utf-8")

        for model in models:
            url = f"{GEMINI_API_BASE}/{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
            req = urllib.request.Request(
                url,
                data=body_bytes,
                headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                cands = data.get("candidates") or []
                if not cands:
                    continue
                parts = ((cands[0].get("content") or {}).get("parts")) or []
                text_out = "".join(str(p.get("text") or "") for p in parts)
                parsed = _extract_json_object(text_out)
                if parsed is not None:
                    parsed["_model_used"] = model
                    return parsed
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 503, 404):
                    logger.info("Gemini 모델 폴백 전환 (%s -> HTTP %d)", model, exc.code)
                    continue
                logger.warning("Gemini API 오류 (%s): HTTP %d", model, exc.code)
                break
            except Exception as exc:
                logger.warning("Gemini 호출 예외 (%s): %s", model, exc)
                continue
        return None

    def analyze_event(self, ev: CatalystEvent, *, now: datetime | None = None) -> dict[str, Any] | None:
        """1단계 고속 노이즈 필터링 -> 통과 시 2단계 밸류체인(2nd_core) / 직접 8-K(direct_8k) 구조화 추론."""
        if not self.is_configured():
            return None
        if not self._check_and_bump_rpd(1, now=now):
            logger.warning("Gemini Stage-1 일일 RPD 보호 한도 도달 — 다음 PT 자정 초기화까지 스킵")
            return None

        screen_models = self._models(
            "GEMINI_SCREEN_MODELS", "gemini-2.5-flash-lite,gemini-2.5-flash,gemini-2.0-flash"
        )
        screen_prompt = (
            "You are a quantitative US equities event-driven filter.\n"
            "Decide whether this SEC Form 8-K or US news item contains a genuine, material bullish corporate/industry "
            "catalyst (major contract win, hyperscaler CAPEX surge, FDA approval, beat-and-raise earnings, large buyback, "
            "supply-chain bottleneck, defense award).\n"
            "Reject routine commentary, lawsuits, stock offerings/dilution, conference attendance, or vague opinion pieces.\n"
            f"Source: {ev.source_name} ({ev.source_type})\n"
            f"Primary Ticker: {ev.primary_ticker or 'N/A'} | MegaCap Source: {ev.is_megacap_catalyst}\n"
            f"Title: {ev.title}\n"
            f"Snippet: {ev.summary[:1800]}\n\n"
            'Respond strictly in JSON: {"pass": true/false, "prelim_score": 0.0-10.0, "reason": "short reason"}'
        )
        s1 = self._call_gemini_json(screen_models, screen_prompt, temperature=0.1)
        if not s1 or not bool(s1.get("pass")) or float(s1.get("prelim_score") or 0.0) < 7.0:
            return None

        self._check_and_bump_rpd(2, now=now)
        deep_models = self._models(
            "GEMINI_DEEP_MODELS", "gemini-2.5-flash,gemini-2.5-flash-lite,gemini-2.0-flash"
        )
        deep_prompt = (
            "You are a US equities PEAD & 2nd-Order Supply-Chain Alpha Analyst.\n"
            "Rules:\n"
            "1. NEVER recommend mega-cap stocks (market cap > $50B such as NVDA, AAPL, MSFT, AMZN, META, GOOGL, TSLA, AVGO, LLY, AMD) as buy candidates.\n"
            "2. Track A ('2nd_core'): If the catalyst comes from a mega-cap, government policy, or industry shock, identify 1 to 3 US-listed (NYSE/NASDAQ) small/mid-cap ($300M to $15B market cap, share price >= $5) suppliers or direct revenue beneficiaries.\n"
            "   - Mark role='core' ONLY if the company has a direct, verifiable supply/revenue link to the catalyst (direct_revenue_link=true).\n"
            "   - Mark role='diffusion' if it is merely a thematic/sympathy peer.\n"
            "3. Track B ('direct_8k'): ONLY if the event is an official Form 8-K (or hard earnings/FDA/contract release) by a $300M-$15B company itself AND is non-dilutive, you may include that company with track='direct_8k', role='core', direct_revenue_link=true.\n"
            "4. Provide Korean explanation fields (`headline_ko`, `thesis_ko`) concisely for a Korean supervisor.\n\n"
            f"Event Source: {ev.source_name} ({ev.source_type})\n"
            f"Primary Ticker: {ev.primary_ticker or 'N/A'} | 8-K Items: {', '.join(ev.items_8k) or 'N/A'}\n"
            f"Title: {ev.title}\n"
            f"Content: {ev.summary[:2500]}\n\n"
            "Return strictly valid JSON matching this schema:\n"
            "{\n"
            '  "catalyst_score": 8.4,\n'
            '  "sector": "AI Optical Interconnect",\n'
            '  "headline_ko": "한글 핵심 촉매 1줄 요약",\n'
            '  "candidates": [\n'
            "    {\n"
            '      "ticker": "LITE",\n'
            '      "track": "2nd_core",\n'
            '      "role": "core",\n'
            '      "direct_revenue_link": true,\n'
            '      "thesis_ko": "구체적 매출/공급망 직결 근거 1~2문장"\n'
            "    }\n"
            "  ]\n"
            "}"
        )
        return self._call_gemini_json(deep_models, deep_prompt, temperature=0.15)


class TelegramNotifier:
    """미국 전용 텔레그램 봇 발송기 — 한국 심야(`23:00~06:00 KST`) 자동 무음(`disable_notification`) 지원."""

    def __init__(self, env: Mapping[str, str] | None = None, repo_dir: Path = REPO_DIR) -> None:
        self._env = env if env is not None else os.environ
        self._repo_dir = repo_dir

    def credentials(self) -> tuple[str, str]:
        env_file = self._repo_dir / ".env"
        token = (str(self._env.get("TELEGRAM_BOT_TOKEN") or "") or read_dotenv_value(env_file, "TELEGRAM_BOT_TOKEN")).strip()
        chat_id = (str(self._env.get("TELEGRAM_CHAT_ID") or "") or read_dotenv_value(env_file, "TELEGRAM_CHAT_ID")).strip()
        return token, chat_id

    def is_configured(self) -> bool:
        t, c = self.credentials()
        return bool(t and c)

    def should_send_silently(self, *, now: datetime | None = None, is_morning_report: bool = False) -> bool:
        if is_morning_report:
            raw_mr = str(self._env.get("MORNING_REPORT_SILENT") or "false").strip().lower()
            return raw_mr in ("1", "true", "yes", "on")
        enabled_raw = str(self._env.get("TELEGRAM_SILENT_ENABLED") or "true").strip().lower()
        silent_enabled = enabled_raw not in ("0", "false", "no", "off")
        window = str(self._env.get("TELEGRAM_SILENT_HOURS") or "23:00-06:00").strip()
        return mcal.is_kst_silent_window(now, silent_enabled=silent_enabled, window_spec=window)

    def send_html(
        self,
        html_text: str,
        *,
        now: datetime | None = None,
        is_morning_report: bool = False,
        force_silent: bool | None = None,
    ) -> bool:
        token, chat_id = self.credentials()
        if not token or not chat_id:
            return False
        silent = force_silent if force_silent is not None else self.should_send_silently(now=now, is_morning_report=is_morning_report)
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": html_text[:4050],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": bool(silent),
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=12.0) as resp:
                return int(getattr(resp, "status", 200)) < 300
        except Exception as exc:
            logger.warning("텔레그램 메시지 발송 실패: %s", exc)
            return False


def format_alert_telegram_html(
    ev: CatalystEvent,
    analysis: Mapping[str, Any],
    audit_rows: list[dict[str, Any]],
) -> str:
    """실시간 촉매 및 워치리스트 편입 결과를 깔끔한 한글 HTML 카드로 포맷팅."""
    score = float(analysis.get("catalyst_score") or 0.0)
    sector = html.escape(str(analysis.get("sector") or "US Equity"))
    headline_ko = html.escape(str(analysis.get("headline_ko") or ev.title))
    src_badge = "📄 SEC 8-K" if ev.source_type == "sec_8k" else f"📰 {html.escape(ev.source_name)}"

    lines = [
        f"🇺🇸 <b>US Alpha Radar</b> | {src_badge} | <b>{score:.1f}점</b>",
        f"• <b>섹터</b>: {sector}",
        f"• <b>촉매</b>: {headline_ko}",
        "",
    ]
    cand_map = {
        str(c.get("ticker") or "").upper(): c
        for c in (analysis.get("candidates") or [])
        if isinstance(c, dict)
    }
    for row in audit_rows:
        tkr = html.escape(str(row.get("ticker") or ""))
        px = float(row.get("ref_price") or 0.0)
        track = "2차 핵심" if row.get("track") == "2nd_core" else "직접 8-K"
        decision = row.get("decision")
        reason = str(row.get("skip_reason_hint") or "")
        thesis = html.escape(str((cand_map.get(tkr) or {}).get("thesis_ko") or ""))
        status_txt = "👀 확인매수 감시 등록" if decision == "watchlisted" else f"⏭ 스킵({html.escape(reason)})"
        lines.append(f"▸ <b>${tkr}</b> (<code>${px:.2f}</code> · {track}) — {status_txt}")
        if thesis:
            lines.append(f"  └ {thesis}")
    if ev.url:
        lines.append(f"\n🔗 <a href=\"{html.escape(ev.url, quote=True)}\">원문 공시/기사 보기</a>")
    return "\n".join(lines)


class UsAlphaRadarEngine:
    """수집 -> AI 밸류체인 추론 -> 확인 매수 워치리스트 -> 포지션 관리 -> 아침 성적표 통합 오케스트레이터."""

    def __init__(self, data_dir: Path, repo_dir: Path = REPO_DIR, env: Mapping[str, str] | None = None) -> None:
        self.data_dir = data_dir
        self.repo_dir = repo_dir
        self.env = env if env is not None else os.environ
        self.state_store = StateStore(data_dir)
        sec_email = (
            str(self.env.get("SEC_USER_AGENT_EMAIL") or "")
            or read_dotenv_value(repo_dir / ".env", "SEC_USER_AGENT_EMAIL")
        ).strip()
        self.collector = Sec8KAndRssCollector(data_dir, contact_email=sec_email)
        self.quotes = UsQuoteService(self.env)
        self.analyzer = UsGeminiAnalyzer(self.state_store, self.env)
        self.notifier = TelegramNotifier(self.env, repo_dir=repo_dir)
        self.trader = UsPaperTrader(
            data_dir,
            runtime_cfg_loader=lambda: load_runtime_config(self.data_dir),
            env=self.env,
        )

    def run_collection_cycle(self, *, now: datetime | None = None) -> dict[str, Any]:
        """단일 수집·분석·워치리스트 적재 사이클 실행 및 funnel trace 기록."""
        ref = mcal.now_et(now)
        git_sha = resolve_git_commit(self.repo_dir)
        st = self.state_store.load()
        seen_set = set(st.get("seen_event_ids") or [])

        fresh_events, poll_stats = self.collector.poll_all(seen_ids=seen_set)
        alerts_sent = 0
        candidates_evaluated = 0
        watchlisted_count = 0
        skip_reasons: dict[str, int] = {}

        dedup_hours = float(self.env.get("STOCK_DEDUP_HOURS") or 24.0)
        max_per_sector = int(float(self.env.get("MAX_DAILY_PER_SECTOR") or 2))
        et_today = ref.date().isoformat()
        sector_counts: dict[str, int] = dict((st.get("sector_daily_counts") or {}).get(et_today) or {})
        ticker_last: dict[str, str] = dict(st.get("ticker_last_alert_at") or {})
        pending_15m: list[dict[str, Any]] = list(st.get("pending_15m_checks") or [])

        for ev in fresh_events:
            seen_set.add(ev.event_id)
            analysis = self.analyzer.analyze_event(ev, now=ref)
            if not analysis:
                continue

            sector = str(analysis.get("sector") or "US-General").strip()
            if max_per_sector > 0 and sector_counts.get(sector, 0) >= max_per_sector:
                skip_reasons["sector_daily_cap"] = skip_reasons.get("sector_daily_cap", 0) + 1
                continue

            score = float(analysis.get("catalyst_score") or 0.0)
            raw_cands = analysis.get("candidates") or []
            prepared_cands: list[dict[str, Any]] = []

            for rc in raw_cands[:3]:
                if not isinstance(rc, dict):
                    continue
                tkr = str(rc.get("ticker") or "").strip().upper()
                if not tkr or is_excluded_non_common_ticker(tkr):
                    continue
                if tkr in MEGA_CAP_TICKERS:
                    skip_reasons["megacap_direct_excluded"] = skip_reasons.get("megacap_direct_excluded", 0) + 1
                    continue

                if dedup_hours > 0 and tkr in ticker_last:
                    last_dt = mcal.parse_iso_dt(ticker_last[tkr], mcal.ET)
                    if last_dt is not None and (ref - last_dt).total_seconds() < dedup_hours * 3600:
                        skip_reasons["ticker_dedup_cooldown"] = skip_reasons.get("ticker_dedup_cooldown", 0) + 1
                        continue

                alert_id = f"{ev.event_id}_{tkr}"
                prepared_cands.append(
                    {
                        "alert_id": alert_id,
                        "ticker": tkr,
                        "sector": sector,
                        "track": str(rc.get("track") or ("direct_8k" if tkr == ev.primary_ticker and ev.source_type == "sec_8k" else "2nd_core")),
                        "role": str(rc.get("role") or "core"),
                        "direct_revenue_link": bool(rc.get("direct_revenue_link", True)),
                        "catalyst_score": score,
                        "catalyst_title": str(analysis.get("headline_ko") or ev.title),
                        "thesis_ko": str(rc.get("thesis_ko") or ""),
                    }
                )

            if not prepared_cands:
                continue

            audit_rows = self.trader.enqueue_candidates(
                prepared_cands,
                self.quotes.get_quote,
                now=ref,
                git_commit=git_sha,
            )
            candidates_evaluated += len(audit_rows)
            for r in audit_rows:
                tkr = str(r.get("ticker") or "")
                ticker_last[tkr] = ref.isoformat()
                if r.get("decision") == "watchlisted":
                    watchlisted_count += 1
                else:
                    rs = str(r.get("skip_reason_hint") or "skipped")
                    skip_reasons[rs] = skip_reasons.get(rs, 0) + 1
                if float(r.get("ref_price") or 0.0) > 0:
                    pending_15m.append(
                        {
                            "alert_id": r["alert_id"],
                            "ticker": tkr,
                            "ref_price": float(r["ref_price"]),
                            "due_at": (ref + timedelta(minutes=15)).isoformat(),
                        }
                    )

            if audit_rows:
                sector_counts[sector] = sector_counts.get(sector, 0) + 1
                msg_html = format_alert_telegram_html(ev, analysis, audit_rows)
                if self.notifier.send_html(msg_html, now=ref):
                    alerts_sent += 1
                append_jsonl(
                    self.data_dir / "alerts_history.jsonl",
                    {
                        "ts": ref.isoformat(),
                        "et_date": et_today,
                        "event_id": ev.event_id,
                        "source_type": ev.source_type,
                        "source_name": ev.source_name,
                        "title": ev.title,
                        "headline_ko": analysis.get("headline_ko", ""),
                        "catalyst_score": score,
                        "sector": sector,
                        "candidates": audit_rows,
                        "git_commit": git_sha,
                    },
                )

        st["seen_event_ids"] = list(seen_set)
        st["ticker_last_alert_at"] = ticker_last
        st["sector_daily_counts"] = {et_today: sector_counts}
        st["pending_15m_checks"] = pending_15m[-300:]
        st["last_heartbeat_at"] = ref.isoformat()
        self.state_store.save(st)

        trace_rec = {
            "ts": ref.isoformat(),
            "et_date": et_today,
            "git_commit": git_sha,
            **poll_stats,
            "candidates_evaluated": candidates_evaluated,
            "watchlisted_count": watchlisted_count,
            "alerts_sent": alerts_sent,
            "skip_reasons": skip_reasons,
        }
        append_jsonl(self.data_dir / "trace.jsonl", trace_rec)
        return trace_rec

    def process_intraday_ticks_and_15m(self, *, now: datetime | None = None) -> dict[str, Any]:
        """20초 주기로 확인 매수 체결·포지션 청산 및 +15분 사후 수익률 스냅샷을 처리."""
        ref = mcal.now_et(now)
        git_sha = resolve_git_commit(self.repo_dir)
        tick_events = self.trader.step_market_tick(self.quotes.get_quote, now=ref, git_commit=git_sha)

        for entry in tick_events.get("entries") or []:
            msg = (
                f"✅ <b>[모의매수 체결] ${html.escape(entry['ticker'])}</b> ({entry['shares']}주)\n"
                f"• 체결단가: <code>${entry['entry_price']:.2f}</code> (총 <code>${entry['cost_basis_usd']:.2f}</code>)\n"
                f"• 트랙: {html.escape(str(entry.get('track')))} | 시가 <code>${entry['open_price_at_entry']:.2f}</code> 위 양전환 확인"
            )
            self.notifier.send_html(msg, now=ref)

        for ex in tick_events.get("exits") or []:
            sign = "+" if ex["pnl_usd"] >= 0 else ""
            msg = (
                f"🔔 <b>[포지션 청산] ${html.escape(ex['ticker'])}</b> ({html.escape(ex['exit_reason'])})\n"
                f"• 실현손익: <b>{sign}${ex['pnl_usd']:.2f} ({sign}{ex['ret_pct']:.2f}%)</b> | 최고점 <code>+{ex['peak_ret_pct']:.2f}%</code>\n"
                f"• 보유일수: {ex['trading_days_held']}거래일 | 규제비용 <code>${ex['reg_fee_usd']:.2f}</code>"
            )
            self.notifier.send_html(msg, now=ref)

        # +15분 사후 가격 측정
        st = self.state_store.load()
        pending = st.get("pending_15m_checks") or []
        remaining: list[dict[str, Any]] = []
        changed = False
        for chk in pending:
            due = mcal.parse_iso_dt(str(chk.get("due_at") or ""), mcal.ET)
            if due is not None and ref >= due:
                changed = True
                q = self.quotes.get_quote(str(chk.get("ticker") or ""))
                ref_px = float(chk.get("ref_price") or 0.0)
                if q and ref_px > 0 and float(q.get("price") or 0.0) > 0:
                    ret_15m = round(((float(q["price"]) / ref_px) - 1.0) * 100.0, 3)
                    self.state_store.record_post_return(str(chk["alert_id"]), ret_15m=ret_15m)
            else:
                remaining.append(chk)
        if changed:
            st["pending_15m_checks"] = remaining
            self.state_store.save(st)

        return tick_events


def run_daemon(data_dir: Path, repo_dir: Path = REPO_DIR) -> None:
    """24/7 상시 데몬 루프: 시간대별 적응형 수집 + 장중 20초 워치리스트/청산 감시 + 16:20 ET 아침 성적표 발송."""
    import us_report_sync

    stop_evt = threading.Event()

    def _handle_sig(signum: int, _frame: Any) -> None:
        logger.info("종료 시그널(%d) 수신 — US Alpha Radar 데몬을 안전하게 종료합니다.", signum)
        stop_evt.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

    load_dotenv_into_environ(repo_dir / ".env", override=False)
    engine = UsAlphaRadarEngine(data_dir=data_dir, repo_dir=repo_dir)
    logger.info("US Alpha Radar 데몬 시작 (data_dir=%s, commit=%s)", data_dir, resolve_git_commit(repo_dir))

    next_collect_mono = 0.0
    while not stop_evt.is_set():
        now_dt = mcal.now_et()
        tcfg = engine.trader.get_config()
        sched = mcal.get_session_schedule(
            now_dt,
            open_entry_hhmm=tcfg["open_entry_et"],
            entry_cutoff_hhmm=tcfg["entry_cutoff_et"],
            eod_exit_hhmm=tcfg["eod_exit_et"],
            daily_report_hhmm=str(os.getenv("DAILY_REPORT_TIME_ET") or "16:20"),
        )

        now_mono = time.monotonic()
        if now_mono >= next_collect_mono:
            try:
                engine.run_collection_cycle(now=now_dt)
            except Exception as exc:
                logger.exception("수집/분석 사이클 예외: %s", exc)

            if sched.phase == "regular":
                interval = float(os.getenv("DAEMON_INTERVAL_MARKET_SEC") or 60.0)
            elif sched.phase in ("premarket", "afterhours"):
                interval = float(os.getenv("DAEMON_INTERVAL_EXTENDED_SEC") or 150.0)
            else:
                interval = float(os.getenv("DAEMON_INTERVAL_OFFHOURS_SEC") or 360.0)
            next_collect_mono = time.monotonic() + max(30.0, interval)

        if sched.is_trading_day and sched.phase == "regular":
            try:
                engine.process_intraday_ticks_and_15m(now=now_dt)
            except Exception as exc:
                logger.exception("장중 워치리스트/포지션 틱 처리 예외: %s", exc)

        # 정규장 마감 후 16:20 ET(조기폐장일 13:20 ET) 일일 성적표 자동 생성·GitHub 백업·아침 텔레그램 전송
        try:
            us_report_sync.maybe_run_daily_report_and_sync(
                data_dir=data_dir,
                repo_dir=repo_dir,
                quote_service=engine.quotes,
                notifier=engine.notifier,
                now=now_dt,
            )
        except Exception as exc:
            logger.warning("일일 성적표 자동 동기화 점검 중 예외: %s", exc)

        stop_evt.wait(20.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="US Alpha Radar — SEC 8-K & US Catalyst Paper Auto-Trader")
    parser.add_argument("--daemon", action="store_true", help="24/7 상시 데몬 모드로 실행")
    parser.add_argument("--once", action="store_true", help="1회 수집·분석 사이클만 실행 후 종료")
    parser.add_argument("--data-dir", default=str(REPO_DIR / "data"), help="런타임 데이터 저장 경로")
    args = parser.parse_args(argv)

    load_dotenv_into_environ(REPO_DIR / ".env", override=False)
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    if args.daemon or not args.once:
        run_daemon(data_dir=data_dir, repo_dir=REPO_DIR)
        return 0

    engine = UsAlphaRadarEngine(data_dir=data_dir, repo_dir=REPO_DIR)
    res = engine.run_collection_cycle()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
