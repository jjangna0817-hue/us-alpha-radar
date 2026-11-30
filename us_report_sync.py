#!/usr/bin/env python3
"""US Alpha Radar — 일일 전수 대조 성적표 생성 · 무결성 백필 병합 · 비공개 GitHub(`us-alpha-radar-logs`) 자동 백업.

핵심 설계 원칙:
1. 외부 패키지 0개 (Python 3.11+ 표준 라이브러리 전용), 민감정보(API 키·비밀번호·채팅 ID·터널 URL) 0% 포함.
2. 전수 사후 수익률 추적:
   - 실제 매수한 종목뿐 아니라 스킵한 모든 후보(`diffusion_solo_blocked`, `watch_expired_no_confirm`, `gap_overheated_above_max` 등)의
     `ret_15m`, `ret_close`, `ret_next_close`, `ret_3d_close`를 측정해 필터의 기대값 기여도를 수치로 검증합니다.
3. 백필 덮어쓰기 원천 차단 (`merge_backfill_returns_only`):
   - `T-1 ~ T-3` 과거 거래일 리포트를 백필할 때 당시의 `account`, `open_positions`, `today_funnel`,
     `config_snapshot`, `skip_reason_hint`, `git_commit`, `today_closed_trades`는 단 1필드도 건드리지 않고
     오직 사후 수익률(`ret_15m`, `ret_close`, `ret_next_close`, `ret_3d_close`)과 사유별 평균 수익률 표만 병합 갱신합니다.
"""

from __future__ import annotations

import base64
import copy
import html
import json
import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

import us_market_calendar as mcal
import us_radar
from us_paper_trader import UsPaperTrader

logger = logging.getLogger("us_alpha_report_sync")

DEFAULT_GITHUB_REPORT_REPO = "jjangna0817-hue/us-alpha-radar-logs"
DEFAULT_DAILY_REPORT_TIME_ET = "16:20"
GITHUB_API_BASE = "https://api.github.com"
RETURN_FIELDS = ("ret_15m", "ret_close", "ret_next_close", "ret_3d_close")

_SYNC_LOCK = threading.Lock()


def _avg_or_none(vals: list[float]) -> float | None:
    return round(sum(vals) / len(vals), 3) if vals else None


