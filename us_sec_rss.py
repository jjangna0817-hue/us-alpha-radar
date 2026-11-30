#!/usr/bin/env python3
"""US Alpha Radar — SEC EDGAR Form 8-K 공식 공시 & 미국 주요 속보 RSS 수집·정제 모듈.

설계 원칙:
1. 외부 패키지 0개 (Python 3.11+ 표준 라이브러리 `urllib`, `xml.etree.ElementTree`, `html` 전용)
2. SEC EDGAR Fair Access 정책 철저 준수:
   - `User-Agent: USAlphaRadar/1.0 (<contact_email>)` 헤더 필수 지정
   - 스레드 안전 레이트리미터 기본 `0.26s` 간격(`<= 3.8 req/sec`, SEC 제한 `10 req/sec` 대비 충분한 마진)
3. Gemini RPD 낭비 및 환각(Hallucination) 원천 차단:
   - 단순 임원 선임/주총 결과(`5.02`, `5.07`)만 있는 노이즈 `8-K` 사전 제거
   - `8-K` 본문 앞부분 핵심 `Item` 텍스트(`<= 2,800자`) 추출 후 유상증자·전환사채·상장폐지 경고 등 희석성/악재 공시를 하드 필터로 즉시 배제
4. 미국 주요 뉴스·보도자료 RSS(GlobeNewswire, CNBC, MarketWatch, Nasdaq, Yahoo Finance) 중복 제거 및 헤드라인 클러스터링
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET_XML
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

import us_market_calendar as mcal

logger = logging.getLogger("us_alpha_sec_rss")

SEC_TICKERS_EXCHANGE_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_CURRENT_8K_ATOM_URL = (
    "https://www.sec.gov/cgi-bin/browse-edgar"
    "?action=getcurrent&CIK=&type=8-K&company=&dateb=&owner=include&start=0&count=40&output=atom"
)

# 핵심 알파 촉매가 발생하는 Form 8-K Item 코드
TARGET_8K_ITEMS = frozenset({"1.01", "2.02", "7.01", "8.01"})

# 메가캡 촉매 원천 리스트 (직접 매수 100% 제외, 2차 공급망/경쟁 반사이익 추론용 Catalyst Source로만 활용)
MEGA_CAP_TICKERS = frozenset(
    {
        "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "TSLA", "AVGO", "BRK.B",
        "BRK-B", "LLY", "WMT", "JPM", "V", "XOM", "MA", "ORCL", "UNH", "COST", "NFLX",
        "HD", "PG", "JNJ", "BAC", "ABBV", "CRM", "AMD", "KO", "CVX", "MRK", "CSCO",
        "TMUS", "WFC", "NOW", "IBM", "PEP", "MCD", "AXP", "ISRG", "DIS", "GE", "INTU",
        "QCOM", "CAT", "TXN", "VZ", "AMGN", "UBER", "BKNG", "GS", "ADBE", "PFE", "BA",
        "PLTR", "PANW", "ANET", "LRCX", "AMAT", "MU", "KLAC", "INTC",
    }
)

ALLOWED_US_EXCHANGES = frozenset(
    {"NYSE", "NASDAQ", "NASD", "NYSE AMERICAN", "AMEX", "BATS", "CBOE"}
)

DEFAULT_US_RSS_FEEDS: tuple[tuple[str, str], ...] = (
    ("GlobeNewswire-Public", "https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20News%20about%20Public%20Companies"),
    ("CNBC-TopNews", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114"),
    ("CNBC-Earnings", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839135"),
    ("MarketWatch-Top", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("MarketWatch-Pulse", "https://feeds.content.dowjones.io/public/rss/mw_marketpulse"),
    ("Nasdaq-Stocks", "https://www.nasdaq.com/feed/rssoutbound?category=Stocks"),
    ("YahooFinance-US", "https://finance.yahoo.com/news/rssindex"),
)

# 유상증자·희석·부실 악재 하드 차단 정규식 (중소형주 8-K 롱 진입 시 치명적 손실 유발 요인)
_TOXIC_8K_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "dilutive_offering",
        re.compile(
            r"\b("
            r"at-the-market\s+(?:equity\s+)?offering"
            r"|equity\s+distribution\s+agreement"
            r"|controlled\s+equity\s+offering"
            r"|underwritten\s+public\s+offering"
            r"|registered\s+direct\s+offering"
            r"|private\s+placement\s+of\s+(?:common|preferred|warrants)"
            r"|convertible\s+senior\s+notes\s+offering"
            r"|pricing\s+of\s+(?:its\s+)?(?:public|upsized)\s+offering"
            r"|standby\s+equity\s+purchase\s+agreement"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "delisting_or_distress",
        re.compile(
            r"\b("
            r"substantial\s+doubt\s+about\s+its\s+ability\s+to\s+continue\s+as\s+a\s+going\s+concern"
            r"|going\s+concern\s+qualification"
            r"|voluntary\s+petition\s+for\s+relief\s+under\s+chapter\s+11"
            r"|chapter\s+11\s+of\s+the\s+united\s+states\s+bankruptcy\s+code"
            r"|failure\s+to\s+satisfy\s+a\s+continued\s+listing\s+rule"
            r"|minimum\s+bid\s+price\s+deficiency"
            r"|non-reliance\s+on\s+previously\s+issued\s+financial\s+statements"
            r"|received\s+a\s+subpoena\s+from\s+the\s+(?:sec|department\s+of\s+justice)"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "reverse_split",
        re.compile(
            r"\breverse\s+stock\s+split\b",
            re.IGNORECASE,
        ),
    ),
)

_ITEM_CODE_RE = re.compile(r"\bItem\s+([1-9]\.\d{2})\b", re.IGNORECASE)
_CIK_FROM_TITLE_RE = re.compile(r"\((\d{7,10})\)")
_ACCESSION_RE = re.compile(r"\b(\d{10}-\d{2}-\d{6})\b")
_EXCHANGE_TICKER_RE = re.compile(
    r"\b(?:NASDAQ|NYSE|NYSE\s+AMERICAN|AMEX)\s*:\s*([A-Z]{1,5})\b"
)
_CASHTAG_RE = re.compile(r"(?<![A-Z0-9])\$([A-Z]{2,5})\b")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|ix:header|ix:hidden)[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_WHITESPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "from", "this", "inc", "corp", "corporation",
        "company", "ltd", "group", "holdings", "announces", "reports", "files", "form",
        "new", "its", "has", "will", "into", "over", "after", "amid", "stock", "shares",
    }
)


def build_sec_user_agent(contact_email: str | None) -> str:
    """SEC EDGAR 정책을 준수하는 User-Agent 문자열 반환."""
    email = (contact_email or "").strip()
    if not email or "@" not in email:
        email = "admin@usalpharadar.local"
    return f"USAlphaRadar/1.0 ({email})"


def is_valid_sec_email(contact_email: str | None) -> bool:
    """사용자가 실제 이메일 형식을 설정했는지 점검."""
    s = (contact_email or "").strip()
    return bool(s and "@" in s and "." in s.split("@", 1)[-1] and not s.endswith(".local"))


class SecRateLimiter:
    """SEC EDGAR 요청 간 최소 간격을 강제하는 스레드 안전 레이트리미터 (기본 <= 3.8 req/s)."""

    def __init__(self, min_interval_sec: float = 0.26, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        self._min_interval = max(0.11, float(min_interval_sec))
        self._sleep_fn = sleep_fn
        self._lock = threading.Lock()
        self._last_ts = 0.0

    def wait(self) -> None:
        with self._lock:
            now_mono = time.monotonic()
            elapsed = now_mono - self._last_ts
            if elapsed < self._min_interval:
                to_sleep = self._min_interval - elapsed
                self._sleep_fn(to_sleep)
                now_mono = time.monotonic()
            self._last_ts = now_mono


@dataclass
class CatalystEvent:
    """SEC 8-K 또는 미국 뉴스 RSS에서 수집·정제된 단일 촉매 이벤트."""

    event_id: str
    source_type: str  # "sec_8k" | "us_rss"
    source_name: str
    title: str
    summary: str
    url: str
    published_at: str  # ISO8601 (ET)
    primary_ticker: str = ""
    mentioned_tickers: list[str] = field(default_factory=list)
    cik: str = ""
    items_8k: list[str] = field(default_factory=list)
    is_megacap_catalyst: bool = False


def clean_html_to_text(raw_html: str, max_chars: int = 2800) -> str:
    """HTML/iXBRL 원문에서 스크립트·스타일·숨김 태그를 제거하고 핵심 본문 텍스트만 정제."""
    if not raw_html:
        return ""
    clipped = raw_html[:180_000]
    cleaned = _SCRIPT_STYLE_RE.sub(" ", clipped)
    cleaned = _TAG_STRIP_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return ""

    # Item 1.01 / 2.02 / 7.01 / 8.01 본문 시작 지점이 있으면 그 주변을 우선 추출
    m = re.search(r"\bItem\s+(?:1\.01|2\.02|7\.01|8\.01)\b", cleaned, re.IGNORECASE)
    if m and m.start() > 200:
        start_idx = max(0, m.start() - 80)
        cleaned = cleaned[start_idx:]
    return cleaned[:max_chars].strip()


def extract_8k_items(text: str) -> list[str]:
    """문자열에서 등장 순서대로 중복 없이 Form 8-K Item 번호 추출."""
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _ITEM_CODE_RE.finditer(text):
        code = m.group(1)
        if code not in seen:
            seen.add(code)
            out.append(code)
    return out


def has_actionable_8k_item(items: list[str]) -> bool:
    """핵심 촉매 Item(1.01, 2.02, 7.01, 8.01)이 최소 1개 포함되어 있는지 판정."""
    if not items:
        return False
    return any(it in TARGET_8K_ITEMS for it in items)


def detect_toxic_8k_reason(text: str) -> str | None:
    """유상증자(ATM/공모), 전환사채 발행, 계속기업 불확실성, 상장폐지 경고 등 하드 차단 사유 반환."""
    if not text:
        return None
    for reason, pattern in _TOXIC_8K_PATTERNS:
        if pattern.search(text):
            return reason
    return None


def is_excluded_non_common_ticker(ticker: str, company_name: str = "") -> bool:
    """워런트·유닛·우선주·권리락 등 비보통주 티커 패턴 필터링."""
    t = (ticker or "").strip().upper()
    if not t or len(t) > 6:
        return True
    if any(sep in t for sep in ("^", "/", "=")):
        return True
    if "-" in t:
        base, suffix = t.split("-", 1)
        if not base:
            return True
        # BRK-B, BF-B 같은 클래스 보통주만 허용, 나머지(-WT, -WS, -U, -UN, -P, -PR, -R)는 제외
        if suffix not in ("A", "B"):
            return True
    name_low = (company_name or "").lower()
    if any(kw in name_low for kw in ("warrant", "warrants", "depositary shares", "preferred", "right ", "unit ")):
        return True
    # NASDAQ 5자리 W/U/R 접미 파생 티커(예: ABCDW, ABCDU, ABCDR) 제외
    if len(t) == 5 and t[-1] in ("W", "U", "R") and ("warrant" in name_low or "acquisition" in name_low or not name_low):
        return True
    return False


class SecUniverseMapper:
    """SEC 공식 `company_tickers_exchange.json` 로컬 캐시 기반 CIK <-> NYSE/NASDAQ 보통주 티커 매퍼."""

    def __init__(self, data_dir: Path, *, contact_email: str = "", rate_limiter: SecRateLimiter | None = None) -> None:
        self.data_dir = data_dir
        self.cache_path = data_dir / "company_tickers_exchange.json"
        self.contact_email = contact_email
        self.rate_limiter = rate_limiter or SecRateLimiter()
        self._cik_to_info: dict[str, dict[str, str]] = {}
        self._ticker_to_info: dict[str, dict[str, str]] = {}
        self._loaded = False

    def load_or_refresh(self, *, allow_network: bool = True, max_age_days: int = 7) -> int:
        """로컬 캐시 로드 또는 만료 시 SEC에서 갱신 후 상장 보통주 수 반환."""
        raw_obj: Any = None
        need_fetch = True
        if self.cache_path.exists():
            try:
                age_sec = time.time() - self.cache_path.stat().st_mtime
                raw_obj = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if age_sec < max_age_days * 86400:
                    need_fetch = False
            except Exception:
                raw_obj = None

        if need_fetch and allow_network:
            try:
                self.rate_limiter.wait()
                req = urllib.request.Request(
                    SEC_TICKERS_EXCHANGE_URL,
                    headers={
                        "User-Agent": build_sec_user_agent(self.contact_email),
                        "Accept": "application/json",
                    },
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(body)
                self.data_dir.mkdir(parents=True, exist_ok=True)
                tmp = self.cache_path.with_suffix(".tmp")
                tmp.write_text(body, encoding="utf-8")
                tmp.replace(self.cache_path)
                raw_obj = parsed
            except Exception as exc:
                logger.warning("SEC 티커 유니버스 갱신 실패 (기존 캐시 폴백): %s", exc)

        if raw_obj is not None:
            self._ingest_payload(raw_obj)
        self._loaded = True
        return len(self._ticker_to_info)

    def _ingest_payload(self, payload: Any) -> None:
        cik_map: dict[str, dict[str, str]] = {}
        ticker_map: dict[str, dict[str, str]] = {}

        if isinstance(payload, dict) and "data" in payload and "fields" in payload:
            fields = [str(f).lower() for f in (payload.get("fields") or [])]
            idx_cik = fields.index("cik") if "cik" in fields else 0
            idx_name = fields.index("name") if "name" in fields else 1
            idx_ticker = fields.index("ticker") if "ticker" in fields else 2
            idx_exch = fields.index("exchange") if "exchange" in fields else -1

            for row in payload.get("data") or []:
                if not isinstance(row, (list, tuple)) or len(row) <= max(idx_cik, idx_name, idx_ticker):
                    continue
                cik_str = str(row[idx_cik]).strip().zfill(10)
                name = str(row[idx_name] or "").strip()
                ticker = str(row[idx_ticker] or "").strip().upper()
                exch = str(row[idx_exch] or "").strip().upper() if idx_exch >= 0 and len(row) > idx_exch else "NASDAQ"
                if exch and exch not in ALLOWED_US_EXCHANGES:
                    continue
                if is_excluded_non_common_ticker(ticker, name):
                    continue
                info = {"cik": cik_str, "ticker": ticker, "name": name, "exchange": exch or "US"}
                ticker_map[ticker] = info
                if cik_str not in cik_map:
                    cik_map[cik_str] = info
        elif isinstance(payload, dict):
            # company_tickers.json 포맷 호환: {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}
            for item in payload.values():
                if not isinstance(item, dict):
                    continue
                cik_str = str(item.get("cik_str") or "").strip().zfill(10)
                ticker = str(item.get("ticker") or "").strip().upper()
                name = str(item.get("title") or "").strip()
                if not cik_str or is_excluded_non_common_ticker(ticker, name):
                    continue
                info = {"cik": cik_str, "ticker": ticker, "name": name, "exchange": "US"}
                ticker_map[ticker] = info
                if cik_str not in cik_map:
                    cik_map[cik_str] = info

        self._cik_to_info = cik_map
        self._ticker_to_info = ticker_map

    def lookup_cik(self, cik: str | int) -> dict[str, str] | None:
        if not self._loaded:
            self.load_or_refresh(allow_network=False)
        key = str(cik).strip().lstrip("0").zfill(10) if str(cik).strip() else ""
        return self._cik_to_info.get(key)

    def lookup_ticker(self, ticker: str) -> dict[str, str] | None:
        if not self._loaded:
            self.load_or_refresh(allow_network=False)
        t = (ticker or "").strip().upper()
        return self._ticker_to_info.get(t)

    def is_known_listed_ticker(self, ticker: str) -> bool:
        t = (ticker or "").strip().upper()
        if not t or is_excluded_non_common_ticker(t):
            return False
        if not self._ticker_to_info:
            # 유니버스 파일이 아직 없을 때도 명백한 미국 보통주 심볼(1~5 영문 대문자)은 통과 허용
            return bool(re.fullmatch(r"[A-Z]{1,5}", t))
        return t in self._ticker_to_info


def normalize_url(url: str) -> str:
    """트래킹 쿼리 파라미터(utm_* 등) 제거 후 정규화된 URL 반환."""
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        q_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        filtered = [(k, v) for (k, v) in q_pairs if not k.lower().startswith(("utm_", "guccounter", "guce_"))]
        clean_q = urllib.parse.urlencode(filtered)
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), clean_q, ""))
    except Exception:
        return url.strip()


def extract_mentioned_tickers(text: str, universe: SecUniverseMapper | None = None) -> list[str]:
    """기사 제목·요약에서 `(NASDAQ: ABCD)`, `(NYSE: XYZ)`, `$ABCD` 형태로 명시된 미국 티커 추출."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for rx in (_EXCHANGE_TICKER_RE, _CASHTAG_RE):
        for m in rx.finditer(text):
            sym = m.group(1).upper()
            if sym in seen:
                continue
            if universe is not None and universe._ticker_to_info and not universe.is_known_listed_ticker(sym):
                continue
            if is_excluded_non_common_ticker(sym):
                continue
            seen.add(sym)
            found.append(sym)
    return found


