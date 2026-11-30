#!/usr/bin/env python3
"""US Alpha Radar — 확인 매수 워치리스트 + 내장 USD 실전형 가상계좌 & Alpaca Paper 하드락 체결 엔진.

핵심 안전장치 및 전략 원칙:
1. Alpaca 실전 오발주 원천 차단:
   - `LOCKED_ALPACA_PAPER_BASE_URL = "https://paper-api.alpaca.markets"` 외의 어떤 URL(`api.alpaca.markets` 등)도
     코드 레벨에서 즉시 `RuntimeError`로 거부합니다.
2. 내장 가상계좌(`builtin_paper`) 현실성:
   - 미국 호가 스프레드 슬리피지(유동성 구간별 `5 / 10 / 18 bps` + 최소 `$0.01` 불리 틱)
   - 매도 시 미국 규제 비용(`SEC Section 31 Fee` + `FINRA TAF`) 정밀 차감
   - 소액 현금계좌 `T+1` 결제 시뮬레이션(`CASH_ACCOUNT_T1_SETTLEMENT=true`)으로 PDT 규제 및 미결제 위반(GFV) 회피 검증
3. 한국판 실전 교훈 + 미국 PEAD 미시구조 반영:
   - 메가캡(`>$50B` 또는 `MEGA_CAP_TICKERS`) 직접 매수 100% 금지 (`2nd_core` 밸류체인 촉매로만 활용)
   - `diffusion`(2차 확산) 단독 후보 기본 차단 (`autotrade_block_diffusion=True`)
   - 알림 직후 0초 시장가 추격 금지 -> 워치리스트 등록 후 `09:40 ET` 이후 당일 시가(`+0.4%`) 및 기준가(`+0.3%`) 양전환 확인 매수
   - 본전보호(`+3.5% -> +0.4%`) + 고점 트레일링(`+6.0% / -2.2%p`) + 기본 3거래일 PEAD 스윙 보유(당일 청산 토글 지원)
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import us_market_calendar as mcal
from us_sec_rss import MEGA_CAP_TICKERS

logger = logging.getLogger("us_alpha_paper_trader")

LOCKED_ALPACA_PAPER_BASE_URL = "https://paper-api.alpaca.markets"

# SEC Section 31 Fee ($27.80 per $1,000,000 principal) & FINRA TAF ($0.000166/share, max $8.30)
SEC_FEE_PER_DOLLAR = 0.0000278
FINRA_TAF_PER_SHARE = 0.000166
FINRA_TAF_MAX_USD = 8.30


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _env_bool(src: Mapping[str, Any], key: str, default: bool) -> bool:
    val = src.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _env_float(src: Mapping[str, Any], key: str, default: float) -> float:
    val = src.get(key)
    if val is None or str(val).strip() == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _env_int(src: Mapping[str, Any], key: str, default: int) -> int:
    val = src.get(key)
    if val is None or str(val).strip() == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def validate_alpaca_paper_base_url(candidate_url: str | None = None, env: Mapping[str, str] | None = None) -> str:
    """Alpaca 연동 URL이 공식 모의투자(`https://paper-api.alpaca.markets`)인지 강제 검증.
    만약 실전 엔드포인트(`api.alpaca.markets`)나 다른 호스트가 감지되면 즉시 `RuntimeError` 발생!
    """
    src = env if env is not None else os.environ
    for env_key in ("ALPACA_BASE_URL", "APCA_API_BASE_URL"):
        env_val = str(src.get(env_key) or "").strip()
        if env_val:
            parsed_env = urllib.parse.urlsplit(env_val)
            if parsed_env.scheme != "https" or parsed_env.netloc.lower() != "paper-api.alpaca.markets":
                raise RuntimeError(
                    f"SECURITY BLOCK: {env_key}='{env_val}' 감지됨 — US Alpha Radar는 오직 "
                    f"'{LOCKED_ALPACA_PAPER_BASE_URL}' 모의투자 서버만 허용합니다!"
                )

    target = (candidate_url or LOCKED_ALPACA_PAPER_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(target)
    if parsed.scheme != "https" or parsed.netloc.lower() != "paper-api.alpaca.markets":
        raise RuntimeError(
            f"SECURITY BLOCK: 허용되지 않은 Alpaca 엔드포인트('{target}')입니다. "
            f"실전 오발주 방지를 위해 '{LOCKED_ALPACA_PAPER_BASE_URL}'로 하드락되어 있습니다."
        )
    return LOCKED_ALPACA_PAPER_BASE_URL


def compute_slippage_bps(avg_dollar_vol_usd: float) -> float:
    """일평균 거래대금 구간별 현실적 편도 호가 슬리피지(bps) 산출."""
    if avg_dollar_vol_usd >= 25_000_000:
        return 5.0
    if avg_dollar_vol_usd >= 10_000_000:
        return 10.0
    return 18.0


def compute_us_execution_fill(
    side: str,
    raw_price: float,
    shares: int,
    *,
    avg_dollar_vol_usd: float = 10_000_000.0,
) -> dict[str, float]:
    """미국 주식 매수/매도 시 스프레드 슬리피지(최소 $0.01 불리 틱) 및 매도 규제비용 계산."""
    if raw_price <= 0 or shares <= 0:
        raise ValueError("가격과 수량은 양수여야 합니다.")

    bps = compute_slippage_bps(avg_dollar_vol_usd)
    adverse_per_share = max(0.01, raw_price * (bps / 10_000.0))

    side_norm = side.strip().lower()
    if side_norm == "buy":
        fill_price = round(raw_price + adverse_per_share, 4)
        gross_usd = round(fill_price * shares, 2)
        reg_fee_usd = 0.0
        net_usd = gross_usd
    elif side_norm == "sell":
        fill_price = round(max(0.01, raw_price - adverse_per_share), 4)
        gross_usd = round(fill_price * shares, 2)
        sec_fee = math.ceil(gross_usd * SEC_FEE_PER_DOLLAR * 100.0) / 100.0
        taf_fee = min(FINRA_TAF_MAX_USD, math.ceil(shares * FINRA_TAF_PER_SHARE * 100.0) / 100.0)
        reg_fee_usd = round(sec_fee + taf_fee, 2)
        net_usd = round(max(0.0, gross_usd - reg_fee_usd), 2)
    else:
        raise ValueError(f"알 수 없는 주문 방향: {side}")

    return {
        "fill_price": fill_price,
        "slippage_bps": bps,
        "gross_usd": gross_usd,
        "reg_fee_usd": reg_fee_usd,
        "net_usd": net_usd,
    }


class AlpacaPaperClient:
    """Alpaca 공식 모의투자 전용 클라이언트 (`paper-api.alpaca.markets` 하드락 + 보호 지정가 주문)."""

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        *,
        base_url: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.base_url = validate_alpaca_paper_base_url(base_url, env=env)
        self.api_key = (api_key or "").strip()
        self.secret_key = (secret_key or "").strip()
        if not self.api_key or not self.secret_key:
            raise ValueError("ALPACA_API_KEY 및 ALPACA_SECRET_KEY가 모두 필요합니다.")

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 12.0,
    ) -> Any:
        # 매 호출마다 하드락 재검증
        validate_alpaca_paper_base_url(self.base_url)
        url = f"{self.base_url}/{path.lstrip('/')}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.secret_key,
            "Accept": "application/json",
            "User-Agent": "USAlphaRadar/1.0",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def get_account(self) -> dict[str, Any]:
        return self._request_json("GET", "/v2/account")

    def submit_marketable_limit_order(
        self,
        *,
        ticker: str,
        side: str,
        qty: int,
        ref_price: float,
        buffer_bps: float = 30.0,
    ) -> dict[str, Any]:
        """호가 공백 슬리피지 방지를 위한 보호 지정가(Marketable Limit Order, 정규장 DAY) 전송."""
        side_l = side.strip().lower()
        if side_l not in ("buy", "sell"):
            raise ValueError(f"지원하지 않는 side: {side}")
        if qty <= 0 or ref_price <= 0:
            raise ValueError("주문 수량과 기준가는 양수여야 합니다.")

        delta = max(0.01, ref_price * (buffer_bps / 10_000.0))
        if side_l == "buy":
            limit_px = round(ref_price + delta, 2)
        else:
            limit_px = round(max(0.01, ref_price - delta), 2)

        order_req = {
            "symbol": ticker.strip().upper(),
            "qty": str(int(qty)),
            "side": side_l,
            "type": "limit",
            "time_in_force": "day",
            "limit_price": f"{limit_px:.2f}",
            "extended_hours": False,
        }
        return self._request_json("POST", "/v2/orders", order_req)


def resolve_trader_config(
    runtime_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """runtime_config.json > 환경변수(.env) > 기본값 순으로 매매 설정 병합."""
    e = env if env is not None else os.environ
    r = runtime_cfg if runtime_cfg is not None else {}

    def _pick_bool(r_key: str, e_key: str, default: bool) -> bool:
        if r.get(r_key) is not None:
            return _env_bool(r, r_key, default)
        return _env_bool(e, e_key, default)

    def _pick_float(r_key: str, e_key: str, default: float) -> float:
        if r.get(r_key) is not None:
            return _env_float(r, r_key, default)
        return _env_float(e, e_key, default)

    def _pick_int(r_key: str, e_key: str, default: int) -> int:
        if r.get(r_key) is not None:
            return _env_int(r, r_key, default)
        return _env_int(e, e_key, default)

    def _pick_str(r_key: str, e_key: str, default: str) -> str:
        val = r.get(r_key)
        if val is not None and str(val).strip():
            return str(val).strip()
        eval_s = str(e.get(e_key) or "").strip()
        return eval_s if eval_s else default

    alpaca_key = str(e.get("ALPACA_API_KEY") or "").strip()
    alpaca_secret = str(e.get("ALPACA_SECRET_KEY") or "").strip()
    broker_mode = "alpaca_paper" if (alpaca_key and alpaca_secret) else "builtin_paper"

    return {
        "autotrade_enabled": _pick_bool("autotrade_enabled", "AUTOTRADE_ENABLED", True),
        "broker_mode": broker_mode,
        "autotrade_block_diffusion": _pick_bool("autotrade_block_diffusion", "AUTOTRADE_BLOCK_DIFFUSION", True),
        "autotrade_allow_direct_8k": _pick_bool("autotrade_allow_direct_8k", "AUTOTRADE_ALLOW_DIRECT_8K", True),
        "initial_cash_usd": _pick_float("initial_cash_usd", "INITIAL_CASH_USD", 10_000.0),
        "order_amount_usd": _pick_float("order_amount_usd", "AUTOTRADE_ORDER_AMOUNT_USD", 1_500.0),
        "max_positions": _pick_int("max_positions", "AUTOTRADE_MAX_POSITIONS", 5),
        "cash_account_t1_settlement": _pick_bool("cash_account_t1_settlement", "CASH_ACCOUNT_T1_SETTLEMENT", True),
        "min_stock_price_usd": _pick_float("min_stock_price_usd", "MIN_STOCK_PRICE_USD", 5.0),
        "min_avg_dollar_vol_usd": _pick_float("min_avg_dollar_vol_usd", "MIN_AVG_DOLLAR_VOL_USD", 5_000_000.0),
        "min_market_cap_usd": _pick_float("min_market_cap_usd", "MIN_MARKET_CAP_USD", 300_000_000.0),
        "max_buyable_market_cap_usd": _pick_float("max_buyable_market_cap_usd", "MAX_BUYABLE_MARKET_CAP_USD", 15_000_000_000.0),
        "megacap_catalyst_min_usd": _pick_float("megacap_catalyst_min_usd", "MEGACAP_CATALYST_MIN_USD", 50_000_000_000.0),
        "open_entry_et": _pick_str("open_entry_et", "AUTOTRADE_OPEN_ENTRY_ET", "09:40"),
        "entry_cutoff_et": _pick_str("entry_cutoff_et", "AUTOTRADE_ENTRY_CUTOFF_ET", "15:30"),
        "min_prev_change_pct": _pick_float("min_prev_change_pct", "AUTOTRADE_MIN_PREV_CHANGE_PCT", -3.0),
        "max_prev_change_pct": _pick_float("max_prev_change_pct", "AUTOTRADE_MAX_PREV_CHANGE_PCT", 8.0),
        "max_prior_drop_pct": _pick_float("max_prior_drop_pct", "AUTOTRADE_MAX_PRIOR_DROP_PCT", 10.0),
        "max_intraday_from_open_pct": _pick_float("max_intraday_from_open_pct", "AUTOTRADE_MAX_INTRADAY_FROM_OPEN_PCT", 6.0),
        "confirm_above_open_pct": _pick_float("confirm_above_open_pct", "CONFIRM_ABOVE_OPEN_PCT", 0.4),
        "confirm_above_ref_pct": _pick_float("confirm_above_ref_pct", "CONFIRM_ABOVE_REF_PCT", 0.3),
        "watchlist_expiry_minutes": _pick_int("watchlist_expiry_minutes", "WATCHLIST_EXPIRY_MINUTES", 90),
        "max_watchlist_size": _pick_int("max_watchlist_size", "MAX_WATCHLIST_SIZE", 15),
        "max_hold_days": _pick_int("max_hold_days", "AUTOTRADE_MAX_HOLD_DAYS", 3),
        "eod_exit_enabled": _pick_bool("eod_exit_enabled", "AUTOTRADE_EOD_EXIT_ENABLED", False),
        "eod_exit_et": _pick_str("eod_exit_et", "AUTOTRADE_EOD_EXIT_ET", "15:50"),
        "stop_loss_pct": _pick_float("stop_loss_pct", "AUTOTRADE_STOP_LOSS_PCT", 3.5),
        "breakeven_trigger_pct": _pick_float("breakeven_trigger_pct", "AUTOTRADE_BREAKEVEN_TRIGGER_PCT", 3.5),
        "breakeven_floor_pct": _pick_float("breakeven_floor_pct", "AUTOTRADE_BREAKEVEN_FLOOR_PCT", 0.4),
        "trailing_arm_pct": _pick_float("trailing_arm_pct", "AUTOTRADE_TRAILING_ARM_PCT", 6.0),
        "trailing_pullback_pct": _pick_float("trailing_pullback_pct", "AUTOTRADE_TRAILING_PULLBACK_PCT", 2.2),
        "avoid_earnings_gamble": _pick_bool("avoid_earnings_gamble", "AVOID_EARNINGS_GAMBLE", True),
        "min_catalyst_score": _pick_float("min_catalyst_score", "MIN_CATALYST_SCORE", 7.8),
    }


def evaluate_candidate_guards(
    candidate: Mapping[str, Any],
    quote: Mapping[str, Any],
    cfg: Mapping[str, Any],
) -> tuple[bool, str]:
    """후보 종목이 워치리스트 편입 자격을 갖췄는지 하드 가드 판정.
    반환: `(통과 여부, 사유 코드)`
    """
    ticker = str(candidate.get("ticker") or "").strip().upper()
    if not ticker:
        return False, "empty_ticker"

    # 1. 메가캡 직접 매수 원천 차단
    mcap = float(quote.get("market_cap_usd") or 0.0)
    if ticker in MEGA_CAP_TICKERS or (mcap > 0 and mcap >= float(cfg["megacap_catalyst_min_usd"])):
        return False, "megacap_direct_excluded"
    if mcap > 0 and mcap > float(cfg["max_buyable_market_cap_usd"]):
        return False, "above_target_market_cap"
    if 0 < mcap < float(cfg["min_market_cap_usd"]):
        return False, "microcap_below_300m"

    # 2. 페니스톡($5 미만) 및 저유동성($5M 미만) 차단
    price = float(quote.get("price") or 0.0)
    if price <= 0:
        return False, "quote_unavailable"
    if price < float(cfg["min_stock_price_usd"]):
        return False, "penny_stock_below_5usd"

    avg_dvol = float(quote.get("avg_dollar_vol_usd") or 0.0)
    if avg_dvol < float(cfg["min_avg_dollar_vol_usd"]):
        return False, "low_dollar_volume"

    # 3. 촉매 점수 및 Track A(2차 밸류체인) / Track B(중소형 직접 8-K) 구조 검증
    score = float(candidate.get("catalyst_score") or 0.0)
    if score < float(cfg["min_catalyst_score"]):
        return False, "below_min_catalyst_score"

    track = str(candidate.get("track") or "2nd_core").strip().lower()
    role = str(candidate.get("role") or "core").strip().lower()
    direct_rev = bool(candidate.get("direct_revenue_link", True))

    if track == "direct_8k":
        if not bool(cfg.get("autotrade_allow_direct_8k", True)):
            return False, "direct_8k_disabled"
    else:
        if role == "diffusion" and bool(cfg.get("autotrade_block_diffusion", True)):
            return False, "diffusion_solo_blocked"
        if not direct_rev:
            return False, "weak_revenue_link"

    # 4. 급락 칼날잡기(-10% 이하) 및 과도한 시초/프리마켓 급등(+8% 초과) 차단
    prev_close = float(quote.get("prev_close") or 0.0)
    if prev_close > 0:
        prev_chg_pct = ((price / prev_close) - 1.0) * 100.0
        max_drop = abs(float(cfg.get("max_prior_drop_pct", 10.0)))
        if max_drop > 0 and prev_chg_pct <= -max_drop:
            return False, "falling_knife_below_10pct"
        if prev_chg_pct > float(cfg["max_prev_change_pct"]):
            return False, "gap_overheated_above_max"

    open_px = float(quote.get("open_price") or 0.0)
    if open_px > 0:
        from_open_pct = ((price / open_px) - 1.0) * 100.0
        if from_open_pct > float(cfg["max_intraday_from_open_pct"]):
            return False, "intraday_overheated_from_open"

    return True, "ok"


class UsPaperTrader:
    """확인 매수 워치리스트 · USD 내장 가상계좌(T+1 옵션) · Alpaca Paper 겸용 자동매매 매니저."""

    def __init__(
        self,
        data_dir: Path,
        *,
        runtime_cfg_loader: Callable[[], Mapping[str, Any]] | None = None,
        env: Mapping[str, str] | None = None,
        alpaca_client: AlpacaPaperClient | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.ledger_path = data_dir / "us_paper_account.json"
        self.audit_path = data_dir / "us_candidate_audit.jsonl"
        self._cfg_loader = runtime_cfg_loader
        self._env = env if env is not None else os.environ
        self._alpaca_override = alpaca_client
        self._lock = threading.Lock()

    def get_config(self) -> dict[str, Any]:
        rcfg = self._cfg_loader() if self._cfg_loader is not None else {}
        return resolve_trader_config(rcfg, self._env)

    def _get_alpaca_client(self) -> AlpacaPaperClient | None:
        if self._alpaca_override is not None:
            return self._alpaca_override
        key = str(self._env.get("ALPACA_API_KEY") or "").strip()
        sec = str(self._env.get("ALPACA_SECRET_KEY") or "").strip()
        if not key or not sec:
            return None
        return AlpacaPaperClient(key, sec, env=self._env)

    def load_state(self) -> dict[str, Any]:
        cfg = self.get_config()
        init_cash = round(float(cfg["initial_cash_usd"]), 2)
        default_state: dict[str, Any] = {
            "initial_cash_usd": init_cash,
            "settled_cash_usd": init_cash,
            "unsettled_proceeds": [],
            "realized_pnl_usd": 0.0,
            "total_reg_fees_usd": 0.0,
            "open_positions": {},
            "watchlist": {},
            "closed_trades": [],
            "updated_at": mcal.now_et().isoformat(),
        }
        if not self.ledger_path.exists():
            return default_state
        try:
            loaded = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return default_state
            for k, v in default_state.items():
                loaded.setdefault(k, v)
            return loaded
        except Exception:
            return default_state

    def save_state(self, state: dict[str, Any]) -> None:
        state["updated_at"] = mcal.now_et().isoformat()
        _atomic_write_json(self.ledger_path, state)

    def record_candidate_audit(self, entry: dict[str, Any]) -> None:
        """매수/스킵 전 후보 종목을 JSONL에 기록하여 장마감 성적표(us_report_sync)가 사후 수익률을 추적하도록 보장."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _update_audit_status(self, alert_id: str, ticker: str, new_status: str, **extra: Any) -> None:
        """워치리스트에서 체결되거나 만료될 때 후보 감사 로그 상태를 보강 기록."""
        self.record_candidate_audit(
            {
                "event_type": "audit_update",
                "alert_id": alert_id,
                "ticker": ticker,
                "decision": new_status,
                "updated_at": mcal.now_et().isoformat(),
                **extra,
            }
        )

    @staticmethod
    def settle_matured_cash(state: dict[str, Any], current_et_date: date) -> float:
        """T+1 결제일이 도래한 매도 대금을 settled_cash_usd로 자동 전환."""
        cur_iso = current_et_date.isoformat()
        pending = state.get("unsettled_proceeds") or []
        still_unsettled: list[dict[str, Any]] = []
        newly_settled = 0.0
        for item in pending:
            if not isinstance(item, dict):
                continue
            s_date = str(item.get("settle_date") or "")
            amt = float(item.get("amount_usd") or 0.0)
            if not s_date or s_date <= cur_iso:
                newly_settled += amt
            else:
                still_unsettled.append(item)
        if newly_settled > 0 or len(still_unsettled) != len(pending):
            state["settled_cash_usd"] = round(float(state.get("settled_cash_usd") or 0.0) + newly_settled, 2)
            state["unsettled_proceeds"] = still_unsettled
        return round(newly_settled, 2)

    def enqueue_candidates(
        self,
        candidates: list[dict[str, Any]],
        quote_lookup: Callable[[str], dict[str, Any] | None],
        *,
        now: datetime | None = None,
        git_commit: str = "unknown",
    ) -> list[dict[str, Any]]:
        """Gemini 분석을 통과한 후보들을 검증하여 확인 매수 워치리스트(Watchlist)에 적재하고 감사 로그 작성."""
        ref = mcal.now_et(now)
        cfg = self.get_config()
        results: list[dict[str, Any]] = []

        with self._lock:
            state = self.load_state()
            self.settle_matured_cash(state, ref.date())
            open_pos = state["open_positions"]
            watchlist = state["watchlist"]

            for cand in candidates:
                ticker = str(cand.get("ticker") or "").strip().upper()
                if not ticker:
                    continue
                alert_id = str(cand.get("alert_id") or f"{ticker}_{int(ref.timestamp())}")
                quote = quote_lookup(ticker) or {}
                ref_price = float(quote.get("price") or 0.0)
                open_px = float(quote.get("open_price") or 0.0)
                prev_close = float(quote.get("prev_close") or 0.0)

                if not cfg["autotrade_enabled"]:
                    reason = "autotrade_disabled"
                    ok = False
                elif ticker in open_pos:
                    reason = "already_holding"
                    ok = False
                else:
                    ok, reason = evaluate_candidate_guards(cand, quote, cfg)

                audit_row = {
                    "event_type": "candidate_evaluated",
                    "alert_id": alert_id,
                    "alert_ts": ref.isoformat(),
                    "et_date": ref.date().isoformat(),
                    "ticker": ticker,
                    "sector": str(cand.get("sector") or "US-General"),
                    "track": str(cand.get("track") or "2nd_core"),
                    "role": str(cand.get("role") or "core"),
                    "direct_revenue_link": bool(cand.get("direct_revenue_link", True)),
                    "catalyst_score": float(cand.get("catalyst_score") or 0.0),
                    "catalyst_title": str(cand.get("catalyst_title") or "")[:180],
                    "ref_price": ref_price,
                    "open_price_at_alert": open_px,
                    "prev_close": prev_close,
                    "market_cap_usd": float(quote.get("market_cap_usd") or 0.0),
                    "avg_dollar_vol_usd": float(quote.get("avg_dollar_vol_usd") or 0.0),
                    "decision": "watchlisted" if ok else "skipped",
                    "skip_reason_hint": "" if ok else reason,
                    "traded": False,
                    "git_commit": git_commit,
                }

                if ok:
                    sched = mcal.get_session_schedule(
                        ref,
                        open_entry_hhmm=cfg["open_entry_et"],
                        entry_cutoff_hhmm=cfg["entry_cutoff_et"],
                        eod_exit_hhmm=cfg["eod_exit_et"],
                    )
                    # 장전/야간에 들어온 후보는 정규장 진입 시작 시각(09:40 ET)부터 만료 타이머 시작
                    if sched.is_trading_day and sched.phase == "regular" and ref.time().replace(tzinfo=None) >= sched.entry_start:
                        watch_anchor = ref
                    else:
                        anchor_date = sched.et_date if (sched.is_trading_day and ref.time().replace(tzinfo=None) < sched.entry_start) else mcal.next_nyse_trading_date(sched.et_date, 1)
                        watch_anchor = datetime.combine(anchor_date, sched.entry_start, tzinfo=mcal.ET)

                    existing_wl = watchlist.get(ticker)
                    if existing_wl is None or float(cand.get("catalyst_score") or 0.0) >= float(existing_wl.get("catalyst_score") or 0.0):
                        # 큐가 꽉 찬 경우 최저 점수 항목 교체
                        max_wl = max(5, int(cfg["max_watchlist_size"]))
                        if ticker not in watchlist and len(watchlist) >= max_wl:
                            lowest_t = min(watchlist.keys(), key=lambda k: float(watchlist[k].get("catalyst_score") or 0.0))
                            if float(cand.get("catalyst_score") or 0.0) > float(watchlist[lowest_t].get("catalyst_score") or 0.0):
                                evicted = watchlist.pop(lowest_t)
                                self._update_audit_status(
                                    str(evicted.get("alert_id") or ""),
                                    lowest_t,
                                    "skipped",
                                    skip_reason_hint="watchlist_evicted_by_higher_score",
                                )
                            else:
                                audit_row["decision"] = "skipped"
                                audit_row["skip_reason_hint"] = "watchlist_full"
                                self.record_candidate_audit(audit_row)
                                results.append(audit_row)
                                continue

                        watchlist[ticker] = {
                            "alert_id": alert_id,
                            "ticker": ticker,
                            "sector": audit_row["sector"],
                            "track": audit_row["track"],
                            "role": audit_row["role"],
                            "direct_revenue_link": audit_row["direct_revenue_link"],
                            "catalyst_score": audit_row["catalyst_score"],
                            "catalyst_title": audit_row["catalyst_title"],
                            "added_at": ref.isoformat(),
                            "watch_anchor_at": watch_anchor.isoformat(),
                            "ref_price": ref_price if sched.phase == "regular" else 0.0,
                            "pre_alert_price": ref_price,
                            "prev_close": prev_close,
                            "git_commit": git_commit,
                        }

                self.record_candidate_audit(audit_row)
                results.append(audit_row)

            self.save_state(state)
        return results

    def step_market_tick(
        self,
        quote_lookup: Callable[[str], dict[str, Any] | None],
        *,
        now: datetime | None = None,
        git_commit: str = "unknown",
    ) -> dict[str, list[dict[str, Any]]]:
        """정규장 루프마다 호출:
        1) 보유 포지션 손절·본전보호·트레일링·실적도박회피·3거래일 만기 청산 먼저 실행(슬롯 확보)
        2) 확인 매수 워치리스트 종목의 시가(`+0.4%`) 및 기준가(`+0.3%`) 양전환 돌파 확인 시 매수 체결
        """
        ref = mcal.now_et(now)
        cfg = self.get_config()
        sched = mcal.get_session_schedule(
            ref,
            open_entry_hhmm=cfg["open_entry_et"],
            entry_cutoff_hhmm=cfg["entry_cutoff_et"],
            eod_exit_hhmm=cfg["eod_exit_et"],
        )

        events: dict[str, list[dict[str, Any]]] = {"entries": [], "exits": [], "expired": []}
        if not sched.is_trading_day or sched.phase != "regular":
            return events

        with self._lock:
            state = self.load_state()
            self.settle_matured_cash(state, sched.et_date)

            # 1단계: 보유 포지션 리스크 관리 및 청산
            exits = self._evaluate_open_positions(state, quote_lookup, cfg, sched, ref)
            events["exits"].extend(exits)

            # 2단계: 확인 매수 워치리스트 감시 및 진입
            if cfg["autotrade_enabled"]:
                entries, expired = self._evaluate_watchlist_entries(
                    state, quote_lookup, cfg, sched, ref, git_commit=git_commit
                )
                events["entries"].extend(entries)
                events["expired"].extend(expired)

            self.save_state(state)

        return events

    def _evaluate_open_positions(
        self,
        state: dict[str, Any],
        quote_lookup: Callable[[str], dict[str, Any] | None],
        cfg: Mapping[str, Any],
        sched: mcal.SessionSchedule,
        ref: datetime,
    ) -> list[dict[str, Any]]:
        exits: list[dict[str, Any]] = []
        open_pos: dict[str, dict[str, Any]] = state["open_positions"]
        cur_time = ref.time().replace(tzinfo=None)

        for ticker in list(open_pos.keys()):
            pos = open_pos[ticker]
            quote = quote_lookup(ticker) or {}
            cur_px = float(quote.get("price") or 0.0)
            if cur_px <= 0:
                continue

            entry_px = float(pos["entry_price"])
            ret_pct = ((cur_px / entry_px) - 1.0) * 100.0
            pos["last_price"] = cur_px
            pos["current_ret_pct"] = round(ret_pct, 3)

            if cur_px > float(pos.get("peak_price") or entry_px):
                pos["peak_price"] = cur_px
            peak_ret = max(float(pos.get("peak_ret_pct") or 0.0), ret_pct)
            pos["peak_ret_pct"] = round(peak_ret, 3)

            be_trig = float(cfg["breakeven_trigger_pct"])
            if be_trig > 0 and peak_ret >= be_trig:
                pos["breakeven_armed"] = True

            tr_arm = float(cfg["trailing_arm_pct"])
            if tr_arm > 0 and peak_ret >= tr_arm:
                pos["trailing_armed"] = True

            entry_d = date.fromisoformat(str(pos.get("entry_et_date") or sched.et_date.isoformat()))
            days_held = mcal.count_nyse_trading_days_held(entry_d, sched.et_date)
            pos["trading_days_held"] = days_held

            exit_reason: str | None = None
            sl_pct = abs(float(cfg["stop_loss_pct"]))
            if sl_pct > 0 and ret_pct <= -sl_pct:
                exit_reason = "stop_loss"
            elif pos.get("trailing_armed") and (peak_ret - ret_pct) >= abs(float(cfg["trailing_pullback_pct"])):
                exit_reason = "trailing_stop"
            elif pos.get("breakeven_armed") and ret_pct <= float(cfg["breakeven_floor_pct"]):
                exit_reason = "breakeven_stop"
            elif cur_time >= sched.eod_exit:
                if bool(cfg.get("avoid_earnings_gamble", True)) and bool(quote.get("earnings_imminent", False)):
                    exit_reason = "earnings_gamble_guard_exit"
                elif bool(cfg.get("eod_exit_enabled", False)):
                    exit_reason = "eod_intraday_exit"
                elif int(cfg["max_hold_days"]) > 0 and days_held >= int(cfg["max_hold_days"]):
                    exit_reason = f"swing_time_exit_{days_held}d"

            if exit_reason is not None:
                closed = self._execute_sell(state, pos, cur_px, quote, cfg, sched, ref, exit_reason)
                exits.append(closed)

        return exits

    def _execute_sell(
        self,
        state: dict[str, Any],
        pos: dict[str, Any],
        raw_price: float,
        quote: Mapping[str, Any],
        cfg: Mapping[str, Any],
        sched: mcal.SessionSchedule,
        ref: datetime,
        exit_reason: str,
    ) -> dict[str, Any]:
        ticker = str(pos["ticker"])
        shares = int(pos["shares"])
        avg_dvol = float(quote.get("avg_dollar_vol_usd") or pos.get("avg_dollar_vol_usd") or 10_000_000.0)

        alpaca_order_id = ""
        if cfg["broker_mode"] == "alpaca_paper":
            try:
                cli = self._get_alpaca_client()
                if cli is not None:
                    resp = cli.submit_marketable_limit_order(
                        ticker=ticker, side="sell", qty=shares, ref_price=raw_price
                    )
                    alpaca_order_id = str(resp.get("id") or "")
            except Exception as exc:
                logger.warning("Alpaca Paper 매도 주문 전송 실패 (내장 원장 동기화 처리): %s", exc)

        fill = compute_us_execution_fill("sell", raw_price, shares, avg_dollar_vol_usd=avg_dvol)
        cost_basis = float(pos["cost_basis_usd"])
        net_proceeds = fill["net_usd"]
        pnl_usd = round(net_proceeds - cost_basis, 2)
        net_ret_pct = round(((net_proceeds / cost_basis) - 1.0) * 100.0, 3) if cost_basis > 0 else 0.0
        giveback_pctp = round(float(pos.get("peak_ret_pct") or 0.0) - net_ret_pct, 3)

        if bool(cfg.get("cash_account_t1_settlement", True)):
            settle_d = mcal.next_nyse_trading_date(sched.et_date, 1).isoformat()
            state["unsettled_proceeds"].append(
                {
                    "ticker": ticker,
                    "amount_usd": net_proceeds,
                    "settle_date": settle_d,
                    "sold_at": ref.isoformat(),
                }
            )
        else:
            state["settled_cash_usd"] = round(float(state["settled_cash_usd"]) + net_proceeds, 2)

        state["realized_pnl_usd"] = round(float(state.get("realized_pnl_usd") or 0.0) + pnl_usd, 2)
        state["total_reg_fees_usd"] = round(float(state.get("total_reg_fees_usd") or 0.0) + fill["reg_fee_usd"], 2)

        closed_record = {
            "ticker": ticker,
            "sector": pos.get("sector", "US-General"),
            "track": pos.get("track", "2nd_core"),
            "role": pos.get("role", "core"),
            "shares": shares,
            "entry_price": pos["entry_price"],
            "exit_price": fill["fill_price"],
            "cost_basis_usd": cost_basis,
            "net_proceeds_usd": net_proceeds,
            "reg_fee_usd": fill["reg_fee_usd"],
            "pnl_usd": pnl_usd,
            "ret_pct": net_ret_pct,
            "peak_ret_pct": float(pos.get("peak_ret_pct") or 0.0),
            "giveback_pctp": giveback_pctp,
            "exit_reason": exit_reason,
            "trading_days_held": int(pos.get("trading_days_held") or 0),
            "entered_at": pos["entered_at"],
            "exited_at": ref.isoformat(),
            "exit_et_date": sched.et_date.isoformat(),
            "broker_mode": cfg["broker_mode"],
            "alpaca_order_id": alpaca_order_id,
            "git_commit": pos.get("git_commit", "unknown"),
            "alert_id": pos.get("alert_id", ""),
        }
        state["open_positions"].pop(ticker, None)
        state["closed_trades"].append(closed_record)
        return closed_record

    def _evaluate_watchlist_entries(
        self,
        state: dict[str, Any],
        quote_lookup: Callable[[str], dict[str, Any] | None],
        cfg: Mapping[str, Any],
        sched: mcal.SessionSchedule,
        ref: datetime,
        *,
        git_commit: str = "unknown",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        entries: list[dict[str, Any]] = []
        expired: list[dict[str, Any]] = []
        watchlist: dict[str, dict[str, Any]] = state["watchlist"]
        open_pos: dict[str, dict[str, Any]] = state["open_positions"]

        # 점수 높은 후보부터 우선 평가
        ordered_tickers = sorted(
            list(watchlist.keys()),
            key=lambda t: float(watchlist[t].get("catalyst_score") or 0.0),
            reverse=True,
        )

        for ticker in ordered_tickers:
            item = watchlist[ticker]
            if ticker in open_pos:
                watchlist.pop(ticker, None)
                continue

            anchor_dt = mcal.parse_iso_dt(str(item.get("watch_anchor_at") or ""), mcal.ET) or ref
            elapsed_min = (ref - anchor_dt).total_seconds() / 60.0
            if elapsed_min > float(cfg["watchlist_expiry_minutes"]) or not sched.can_enter_now:
                if elapsed_min > float(cfg["watchlist_expiry_minutes"]) or ref.time().replace(tzinfo=None) > sched.entry_cutoff:
                    watchlist.pop(ticker, None)
                    exp_info = {
                        "ticker": ticker,
                        "alert_id": item.get("alert_id", ""),
                        "reason": "watch_expired_no_confirm",
                    }
                    expired.append(exp_info)
                    self._update_audit_status(
                        str(item.get("alert_id") or ""),
                        ticker,
                        "skipped",
                        skip_reason_hint="watch_expired_no_confirm",
                    )
                continue

            quote = quote_lookup(ticker) or {}
            cur_px = float(quote.get("price") or 0.0)
            open_px = float(quote.get("open_price") or 0.0)
            prev_close = float(quote.get("prev_close") or item.get("prev_close") or 0.0)
            if cur_px <= 0 or open_px <= 0:
                continue

            # 장전 등록 종목은 첫 정규장 틱에서 기준가(ref_price)를 시가(open_price)로 고정
            if float(item.get("ref_price") or 0.0) <= 0:
                item["ref_price"] = open_px
            ref_px = float(item["ref_price"])

            # 급락/과열 이탈 즉시 제거
            if prev_close > 0:
                prev_chg_pct = ((cur_px / prev_close) - 1.0) * 100.0
                if prev_chg_pct <= -abs(float(cfg["max_prior_drop_pct"])):
                    watchlist.pop(ticker, None)
                    self._update_audit_status(str(item.get("alert_id") or ""), ticker, "skipped", skip_reason_hint="falling_knife_below_10pct")
                    continue
                if prev_chg_pct > float(cfg["max_prev_change_pct"]):
                    watchlist.pop(ticker, None)
                    self._update_audit_status(str(item.get("alert_id") or ""), ticker, "skipped", skip_reason_hint="gap_overheated_above_max")
                    continue
                if prev_chg_pct < float(cfg["min_prev_change_pct"]):
                    # 아직 전일 종가 대비 허용 하한(-3.0%) 아래이면 만료 전까지 대기
                    continue

            from_open_pct = ((cur_px / open_px) - 1.0) * 100.0
            if from_open_pct > float(cfg["max_intraday_from_open_pct"]):
                watchlist.pop(ticker, None)
                self._update_audit_status(str(item.get("alert_id") or ""), ticker, "skipped", skip_reason_hint="intraday_overheated_from_open")
                continue

            # 핵심 확인 매수(Confirmation) 조건: 당일 시가 +0.4% & 기준가 +0.3% 동시 돌파 확인
            req_open_px = open_px * (1.0 + float(cfg["confirm_above_open_pct"]) / 100.0)
            req_ref_px = ref_px * (1.0 + float(cfg["confirm_above_ref_pct"]) / 100.0)
            if cur_px < req_open_px or cur_px < req_ref_px:
                continue

            # 포지션 슬롯 및 가용 결제 현금(T+1) 점검
            if len(open_pos) >= int(cfg["max_positions"]):
                continue

            avail_cash = float(state["settled_cash_usd"])
            target_order_usd = min(float(cfg["order_amount_usd"]), avail_cash)
            avg_dvol = float(quote.get("avg_dollar_vol_usd") or 10_000_000.0)
            est_bps = compute_slippage_bps(avg_dvol)
            est_fill_px = cur_px + max(0.01, cur_px * (est_bps / 10_000.0))
            shares = int(target_order_usd // est_fill_px)
            if shares <= 0:
                watchlist.pop(ticker, None)
                reason = "unsettled_t1_cash_wait" if state.get("unsettled_proceeds") else "insufficient_settled_cash"
                self._update_audit_status(str(item.get("alert_id") or ""), ticker, "skipped", skip_reason_hint=reason)
                continue

            fill = compute_us_execution_fill("buy", cur_px, shares, avg_dollar_vol_usd=avg_dvol)
            if fill["net_usd"] > avail_cash:
                shares -= 1
                if shares <= 0:
                    continue
                fill = compute_us_execution_fill("buy", cur_px, shares, avg_dollar_vol_usd=avg_dvol)

            alpaca_order_id = ""
            if cfg["broker_mode"] == "alpaca_paper":
                try:
                    cli = self._get_alpaca_client()
                    if cli is not None:
                        resp = cli.submit_marketable_limit_order(
                            ticker=ticker, side="buy", qty=shares, ref_price=cur_px
                        )
                        alpaca_order_id = str(resp.get("id") or "")
                except Exception as exc:
                    logger.error("Alpaca Paper 매수 주문 실패 (%s): %s", ticker, exc)
                    continue

            state["settled_cash_usd"] = round(avail_cash - fill["net_usd"], 2)
            pos_record = {
                "ticker": ticker,
                "sector": item.get("sector", "US-General"),
                "track": item.get("track", "2nd_core"),
                "role": item.get("role", "core"),
                "catalyst_score": item.get("catalyst_score", 0.0),
                "catalyst_title": item.get("catalyst_title", ""),
                "shares": shares,
                "entry_price": fill["fill_price"],
                "last_price": cur_px,
                "open_price_at_entry": open_px,
                "ref_price": ref_px,
                "cost_basis_usd": fill["net_usd"],
                "peak_price": fill["fill_price"],
                "peak_ret_pct": 0.0,
                "current_ret_pct": 0.0,
                "breakeven_armed": False,
                "trailing_armed": False,
                "trading_days_held": 0,
                "entry_et_date": sched.et_date.isoformat(),
                "entered_at": ref.isoformat(),
                "avg_dollar_vol_usd": avg_dvol,
                "broker_mode": cfg["broker_mode"],
                "alpaca_order_id": alpaca_order_id,
                "git_commit": item.get("git_commit") or git_commit,
                "alert_id": item.get("alert_id", ""),
            }
            open_pos[ticker] = pos_record
            watchlist.pop(ticker, None)
            entries.append(pos_record)
            self._update_audit_status(
                str(item.get("alert_id") or ""),
                ticker,
                "traded",
                traded=True,
                skip_reason_hint="",
                entry_price=fill["fill_price"],
                entered_at=ref.isoformat(),
            )

        return entries, expired

    def build_account_summary(self, state: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """대시보드 및 일일 성적표용 계좌 자산·수익률 요약 스냅샷 생성 (민감정보 0%)."""
        st = state if state is not None else self.load_state()
        cfg = self.get_config()
        init_cash = float(st.get("initial_cash_usd") or cfg["initial_cash_usd"])
        settled = float(st.get("settled_cash_usd") or 0.0)
        unsettled = sum(float(x.get("amount_usd") or 0.0) for x in (st.get("unsettled_proceeds") or []))
        open_pos = st.get("open_positions") or {}
        pos_mkt_val = 0.0
        pos_cost = 0.0
        for p in open_pos.values():
            sh = int(p.get("shares") or 0)
            px = float(p.get("last_price") or p.get("entry_price") or 0.0)
            pos_mkt_val += sh * px
            pos_cost += float(p.get("cost_basis_usd") or 0.0)

        total_equity = round(settled + unsettled + pos_mkt_val, 2)
        unrealized = round(pos_mkt_val - pos_cost, 2)
        realized = round(float(st.get("realized_pnl_usd") or 0.0), 2)
        total_ret_pct = round(((total_equity / init_cash) - 1.0) * 100.0, 2) if init_cash > 0 else 0.0

        closed = st.get("closed_trades") or []
        wins = sum(1 for t in closed if float(t.get("pnl_usd") or 0.0) > 0)
        win_rate = round((wins / len(closed)) * 100.0, 1) if closed else 0.0

        return {
            "broker_mode": cfg["broker_mode"],
            "cash_account_t1_settlement": bool(cfg["cash_account_t1_settlement"]),
            "initial_cash_usd": round(init_cash, 2),
            "settled_cash_usd": round(settled, 2),
            "unsettled_t1_cash_usd": round(unsettled, 2),
            "positions_market_value_usd": round(pos_mkt_val, 2),
            "total_equity_usd": total_equity,
            "realized_pnl_usd": realized,
            "unrealized_pnl_usd": unrealized,
            "total_return_pct": total_ret_pct,
            "total_reg_fees_usd": round(float(st.get("total_reg_fees_usd") or 0.0), 2),
            "open_positions_count": len(open_pos),
            "watchlist_count": len(st.get("watchlist") or {}),
            "closed_trades_count": len(closed),
            "win_rate_pct": win_rate,
        }