def resolve_github_sync_config(repo_dir: Path | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """환경변수 또는 .env에서 GITHUB_REPORT_TOKEN 및 GITHUB_REPORT_REPO 안전 조회."""
    src_env = env if env is not None else os.environ
    env_file = (repo_dir / ".env") if repo_dir is not None else Path(".env")
    token = (
        str(src_env.get("GITHUB_REPORT_TOKEN") or "")
        or us_radar.read_dotenv_value(env_file, "GITHUB_REPORT_TOKEN")
    ).strip()

    repo = (
        str(src_env.get("GITHUB_REPORT_REPO") or "")
        or us_radar.read_dotenv_value(env_file, "GITHUB_REPORT_REPO")
        or DEFAULT_GITHUB_REPORT_REPO
    ).strip()
    if repo.startswith("https://github.com/"):
        repo = repo[len("https://github.com/") :].strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    if "/" not in repo:
        repo = DEFAULT_GITHUB_REPORT_REPO

    masked = (token[:7] + "****" + token[-4:]) if len(token) > 12 else ("****" if token else "")
    return {
        "configured": bool(token and "/" in repo),
        "token": token,
        "token_masked": masked,
        "repo": repo,
    }


def save_github_sync_settings(
    env_path: Path,
    *,
    token: str | None = None,
    repo: str | None = None,
) -> dict[str, Any]:
    """웹 대시보드에서 입력한 GitHub 백업 토큰·저장소명을 주석 보존하며 .env(0600)에 저장."""
    cur = resolve_github_sync_config(env_path.parent)
    new_token = cur["token"] if (token is None or not str(token).strip()) else str(token).strip()
    new_repo = str(repo).strip() if (repo is not None and str(repo).strip()) else cur["repo"]
    if new_repo.startswith("https://github.com/"):
        new_repo = new_repo[len("https://github.com/") :].strip("/")
    if new_repo.endswith(".git"):
        new_repo = new_repo[:-4]
    if "/" not in new_repo:
        raise ValueError("저장소 형식은 'owner/repo' 이어야 합니다 (예: jjangna0817-hue/us-alpha-radar-logs).")

    updates: dict[str, str] = {"GITHUB_REPORT_REPO": new_repo}
    if new_token:
        updates["GITHUB_REPORT_TOKEN"] = new_token

    lines: list[str] = []
    seen_keys: set[str] = set()
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = raw.strip()
            if s and not s.startswith("#") and "=" in s:
                k = s.split("=", 1)[0].strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                if k in updates:
                    lines.append(f"{k}={updates[k]}")
                    seen_keys.add(k)
                    continue
            lines.append(raw)
    for k, v in updates.items():
        if k not in seen_keys:
            lines.append(f"{k}={v}")

    us_radar.atomic_write_text(env_path, "\n".join(lines) + "\n", mode=0o600)
    for k, v in updates.items():
        os.environ[k] = v
    return resolve_github_sync_config(env_path.parent)


def _load_sync_state(data_dir: Path) -> dict[str, Any]:
    p = data_dir / "report_sync_state.json"
    if not p.exists():
        return {}
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _save_sync_state(data_dir: Path, state: Mapping[str, Any]) -> None:
    us_radar.atomic_write_text(
        data_dir / "report_sync_state.json",
        json.dumps(dict(state), ensure_ascii=False, indent=2) + "\n",
    )


def _local_report_cache_path(data_dir: Path, target_date: str) -> Path:
    return data_dir / "daily_reports" / f"{target_date}.json"


def save_local_daily_bundle(data_dir: Path, target_date: str, bundle: Mapping[str, Any]) -> None:
    us_radar.atomic_write_text(
        _local_report_cache_path(data_dir, target_date),
        json.dumps(dict(bundle), ensure_ascii=False, indent=2) + "\n",
    )


def load_local_daily_bundle(data_dir: Path, target_date: str) -> dict[str, Any] | None:
    p = _local_report_cache_path(data_dir, target_date)
    if not p.exists():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def summarize_traded_vs_skipped(matrix: list[dict[str, Any]]) -> dict[str, Any]:
    """후보 전수 행렬(matrix)로부터 매수군 vs 스킵 사유별 평균 사후 수익률 요약표 산출."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_track: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for row in matrix:
        bucket = "TRADED" if bool(row.get("traded")) else (str(row.get("skip_reason_hint") or "skipped_other"))
        groups[bucket].append(row)
        trk = str(row.get("track") or "2nd_core")
        by_track[trk].append(row)

    def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {"count": len(rows)}
        for fld in RETURN_FIELDS:
            vals = [float(r[fld]) for r in rows if r.get(fld) is not None]
            out[f"avg_{fld}"] = _avg_or_none(vals)
            out[f"measured_{fld}"] = len(vals)
        return out

    return {
        "by_decision_or_skip_reason": {k: _agg(v) for k, v in sorted(groups.items())},
        "by_track": {k: _agg(v) for k, v in sorted(by_track.items())},
    }


def _load_audit_matrix_for_date(
    data_dir: Path,
    target_date: str,
    *,
    historical_closes_fn: Callable[[str], dict[str, float]] | None = None,
) -> list[dict[str, Any]]:
    """us_candidate_audit.jsonl에서 target_date(ET) 후보들을 복원하고 +15m/종가/익일/+3일 수익률을 계산."""
    audit_path = data_dir / "us_candidate_audit.jsonl"
    if not audit_path.exists():
        return []

    base_rows: dict[str, dict[str, Any]] = {}
    updates: dict[str, dict[str, Any]] = {}
    for line in audit_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        aid = str(rec.get("alert_id") or "")
        if not aid:
            continue
        if rec.get("event_type") == "candidate_evaluated" and str(rec.get("et_date") or "") == target_date:
            base_rows[aid] = rec
        elif rec.get("event_type") == "audit_update":
            updates[aid] = rec

    post_15m_store = us_radar.StateStore(data_dir).load_post_returns()
    t_date_obj = date.fromisoformat(target_date)
    next_1d_iso = mcal.next_nyse_trading_date(t_date_obj, 1).isoformat()
    next_3d_iso = mcal.next_nyse_trading_date(t_date_obj, 3).isoformat()

    closes_cache: dict[str, dict[str, float]] = {}

    def _closes_for(sym: str) -> dict[str, float]:
        if sym not in closes_cache:
            closes_cache[sym] = historical_closes_fn(sym) if historical_closes_fn is not None else {}
        return closes_cache[sym]

    matrix: list[dict[str, Any]] = []
    for aid, row in base_rows.items():
        upd = updates.get(aid) or {}
        ticker = str(row.get("ticker") or "").upper()
        ref_px = float(row.get("ref_price") or 0.0)
        traded = bool(upd.get("traded", row.get("traded", False)))
        decision = str(upd.get("decision") or row.get("decision") or "skipped")
        skip_hint = "" if traded else str(upd.get("skip_reason_hint") or row.get("skip_reason_hint") or ("untriggered_watchlist" if decision == "watchlisted" else "skipped"))

        p15 = (post_15m_store.get(aid) or {}).get("ret_15m")
        ret_15m = round(float(p15), 3) if p15 is not None else None
        ret_close = None
        ret_next_close = None
        ret_3d_close = None

        if ref_px > 0 and ticker:
            hist = _closes_for(ticker)
            if target_date in hist and hist[target_date] > 0:
                ret_close = round(((hist[target_date] / ref_px) - 1.0) * 100.0, 3)
            if next_1d_iso in hist and hist[next_1d_iso] > 0:
                ret_next_close = round(((hist[next_1d_iso] / ref_px) - 1.0) * 100.0, 3)
            if next_3d_iso in hist and hist[next_3d_iso] > 0:
                ret_3d_close = round(((hist[next_3d_iso] / ref_px) - 1.0) * 100.0, 3)

        matrix.append(
            {
                "alert_id": aid,
                "alert_ts": row.get("alert_ts", ""),
                "ticker": ticker,
                "sector": row.get("sector", "US-General"),
                "track": row.get("track", "2nd_core"),
                "role": row.get("role", "core"),
                "catalyst_score": row.get("catalyst_score", 0.0),
                "catalyst_title": row.get("catalyst_title", ""),
                "ref_price": ref_px,
                "traded": traded,
                "decision": "traded" if traded else decision,
                "skip_reason_hint": skip_hint,
                "ret_15m": ret_15m,
                "ret_close": ret_close,
                "ret_next_close": ret_next_close,
                "ret_3d_close": ret_3d_close,
                "git_commit": row.get("git_commit", "unknown"),
            }
        )

    return matrix


def _summarize_funnel_for_date(data_dir: Path, target_date: str) -> dict[str, Any]:
    trace_path = data_dir / "trace.jsonl"
    summary: dict[str, Any] = {
        "cycles_run": 0,
        "raw_sec_8k": 0,
        "raw_rss": 0,
        "blocked_toxic_8k": 0,
        "blocked_non_catalyst_8k": 0,
        "deduped_fresh": 0,
        "candidates_evaluated": 0,
        "watchlisted_count": 0,
        "alerts_sent": 0,
        "skip_reasons": {},
    }
    if not trace_path.exists():
        return summary

    skip_agg: dict[str, int] = defaultdict(int)
    for line in trace_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or str(rec.get("et_date") or "") != target_date:
            continue
        summary["cycles_run"] += 1
        for k in (
            "raw_sec_8k",
            "raw_rss",
            "blocked_toxic_8k",
            "blocked_non_catalyst_8k",
            "deduped_fresh",
            "candidates_evaluated",
            "watchlisted_count",
            "alerts_sent",
        ):
            summary[k] += int(rec.get(k) or 0)
        for sk, cnt in (rec.get("skip_reasons") or {}).items():
            skip_agg[str(sk)] += int(cnt or 0)

    summary["skip_reasons"] = dict(sorted(skip_agg.items(), key=lambda x: (-x[1], x[0])))
    return summary


def _summarize_by_commit(closed_trades: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tr in closed_trades:
        sha = str(tr.get("git_commit") or "unknown")
        buckets[sha].append(tr)

    out: dict[str, dict[str, Any]] = {}
    for sha, rows in buckets.items():
        wins = sum(1 for r in rows if float(r.get("pnl_usd") or 0.0) > 0)
        pnl_sum = round(sum(float(r.get("pnl_usd") or 0.0) for r in rows), 2)
        avg_ret = _avg_or_none([float(r.get("ret_pct") or 0.0) for r in rows]) or 0.0
        avg_giveback = _avg_or_none([float(r.get("giveback_pctp") or 0.0) for r in rows]) or 0.0
        out[sha] = {
            "trades": len(rows),
            "wins": wins,
            "losses": len(rows) - wins,
            "win_rate_pct": round((wins / len(rows)) * 100.0, 1) if rows else 0.0,
            "realized_pnl_usd": pnl_sum,
            "avg_ret_pct": avg_ret,
            "avg_giveback_pctp": avg_giveback,
        }
    return out


def build_analytics_bundle(
    data_dir: Path,
    repo_dir: Path = us_radar.REPO_DIR,
    *,
    target_date: str | None = None,
    historical_closes_fn: Callable[[str], dict[str, float]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """당일 계좌·포지션·체결·전수 스킵 대조·퍼널·버전별 누적 성적 통합 JSON 번들 생성 (민감정보 0%)."""
    ref = mcal.now_et(now)
    t_date = (target_date or ref.date().isoformat()).strip()
    trader = UsPaperTrader(
        data_dir,
        runtime_cfg_loader=lambda: us_radar.load_runtime_config(data_dir),
    )
    ledger = trader.load_state()
    account_summary = trader.build_account_summary(ledger)
    cfg_snapshot = trader.get_config()

    all_closed: list[dict[str, Any]] = list(ledger.get("closed_trades") or [])
    today_closed = [t for t in all_closed if str(t.get("exit_et_date") or "") == t_date]

    matrix = _load_audit_matrix_for_date(
        data_dir,
        t_date,
        historical_closes_fn=historical_closes_fn,
    )

    return {
        "schema_version": "us-alpha-radar-report-v1",
        "target_date": t_date,
        "generated_at": ref.isoformat(),
        "git_commit": us_radar.resolve_git_commit(repo_dir),
        "account": account_summary,
        "open_positions": list((ledger.get("open_positions") or {}).values()),
        "watchlist_snapshot": list((ledger.get("watchlist") or {}).values()),
        "today_closed_trades": today_closed,
        "today_alert_vs_trade_matrix": matrix,
        "traded_vs_skipped_summary": summarize_traded_vs_skipped(matrix),
        "today_funnel": _summarize_funnel_for_date(data_dir, t_date),
        "by_commit": _summarize_by_commit(all_closed),
        "config_snapshot": cfg_snapshot,
    }


def merge_backfill_returns_only(
    existing_bundle: Mapping[str, Any],
    fresh_returns_by_key: Mapping[str, Mapping[str, float | None]],
    *,
    backfilled_at: str | None = None,
) -> dict[str, Any]:
    """과거 거래일 성적표에 사후 수익률(`ret_15m`, `ret_close`, `ret_next_close`, `ret_3d_close`)만 병합하는 순수 함수.

    보장 불변성 (한국판 백필 교훈 반영):
    - 과거 시점의 `account`, `open_positions`, `watchlist_snapshot`, `today_funnel`,
      `config_snapshot`, `today_closed_trades`, `git_commit`, 각 행의 `skip_reason_hint` 및 `traded`는
      절대 덮어쓰지 않고 100% 원본 그대로 유지합니다!
    """
    merged: dict[str, Any] = copy.deepcopy(dict(existing_bundle))
    old_matrix = merged.get("today_alert_vs_trade_matrix") or []
    updated_matrix: list[dict[str, Any]] = []

    for row in old_matrix:
        nrow = copy.deepcopy(dict(row))
        aid = str(nrow.get("alert_id") or "")
        alt_key = f"{nrow.get('alert_ts', '')}::{nrow.get('ticker', '')}"
        fresh_vals = fresh_returns_by_key.get(aid) or fresh_returns_by_key.get(alt_key)
        if fresh_vals is not None:
            for fld in RETURN_FIELDS:
                if fresh_vals.get(fld) is not None:
                    nrow[fld] = fresh_vals[fld]
        updated_matrix.append(nrow)

    merged["today_alert_vs_trade_matrix"] = updated_matrix
    merged["traded_vs_skipped_summary"] = summarize_traded_vs_skipped(updated_matrix)
    merged["backfilled_at"] = backfilled_at or mcal.now_et().isoformat()
    return merged


def extract_return_lookup_from_matrix(matrix: list[dict[str, Any]]) -> dict[str, dict[str, float | None]]:
    """신규 조회한 matrix에서 alert_id 기준 사후 수익률 딕셔너리만 추출."""
    out: dict[str, dict[str, float | None]] = {}
    for r in matrix:
        aid = str(r.get("alert_id") or "")
        alt_key = f"{r.get('alert_ts', '')}::{r.get('ticker', '')}"
        vals = {fld: r.get(fld) for fld in RETURN_FIELDS}
        if aid:
            out[aid] = vals
        out[alt_key] = vals
    return out


def format_report_markdown(bundle: Mapping[str, Any]) -> str:
    """비공개 로그 저장소(`reports/YYYY-MM-DD.md`)용 마크다운 일일 성적표 포맷팅."""
    acc = bundle.get("account") or {}
    t_date = bundle.get("target_date", "")
    commit = bundle.get("git_commit", "unknown")
    funnel = bundle.get("today_funnel") or {}

    lines = [
        f"# 🇺🇸 US Alpha Radar — Daily Report ({t_date})",
        "",
        f"- **Generated (ET)**: `{bundle.get('generated_at', '')}`",
        f"- **Version Commit**: `{commit}` | **Broker Mode**: `{acc.get('broker_mode', 'builtin_paper')}` (`T+1={acc.get('cash_account_t1_settlement')}`)",
        "",
        "## 1. Account Summary (USD)",
        "",
        "| Total Equity | Settled Cash | Unsettled (T+1) | Realized PnL | Unrealized PnL | Total Return | Win Rate |",
        "|---|---|---|---|---|---|---|",
        (
            f"| `${acc.get('total_equity_usd', 0):,.2f}` "
            f"| `${acc.get('settled_cash_usd', 0):,.2f}` "
            f"| `${acc.get('unsettled_t1_cash_usd', 0):,.2f}` "
            f"| `${acc.get('realized_pnl_usd', 0):+,.2f}` "
            f"| `${acc.get('unrealized_pnl_usd', 0):+,.2f}` "
            f"| `{acc.get('total_return_pct', 0):+.2f}%` "
            f"| `{acc.get('win_rate_pct', 0):.1f}%` ({acc.get('closed_trades_count', 0)}건) |"
        ),
        "",
        "## 2. Today's Closed Trades",
        "",
    ]

    closed = bundle.get("today_closed_trades") or []
    if not closed:
        lines.append("_당일 청산된 포지션이 없습니다._\n")
    else:
        lines.extend(
            [
                "| Ticker | Track | Shares | Entry -> Exit | Net PnL ($) | Net Ret (%) | Peak (%) | Giveback (%p) | Exit Reason | Commit |",
                "|---|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for tr in closed:
            lines.append(
                f"| `{tr['ticker']}` | `{tr.get('track')}` | {tr['shares']} "
                f"| `${tr['entry_price']:.2f}` -> `${tr['exit_price']:.2f}` "
                f"| `${tr['pnl_usd']:+.2f}` | `{tr['ret_pct']:+.2f}%` "
                f"| `{tr['peak_ret_pct']:+.2f}%` | `{tr['giveback_pctp']:+.2f}%p` "
                f"| `{tr['exit_reason']}` | `{tr.get('git_commit', '')}` |"
            )
        lines.append("")

    lines.extend(["## 3. Open Swing Positions (Overnight PEAD)", ""])
    open_pos = bundle.get("open_positions") or []
    if not open_pos:
        lines.append("_보유 중인 오버나잇 포지션이 없습니다._\n")
    else:
        lines.extend(
            [
                "| Ticker | Track | Shares | Entry | Last | Ret (%) | Peak (%) | Breakeven Armed | Days Held |",
                "|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for p in open_pos:
            lines.append(
                f"| `{p['ticker']}` | `{p.get('track')}` | {p['shares']} "
                f"| `${p['entry_price']:.2f}` | `${p.get('last_price', p['entry_price']):.2f}` "
                f"| `{p.get('current_ret_pct', 0):+.2f}%` | `{p.get('peak_ret_pct', 0):+.2f}%` "
                f"| `{bool(p.get('breakeven_armed'))}` | `{p.get('trading_days_held', 0)}d` |"
            )
        lines.append("")

    lines.extend(["## 4. Traded vs. Skipped Post-Alert Return Audit (`+15m` / `Close` / `+1d` / `+3d`)", ""])
    tvs = ((bundle.get("traded_vs_skipped_summary") or {}).get("by_decision_or_skip_reason")) or {}
    if not tvs:
        lines.append("_당일 평가된 후보 종목이 없습니다._\n")
    else:
        lines.extend(
            [
                "| Bucket / Skip Reason | Count | Avg +15m | Avg Same Close | Avg Next Close (+1d) | Avg +3d Close |",
                "|---|---|---|---|---|---|",
            ]
        )
        for bucket, st in tvs.items():
            def _fmt(v: Any) -> str:
                return f"`{float(v):+.2f}%`" if v is not None else "—"

            lines.append(
                f"| `{bucket}` | {st['count']} | {_fmt(st.get('avg_ret_15m'))} "
                f"| {_fmt(st.get('avg_ret_close'))} | {_fmt(st.get('avg_ret_next_close'))} "
                f"| {_fmt(st.get('avg_ret_3d_close'))} |"
            )
        lines.append("")

    lines.extend(
        [
            "## 5. Version (`git_commit`) Cumulative Scorecard & Collection Funnel",
            "",
            f"- **Funnel**: Cycles `{funnel.get('cycles_run', 0)}` | Raw 8-K `{funnel.get('raw_sec_8k', 0)}` | Raw RSS `{funnel.get('raw_rss', 0)}` | Toxic 8-K Blocked `{funnel.get('blocked_toxic_8k', 0)}` | Watchlisted `{funnel.get('watchlisted_count', 0)}` | Alerts `{funnel.get('alerts_sent', 0)}`",
            "",
        ]
    )
    by_commit = bundle.get("by_commit") or {}
    if by_commit:
        lines.extend(
            [
                "| Commit | Trades | Win Rate | Realized PnL ($) | Avg Ret (%) | Avg Giveback (%p) |",
                "|---|---|---|---|---|---|",
            ]
        )
        for sha, cs in by_commit.items():
            lines.append(
                f"| `{sha}` | {cs['trades']} | `{cs['win_rate_pct']:.1f}%` "
                f"| `${cs['realized_pnl_usd']:+.2f}` | `{cs['avg_ret_pct']:+.2f}%` | `{cs['avg_giveback_pctp']:+.2f}%p` |"
            )
        lines.append("")

    return "\n".join(lines) + "\n"


def format_morning_telegram_html(bundle: Mapping[str, Any], *, synced_repo: str = "") -> str:
    """한국시간 아침 06:20 KST(서머타임 05:20 KST) 감독용 1장 요약 성적표 HTML."""
    acc = bundle.get("account") or {}
    t_date = html.escape(str(bundle.get("target_date") or ""))
    closed = bundle.get("today_closed_trades") or []
    open_pos = bundle.get("open_positions") or []
    funnel = bundle.get("today_funnel") or {}
    tvs = ((bundle.get("traded_vs_skipped_summary") or {}).get("by_decision_or_skip_reason")) or {}

    eq = float(acc.get("total_equity_usd") or 0.0)
    tot_ret = float(acc.get("total_return_pct") or 0.0)
    realized = float(acc.get("realized_pnl_usd") or 0.0)
    unreal = float(acc.get("unrealized_pnl_usd") or 0.0)
    settled = float(acc.get("settled_cash_usd") or 0.0)
    unsettled = float(acc.get("unsettled_t1_cash_usd") or 0.0)

    lines = [
        f"🌅 <b>[US Alpha Radar 아침 성적표] {t_date}</b> (<code>{html.escape(str(bundle.get('git_commit') or ''))}</code>)",
        "━━━━━━━━━━━━━━━━━━",
        f"💰 <b>총자산</b>: <b>${eq:,.2f}</b> (<code>{tot_ret:+.2f}%</code>)",
        f"• 실현손익: <code>${realized:+,.2f}</code> | 평가손익: <code>${unreal:+,.2f}</code>",
        f"• 가용현금: <code>${settled:,.2f}</code> (T+1 미결제 <code>${unsettled:,.2f}</code>)",
        f"• 당일청산: <b>{len(closed)}건</b> | 스윙보유: <b>{len(open_pos)}종목</b>",
    ]

    if closed:
        lines.append("\n📊 <b>당일 청산 내역</b>")
        for tr in closed[:5]:
            lines.append(
                f"▸ <b>${html.escape(tr['ticker'])}</b>: <code>${tr['pnl_usd']:+.2f}</code> "
                f"(<code>{tr['ret_pct']:+.2f}%</code>, 고점 <code>+{tr['peak_ret_pct']:.1f}%</code>, {html.escape(tr['exit_reason'])})"
            )

    if open_pos:
        lines.append("\n🛡 <b>보유 스윙 포지션</b>")
        for p in open_pos[:5]:
            be_tag = " [본전보호ON]" if p.get("breakeven_armed") else ""
            lines.append(
                f"▸ <b>${html.escape(p['ticker'])}</b> ({p.get('trading_days_held', 0)}일차): "
                f"<code>{float(p.get('current_ret_pct') or 0.0):+.2f}%</code>{be_tag}"
            )

    if tvs:
        lines.append("\n🔍 <b>매수 vs 스킵 종가 대조</b>")
        for bkt, st in list(tvs.items())[:5]:
            rc = st.get("avg_ret_close")
            rc_txt = f"{float(rc):+.2f}%" if rc is not None else "집계대기"
            lines.append(f"• {html.escape(bkt)} ({st['count']}건): 당일종가 <code>{rc_txt}</code>")

    lines.append(
        f"\n📡 수집 퍼널: 8-K <code>{funnel.get('raw_sec_8k', 0)}</code>(희석차단 <code>{funnel.get('blocked_toxic_8k', 0)}</code>) "
        f"| RSS <code>{funnel.get('raw_rss', 0)}</code> | 감시등록 <code>{funnel.get('watchlisted_count', 0)}</code>"
    )
    if synced_repo:
        lines.append(f"🗂 백업 완료: <code>{html.escape(synced_repo)}</code>")
    return "\n".join(lines)


def _github_get_file_sha_and_bytes(owner_repo: str, rel_path: str, token: str) -> tuple[str | None, bytes | None]:
    url = f"{GITHUB_API_BASE}/repos/{owner_repo}/contents/{urllib.parse.quote(rel_path)}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "USAlphaRadar/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        sha = str(data.get("sha") or "") or None
        content_b64 = str(data.get("content") or "")
        raw_bytes = base64.b64decode(content_b64) if content_b64 else None
        return sha, raw_bytes
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, None
        raise


def _github_put_file(
    *,
    owner_repo: str,
    rel_path: str,
    content_bytes: bytes,
    commit_message: str,
    token: str,
) -> bool:
    sha, existing_bytes = _github_get_file_sha_and_bytes(owner_repo, rel_path, token)
    if existing_bytes is not None and existing_bytes == content_bytes:
        return False

    url = f"{GITHUB_API_BASE}/repos/{owner_repo}/contents/{urllib.parse.quote(rel_path)}"
    payload: dict[str, Any] = {
        "message": commit_message,
        "content": base64.b64encode(content_bytes).decode("ascii"),
    }
    if sha:
        payload["sha"] = sha

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "USAlphaRadar/1.0",
        },
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        return int(getattr(resp, "status", 200)) in (200, 201)


def sync_report_to_github(
    data_dir: Path,
    repo_dir: Path = us_radar.REPO_DIR,
    *,
    target_date: str | None = None,
    backfill_days: int = 3,
    historical_closes_fn: Callable[[str], dict[str, float]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """당일 리포트 생성 + 과거 1~3거래일(`ret_next_close`, `ret_3d_close`) 무결성 병합 백필 후 GitHub 업로드."""
    ref = mcal.now_et(now)
    t_date = (target_date or ref.date().isoformat()).strip()
    closes_fn = historical_closes_fn or us_radar.UsQuoteService().get_historical_closes

    with _SYNC_LOCK:
        bundle_today = build_analytics_bundle(
            data_dir,
            repo_dir,
            target_date=t_date,
            historical_closes_fn=closes_fn,
            now=ref,
        )
        save_local_daily_bundle(data_dir, t_date, bundle_today)

        cfg = resolve_github_sync_config(repo_dir)
        st = _load_sync_state(data_dir)
        if not cfg["configured"]:
            return {
                "ok": False,
                "configured": False,
                "repo": cfg["repo"],
                "bundle": bundle_today,
                "error": "GITHUB_REPORT_TOKEN 미설정 (로컬 저장만 완료)",
            }

        updated_files: list[str] = []
        try:
            json_bytes = (json.dumps(bundle_today, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            md_bytes = format_report_markdown(bundle_today).encode("utf-8")

            if _github_put_file(
                owner_repo=cfg["repo"],
                rel_path=f"reports/{t_date}.json",
                content_bytes=json_bytes,
                commit_message=f"report: update {t_date}.json",
                token=cfg["token"],
            ):
                updated_files.append(f"reports/{t_date}.json")

            if _github_put_file(
                owner_repo=cfg["repo"],
                rel_path=f"reports/{t_date}.md",
                content_bytes=md_bytes,
                commit_message=f"report: update {t_date}.md",
                token=cfg["token"],
            ):
                updated_files.append(f"reports/{t_date}.md")

            if _github_put_file(
                owner_repo=cfg["repo"],
                rel_path="reports/latest.json",
                content_bytes=json_bytes,
                commit_message=f"report: update latest.json ({t_date})",
                token=cfg["token"],
            ):
                updated_files.append("reports/latest.json")

            # 과거 1~3 NYSE 거래일 리포트의 ret_next_close / ret_3d_close 수익률 필드만 안전 병합 백필
            cur_d = date.fromisoformat(t_date)
            for step in range(1, max(0, int(backfill_days)) + 1):
                prev_d = mcal.previous_nyse_trading_date(cur_d, step).isoformat()
                existing_prev = load_local_daily_bundle(data_dir, prev_d)
                if existing_prev is None:
                    _, remote_bytes = _github_get_file_sha_and_bytes(
                        cfg["repo"], f"reports/{prev_d}.json", cfg["token"]
                    )
                    if remote_bytes:
                        try:
                            parsed = json.loads(remote_bytes.decode("utf-8"))
                            if isinstance(parsed, dict):
                                existing_prev = parsed
                        except Exception:
                            existing_prev = None

                if existing_prev is None or str(existing_prev.get("target_date") or "") != prev_d:
                    continue
                if not (existing_prev.get("today_alert_vs_trade_matrix") or []):
                    continue

                fresh_matrix = _load_audit_matrix_for_date(
                    data_dir, prev_d, historical_closes_fn=closes_fn
                )
                if not fresh_matrix:
                    # 로컬 audit JSONL이 로테이션되었더라도 기존 행의 ticker/ref_price로 종가 수익률을 직접 보충
                    recomputed_lookup: dict[str, dict[str, float | None]] = {}
                    p_obj = date.fromisoformat(prev_d)
                    n1_iso = mcal.next_nyse_trading_date(p_obj, 1).isoformat()
                    n3_iso = mcal.next_nyse_trading_date(p_obj, 3).isoformat()
                    for old_row in existing_prev.get("today_alert_vs_trade_matrix") or []:
                        sym = str(old_row.get("ticker") or "").upper()
                        rpx = float(old_row.get("ref_price") or 0.0)
                        aid = str(old_row.get("alert_id") or "")
                        if sym and rpx > 0 and aid:
                            hist = closes_fn(sym)
                            recomputed_lookup[aid] = {
                                "ret_15m": old_row.get("ret_15m"),
                                "ret_close": round(((hist[prev_d] / rpx) - 1.0) * 100.0, 3) if prev_d in hist else None,
                                "ret_next_close": round(((hist[n1_iso] / rpx) - 1.0) * 100.0, 3) if n1_iso in hist else None,
                                "ret_3d_close": round(((hist[n3_iso] / rpx) - 1.0) * 100.0, 3) if n3_iso in hist else None,
                            }
                    return_lookup = recomputed_lookup
                else:
                    return_lookup = extract_return_lookup_from_matrix(fresh_matrix)

                merged_prev = merge_backfill_returns_only(
                    existing_prev,
                    return_lookup,
                    backfilled_at=ref.isoformat(),
                )
                save_local_daily_bundle(data_dir, prev_d, merged_prev)

                prev_json = (json.dumps(merged_prev, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                prev_md = format_report_markdown(merged_prev).encode("utf-8")
                if _github_put_file(
                    owner_repo=cfg["repo"],
                    rel_path=f"reports/{prev_d}.json",
                    content_bytes=prev_json,
                    commit_message=f"report: backfill returns {prev_d}.json",
                    token=cfg["token"],
                ):
                    updated_files.append(f"reports/{prev_d}.json")
                if _github_put_file(
                    owner_repo=cfg["repo"],
                    rel_path=f"reports/{prev_d}.md",
                    content_bytes=prev_md,
                    commit_message=f"report: backfill returns {prev_d}.md",
                    token=cfg["token"],
                ):
                    updated_files.append(f"reports/{prev_d}.md")

            st["last_synced_at"] = ref.isoformat()
            st["last_synced_date"] = t_date
            st["last_sync_error"] = None
            st["repo"] = cfg["repo"]
            _save_sync_state(data_dir, st)
            return {
                "ok": True,
                "configured": True,
                "repo": cfg["repo"],
                "target_date": t_date,
                "updated_files": updated_files,
                "bundle": bundle_today,
            }
        except Exception as exc:
            err = str(exc)[:220]
            st["last_sync_error"] = err
            _save_sync_state(data_dir, st)
            logger.warning("GitHub 성적표 업로드 실패: %s", err)
            return {
                "ok": False,
                "configured": True,
                "repo": cfg["repo"],
                "bundle": bundle_today,
                "error": err,
            }


def maybe_run_daily_report_and_sync(
    *,
    data_dir: Path,
    repo_dir: Path = us_radar.REPO_DIR,
    quote_service: us_radar.UsQuoteService | None = None,
    notifier: us_radar.TelegramNotifier | None = None,
    now: datetime | None = None,
) -> bool:
    """미국 거래일 마감 직후(`16:20 ET`, 조기폐장일 `13:20 ET`) 하루 1회 성적표 백업 및 아침 텔레그램 발송."""
    ref = mcal.now_et(now)
    rpt_hhmm = str(os.getenv("DAILY_REPORT_TIME_ET") or DEFAULT_DAILY_REPORT_TIME_ET).strip()
    sched = mcal.get_session_schedule(ref, daily_report_hhmm=rpt_hhmm)
    if not sched.is_trading_day:
        return False
    if ref.time().replace(tzinfo=None) < sched.daily_report:
        return False

    et_today = sched.et_date.isoformat()
    st = _load_sync_state(data_dir)
    if st.get("last_morning_report_date") == et_today:
        return False

    qs = quote_service or us_radar.UsQuoteService()
    sync_res = sync_report_to_github(
        data_dir,
        repo_dir,
        target_date=et_today,
        historical_closes_fn=qs.get_historical_closes,
        now=ref,
    )
    bundle = sync_res.get("bundle") or build_analytics_bundle(
        data_dir, repo_dir, target_date=et_today, historical_closes_fn=qs.get_historical_closes, now=ref
    )

    tg = notifier or us_radar.TelegramNotifier(repo_dir=repo_dir)
    if tg.is_configured():
        synced_label = sync_res["repo"] if sync_res.get("ok") else ""
        html_msg = format_morning_telegram_html(bundle, synced_repo=synced_label)
        tg.send_html(html_msg, now=ref, is_morning_report=True)

    st = _load_sync_state(data_dir)
    st["last_morning_report_date"] = et_today
    _save_sync_state(data_dir, st)
    return True