def headline_tokens(title: str) -> set[str]:
    """클러스터링 중복 제거를 위한 핵심 영문/숫자 토큰 집합 반환."""
    toks = {m.group(0) for m in _TOKEN_RE.finditer((title or "").lower())}
    return {t for t in toks if t not in _STOPWORDS}


def jaccard_similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union > 0 else 0.0


def cluster_and_dedup_events(
    events: list[CatalystEvent],
    *,
    seen_ids: set[str] | None = None,
    similarity_threshold: float = 0.58,
) -> list[CatalystEvent]:
    """동일 공시/보도자료가 여러 매체에 동시 배포될 때 1건으로 클러스터링하여 Gemini RPD 절약."""
    known = seen_ids if seen_ids is not None else set()
    accepted: list[CatalystEvent] = []
    accepted_tokens: list[tuple[CatalystEvent, set[str]]] = []

    # SEC 공식 8-K 공시를 일반 뉴스 RSS보다 우선 배치
    ordered = sorted(events, key=lambda e: (0 if e.source_type == "sec_8k" else 1, e.published_at))

    for ev in ordered:
        if ev.event_id in known:
            continue
        toks = headline_tokens(ev.title)
        is_dup = False
        for prev_ev, prev_toks in accepted_tokens:
            if ev.primary_ticker and prev_ev.primary_ticker and ev.primary_ticker == prev_ev.primary_ticker:
                if ev.source_type == prev_ev.source_type and jaccard_similarity(toks, prev_toks) >= 0.45:
                    is_dup = True
                    break
            if len(toks) >= 4 and jaccard_similarity(toks, prev_toks) >= similarity_threshold:
                is_dup = True
                break
        if is_dup:
            continue
        accepted.append(ev)
        accepted_tokens.append((ev, toks))
    return accepted


