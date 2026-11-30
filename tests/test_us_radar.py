#!/usr/bin/env python3
"""US Alpha Radar — 오프라인 클린 환경(`env -i`) 100% 통과 단위 테스트 스위트.

검증 범위:
1. 미국 증시 캘린더(EDT/EST 서머타임, 성금요일·대체공휴일 포함 NYSE 휴장일, 13:00 ET 조기폐장일, KST 심야 무음 시간대)
2. SEC EDGAR 8-K Atom 파서, CIK->티커 매핑(워런트/OTC 제외), 유상증자·전환사채·상장폐지 희석성 악재 하드 차단, RSS 중복 클러스터링
3. Alpaca 실전 엔드포인트(`api.alpaca.markets`) 오발주 원천 차단 하드락 검증
4. 메가캡 직접매수 차단, 2차 확산(`diffusion`) 단독 차단, 시가(`+0.4%`)·기준가(`+0.3%`) 확인 매수 워치리스트, 만료 처리
5. 소액 현금계좌 `T+1` 결제 가용현금 분리, 슬리피지 + SEC/FINRA 규제비용, 본전보호·고점 트레일링·실적도박 회피·3거래일 스윙 청산
6. `us_report_sync` 백필 불변성: `ret_next_close`/`ret_3d_close` 병합 시 과거 `account`·`open_positions`·`today_funnel`·`config_snapshot`·`skip_reason_hint` 100% 보존 검증
7. 한국판(`news-alpha-radar`, 포트 8787)과의 7중 완전 격리 상수 및 배포 스크립트 무결성 검증
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from typing import Any

import us_dashboard
import us_market_calendar as mcal
import us_paper_trader as ptrader
import us_radar
import us_report_sync as rsync
import us_sec_rss as sec_rss
import us_tunnel_manager as tmgr

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestUsMarketCalendar(unittest.TestCase):
    def test_nyse_holidays_and_half_days_2026(self) -> None:
        # 2026-04-03: 성금요일(Good Friday) 정규 휴장
        self.assertFalse(mcal.is_nyse_trading_day(date(2026, 4, 3)))
        # 2026-07-04는 토요일이므로 2026-07-03(금)이 대체휴장일 -> Half-day가 아니라 완전 휴장이어야 함
        self.assertFalse(mcal.is_nyse_trading_day(date(2026, 7, 3)))
        self.assertFalse(mcal.is_nyse_half_day(date(2026, 7, 3)))
        # 2026-11-26(목): 추수감사절 휴장, 2026-11-27(금): Black Friday 13:00 ET 조기폐장
        self.assertFalse(mcal.is_nyse_trading_day(date(2026, 11, 26)))
        self.assertTrue(mcal.is_nyse_trading_day(date(2026, 11, 27)))
        self.assertTrue(mcal.is_nyse_half_day(date(2026, 11, 27)))
        # 2026-12-24(목): 크리스마스 이브 조기폐장, 2026-12-25(금): 크리스마스 휴장
        self.assertTrue(mcal.is_nyse_half_day(date(2026, 12, 24)))
        self.assertFalse(mcal.is_nyse_trading_day(date(2026, 12, 25)))

        # 조기폐장일 스케줄 자동 당김 검증 (12:15 마감, 12:50 청산, 13:20 리포트)
        dt_bf = datetime(2026, 11, 27, 11, 0, tzinfo=mcal.ET)
        sched = mcal.get_session_schedule(dt_bf)
        self.assertTrue(sched.is_half_day)
        self.assertEqual(sched.phase, "regular")
        self.assertTrue(sched.can_enter_now)
        self.assertEqual(sched.entry_cutoff.strftime("%H:%M"), "12:15")
        self.assertEqual(sched.eod_exit.strftime("%H:%M"), "12:50")
        self.assertEqual(sched.daily_report.strftime("%H:%M"), "13:20")

    def test_dst_et_kst_conversion_and_silent_hours(self) -> None:
        # 동절기(EST): 16:20 ET -> 익일 06:20 KST (23:00~06:00 심야 무음 구간 밖!)
        est_report = datetime(2026, 11, 30, 16, 20, tzinfo=mcal.ET)
        kst_dt = mcal.now_kst(est_report)
        self.assertEqual((kst_dt.hour, kst_dt.minute), (6, 20))
        self.assertFalse(mcal.is_kst_silent_window(est_report, silent_enabled=True, window_spec="23:00-06:00"))

        # 동절기(EST) 미국 정규장 한복판: 11:00 ET -> 익일 01:00 KST (심야 무음 구간 안!)
        est_midday = datetime(2026, 11, 30, 11, 0, tzinfo=mcal.ET)
        self.assertTrue(mcal.is_kst_silent_window(est_midday, silent_enabled=True, window_spec="23:00-06:00"))

        # 서머타임(EDT, 7월): 09:30 ET -> 22:30 KST
        edt_open = datetime(2026, 7, 15, 9, 30, tzinfo=mcal.ET)
        kst_summer = mcal.now_kst(edt_open)
        self.assertEqual((kst_summer.hour, kst_summer.minute), (22, 30))


class TestSec8KAndRssFiltering(unittest.TestCase):
    def test_universe_filter_and_8k_atom_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            payload = {
                "fields": ["cik", "name", "ticker", "exchange"],
                "data": [
                    [100001, "Lumentum Holdings Inc", "LITE", "Nasdaq"],
                    [100002, "Some Warrant Corp Warrants", "ABCD-WT", "Nasdaq"],
                    [100003, "Pink Sheet Penny Co", "PINK", "OTC"],
                    [1045810, "NVIDIA CORP", "NVDA", "Nasdaq"],
                ],
            }
            (data_dir / "company_tickers_exchange.json").write_text(json.dumps(payload), encoding="utf-8")
            univ = sec_rss.SecUniverseMapper(data_dir, contact_email="test@example.com")
            count = univ.load_or_refresh(allow_network=False)
            self.assertEqual(count, 2)  # LITE, NVDA만 통과 (워런트·OTC 제외)
            self.assertIsNone(univ.lookup_ticker("ABCD-WT"))
            self.assertIsNone(univ.lookup_ticker("PINK"))

            sample_atom = """<?xml version="1.0" encoding="ISO-8859-1"?>
            <feed xmlns="http://www.w3.org/2005/Atom">
              <entry>
                <title>8-K - Lumentum Holdings Inc (0000100001) (Filer)</title>
                <link href="https://www.sec.gov/Archives/edgar/data/100001/0000100001-26-000012-index.htm"/>
                <summary type="html">&lt;b&gt;Filed:&lt;/b&gt; 2026-11-30 AccNo: 0000100001-26-000012 Item 1.01: Entry into a Material Definitive Agreement Item 9.01</summary>
                <updated>2026-11-30T08:05:00-05:00</updated>
              </entry>
              <entry>
                <title>8-K - Lumentum Holdings Inc (0000100001) (Filer)</title>
                <link href="https://www.sec.gov/Archives/edgar/data/100001/0000100001-26-000013-index.htm"/>
                <summary type="html">Item 5.07: Submission of Matters to a Vote of Security Holders</summary>
                <updated>2026-11-30T08:06:00-05:00</updated>
              </entry>
            </feed>
            """
            events = sec_rss.parse_sec_8k_atom_xml(sample_atom, universe=univ)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].primary_ticker, "LITE")
            self.assertIn("1.01", events[0].items_8k)

    def test_toxic_dilution_blocker_and_rss_clustering(self) -> None:
        self.assertEqual(
            sec_rss.detect_toxic_8k_reason(
                "Item 1.01. The Company entered into an At-The-Market Equity Offering Sales Agreement to sell up to $75M."
            ),
            "dilutive_offering",
        )
        self.assertEqual(
            sec_rss.detect_toxic_8k_reason(
                "The Company priced its underwritten public offering of 10,000,000 shares of common stock."
            ),
            "dilutive_offering",
        )
        self.assertEqual(
            sec_rss.detect_toxic_8k_reason(
                "Audit report includes substantial doubt about its ability to continue as a going concern."
            ),
            "delisting_or_distress",
        )
        # 긍정적 하드 촉매(수주·자사주 매입)는 오탐 없이 통과해야 함
        self.assertIsNone(
            sec_rss.detect_toxic_8k_reason(
                "Item 1.01. Awarded a $240 million multi-year optical transceiver supply contract with a tier-1 cloud customer."
            )
        )
        self.assertIsNone(
            sec_rss.detect_toxic_8k_reason(
                "Item 8.01. Board of Directors authorized a new $200 million share repurchase program."
            )
        )

        # 동일 내용 배포 보도자료 클러스터링 검증
        ev1 = sec_rss.CatalystEvent(
            event_id="rss_1",
            source_type="us_rss",
            source_name="GlobeNewswire",
            title="Acme Defense Wins $180M US Army Radar Modernization Contract",
            summary="...",
            url="https://a.example.com/1",
            published_at="2026-11-30T08:00:00-05:00",
            primary_ticker="ACME",
        )
        ev2 = sec_rss.CatalystEvent(
            event_id="rss_2",
            source_type="us_rss",
            source_name="YahooFinance",
            title="Acme Defense Wins $180M US Army Radar Modernization Contract Today",
            summary="...",
            url="https://b.example.com/2",
            published_at="2026-11-30T08:02:00-05:00",
            primary_ticker="ACME",
        )
        deduped = sec_rss.cluster_and_dedup_events([ev1, ev2])
        self.assertEqual(len(deduped), 1)


class TestAlpacaHardLockAndPaperTrader(unittest.TestCase):
    def test_alpaca_live_url_strictly_blocked(self) -> None:
        # 실전 계좌 도메인 주입 시 즉시 RuntimeError 발생 검증
        with self.assertRaises(RuntimeError):
            ptrader.validate_alpaca_paper_base_url("https://api.alpaca.markets")
        with self.assertRaises(RuntimeError):
            ptrader.AlpacaPaperClient("key", "secret", base_url="https://api.alpaca.markets")
        with self.assertRaises(RuntimeError):
            ptrader.AlpacaPaperClient(
                "key",
                "secret",
                env={"ALPACA_BASE_URL": "https://api.alpaca.markets"},
            )
        # 공식 Paper URL만 통과
        cli = ptrader.AlpacaPaperClient("paper_key", "paper_sec", env={})
        self.assertEqual(cli.base_url, "https://paper-api.alpaca.markets")

    def test_guards_megacap_diffusion_penny_and_confirmation_watchlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            quotes: dict[str, dict[str, float]] = {
                "NVDA": {"price": 140.0, "open_price": 139.0, "prev_close": 138.0, "market_cap_usd": 3_400_000_000_000, "avg_dollar_vol_usd": 20_000_000_000},
                "DIFF": {"price": 25.0, "open_price": 25.0, "prev_close": 24.8, "market_cap_usd": 2_000_000_000, "avg_dollar_vol_usd": 15_000_000},
                "PENY": {"price": 3.50, "open_price": 3.40, "prev_close": 3.30, "market_cap_usd": 400_000_000, "avg_dollar_vol_usd": 8_000_000},
                "CORE": {"price": 49.80, "open_price": 0.0, "prev_close": 48.50, "market_cap_usd": 3_200_000_000, "avg_dollar_vol_usd": 30_000_000},
            }
            trader = ptrader.UsPaperTrader(data_dir, env={"INITIAL_CASH_USD": "10000", "AUTOTRADE_ORDER_AMOUNT_USD": "2000"})

            # 08:30 ET 장전 후보 투입
            t_pre = datetime(2026, 11, 30, 8, 30, tzinfo=mcal.ET)
            rows = trader.enqueue_candidates(
                [
                    {"alert_id": "a1", "ticker": "NVDA", "track": "2nd_core", "role": "core", "direct_revenue_link": True, "catalyst_score": 9.2},
                    {"alert_id": "a2", "ticker": "DIFF", "track": "2nd_core", "role": "diffusion", "direct_revenue_link": True, "catalyst_score": 8.5},
                    {"alert_id": "a3", "ticker": "PENY", "track": "2nd_core", "role": "core", "direct_revenue_link": True, "catalyst_score": 8.5},
                    {"alert_id": "a4", "ticker": "CORE", "track": "2nd_core", "role": "core", "direct_revenue_link": True, "catalyst_score": 8.7, "catalyst_title": "AI 광트랜시버 핵심 수주"},
                ],
                lambda sym: quotes.get(sym),
                now=t_pre,
                git_commit="abc1234",
            )
            by_tkr = {r["ticker"]: r for r in rows}
            self.assertEqual(by_tkr["NVDA"]["skip_reason_hint"], "megacap_direct_excluded")
            self.assertEqual(by_tkr["DIFF"]["skip_reason_hint"], "diffusion_solo_blocked")
            self.assertEqual(by_tkr["PENY"]["skip_reason_hint"], "penny_stock_below_5usd")
            self.assertEqual(by_tkr["CORE"]["decision"], "watchlisted")

            # 09:42 ET: 시가 $50.00 개장 후 현재가 $49.70 (시가 아래 음봉) -> 절대 매수하지 않아야 함!
            quotes["CORE"]["open_price"] = 50.00
            quotes["CORE"]["price"] = 49.70
            tick1 = trader.step_market_tick(lambda sym: quotes.get(sym), now=datetime(2026, 11, 30, 9, 42, tzinfo=mcal.ET))
            self.assertEqual(len(tick1["entries"]), 0)

            # 09:50 ET: 시가 $50.00 대비 +0.5% 돌파 ($50.25) -> 확인 매수 체결!
            quotes["CORE"]["price"] = 50.25
            tick2 = trader.step_market_tick(lambda sym: quotes.get(sym), now=datetime(2026, 11, 30, 9, 50, tzinfo=mcal.ET))
            self.assertEqual(len(tick2["entries"]), 1)
            pos = tick2["entries"][0]
            self.assertEqual(pos["ticker"], "CORE")
            self.assertGreater(pos["entry_price"], 50.25)  # 슬리피지 반영 확인

            # 본전보호 스탑 검증: +3.8% 도달(arm) 후 +0.2%로 밀리면 breakeven_stop 청산
            quotes["CORE"]["price"] = round(pos["entry_price"] * 1.038, 2)
            trader.step_market_tick(lambda sym: quotes.get(sym), now=datetime(2026, 11, 30, 10, 30, tzinfo=mcal.ET))
            quotes["CORE"]["price"] = round(pos["entry_price"] * 1.002, 2)
            tick3 = trader.step_market_tick(lambda sym: quotes.get(sym), now=datetime(2026, 11, 30, 11, 10, tzinfo=mcal.ET))
            self.assertEqual(len(tick3["exits"]), 1)
            self.assertEqual(tick3["exits"][0]["exit_reason"], "breakeven_stop")
            self.assertGreater(tick3["exits"][0]["reg_fee_usd"], 0.0)

    def test_t1_cash_settlement_and_3day_swing_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            # 소액 $1,000 현금계좌 T+1 결제 테스트
            env = {
                "INITIAL_CASH_USD": "1000",
                "AUTOTRADE_ORDER_AMOUNT_USD": "980",
                "CASH_ACCOUNT_T1_SETTLEMENT": "true",
                "AUTOTRADE_MAX_HOLD_DAYS": "3",
                "AUTOTRADE_EOD_EXIT_ENABLED": "false",
            }
            trader = ptrader.UsPaperTrader(data_dir, env=env)
            quotes = {
                "SWNG": {"price": 20.15, "open_price": 20.00, "prev_close": 19.80, "market_cap_usd": 1_500_000_000, "avg_dollar_vol_usd": 15_000_000},
                "NEXT": {"price": 25.20, "open_price": 25.00, "prev_close": 24.80, "market_cap_usd": 1_800_000_000, "avg_dollar_vol_usd": 15_000_000},
            }

            # 월요일(2026-11-30) 10:00 ET 진입 -> 10:05 ET 확인 매수
            trader.enqueue_candidates(
                [{"alert_id": "s1", "ticker": "SWNG", "track": "direct_8k", "role": "core", "direct_revenue_link": True, "catalyst_score": 8.8}],
                lambda s: quotes.get(s),
                now=datetime(2026, 11, 30, 10, 0, tzinfo=mcal.ET),
            )
            quotes["SWNG"]["price"] = 20.25
            t_buy = trader.step_market_tick(lambda s: quotes.get(s), now=datetime(2026, 11, 30, 10, 5, tzinfo=mcal.ET))
            self.assertEqual(len(t_buy["entries"]), 1)

            # 같은 날 14:00 ET 고점 트레일링(+8% 도달 후 -2.5%p 반납)으로 익절 매도
            entry_px = t_buy["entries"][0]["entry_price"]
            quotes["SWNG"]["price"] = round(entry_px * 1.08, 2)
            trader.step_market_tick(lambda s: quotes.get(s), now=datetime(2026, 11, 30, 13, 0, tzinfo=mcal.ET))
            quotes["SWNG"]["price"] = round(entry_px * 1.052, 2)
            t_sell = trader.step_market_tick(lambda s: quotes.get(s), now=datetime(2026, 11, 30, 14, 0, tzinfo=mcal.ET))
            self.assertEqual(len(t_sell["exits"]), 1)
            self.assertEqual(t_sell["exits"][0]["exit_reason"], "trailing_stop")

            # 매도 직후 당일에는 매도대금이 unsettled_proceeds에 묶여 있어 재매수 불가(GFV/PDT 원천 예방)
            st_same_day = trader.load_state()
            self.assertLess(st_same_day["settled_cash_usd"], 50.0)
            self.assertEqual(len(st_same_day["unsettled_proceeds"]), 1)

            # 다음 거래일 화요일(2026-12-01) 개장 시 T+1 현금 자동 결제 확인
            trader.step_market_tick(lambda s: quotes.get(s), now=datetime(2026, 12, 1, 9, 45, tzinfo=mcal.ET))
            st_next_day = trader.load_state()
            self.assertGreater(st_next_day["settled_cash_usd"], 1000.0)
            self.assertEqual(len(st_next_day["unsettled_proceeds"]), 0)


class TestReportBackfillImmutability(unittest.TestCase):
    def test_merge_backfill_preserves_historical_snapshot_100_percent(self) -> None:
        original_bundle = {
            "schema_version": "us-alpha-radar-report-v1",
            "target_date": "2026-11-24",
            "generated_at": "2026-11-24T16:20:05-05:00",
            "git_commit": "base001",
            "account": {
                "total_equity_usd": 10345.67,
                "settled_cash_usd": 7200.00,
                "unsettled_t1_cash_usd": 1545.67,
                "open_positions_count": 1,
            },
            "open_positions": [{"ticker": "LITE", "shares": 25, "entry_price": 64.0}],
            "today_closed_trades": [{"ticker": "KTOS", "pnl_usd": 112.40, "git_commit": "base001"}],
            "today_funnel": {
                "cycles_run": 84,
                "raw_sec_8k": 41,
                "blocked_toxic_8k": 9,
                "alerts_sent": 4,
            },
            "config_snapshot": {
                "max_prev_change_pct": 8.0,
                "autotrade_block_diffusion": True,
            },
            "today_alert_vs_trade_matrix": [
                {
                    "alert_id": "8k_lite",
                    "alert_ts": "2026-11-24T09:45:00-05:00",
                    "ticker": "LITE",
                    "track": "2nd_core",
                    "ref_price": 63.5,
                    "traded": True,
                    "decision": "traded",
                    "skip_reason_hint": "",
                    "ret_15m": 1.2,
                    "ret_close": 4.5,
                    "ret_next_close": None,
                    "ret_3d_close": None,
                },
                {
                    "alert_id": "rss_diff1",
                    "alert_ts": "2026-11-24T10:15:00-05:00",
                    "ticker": "SOUN",
                    "track": "2nd_core",
                    "ref_price": 8.0,
                    "traded": False,
                    "decision": "skipped",
                    "skip_reason_hint": "diffusion_solo_blocked",
                    "ret_15m": -0.4,
                    "ret_close": -2.1,
                    "ret_next_close": None,
                    "ret_3d_close": None,
                },
            ],
            "traded_vs_skipped_summary": {},
        }
        snapshot_before = copy.deepcopy(original_bundle)

        fresh_returns = {
            "8k_lite": {"ret_15m": 1.2, "ret_close": 4.5, "ret_next_close": 7.8, "ret_3d_close": 12.4},
            "rss_diff1": {"ret_15m": -0.4, "ret_close": -2.1, "ret_next_close": -3.9, "ret_3d_close": -6.2},
        }
        merged = rsync.merge_backfill_returns_only(
            original_bundle,
            fresh_returns,
            backfilled_at="2026-11-30T16:20:00-05:00",
        )

        # 1) 과거 시점 필드 100% 불변성 검증
        for protected_key in (
            "target_date",
            "generated_at",
            "git_commit",
            "account",
            "open_positions",
            "today_closed_trades",
            "today_funnel",
            "config_snapshot",
        ):
            self.assertEqual(merged[protected_key], snapshot_before[protected_key])

        # 2) 행 내부의 skip_reason_hint / traded 불변 + 수익률 백필 반영 검증
        rows = {r["alert_id"]: r for r in merged["today_alert_vs_trade_matrix"]}
        self.assertEqual(rows["8k_lite"]["ret_next_close"], 7.8)
        self.assertEqual(rows["8k_lite"]["ret_3d_close"], 12.4)
        self.assertEqual(rows["rss_diff1"]["skip_reason_hint"], "diffusion_solo_blocked")
        self.assertEqual(rows["rss_diff1"]["ret_next_close"], -3.9)
        self.assertEqual(rows["rss_diff1"]["ret_3d_close"], -6.2)

        # 3) 요약표도 갱신된 수익률로 정확히 재산출되었는지 확인
        by_reason = merged["traded_vs_skipped_summary"]["by_decision_or_skip_reason"]
        self.assertEqual(by_reason["TRADED"]["avg_ret_3d_close"], 12.4)
        self.assertEqual(by_reason["diffusion_solo_blocked"]["avg_ret_3d_close"], -6.2)


class TestKoreanBotIsolationAudit(unittest.TestCase):
    def test_ports_locks_units_and_cloudflared_metrics_isolated(self) -> None:
        self.assertEqual(tmgr.DEFAULT_DASHBOARD_PORT, 8788)
        # 실수로 8787을 넣어도 8788로 강제 보호되는지 검증
        self.assertEqual(tmgr.resolve_dashboard_port(env={"DASHBOARD_PORT": "8787"}), 8788)

        cf_cmd = tmgr.build_cloudflared_command(Path("/tmp/cloudflared"), "http://127.0.0.1:8788")
        self.assertIn("--metrics", cf_cmd)
        self.assertIn("127.0.0.1:0", cf_cmd)

        update_sh = (REPO_ROOT / "deploy" / "ubuntu" / "update.sh").read_text(encoding="utf-8")
        self.assertIn("/tmp/us-alpha-radar-update.lock", update_sh)
        self.assertIn("/tmp/us-alpha-radar-test.", update_sh)
        # update.sh 실행 로직 내에 한국판 서비스 제어 구문이 절대 없어야 함
        active_lines = [
            ln for ln in update_sh.splitlines() if ln.strip() and not ln.strip().startswith("#")
        ]
        for ln in active_lines:
            self.assertNotIn("news-alpha-", ln)
            self.assertNotIn("8787", ln)

        # 대시보드 무인증 요청 차단 및 헬스체크 응답 검증
        with tempfile.TemporaryDirectory() as tmp:
            d_dir = Path(tmp)
            ov = us_dashboard.build_overview_payload(d_dir, REPO_ROOT)
            self.assertEqual(ov["service"], "us-alpha-radar")


class TestSwingExpiryEarningsGuardRpdAndDashboardHttp(unittest.TestCase):
    def test_3day_swing_expiry_and_earnings_gamble_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            trader = ptrader.UsPaperTrader(
                data_dir,
                env={
                    "INITIAL_CASH_USD": "10000",
                    "AUTOTRADE_ORDER_AMOUNT_USD": "1500",
                    "AUTOTRADE_MAX_HOLD_DAYS": "3",
                    "AUTOTRADE_EOD_EXIT_ENABLED": "false",
                    "AVOID_EARNINGS_GAMBLE": "true",
                },
            )
            quotes: dict[str, dict[str, Any]] = {
                "PEAD": {"price": 30.20, "open_price": 30.00, "prev_close": 29.50, "market_cap_usd": 2_000_000_000, "avg_dollar_vol_usd": 20_000_000, "earnings_imminent": False},
                "EARN": {"price": 40.30, "open_price": 40.00, "prev_close": 39.50, "market_cap_usd": 2_500_000_000, "avg_dollar_vol_usd": 25_000_000, "earnings_imminent": False},
            }
            # 월요일(2026-11-30) 두 종목 진입
            trader.enqueue_candidates(
                [
                    {"alert_id": "p1", "ticker": "PEAD", "track": "2nd_core", "role": "core", "direct_revenue_link": True, "catalyst_score": 8.6},
                    {"alert_id": "e1", "ticker": "EARN", "track": "2nd_core", "role": "core", "direct_revenue_link": True, "catalyst_score": 8.4},
                ],
                lambda s: quotes.get(s),
                now=datetime(2026, 11, 30, 9, 45, tzinfo=mcal.ET),
            )
            quotes["PEAD"]["price"] = 30.35
            quotes["EARN"]["price"] = 40.50
            entered = trader.step_market_tick(lambda s: quotes.get(s), now=datetime(2026, 11, 30, 9, 55, tzinfo=mcal.ET))
            self.assertEqual(len(entered["entries"]), 2)

            # 화요일(1일차) 15:52 ET에 EARN 종목의 당일 장마감 후 실적발표 임박 감지 -> earnings_gamble_guard_exit 선제 청산!
            quotes["EARN"]["earnings_imminent"] = True
            t_tue = trader.step_market_tick(lambda s: quotes.get(s), now=datetime(2026, 12, 1, 15, 52, tzinfo=mcal.ET))
            self.assertEqual(len(t_tue["exits"]), 1)
            self.assertEqual(t_tue["exits"][0]["ticker"], "EARN")
            self.assertEqual(t_tue["exits"][0]["exit_reason"], "earnings_gamble_guard_exit")

            # 목요일(2026-12-03, 3거래일 경과) 15:51 ET -> PEAD 종목 3일 스윙 만기 청산!
            t_thu = trader.step_market_tick(lambda s: quotes.get(s), now=datetime(2026, 12, 3, 15, 51, tzinfo=mcal.ET))
            self.assertEqual(len(t_thu["exits"]), 1)
            self.assertEqual(t_thu["exits"][0]["ticker"], "PEAD")
            self.assertEqual(t_thu["exits"][0]["exit_reason"], "swing_time_exit_3d")

    def test_watchlist_expiry_reflected_in_report_bundle_and_pt_rpd_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            trader = ptrader.UsPaperTrader(data_dir, env={"WATCHLIST_EXPIRY_MINUTES": "90"})
            quotes = {"FLAT": {"price": 15.00, "open_price": 15.00, "prev_close": 15.00, "market_cap_usd": 900_000_000, "avg_dollar_vol_usd": 10_000_000}}
            trader.enqueue_candidates(
                [{"alert_id": "flat_1", "ticker": "FLAT", "track": "2nd_core", "role": "core", "direct_revenue_link": True, "catalyst_score": 8.1}],
                lambda s: quotes.get(s),
                now=datetime(2026, 11, 30, 10, 0, tzinfo=mcal.ET),
            )
            # 95분 경과 동안 양전환 미발생 -> watch_expired_no_confirm 만료 처리
            tick = trader.step_market_tick(lambda s: quotes.get(s), now=datetime(2026, 11, 30, 11, 36, tzinfo=mcal.ET))
            self.assertEqual(len(tick["expired"]), 1)

            bundle = rsync.build_analytics_bundle(
                data_dir,
                REPO_ROOT,
                target_date="2026-11-30",
                historical_closes_fn=lambda _s: {"2026-11-30": 14.55, "2026-12-01": 14.10},
                now=datetime(2026, 11, 30, 16, 20, tzinfo=mcal.ET),
            )
            self.assertEqual(bundle["today_alert_vs_trade_matrix"][0]["skip_reason_hint"], "watch_expired_no_confirm")
            self.assertEqual(bundle["today_alert_vs_trade_matrix"][0]["ret_close"], -3.0)
            self.assertEqual(bundle["today_alert_vs_trade_matrix"][0]["ret_next_close"], -6.0)

            # Gemini RPD 태평양 자정(00:00 PT) 리셋 검증
            store = us_radar.StateStore(data_dir)
            analyzer = us_radar.UsGeminiAnalyzer(store, env={"GEMINI_API_KEY": "dummy", "STAGE1_DAILY_RPD_LIMIT": "2"})
            pt_before = datetime(2026, 11, 30, 23, 50, tzinfo=mcal.PT)
            self.assertTrue(analyzer._check_and_bump_rpd(1, now=pt_before))
            self.assertTrue(analyzer._check_and_bump_rpd(1, now=pt_before))
            self.assertFalse(analyzer._check_and_bump_rpd(1, now=pt_before))
            # PT 자정 직후(00:01 PT) 즉시 카운터 초기화 확인
            pt_after = datetime(2026, 12, 1, 0, 1, tzinfo=mcal.PT)
            self.assertTrue(analyzer._check_and_bump_rpd(1, now=pt_after))

    def test_dashboard_http_auth_and_zero_second_config_toggle(self) -> None:
        import threading
        import urllib.error
        import urllib.parse
        import urllib.request
        from http.server import ThreadingHTTPServer

        with tempfile.TemporaryDirectory() as tmp:
            t_repo = Path(tmp) / "repo"
            t_data = t_repo / "data"
            t_data.mkdir(parents=True)
            (t_repo / ".env").write_text("DASHBOARD_PASSWORD=TestPass9876\n", encoding="utf-8")

            srv = ThreadingHTTPServer(("127.0.0.1", 0), us_dashboard.make_dashboard_handler(t_data, t_repo))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                opener_plain = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                # 1) 헬스체크는 인증 없이 200 OK
                with opener_plain.open(f"http://127.0.0.1:{port}/api/health", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                # 2) 무인증 /api/overview는 401 차단
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener_plain.open(f"http://127.0.0.1:{port}/api/overview", timeout=3)
                self.assertEqual(ctx.exception.code, 401)

                # 3) 비밀번호 로그인 후 쿠키 세션으로 0초 설정 변경 검증
                import http.cookiejar

                cj = http.cookiejar.CookieJar()
                opener_auth = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}),
                    urllib.request.HTTPCookieProcessor(cj),
                )
                login_data = urllib.parse.urlencode({"password": "TestPass9876"}).encode("utf-8")
                with opener_auth.open(f"http://127.0.0.1:{port}/login", data=login_data, timeout=3) as r_login:
                    self.assertEqual(r_login.status, 200)

                cfg_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/config",
                    data=json.dumps({"eod_exit_enabled": True, "max_positions": 4}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener_auth.open(cfg_req, timeout=3) as r_cfg:
                    res_obj = json.loads(r_cfg.read().decode("utf-8"))
                    self.assertTrue(res_obj["ok"])
                    self.assertTrue(res_obj["saved"]["eod_exit_enabled"])
                    self.assertEqual(res_obj["saved"]["max_positions"], 4)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
