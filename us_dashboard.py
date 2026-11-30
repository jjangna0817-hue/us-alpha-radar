#!/usr/bin/env python3
"""US Alpha Radar — 포트 8788 전용 웹 감독·제어 대시보드 (외부 패키지 0개, 모바일 반응형).

주요 기능:
1. 포트 `8788` 바인딩 고정 (한국판 `8787`과 100% 분리)
2. `DASHBOARD_PASSWORD` 기반 HMAC 서명 쿠키 인증으로 외부 터널 노출 시 무단 접속 원천 차단
3. USD 자산(`settled` / `T+1 unsettled`), 보유 스윙 포지션, 확인 매수 워치리스트, 스킵 사유별 성적표 실시간 조회
4. 코드 수정·재배포 없이 즉시 반영되는 0초 전략 파라미터 토글(`runtime_config.json`) 및 `us-alpha-radar-logs` 토큰 설정 지원
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import http.cookies
import json
import logging
import os
import subprocess
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import us_market_calendar as mcal
import us_radar
import us_report_sync
import us_tunnel_manager
from us_paper_trader import UsPaperTrader

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("us_alpha_dashboard")

REPO_DIR = Path(__file__).resolve().parent
COOKIE_NAME = "us_alpha_sess"

ALLOWED_BOOL_KEYS = frozenset(
    {
        "autotrade_enabled",
        "autotrade_block_diffusion",
        "autotrade_allow_direct_8k",
        "cash_account_t1_settlement",
        "eod_exit_enabled",
        "avoid_earnings_gamble",
        "tunnel_enabled",
    }
)
ALLOWED_FLOAT_KEYS = frozenset(
    {
        "order_amount_usd",
        "min_prev_change_pct",
        "max_prev_change_pct",
        "max_prior_drop_pct",
        "max_intraday_from_open_pct",
        "confirm_above_open_pct",
        "confirm_above_ref_pct",
        "stop_loss_pct",
        "breakeven_trigger_pct",
        "breakeven_floor_pct",
        "trailing_arm_pct",
        "trailing_pullback_pct",
        "min_catalyst_score",
    }
)
ALLOWED_INT_KEYS = frozenset({"max_positions", "max_hold_days", "watchlist_expiry_minutes"})


def _expected_password(repo_dir: Path) -> str:
    env_path = repo_dir / ".env"
    return (os.getenv("DASHBOARD_PASSWORD") or us_radar.read_dotenv_value(env_path, "DASHBOARD_PASSWORD")).strip()


def _make_session_token(password: str) -> str:
    return hmac.new(password.encode("utf-8"), b"us-alpha-radar-8788-auth", hashlib.sha256).hexdigest()


def build_overview_payload(data_dir: Path, repo_dir: Path = REPO_DIR) -> dict[str, Any]:
    """대시보드 메인 화면 렌더링을 위한 통합 상태 JSON 생성."""
    now_e = mcal.now_et()
    now_k = mcal.now_kst(now_e)
    trader = UsPaperTrader(
        data_dir,
        runtime_cfg_loader=lambda: us_radar.load_runtime_config(data_dir),
    )
    ledger = trader.load_state()
    cfg = trader.get_config()
    sched = mcal.get_session_schedule(
        now_e,
        open_entry_hhmm=cfg["open_entry_et"],
        entry_cutoff_hhmm=cfg["entry_cutoff_et"],
        eod_exit_hhmm=cfg["eod_exit_et"],
    )
    bundle = us_report_sync.build_analytics_bundle(data_dir, repo_dir, target_date=sched.et_date.isoformat(), now=now_e)
    gh_cfg = us_report_sync.resolve_github_sync_config(repo_dir)
    sync_state = us_report_sync._load_sync_state(data_dir)
    tunnel_st = us_tunnel_manager.read_tunnel_status(data_dir, now=now_e)

    return {
        "service": "us-alpha-radar",
        "git_commit": us_radar.resolve_git_commit(repo_dir),
        "clock": {
            "et": now_e.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "kst": now_k.strftime("%Y-%m-%d %H:%M:%S KST"),
            "phase": sched.phase,
            "is_trading_day": sched.is_trading_day,
            "is_half_day": sched.is_half_day,
            "can_enter_now": sched.can_enter_now,
        },
        "account": bundle["account"],
        "open_positions": bundle["open_positions"],
        "watchlist": bundle["watchlist_snapshot"],
        "recent_closed_trades": list(reversed((ledger.get("closed_trades") or [])[-20:])),
        "traded_vs_skipped_summary": bundle["traded_vs_skipped_summary"],
        "today_funnel": bundle["today_funnel"],
        "by_commit": bundle["by_commit"],
        "config": cfg,
        "tunnel": {
            "state": tunnel_st.get("state"),
            "alive": tunnel_st.get("alive"),
            "url": tunnel_st.get("url"),
        },
        "github_sync": {
            "configured": gh_cfg["configured"],
            "repo": gh_cfg["repo"],
            "token_masked": gh_cfg["token_masked"],
            "last_synced_at": sync_state.get("last_synced_at"),
            "last_sync_error": sync_state.get("last_sync_error"),
        },
    }


LOGIN_HTML = """<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>US Alpha Radar (:8788) — 로그인</title>
  <style>
    body{margin:0;background:#0b1220;color:#e5e7eb;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center}
    .card{background:#131c2e;border:1px solid #24324d;border-radius:14px;padding:28px;width:min(90vw,360px);box-shadow:0 16px 40px rgba(0,0,0,.45)}
    h1{margin:0 0 8px;font-size:20px}
    p{margin:0 0 18px;color:#9ca3af;font-size:13px}
    input{width:100%;box-sizing:border-box;padding:11px 12px;border-radius:8px;border:1px solid #334155;background:#0b1220;color:#fff;font-size:15px;margin-bottom:12px}
    button{width:100%;padding:11px;border:0;border-radius:8px;background:#2563eb;color:#fff;font-weight:600;font-size:15px;cursor:pointer}
    .err{color:#f87171;font-size:13px;margin-bottom:10px}
  </style>
</head>
<body>
  <form class="card" method="POST" action="/login">
    <h1>🇺🇸 US Alpha Radar</h1>
    <p>미국장 모의자동매매 감독 콘솔 (Port 8788)</p>
    __ERROR__
    <input type="password" name="password" placeholder="대시보드 비밀번호 입력 (텔레그램 /pw)" autofocus required>
    <button type="submit">접속하기</button>
  </form>
</body>
</html>
"""

DASHBOARD_HTML = """<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>US Alpha Radar (:8788)</title>
  <style>
    :root{--bg:#0b1220;--panel:#131c2e;--line:#24324d;--txt:#e5e7eb;--muted:#94a3b8;--accent:#3b82f6;--up:#22c55e;--dn:#ef4444}
    body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;padding:14px}
    .wrap{max-width:1120px;margin:0 auto}
    header{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;margin-bottom:14px;padding:14px 16px;background:var(--panel);border:1px solid var(--line);border-radius:12px}
    .badge{display:inline-block;padding:3px 9px;border-radius:999px;font-size:12px;font-weight:600;background:#1e293b;border:1px solid #334155}
    .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px;margin-bottom:14px}
    .card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:14px}
    .kpi-label{font-size:12px;color:var(--muted)}
    .kpi-val{font-size:22px;font-weight:700;margin-top:4px}
    h2{margin:0 0 10px;font-size:16px}
    table{width:100%;border-collapse:collapse;font-size:13px}
    th,td{padding:8px 6px;border-bottom:1px solid #1e293b;text-align:left}
    th{color:var(--muted);font-weight:600}
    .up{color:var(--up)} .dn{color:var(--dn)}
    .form-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}
    label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted)}
    input[type=number],input[type=text],input[type=password]{padding:8px;border-radius:7px;border:1px solid #334155;background:#0b1220;color:#fff}
    .chk{flex-direction:row;align-items:center;gap:8px;color:var(--txt);font-size:13px;padding:6px 0}
    button{padding:9px 14px;border-radius:8px;border:0;background:var(--accent);color:#fff;font-weight:600;cursor:pointer}
    button.sec{background:#334155}
    .msg{font-size:13px;color:#93c5fd;margin-left:8px}
  </style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <strong style="font-size:18px">🇺🇸 US Alpha Radar</strong>
      <span class="badge" id="commitBadge">...</span>
      <span class="badge" id="phaseBadge">...</span>
    </div>
    <div style="font-size:12px;color:var(--muted)" id="clockBox">로딩 중...</div>
  </header>

  <div class="grid" id="kpiGrid"></div>

  <div class="card">
    <h2>🛡 보유 스윙 포지션 (PEAD)</h2>
    <div style="overflow-x:auto"><table id="posTable"><thead><tr><th>티커</th><th>트랙</th><th>수량</th><th>진입가</th><th>현재가</th><th>수익률</th><th>고점</th><th>본전보호</th><th>보유일</th></tr></thead><tbody></tbody></table></div>
  </div>

  <div class="card">
    <h2>👀 확인 매수 워치리스트 (09:40 ET 이후 시가 & 기준가 돌파 감시)</h2>
    <div style="overflow-x:auto"><table id="wlTable"><thead><tr><th>티커</th><th>트랙</th><th>점수</th><th>기준가</th><th>전일종가</th><th>촉매 요약</th></tr></thead><tbody></tbody></table></div>
  </div>

  <div class="card">
    <h2>📊 최근 청산 내역</h2>
    <div style="overflow-x:auto"><table id="closedTable"><thead><tr><th>티커</th><th>트랙</th><th>진입→청산</th><th>실현손익($)</th><th>수익률</th><th>고점</th><th>청산사유</th><th>버전</th></tr></thead><tbody></tbody></table></div>
  </div>

  <div class="card">
    <h2>⚙️ 0초 전략 파라미터 토글 (즉시 반영 · 롤백 방법 A)</h2>
    <div class="form-grid" style="margin-bottom:12px">
      <label class="chk"><input type="checkbox" id="c_autotrade_enabled"> 모의 자동매매 가동</label>
      <label class="chk"><input type="checkbox" id="c_autotrade_block_diffusion"> 2차 파급(확산) 단독 차단</label>
      <label class="chk"><input type="checkbox" id="c_autotrade_allow_direct_8k"> 중소형 직접 8-K 진입 허용</label>
      <label class="chk"><input type="checkbox" id="c_cash_account_t1_settlement"> T+1 현금결제 시뮬레이션</label>
      <label class="chk"><input type="checkbox" id="c_eod_exit_enabled"> 당일 청산 모드 (OFF=3일 스윙)</label>
      <label class="chk"><input type="checkbox" id="c_avoid_earnings_gamble"> 실적발표 도박 선제청산 가드</label>
    </div>
    <div class="form-grid">
      <label>1회 주문금액 ($)<input type="number" step="50" id="f_order_amount_usd"></label>
      <label>최대 보유 종목수<input type="number" step="1" id="f_max_positions"></label>
      <label>최대 보유 거래일수<input type="number" step="1" id="f_max_hold_days"></label>
      <label>전일대비 하한 (%)<input type="number" step="0.5" id="f_min_prev_change_pct"></label>
      <label>전일대비 상한 (%)<input type="number" step="0.5" id="f_max_prev_change_pct"></label>
      <label>시가대비 과열상한 (%)<input type="number" step="0.5" id="f_max_intraday_from_open_pct"></label>
      <label>확인매수 시가돌파 (%)<input type="number" step="0.1" id="f_confirm_above_open_pct"></label>
      <label>확인매수 기준가돌파 (%)<input type="number" step="0.1" id="f_confirm_above_ref_pct"></label>
      <label>손절폭 (%)<input type="number" step="0.2" id="f_stop_loss_pct"></label>
      <label>본전보호 가동 (%)<input type="number" step="0.2" id="f_breakeven_trigger_pct"></label>
      <label>본전보호 바닥 (%)<input type="number" step="0.1" id="f_breakeven_floor_pct"></label>
      <label>트레일링 가동 (%)<input type="number" step="0.5" id="f_trailing_arm_pct"></label>
      <label>트레일링 반납폭 (%p)<input type="number" step="0.2" id="f_trailing_pullback_pct"></label>
    </div>
    <div style="margin-top:12px">
      <button onclick="saveConfig()">설정 즉시 저장</button>
      <button class="sec" onclick="triggerUpdate()">GitHub 최신코드 업데이트</button>
      <span class="msg" id="cfgMsg"></span>
    </div>
  </div>

  <div class="card">
    <h2>🗂 비공개 성적표 저장소(`us-alpha-radar-logs`) 연동</h2>
    <div class="form-grid">
      <label>저장소 (owner/repo)<input type="text" id="gh_repo"></label>
      <label>GitHub Fine-grained Token (Contents Read/Write)<input type="password" id="gh_token" placeholder="변경 시에만 입력"></label>
    </div>
    <div style="margin-top:12px">
      <button onclick="saveGithub(false)">토큰 저장</button>
      <button class="sec" onclick="saveGithub(true)">지금 성적표 즉시 백업</button>
      <span class="msg" id="ghMsg"></span>
    </div>
  </div>
</div>

<script>
const BOOL_KEYS=['autotrade_enabled','autotrade_block_diffusion','autotrade_allow_direct_8k','cash_account_t1_settlement','eod_exit_enabled','avoid_earnings_gamble'];
const NUM_KEYS=['order_amount_usd','max_positions','max_hold_days','min_prev_change_pct','max_prev_change_pct','max_intraday_from_open_pct','confirm_above_open_pct','confirm_above_ref_pct','stop_loss_pct','breakeven_trigger_pct','breakeven_floor_pct','trailing_arm_pct','trailing_pullback_pct'];
let formInitialized=false;

function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function fmtUsd(v){const n=Number(v||0);return (n<0?'-':'')+'$'+Math.abs(n).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});}
function clsPnl(v){return Number(v||0)>=0?'up':'dn';}

async function refresh(){
  const r=await fetch('/api/overview');
  if(r.status===401){location.reload();return;}
  const d=await r.json();
  document.getElementById('commitBadge').textContent='commit '+d.git_commit+' · '+d.account.broker_mode;
  document.getElementById('phaseBadge').textContent='US '+d.clock.phase.toUpperCase()+(d.clock.is_half_day?' (HALF-DAY)':'');
  document.getElementById('clockBox').textContent=d.clock.et+' | '+d.clock.kst;

  const a=d.account;
  document.getElementById('kpiGrid').innerHTML=`
    <div class="card" style="margin:0"><div class="kpi-label">총 자산 (Total Equity)</div><div class="kpi-val">${fmtUsd(a.total_equity_usd)} <span class="${clsPnl(a.total_return_pct)}" style="font-size:14px">(${a.total_return_pct>=0?'+':''}${a.total_return_pct}%)</span></div></div>
    <div class="card" style="margin:0"><div class="kpi-label">가용 결제현금 / T+1 대기</div><div class="kpi-val" style="font-size:18px">${fmtUsd(a.settled_cash_usd)} <span style="color:#94a3b8;font-size:13px">/ ${fmtUsd(a.unsettled_t1_cash_usd)}</span></div></div>
    <div class="card" style="margin:0"><div class="kpi-label">누적 실현손익 / 평가손익</div><div class="kpi-val" style="font-size:18px"><span class="${clsPnl(a.realized_pnl_usd)}">${fmtUsd(a.realized_pnl_usd)}</span> / <span class="${clsPnl(a.unrealized_pnl_usd)}">${fmtUsd(a.unrealized_pnl_usd)}</span></div></div>
    <div class="card" style="margin:0"><div class="kpi-label">누적 승률 / 청산 건수</div><div class="kpi-val" style="font-size:18px">${a.win_rate_pct}% <span style="color:#94a3b8;font-size:13px">(${a.closed_trades_count}건 · 규제비 ${fmtUsd(a.total_reg_fees_usd)})</span></div></div>
  `;

  const posRows=(d.open_positions||[]).map(p=>`<tr><td><b>$${esc(p.ticker)}</b></td><td>${esc(p.track)}</td><td>${p.shares}</td><td>$${Number(p.entry_price).toFixed(2)}</td><td>$${Number(p.last_price||p.entry_price).toFixed(2)}</td><td class="${clsPnl(p.current_ret_pct)}">${Number(p.current_ret_pct||0).toFixed(2)}%</td><td>+${Number(p.peak_ret_pct||0).toFixed(2)}%</td><td>${p.breakeven_armed?'ON':'-'}</td><td>${p.trading_days_held||0}d</td></tr>`).join('');
  document.querySelector('#posTable tbody').innerHTML=posRows||'<tr><td colspan="9" style="color:#94a3b8">보유 중인 포지션이 없습니다.</td></tr>';

  const wlRows=(d.watchlist||[]).map(w=>`<tr><td><b>$${esc(w.ticker)}</b></td><td>${esc(w.track)}</td><td>${Number(w.catalyst_score||0).toFixed(1)}</td><td>$${Number(w.ref_price||w.pre_alert_price||0).toFixed(2)}</td><td>$${Number(w.prev_close||0).toFixed(2)}</td><td>${esc(w.catalyst_title)}</td></tr>`).join('');
  document.querySelector('#wlTable tbody').innerHTML=wlRows||'<tr><td colspan="6" style="color:#94a3b8">대기 중인 확인 매수 종목이 없습니다.</td></tr>';

  const clRows=(d.recent_closed_trades||[]).map(t=>`<tr><td><b>$${esc(t.ticker)}</b></td><td>${esc(t.track)}</td><td>$${Number(t.entry_price).toFixed(2)}→$${Number(t.exit_price).toFixed(2)}</td><td class="${clsPnl(t.pnl_usd)}">${fmtUsd(t.pnl_usd)}</td><td class="${clsPnl(t.ret_pct)}">${Number(t.ret_pct).toFixed(2)}%</td><td>+${Number(t.peak_ret_pct||0).toFixed(2)}%</td><td>${esc(t.exit_reason)}</td><td><code>${esc(t.git_commit)}</code></td></tr>`).join('');
  document.querySelector('#closedTable tbody').innerHTML=clRows||'<tr><td colspan="8" style="color:#94a3b8">청산 내역이 아직 없습니다.</td></tr>';

  if(!formInitialized){
    BOOL_KEYS.forEach(k=>{const el=document.getElementById('c_'+k);if(el)el.checked=Boolean(d.config[k]);});
    NUM_KEYS.forEach(k=>{const el=document.getElementById('f_'+k);if(el)el.value=d.config[k];});
    document.getElementById('gh_repo').value=d.github_sync.repo||'';
    formInitialized=true;
  }
}

async function saveConfig(){
  const body={};
  BOOL_KEYS.forEach(k=>body[k]=document.getElementById('c_'+k).checked);
  NUM_KEYS.forEach(k=>body[k]=Number(document.getElementById('f_'+k).value));
  const r=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const res=await r.json();
  document.getElementById('cfgMsg').textContent=res.ok?'저장 완료 (즉시 반영됨)':'오류: '+(res.error||'');
  refresh();
}

async function triggerUpdate(){
  document.getElementById('cfgMsg').textContent='업데이트 확인 중...';
  const r=await fetch('/api/update',{method:'POST'});
  const res=await r.json();
  document.getElementById('cfgMsg').textContent=res.message||res.status||'완료';
}

async function saveGithub(syncNow){
  const body={repo:document.getElementById('gh_repo').value,token:document.getElementById('gh_token').value,sync_now:syncNow};
  const r=await fetch('/api/github-sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const res=await r.json();
  document.getElementById('ghMsg').textContent=res.ok?(syncNow?'GitHub 성적표 백업 완료!':'토큰 저장 완료!'):('안내: '+(res.error||''));
  document.getElementById('gh_token').value='';
}

refresh();
setInterval(refresh,15000);
</script>
</body>
</html>
"""


def make_dashboard_handler(data_dir: Path, repo_dir: Path = REPO_DIR) -> type[BaseHTTPRequestHandler]:
    class UsDashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _is_authenticated(self) -> bool:
            pw = _expected_password(repo_dir)
            if not pw:
                return True
            raw_cookie = self.headers.get("Cookie") or ""
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return False
            morsel = jar.get(COOKIE_NAME)
            if morsel is None:
                return False
            return hmac.compare_digest(morsel.value, _make_session_token(pw))

        def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, text: str, status: int = HTTPStatus.OK, set_cookie: str | None = None) -> None:
            raw = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/health":
                self._send_json({"ok": True, "service": "us-alpha-dashboard"})
                return

            if not self._is_authenticated():
                if parsed.path.startswith("/api/"):
                    self._send_json({"ok": False, "error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                else:
                    self._send_html(LOGIN_HTML.replace("__ERROR__", ""))
                return

            if parsed.path == "/api/overview":
                self._send_json(build_overview_payload(data_dir, repo_dir))
                return

            self._send_html(DASHBOARD_HTML)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            length = min(65536, int(self.headers.get("Content-Length") or 0))
            body_bytes = self.rfile.read(length) if length > 0 else b""

            if parsed.path == "/login":
                form = urllib.parse.parse_qs(body_bytes.decode("utf-8", errors="replace"))
                submitted = (form.get("password") or [""])[0].strip()
                pw = _expected_password(repo_dir)
                if not pw or hmac.compare_digest(submitted, pw):
                    tok = _make_session_token(pw) if pw else "open"
                    cookie = f"{COOKIE_NAME}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
                    self.send_response(HTTPStatus.SEE_OTHER)
                    self.send_header("Location", "/")
                    self.send_header("Set-Cookie", cookie)
                    self.end_headers()
                else:
                    err_div = '<div class="err">비밀번호가 일치하지 않습니다.</div>'
                    self._send_html(LOGIN_HTML.replace("__ERROR__", err_div), status=HTTPStatus.UNAUTHORIZED)
                return

            if not self._is_authenticated():
                self._send_json({"ok": False, "error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return

            try:
                payload = json.loads(body_bytes.decode("utf-8", errors="replace")) if body_bytes else {}
            except ValueError:
                self._send_json({"ok": False, "error": "invalid_json"}, status=HTTPStatus.BAD_REQUEST)
                return

            if parsed.path == "/api/config":
                updates: dict[str, Any] = {}
                for k, v in payload.items():
                    if k in ALLOWED_BOOL_KEYS:
                        updates[k] = bool(v)
                    elif k in ALLOWED_FLOAT_KEYS:
                        updates[k] = float(v)
                    elif k in ALLOWED_INT_KEYS:
                        updates[k] = int(v)
                saved = us_radar.save_runtime_config(data_dir, updates)
                self._send_json({"ok": True, "saved": saved})
                return

            if parsed.path == "/api/github-sync":
                try:
                    cfg = us_report_sync.save_github_sync_settings(
                        repo_dir / ".env",
                        token=payload.get("token"),
                        repo=payload.get("repo"),
                    )
                    if payload.get("sync_now"):
                        res = us_report_sync.sync_report_to_github(data_dir, repo_dir)
                        res.pop("bundle", None)
                        self._send_json(res)
                    else:
                        self._send_json({"ok": True, "configured": cfg["configured"], "repo": cfg["repo"]})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

            if parsed.path == "/api/update":
                script = repo_dir / "deploy" / "ubuntu" / "update.sh"
                if not script.exists():
                    self._send_json({"ok": False, "message": "update.sh 스크립트를 찾을 수 없습니다."})
                    return
                try:
                    proc = subprocess.run(
                        ["bash", str(script), "--defer-dashboard"],
                        capture_output=True,
                        text=True,
                        timeout=45,
                        check=False,
                    )
                    out_tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-1:]
                    self._send_json({"ok": proc.returncode == 0, "message": out_tail[0] if out_tail else "업데이트 점검 완료"})
                except Exception as exc:
                    self._send_json({"ok": False, "message": str(exc)[:150]})
                return

            self._send_json({"ok": False, "error": "not_found"}, status=HTTPStatus.NOT_FOUND)

    return UsDashboardHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="US Alpha Radar Web Dashboard (Port 8788)")
    parser.add_argument("--host", default="")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--data-dir", default=str(REPO_DIR / "data"))
    args = parser.parse_args(argv)

    env_path = REPO_DIR / ".env"
    us_radar.load_dotenv_into_environ(env_path, override=False)
    us_tunnel_manager.ensure_dashboard_password(env_path)

    host = (args.host or os.getenv("DASHBOARD_HOST") or "0.0.0.0").strip()
    port = args.port if args.port > 0 else us_tunnel_manager.resolve_dashboard_port(env_path)
    if port == 8787:
        port = 8788

    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    server = ThreadingHTTPServer((host, port), make_dashboard_handler(data_dir, REPO_DIR))
    logger.info("US Alpha Radar 웹 대시보드 가동 시작: http://%s:%d (한국판 8787과 완전 격리)", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