def parse_sec_8k_atom_xml(
    atom_xml: str,
    *,
    universe: SecUniverseMapper | None = None,
) -> list[CatalystEvent]:
    """SEC EDGAR Form 8-K Atom XML 문자열을 파싱해 핵심 촉매 후보 리스트 반환 (순수 함수, 오프라인 테스트 용이)."""
    if not atom_xml or not atom_xml.strip():
        return []
    try:
        root = ET_XML.fromstring(atom_xml)
    except ET_XML.ParseError as exc:
        logger.warning("SEC Atom XML 파싱 오류: %s", exc)
        return []

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    entries = root.findall("atom:entry", ns) or root.findall("entry")
    results: list[CatalystEvent] = []

    for entry in entries:
        title_el = entry.find("atom:title", ns)
        if title_el is None:
            title_el = entry.find("title")
        summary_el = entry.find("atom:summary", ns)
        if summary_el is None:
            summary_el = entry.find("summary")
        updated_el = entry.find("atom:updated", ns)
        if updated_el is None:
            updated_el = entry.find("updated")
        link_el = entry.find("atom:link", ns)
        if link_el is None:
            link_el = entry.find("link")

        raw_title = (title_el.text or "").strip() if title_el is not None else ""
        raw_summary = clean_html_to_text((summary_el.text or "") if summary_el is not None else "", max_chars=800)
        href = (link_el.attrib.get("href") or "").strip() if link_el is not None else ""
        updated_raw = (updated_el.text or "").strip() if updated_el is not None else ""

        cik_match = _CIK_FROM_TITLE_RE.search(raw_title)
        cik_10 = cik_match.group(1).zfill(10) if cik_match else ""
        acc_match = _ACCESSION_RE.search(href) or _ACCESSION_RE.search(raw_summary)
        accession = acc_match.group(1) if acc_match else ""

        items = extract_8k_items(raw_summary)
        # summary에 Item 코드가 표기되어 있는데 핵심 촉매 Item(1.01, 2.02, 7.01, 8.01)이 전혀 없으면 즉시 스킵
        if items and not has_actionable_8k_item(items):
            continue

        ticker = ""
        comp_name = raw_title
        if universe is not None and cik_10:
            info = universe.lookup_cik(cik_10)
            if info is None and universe._cik_to_info:
                # OTC/비보통주로 유니버스에서 제외된 CIK는 조기 스킵
                continue
            if info is not None:
                ticker = info["ticker"]
                comp_name = info["name"]

        pub_dt = mcal.parse_iso_dt(updated_raw, mcal.ET) or mcal.now_et()
        ev_id_seed = accession or href or f"{cik_10}:{raw_title}:{updated_raw}"
        ev_id = "8k_" + hashlib.sha1(ev_id_seed.encode("utf-8")).hexdigest()[:16]

        results.append(
            CatalystEvent(
                event_id=ev_id,
                source_type="sec_8k",
                source_name="SEC-EDGAR-8K",
                title=f"[Form 8-K] {ticker or cik_10} — {comp_name} ({', '.join(items) if items else 'Filing'})",
                summary=raw_summary,
                url=href,
                published_at=pub_dt.isoformat(),
                primary_ticker=ticker,
                mentioned_tickers=[ticker] if ticker else [],
                cik=cik_10,
                items_8k=items,
                is_megacap_catalyst=(ticker in MEGA_CAP_TICKERS) if ticker else False,
            )
        )

    return results


