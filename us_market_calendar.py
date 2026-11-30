#!/usr/bin/env python3
"""US Alpha Radar — 미국 증시(NYSE/NASDAQ) 영업일·조기폐장·서머타임(ET/KST/PT) 캘린더 모듈.

외부 패키지 없이 Python 3.11+ 표준 `zoneinfo`만으로:
- 미국 동부시간(`America/New_York`, EST/EDT 서머타임 자동 전환)
- 한국 표준시(`Asia/Seoul`, 심야 무음 알림 시간대 및 아침 성적표 시각 계산)
- 미국 태평양시간(`America/Los_Angeles`, Gemini 무료 RPD 자정 초기화 기준)
- NYSE 정규 휴장일(부활절 기반 성금요일 포함 10대 공휴일 + 주말 대체휴일) 및 조기 폐장일(`13:00 ET` Half-day)을 정밀 판정합니다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")
PT = ZoneInfo("America/Los_Angeles")
UTC = timezone.utc


def now_et(ref: datetime | None = None) -> datetime:
    """현재 또는 기준 시각을 미국 동부시간(America/New_York) timezone-aware datetime으로 반환."""
    if ref is None:
        return datetime.now(ET)
    if ref.tzinfo is None:
        return ref.replace(tzinfo=ET)
    return ref.astimezone(ET)


def now_kst(ref: datetime | None = None) -> datetime:
    """현재 또는 기준 시각을 한국시간(Asia/Seoul) timezone-aware datetime으로 반환."""
    if ref is None:
        return datetime.now(KST)
    if ref.tzinfo is None:
        return ref.replace(tzinfo=KST)
    return ref.astimezone(KST)


def now_pt(ref: datetime | None = None) -> datetime:
    """현재 또는 기준 시각을 태평양시간(America/Los_Angeles, Gemini RPD 리셋 기준)으로 반환."""
    if ref is None:
        return datetime.now(PT)
    if ref.tzinfo is None:
        return ref.replace(tzinfo=PT)
    return ref.astimezone(PT)


def parse_iso_dt(val: str | None, default_tz: ZoneInfo = ET) -> datetime | None:
    """ISO8601 문자열을 파싱하여 default_tz 기준 datetime으로 반환."""
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=default_tz)
    return dt.astimezone(default_tz)


def parse_hhmm(raw: str, fallback: time) -> time:
    """'09:40' 형식 문자열을 datetime.time으로 안전 파싱."""
    if not raw or ":" not in raw:
        return fallback
    parts = raw.strip().split(":", 1)
    try:
        hh = int(parts[0])
        mm = int(parts[1])
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return time(hh, mm)
    except ValueError:
        pass
    return fallback


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """해당 연·월의 n번째 특정 요일(0=월..6=일) 날짜 반환."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """해당 연·월의 마지막 특정 요일 날짜 반환."""
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last_day = nxt - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _observed_holiday(d: date) -> date:
    """NYSE 주말 대체휴일 규칙: 토요일 공휴일은 직전 금요일, 일요일 공휴일은 직후 월요일 휴장."""
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def easter_sunday(year: int) -> date:
    """그레고리력 부활절 일요일 계산 (Anonymous Gregorian / Butcher's algorithm) — 성금요일 산출용."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l_val = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_val) // 451
    month = (h + l_val - 7 * m + 114) // 31
    day = ((h + l_val - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def nyse_holidays_for_year(year: int) -> set[date]:
    """해당 연도의 NYSE 정규 휴장일 집합 반환 (익년 신정이 12/31 금요일로 앞당겨지는 경우 포함)."""
    holidays: set[date] = set()

    # 1. New Year's Day (1/1, 단 1/1이 토요일이면 NYSE는 전년도 12/31에 휴장하지 않는 관례가 있으나,
    #    1/1 일요일 -> 1/2 월요일 휴장. NYSE Rule 7.2 기준 토요일 1/1은 대체휴일 없음)
    nyd = date(year, 1, 1)
    if nyd.weekday() == 6:
        holidays.add(date(year, 1, 2))
    elif nyd.weekday() < 5:
        holidays.add(nyd)

    # 2. Martin Luther King, Jr. Day (1월 셋째 월요일)
    holidays.add(_nth_weekday_of_month(year, 1, 0, 3))

    # 3. Washington's Birthday / Presidents' Day (2월 셋째 월요일)
    holidays.add(_nth_weekday_of_month(year, 2, 0, 3))

    # 4. Good Friday (부활절 직전 금요일)
    holidays.add(easter_sunday(year) - timedelta(days=2))

    # 5. Memorial Day (5월 마지막 월요일)
    holidays.add(_last_weekday_of_month(year, 5, 0))

    # 6. Juneteenth National Independence Day (6/19, 2022년부터 NYSE 공식 휴장)
    if year >= 2022:
        holidays.add(_observed_holiday(date(year, 6, 19)))

    # 7. Independence Day (7/4)
    holidays.add(_observed_holiday(date(year, 7, 4)))

    # 8. Labor Day (9월 첫째 월요일)
    holidays.add(_nth_weekday_of_month(year, 9, 0, 1))

    # 9. Thanksgiving Day (11월 넷째 목요일)
    holidays.add(_nth_weekday_of_month(year, 11, 3, 4))

    # 10. Christmas Day (12/25)
    holidays.add(_observed_holiday(date(year, 12, 25)))

    return holidays


def is_nyse_trading_day(d: date) -> bool:
    """주말 및 NYSE 정규 공휴일을 제외한 실제 미국 증시 개장일 여부."""
    if d.weekday() >= 5:
        return False
    return d not in nyse_holidays_for_year(d.year)


def is_nyse_half_day(d: date) -> bool:
    """NYSE 조기 폐장일(13:00 ET 마감) 여부:
    1) 추수감사절 다음 날 금요일(Black Friday)
    2) 크리스마스 이브(12/24)가 평일이고 거래일인 경우
    3) 독립기념일 전날(7/3)이 평일이고 거래일인 경우 (7/4가 토요일이라 7/3이 대체휴장인 해는 is_nyse_trading_day=False로 자동 제외)
    """
    if not is_nyse_trading_day(d):
        return False

    thanksgiving = _nth_weekday_of_month(d.year, 11, 3, 4)
    if d == thanksgiving + timedelta(days=1):
        return True

    if d.month == 12 and d.day == 24:
        return True

    if d.month == 7 and d.day == 3:
        return True

    return False


def previous_nyse_trading_date(d: date, steps: int = 1) -> date:
    """기준일 d로부터 steps 거래일 이전의 NYSE 개장일 반환 (steps=1 -> 직전 거래일)."""
    cur = d
    remaining = max(1, int(steps))
    while remaining > 0:
        cur -= timedelta(days=1)
        if is_nyse_trading_day(cur):
            remaining -= 1
    return cur


def next_nyse_trading_date(d: date, steps: int = 1) -> date:
    """기준일 d로부터 steps 거래일 이후의 NYSE 개장일 반환 (T+1 현금 결제일 및 익일 종가 계산용)."""
    cur = d
    remaining = max(1, int(steps))
    while remaining > 0:
        cur += timedelta(days=1)
        if is_nyse_trading_day(cur):
            remaining -= 1
    return cur


def count_nyse_trading_days_held(entry_date: date, current_date: date) -> int:
    """진입 거래일(0일차) 이후 경과한 NYSE 거래일 수 반환.
    예: 월요일 매수 -> 월요일=0, 화요일=1, 수요일=2, 목요일=3 (최대 3거래일 스윙 만기 판정용).
    """
    if current_date <= entry_date:
        return 0
    cnt = 0
    cur = entry_date
    while cur < current_date:
        cur += timedelta(days=1)
        if is_nyse_trading_day(cur):
            cnt += 1
    return cnt


@dataclass(frozen=True)
class SessionSchedule:
    """특정 날짜(ET)의 미국장 세션 시간표 및 현재 장 상태."""

    et_date: date
    is_trading_day: bool
    is_half_day: bool
    phase: str  # "premarket" | "regular" | "afterhours" | "closed"
    market_open: time
    entry_start: time
    entry_cutoff: time
    eod_exit: time
    market_close: time
    daily_report: time
    can_enter_now: bool


def get_session_schedule(
    ref: datetime | None = None,
    *,
    open_entry_hhmm: str = "09:40",
    entry_cutoff_hhmm: str = "15:30",
    eod_exit_hhmm: str = "15:50",
    daily_report_hhmm: str = "16:20",
) -> SessionSchedule:
    """현재 시각(ET) 기준 정규장·프리마켓·애프터마켓 상태 및 조기폐장 보정 시간표 반환."""
    cur = now_et(ref)
    d = cur.date()
    t_now = cur.time().replace(tzinfo=None)
    trading = is_nyse_trading_day(d)
    half = is_nyse_half_day(d)

    m_open = time(9, 30)
    ent_start = parse_hhmm(open_entry_hhmm, time(9, 40))

    if half:
        m_close = time(13, 0)
        ent_cutoff = min(parse_hhmm(entry_cutoff_hhmm, time(12, 15)), time(12, 15))
        eod_exit = min(parse_hhmm(eod_exit_hhmm, time(12, 50)), time(12, 50))
        rpt_time = time(13, 20)
    else:
        m_close = time(16, 0)
        ent_cutoff = parse_hhmm(entry_cutoff_hhmm, time(15, 30))
        eod_exit = parse_hhmm(eod_exit_hhmm, time(15, 50))
        rpt_time = parse_hhmm(daily_report_hhmm, time(16, 20))

    if not trading:
        phase = "closed"
    elif time(4, 0) <= t_now < m_open:
        phase = "premarket"
    elif m_open <= t_now < m_close:
        phase = "regular"
    elif m_close <= t_now < (time(17, 0) if half else time(20, 0)):
        phase = "afterhours"
    else:
        phase = "closed"

    can_enter = bool(trading and phase == "regular" and ent_start <= t_now <= ent_cutoff)

    return SessionSchedule(
        et_date=d,
        is_trading_day=trading,
        is_half_day=half,
        phase=phase,
        market_open=m_open,
        entry_start=ent_start,
        entry_cutoff=ent_cutoff,
        eod_exit=eod_exit,
        market_close=m_close,
        daily_report=rpt_time,
        can_enter_now=can_enter,
    )


def is_kst_silent_window(
    ref: datetime | None = None,
    *,
    silent_enabled: bool = True,
    window_spec: str = "23:00-06:00",
) -> bool:
    """한국시간(KST) 기준 심야 무음 알림 시간대(예: 23:00~06:00) 해당 여부 판정."""
    if not silent_enabled:
        return False
    spec = (window_spec or "").strip()
    if "-" not in spec:
        return False
    start_s, end_s = spec.split("-", 1)
    t_start = parse_hhmm(start_s, time(23, 0))
    t_end = parse_hhmm(end_s, time(6, 0))
    cur_t = now_kst(ref).time().replace(tzinfo=None)
    if t_start <= t_end:
        return t_start <= cur_t < t_end
    # 자정을 넘어가는 구간 (23:00 ~ 06:00)
    return cur_t >= t_start or cur_t < t_end