def parse_rss_xml(
    xml_text: str,
    *,
    source_name: str,
    universe: SecUniverseMapper | None = None,
) -> list[CatalystEvent]:
    """RSS 2.0 및 Atom 뉴스 피드를 파싱해 CatalystEvent 리스트로 반환."""
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ET_XML.fromstring(xml_text)
    except ET_XML.ParseError:
        return []

    events: list[CatalystEvent] = []
    # RSS 2.0 <item> 탐색
    items = root.findall(".//item")
    if items:
        for it in items[:30]:
            title = clean_html_to_text(it.findtext("title") or "", max_chars=300)
            link = normalize_url(it.findtext("link") or "")
            desc = clean_html_to_text(it.findtext("description") or "", max_chars=1200)
            pub_raw = (it.findtext("pubDate") or "").strip()
            if not title:
                continue
            pub_dt: datetime | None = None
            if pub_raw:
                try:
                    dt_parsed = parsedate_to_datetime(pub_raw)
                    if dt_parsed.tzinfo is None:
                        dt_parsed = dt_parsed.replace(tzinfo=timezone.utc)
                    pub_dt = dt_parsed.astimezone(mcal.ET)
                except Exception:
                    pub_dt = mcal.parse_iso_dt(pub_raw, mcal.ET)
            if pub_dt is None:
                pub_dt = mcal.now_et()

            mentioned = extract_mentioned_tickers(f"{title} {desc}", universe=universe)
            primary = mentioned[0] if mentioned else ""
            is_mega = any(t in MEGA_CAP_TICKERS for t in mentioned)
            seed = link or f"{source_name}:{title}"
            ev_id = "rss_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]
            events.append(
                CatalystEvent(
                    event_id=ev_id,
                    source_type="us_rss",
                    source_name=source_name,
                    title=title,
                    summary=desc,
                    url=link,
                    published_at=pub_dt.isoformat(),
                    primary_ticker=primary,
                    mentioned_tickers=mentioned,
                    is_megacap_catalyst=is_mega,
                )
            )
        return events

    # Atom <entry> 폴백
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    entries = root.findall("atom:entry", ns) or root.findall("entry")
    for ent in entries[:30]:
        t_el = ent.find("atom:title", ns) or ent.find("title")
        s_el = ent.find("atom:summary", ns) or ent.find("summary") or ent.find("atom:content", ns)
        l_el = ent.find("atom:link", ns) or ent.find("link")
        u_el = ent.find("atom:updated", ns) or ent.find("updated")
        title = clean_html_to_text((t_el.text or "") if t_el is not None else "", max_chars=300)
        if not title:
            continue
        desc = clean_html_to_text((s_el.text or "") if s_el is not None else "", max_chars=1200)
        link = normalize_url((l_el.attrib.get("href") or "") if l_el is not None else "")
        pub_dt = mcal.parse_iso_dt((u_el.text or "") if u_el is not None else "", mcal.ET) or mcal.now_et()
        mentioned = extract_mentioned_tickers(f"{title} {desc}", universe=universe)
        primary = mentioned[0] if mentioned else ""
        seed = link or f"{source_name}:{title}"
        ev_id = "rss_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]
        events.append(
            CatalystEvent(
                event_id=ev_id,
                source_type="us_rss",
                source_name=source_name,
                title=title,
                summary=desc,
                url=link,
                published_at=pub_dt.isoformat(),
                primary_ticker=primary,
                mentioned_tickers=mentioned,
                is_megacap_catalyst=any(t in MEGA_CAP_TICKERS for t in mentioned),
            )
        )
    return events


class Sec8KAndRssCollector:
    """SEC EDGAR Form 8-K 본문 스니펫 보강 및 US 뉴스 RSS 통합 수집기."""

    def __init__(
        self,
        data_dir: Path,
        *,
        contact_email: str = "",
        rss_feeds: tuple[tuple[str, str], ...] = DEFAULT_US_RSS_FEEDS,
        rate_limiter: SecRateLimiter | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.contact_email = contact_email
        self.rss_feeds = rss_feeds
        self.rate_limiter = rate_limiter or SecRateLimiter()
        self.universe = SecUniverseMapper(data_dir, contact_email=contact_email, rate_limiter=self.rate_limiter)

    def _http_get_text(self, url: str, *, is_sec: bool = False, timeout: float = 15.0, max_bytes: int = 250_000) -> str:
        if is_sec:
            self.rate_limiter.wait()
            ua = build_sec_user_agent(self.contact_email)
        else:
            ua = "Mozilla/5.0 (compatible; USAlphaRadar/1.0)"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": ua,
                "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml, text/html, */*",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes)
        return raw.decode("utf-8", errors="replace")

    def enrich_8k_body_and_filter(self, ev: CatalystEvent) -> tuple[CatalystEvent | None, str | None]:
        """SEC 8-K 인덱스 페이지에서 주 공시 문서 스니펫(2.5KB)을 추출하고 희석성 악재를 필터링.
        반환: `(보강된 이벤트 또는 None, 차단 사유 또는 None)`
        """
        combined_initial = f"{ev.title} {ev.summary}"
        early_toxic = detect_toxic_8k_reason(combined_initial)
        if early_toxic:
            return None, f"toxic_8k:{early_toxic}"

        if not ev.url or "sec.gov" not in ev.url:
            return ev, None

        try:
            index_html = self._http_get_text(ev.url, is_sec=True, timeout=12.0, max_bytes=160_000)
            doc_href = self._extract_primary_8k_doc_url(index_html, ev.url)
            if doc_href:
                doc_html = self._http_get_text(doc_href, is_sec=True, timeout=14.0, max_bytes=220_000)
                snippet = clean_html_to_text(doc_html, max_chars=2600)
                if snippet:
                    found_items = extract_8k_items(snippet)
                    merged_items = list(dict.fromkeys([*ev.items_8k, *found_items]))
                    if merged_items and not has_actionable_8k_item(merged_items):
                        return None, "non_catalyst_8k_item"
                    toxic_reason = detect_toxic_8k_reason(snippet)
                    if toxic_reason:
                        return None, f"toxic_8k:{toxic_reason}"
                    ev.items_8k = merged_items
                    ev.summary = snippet
                    if ev.primary_ticker and merged_items:
                        ev.title = f"[Form 8-K] {ev.primary_ticker} ({', '.join(merged_items)})"
        except Exception as exc:
            logger.debug("8-K 원문 스니펫 보강 실패 (%s): %s", ev.url, exc)

        return ev, None

    @staticmethod
    def _extract_primary_8k_doc_url(index_html: str, base_url: str) -> str | None:
        """SEC `-index.htm` 테이블에서 첫 번째 8-K 본문(`.htm`/`.html`/`.txt`) 링크 추출."""
        if not index_html:
            return None
        # ix?doc=/Archives/... 링크가 있으면 순수 Archives 경로로 변환
        ix_match = re.search(r'href=["\'](?:/ix\?doc=)?(/Archives/edgar/data/[^"\']+\.(?:htm|html|txt))["\']', index_html, re.IGNORECASE)
        if ix_match:
            return urllib.parse.urljoin("https://www.sec.gov", ix_match.group(1))
        return base_url if base_url.lower().endswith((".htm", ".html", ".txt")) else None

    def poll_all(
        self,
        *,
        seen_ids: set[str] | None = None,
        max_8k_enrich: int = 8,
    ) -> tuple[list[CatalystEvent], dict[str, int]]:
        """SEC 8-K 및 US RSS를 폴링하고 클러스터링·희석차단 통계와 함께 신규 이벤트 반환."""
        stats = {
            "raw_sec_8k": 0,
            "raw_rss": 0,
            "blocked_toxic_8k": 0,
            "blocked_non_catalyst_8k": 0,
            "deduped_fresh": 0,
        }
        self.universe.load_or_refresh(allow_network=True)
        collected: list[CatalystEvent] = []

        # 1) SEC EDGAR Form 8-K 폴링
        if is_valid_sec_email(self.contact_email):
            try:
                atom_xml = self._http_get_text(SEC_CURRENT_8K_ATOM_URL, is_sec=True, timeout=15.0)
                sec_events = parse_sec_8k_atom_xml(atom_xml, universe=self.universe)
                stats["raw_sec_8k"] = len(sec_events)
                collected.extend(sec_events)
            except Exception as exc:
                logger.warning("SEC EDGAR 8-K 피드 폴링 실패: %s", exc)
        else:
            logger.warning("SEC_USER_AGENT_EMAIL 미설정 상태 — US RSS 수집만 수행합니다 (.env에 이메일을 설정하세요).")

        # 2) 미국 주요 뉴스·보도자료 RSS 폴링
        for feed_name, feed_url in self.rss_feeds:
            try:
                rss_xml = self._http_get_text(feed_url, is_sec=False, timeout=12.0)
                rss_events = parse_rss_xml(rss_xml, source_name=feed_name, universe=self.universe)
                stats["raw_rss"] += len(rss_events)
                collected.extend(rss_events)
            except Exception as exc:
                logger.debug("US RSS 폴링 스킵 (%s): %s", feed_name, exc)

        # 3) 이미 처리된 ID 제외 및 헤드라인 유사도 클러스터링
        clustered = cluster_and_dedup_events(collected, seen_ids=seen_ids)

        # 4) 신규 SEC 8-K 이벤트에 한해 본문 스니펫 추출 및 유상증자/악재 하드 차단
        final_events: list[CatalystEvent] = []
        enriched_cnt = 0
        for ev in clustered:
            if ev.source_type == "sec_8k" and enriched_cnt < max_8k_enrich:
                enriched_cnt += 1
                enriched_ev, block_reason = self.enrich_8k_body_and_filter(ev)
                if enriched_ev is None:
                    if block_reason and block_reason.startswith("toxic_8k"):
                        stats["blocked_toxic_8k"] += 1
                    else:
                        stats["blocked_non_catalyst_8k"] += 1
                    continue
                final_events.append(enriched_ev)
            else:
                toxic = detect_toxic_8k_reason(f"{ev.title} {ev.summary}")
                if toxic:
                    stats["blocked_toxic_8k"] += 1
                    continue
                final_events.append(ev)

        stats["deduped_fresh"] = len(final_events)
        return final_events, stats
