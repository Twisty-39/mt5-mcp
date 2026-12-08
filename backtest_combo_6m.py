"""
1-Semester (6-Month) Zero-Lookahead Session x Pair Combo Backtest & Real-Account Gatekeeper.

Incorporates:
- tradermonty/claude-trading-skills:
  * 5-dimension adversarial readiness gates (Sample Size, Expectancy, Risk/DD, Stress Survival, OOS WR)
  * 1.5x / 2.0x spread friction stress testing
  * Drawdown circuit breaker (-2.0R daily loss stop)
- Jakeschincariol/day-trader-skill:
  * Closed-bar London & NY 30m Opening Range Breakout (ORB30)
  * Structural OR-midpoint stop & session flat-by timeout
  * 5,000-iteration Monte Carlo bootstrap replay (trader-timemachine style)

Strict anti-overfitting discipline:
- Full 1-semester window: 2026-06-08 .. 2026-12-08 WIB (6 months)
- In-Sample (IS, 4 months): 2026-06-08 .. 2026-10-08 WIB (ONLY window used to pick combo matrix)
- Blind Out-of-Sample (OOS, 2 months): 2026-10-08 .. 2026-12-08 WIB (never seen during selection)
"""

from __future__ import annotations

import math
import random
import sys
import time
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import MetaTrader5 as mt5

PAIRS = ["EURUSD", "AUDUSD", "USDCAD", "USDJPY", "GBPUSD"]
SESSIONS = ["ASIA", "LONDON", "OVERLAP_NY"]

SPREAD_PIPS = {
    "EURUSD": 0.5,
    "AUDUSD": 0.6,
    "USDCAD": 0.7,
    "USDJPY": 0.6,
    "GBPUSD": 0.7,
}

DEFAULT_WINTER_BROKER_OFFSET = 2
WIB_OFFSET = 7
WIB_TZ = timezone(timedelta(hours=WIB_OFFSET))

START_WIB = datetime(2026, 6, 8, 0, 0, 0, tzinfo=WIB_TZ)
SPLIT_WIB = datetime(2026, 10, 8, 0, 0, 0, tzinfo=WIB_TZ)
END_WIB = datetime(2026, 12, 8, 18, 0, 0, tzinfo=WIB_TZ)

M15_FETCH_START = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
HTF_FETCH_START = datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc)
FETCH_END = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class ExitProfile:
    name: str
    tp1_r: float
    tp1_frac: float  # 1.0 = full fixed TP; < 1.0 = partial TP1 + move runner SL to BE
    tp2_r: float     # used only when tp1_frac < 1.0


EXIT_PROFILES: list[ExitProfile] = [
    ExitProfile("SCALE_60_065", tp1_r=0.65, tp1_frac=0.60, tp2_r=1.80),
    ExitProfile("SCALE_70_055", tp1_r=0.55, tp1_frac=0.70, tp2_r=1.80),
    ExitProfile("QUICK_075", tp1_r=0.75, tp1_frac=1.00, tp2_r=0.75),
    ExitProfile("CLASSIC_200", tp1_r=2.00, tp1_frac=1.00, tp2_r=2.00),
]


@dataclass(frozen=True)
class EntryModel:
    name: str
    tf: str  # "H1" | "M15"
    sessions: tuple[str, ...]


ENTRY_MODELS: list[EntryModel] = [
    EntryModel("M1_H1_BB_MeanRev", "H1", ("ASIA", "OVERLAP_NY")),
    EntryModel("M2_M15_BB_RSI_MeanRev", "M15", ("ASIA", "OVERLAP_NY")),
    EntryModel("M3_H1_EMA20_Snap", "H1", ("ASIA", "OVERLAP_NY")),
    EntryModel("M4_H1_Pullback_D1H4", "H1", ("ASIA", "LONDON", "OVERLAP_NY")),
    EntryModel("M5_H1_Donchian20_H4", "H1", ("ASIA", "LONDON", "OVERLAP_NY")),
    EntryModel("M6_H1_Trend_D1H4_EMA", "H1", ("LONDON", "OVERLAP_NY")),
    EntryModel("M7_London_AsiaBox_H4", "M15", ("LONDON",)),
    EntryModel("M8_London_ORB30_H4", "M15", ("LONDON",)),
    EntryModel("M9_NY_ORB30_H4", "M15", ("OVERLAP_NY",)),
    EntryModel("M10_AsiaSweep_Reclaim", "M15", ("LONDON", "OVERLAP_NY")),
]


@dataclass
class SignalEvent:
    entry_idx: int
    direction: str
    sl_dist: float
    is_oos: bool
    wib_dt: datetime


@dataclass
class Trade:
    pair: str
    session: str
    model: str
    exit_name: str
    direction: str
    entry_time: int
    exit_time: int
    entry_wib: datetime
    exit_wib: datetime
    r_mult: float
    outcome: str
    is_oos: bool


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + timedelta(days=delta + (n - 1) * 7)


def _us_dst_active(dt_utc: datetime) -> bool:
    year = dt_utc.year
    dst_start_d = _nth_weekday_of_month(year, 3, 6, 2)
    dst_start = datetime(year, 3, dst_start_d.day, 7, 0, 0, tzinfo=timezone.utc)
    dst_end_d = _nth_weekday_of_month(year, 11, 6, 1)
    dst_end = datetime(year, 11, dst_end_d.day, 6, 0, 0, tzinfo=timezone.utc)
    return dst_start <= dt_utc < dst_end


def detect_winter_broker_offset() -> int:
    now_utc = datetime.now(timezone.utc)
    now_ts = time.time()
    for sym in PAIRS:
        tick = mt5.symbol_info_tick(sym)
        if tick is not None and tick.time > 0:
            diff_hours = round((tick.time - now_ts) / 3600.0)
            if -6 <= diff_hours <= 6:
                return int(diff_hours - (1 if _us_dst_active(now_utc) else 0))
    return DEFAULT_WINTER_BROKER_OFFSET


def broker_ts_to_wib(ts: int, winter_offset: int) -> datetime:
    approx_utc = datetime.fromtimestamp(ts - winter_offset * 3600, tz=timezone.utc)
    exact_offset = winter_offset + (1 if _us_dst_active(approx_utc) else 0)
    utc_dt = datetime.fromtimestamp(ts - exact_offset * 3600, tz=timezone.utc)
    return utc_dt.astimezone(WIB_TZ)


def ema_series(values: list[float], period: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    if n < period:
        return out
    sma = sum(values[:period]) / period
    out[period - 1] = sma
    k = 2.0 / (period + 1.0)
    prev = sma
    for i in range(period, n):
        prev = values[i] * k + prev * (1.0 - k)
        out[i] = prev
    return out


def rsi_series(closes: list[float], period: int = 14) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    out[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    for i in range(period + 1, n):
        diff = closes[i] - closes[i - 1]
        gain = diff if diff > 0 else 0.0
        loss = -diff if diff < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + avg_gain / avg_loss))
    return out


def atr_series(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    trs = [0.0] * n
    trs[0] = highs[0] - lows[0]
    for i in range(1, n):
        trs[i] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
    atr = sum(trs[1 : period + 1]) / period
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + trs[i]) / period
        out[i] = atr
    return out


def adx_series(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= 2 * period:
        return out
    tr_list = [0.0] * n
    pdm_list = [0.0] * n
    mdm_list = [0.0] * n
    for i in range(1, n):
        up_move = highs[i] - highs[i - 1]
        down_move = lows[i - 1] - lows[i]
        pdm_list[i] = up_move if (up_move > down_move and up_move > 0) else 0.0
        mdm_list[i] = down_move if (down_move > up_move and down_move > 0) else 0.0
        tr_list[i] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )

    sm_tr = sum(tr_list[1 : period + 1])
    sm_pdm = sum(pdm_list[1 : period + 1])
    sm_mdm = sum(mdm_list[1 : period + 1])

    dx_vals: list[float | None] = [None] * n
    if sm_tr > 0:
        pdi = 100.0 * sm_pdm / sm_tr
        mdi = 100.0 * sm_mdm / sm_tr
        denom = pdi + mdi
        dx_vals[period] = 100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0
    else:
        dx_vals[period] = 0.0

    for i in range(period + 1, n):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_pdm = sm_pdm - (sm_pdm / period) + pdm_list[i]
        sm_mdm = sm_mdm - (sm_mdm / period) + mdm_list[i]
        if sm_tr > 0:
            pdi = 100.0 * sm_pdm / sm_tr
            mdi = 100.0 * sm_mdm / sm_tr
            denom = pdi + mdi
            dx_vals[i] = 100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0
        else:
            dx_vals[i] = 0.0

    first_adx_idx = 2 * period - 1
    seed = [dx_vals[j] for j in range(period, first_adx_idx + 1) if dx_vals[j] is not None]
    if len(seed) < period:
        return out
    adx = sum(seed) / period
    out[first_adx_idx] = adx
    for i in range(first_adx_idx + 1, n):
        dx = dx_vals[i]
        if dx is None:
            continue
        adx = (adx * (period - 1) + dx) / period
        out[i] = adx
    return out


def bollinger_series(
    closes: list[float], period: int = 20, num_std: float = 2.0
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    n = len(closes)
    mid: list[float | None] = [None] * n
    upper: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    if n < period:
        return mid, upper, lower
    run_sum = sum(closes[:period])
    run_sq = sum(x * x for x in closes[:period])
    for i in range(period - 1, n):
        if i >= period:
            add_v = closes[i]
            rem_v = closes[i - period]
            run_sum += add_v - rem_v
            run_sq += add_v * add_v - rem_v * rem_v
        mean = run_sum / period
        var = max(0.0, (run_sq / period) - mean * mean)
        std = math.sqrt(var)
        mid[i] = mean
        upper[i] = mean + num_std * std
        lower[i] = mean - num_std * std
    return mid, upper, lower


def _select_symbol(symbol: str) -> str | None:
    info = mt5.symbol_info(symbol)
    if info is None:
        return f"Symbol {symbol} not found"
    if not info.visible:
        if not mt5.symbol_select(symbol, True):
            return f"Failed to select {symbol}: {mt5.last_error()}"
    return None


def load_pair_data(pair: str, winter_offset: int) -> dict[str, Any] | None:
    err = _select_symbol(pair)
    if err:
        print(f"[WARN] {err}")
        return None
    info = mt5.symbol_info(pair)
    if info is None:
        return None

    pip_size = 0.01 if info.digits in (2, 3) else 0.0001
    base_spread = SPREAD_PIPS.get(pair, 0.7) * pip_size

    m15_raw = mt5.copy_rates_range(pair, mt5.TIMEFRAME_M15, M15_FETCH_START, FETCH_END)
    h1_raw = mt5.copy_rates_range(pair, mt5.TIMEFRAME_H1, HTF_FETCH_START, FETCH_END)
    h4_raw = mt5.copy_rates_range(pair, mt5.TIMEFRAME_H4, HTF_FETCH_START, FETCH_END)
    d1_raw = mt5.copy_rates_range(pair, mt5.TIMEFRAME_D1, HTF_FETCH_START, FETCH_END)
    if any(r is None or len(r) < 50 for r in (m15_raw, h1_raw, h4_raw, d1_raw)):
        print(f"[WARN] Insufficient bars for {pair}")
        return None

    # Strictly exclude the last currently forming bar
    m15 = m15_raw[:-1]
    h1 = h1_raw[:-1]
    h4 = h4_raw[:-1]
    d1 = d1_raw[:-1]

    m15_t = [int(r["time"]) for r in m15]
    m15_o = [float(r["open"]) for r in m15]
    m15_h = [float(r["high"]) for r in m15]
    m15_l = [float(r["low"]) for r in m15]
    m15_c = [float(r["close"]) for r in m15]
    m15_wib = [broker_ts_to_wib(t, winter_offset) for t in m15_t]

    h1_t = [int(r["time"]) for r in h1]
    h1_o = [float(r["open"]) for r in h1]
    h1_h = [float(r["high"]) for r in h1]
    h1_l = [float(r["low"]) for r in h1]
    h1_c = [float(r["close"]) for r in h1]
    h1_close_t = [t + 3600 for t in h1_t]
    h1_wib = [broker_ts_to_wib(t, winter_offset) for t in h1_t]

    h4_t = [int(r["time"]) for r in h4]
    h4_c = [float(r["close"]) for r in h4]
    h4_close_t = [t + 14400 for t in h4_t]

    d1_t = [int(r["time"]) for r in d1]
    d1_h = [float(r["high"]) for r in d1]
    d1_l = [float(r["low"]) for r in d1]
    d1_c = [float(r["close"]) for r in d1]
    d1_close_t = [t + 86400 for t in d1_t]

    # Precompute zero-lookahead daily session boxes from M15 bars
    asia_acc: dict[date, list[float]] = {}
    asia_cnt: dict[date, int] = {}
    lon_or_acc: dict[date, list[float]] = {}
    lon_or_cnt: dict[date, int] = {}
    ny_or_acc: dict[date, list[float]] = {}
    ny_or_cnt: dict[date, int] = {}
    ny_or_ready_hm: dict[date, int] = {}

    for idx, dt in enumerate(m15_wib):
        d = dt.date()
        hm = dt.hour * 60 + dt.minute
        # Asia range: 07:00..13:45 WIB (strictly finished at 14:00 WIB)
        if 7 * 60 <= hm < 14 * 60:
            if d not in asia_acc:
                asia_acc[d] = [m15_h[idx], m15_l[idx]]
                asia_cnt[d] = 1
            else:
                if m15_h[idx] > asia_acc[d][0]:
                    asia_acc[d][0] = m15_h[idx]
                if m15_l[idx] < asia_acc[d][1]:
                    asia_acc[d][1] = m15_l[idx]
                asia_cnt[d] += 1

        # London OR30: 14:00 & 14:15 WIB bars (strictly finished at 14:30 WIB)
        if hm in (14 * 60, 14 * 60 + 15):
            if d not in lon_or_acc:
                lon_or_acc[d] = [m15_h[idx], m15_l[idx]]
                lon_or_cnt[d] = 1
            else:
                lon_or_acc[d][0] = max(lon_or_acc[d][0], m15_h[idx])
                lon_or_acc[d][1] = min(lon_or_acc[d][1], m15_l[idx])
                lon_or_cnt[d] += 1

        # NY OR30: DST-aware (19:30 & 19:45 WIB in EDT -> ready 20:00; 20:30 & 20:45 WIB in EST -> ready 21:00)
        is_dst = _us_dst_active(dt.astimezone(timezone.utc))
        ny_start_hm = (19 * 60 + 30) if is_dst else (20 * 60 + 30)
        ny_ready_hm = (20 * 60) if is_dst else (21 * 60)
        if hm in (ny_start_hm, ny_start_hm + 15):
            ny_or_ready_hm[d] = ny_ready_hm
            if d not in ny_or_acc:
                ny_or_acc[d] = [m15_h[idx], m15_l[idx]]
                ny_or_cnt[d] = 1
            else:
                ny_or_acc[d][0] = max(ny_or_acc[d][0], m15_h[idx])
                ny_or_acc[d][1] = min(ny_or_acc[d][1], m15_l[idx])
                ny_or_cnt[d] += 1

    asia_ranges = {d: (hl[0], hl[1]) for d, hl in asia_acc.items() if asia_cnt[d] >= 16}
    london_or30 = {
        d: (hl[0], hl[1], 0.5 * (hl[0] + hl[1]))
        for d, hl in lon_or_acc.items()
        if lon_or_cnt[d] == 2
    }
    ny_or30 = {
        d: (hl[0], hl[1], 0.5 * (hl[0] + hl[1]), ny_or_ready_hm[d])
        for d, hl in ny_or_acc.items()
        if ny_or_cnt[d] == 2
    }

    # Precompute HTF closed indices for every M15 and H1 bar once
    m15_h1_idx = [bisect_right(h1_close_t, t) - 1 for t in m15_t]
    m15_h4_idx = [bisect_right(h4_close_t, t) - 1 for t in m15_t]
    m15_d1_idx = [bisect_right(d1_close_t, t) - 1 for t in m15_t]
    h1_h4_idx = [bisect_right(h4_close_t, t) - 1 for t in h1_t]
    h1_d1_idx = [bisect_right(d1_close_t, t) - 1 for t in h1_t]

    _, m15_bb22_up, m15_bb22_lo = bollinger_series(m15_c, 20, 2.2)
    _, h1_bb20_up, h1_bb20_lo = bollinger_series(h1_c, 20, 2.0)

    return {
        "pair": pair,
        "pip_size": pip_size,
        "base_spread": base_spread,
        "m15_t": m15_t,
        "m15_o": m15_o,
        "m15_h": m15_h,
        "m15_l": m15_l,
        "m15_c": m15_c,
        "m15_wib": m15_wib,
        "m15_ema20": ema_series(m15_c, 20),
        "m15_ema50": ema_series(m15_c, 50),
        "m15_rsi": rsi_series(m15_c, 14),
        "m15_atr": atr_series(m15_h, m15_l, m15_c, 14),
        "m15_bb22_up": m15_bb22_up,
        "m15_bb22_lo": m15_bb22_lo,
        "m15_h1_idx": m15_h1_idx,
        "m15_h4_idx": m15_h4_idx,
        "m15_d1_idx": m15_d1_idx,
        "h1_t": h1_t,
        "h1_o": h1_o,
        "h1_h": h1_h,
        "h1_l": h1_l,
        "h1_c": h1_c,
        "h1_wib": h1_wib,
        "h1_ema20": ema_series(h1_c, 20),
        "h1_ema50": ema_series(h1_c, 50),
        "h1_rsi": rsi_series(h1_c, 14),
        "h1_atr": atr_series(h1_h, h1_l, h1_c, 14),
        "h1_adx": adx_series(h1_h, h1_l, h1_c, 14),
        "h1_bb20_up": h1_bb20_up,
        "h1_bb20_lo": h1_bb20_lo,
        "h1_h4_idx": h1_h4_idx,
        "h1_d1_idx": h1_d1_idx,
        "h4_c": h4_c,
        "h4_ema20": ema_series(h4_c, 20),
        "h4_ema50": ema_series(h4_c, 50),
        "d1_c": d1_c,
        "d1_ema20": ema_series(d1_c, 20),
        "d1_atr": atr_series(d1_h, d1_l, d1_c, 14),
        "asia_ranges": asia_ranges,
        "london_or30": london_or30,
        "ny_or30": ny_or30,
    }


def in_session_window(dt_wib: datetime, session: str) -> bool:
    hm = dt_wib.hour * 60 + dt_wib.minute
    if session == "ASIA":
        return 7 * 60 + 30 <= hm <= 13 * 60 + 30
    if session == "LONDON":
        return 14 * 60 <= hm <= 18 * 60
    if session == "OVERLAP_NY":
        return 18 * 60 + 30 <= hm <= 22 * 60
    return False


def flat_by_hm_for_m15(session: str) -> int:
    if session == "ASIA":
        return 14 * 60
    if session == "LONDON":
        return 22 * 60 + 30
    return 23 * 60 + 30


def evaluate_signal(
    data: dict[str, Any],
    model: EntryModel,
    session: str,
    i: int,
) -> tuple[str | None, float]:
    s = i - 1
    pip = data["pip_size"]

    if model.tf == "H1":
        if s < 25:
            return None, 0.0
        h4_idx = data["h1_h4_idx"][i]
        d1_idx = data["h1_d1_idx"][i]
        if h4_idx < 55 or d1_idx < 25:
            return None, 0.0

        o = data["h1_o"][s]
        h = data["h1_h"][s]
        l = data["h1_l"][s]
        c = data["h1_c"][s]
        e20 = data["h1_ema20"][s]
        e50 = data["h1_ema50"][s]
        rsi = data["h1_rsi"][s]
        atr = data["h1_atr"][s]
        adx = data["h1_adx"][s]
        bb_up = data["h1_bb20_up"][s]
        bb_lo = data["h1_bb20_lo"][s]

        h4_c = data["h4_c"][h4_idx]
        h4_e20 = data["h4_ema20"][h4_idx]
        h4_e50 = data["h4_ema50"][h4_idx]
        d1_c = data["d1_c"][d1_idx]
        d1_e20 = data["d1_ema20"][d1_idx]

        if None in (e20, e50, rsi, atr, adx, h4_e20, h4_e50, d1_e20) or atr <= 0:
            return None, 0.0

        entry_open = data["h1_o"][i]
        min_sl = 12.0 * pip
        max_sl = 70.0 * pip

        def clamp_h1(val: float) -> float:
            return min(max(val, min_sl), max_sl)

        if model.name == "M1_H1_BB_MeanRev":
            prev_c = data["h1_c"][s - 1]
            prev_up = data["h1_bb20_up"][s - 1]
            prev_lo = data["h1_bb20_lo"][s - 1]
            if None in (bb_up, bb_lo, prev_up, prev_lo) or adx >= 25.0:
                return None, 0.0
            if (prev_c < prev_lo) and (c >= bb_lo) and (c > o):
                return "BUY", clamp_h1(1.8 * atr)
            if (prev_c > prev_up) and (c <= bb_up) and (c < o):
                return "SELL", clamp_h1(1.8 * atr)
            return None, 0.0

        if model.name == "M3_H1_EMA20_Snap":
            if adx >= 26.0:
                return None, 0.0
            if (e20 - l) >= 1.6 * atr and (c > o):
                return "BUY", clamp_h1(max(1.5 * atr, (entry_open - l) + 0.3 * atr))
            if (h - e20) >= 1.6 * atr and (c < o):
                return "SELL", clamp_h1(max(1.5 * atr, (h - entry_open) + 0.3 * atr))
            return None, 0.0

        if model.name == "M4_H1_Pullback_D1H4":
            if (d1_c > d1_e20) and (h4_c > h4_e20 > h4_e50) and (e20 > e50) and (l <= e20) and (c > e20) and (c > o):
                return "BUY", clamp_h1(max(1.6 * atr, (entry_open - l) + 0.3 * atr))
            if (d1_c < d1_e20) and (h4_c < h4_e20 < h4_e50) and (e20 < e50) and (h >= e20) and (c < e20) and (c < o):
                return "SELL", clamp_h1(max(1.6 * atr, (h - entry_open) + 0.3 * atr))
            return None, 0.0

        if model.name == "M5_H1_Donchian20_H4":
            if adx < 20.0:
                return None, 0.0
            prev_20_h = max(data["h1_h"][s - 20 : s])
            prev_20_l = min(data["h1_l"][s - 20 : s])
            if (h4_e20 > h4_e50) and (c > prev_20_h):
                return "BUY", clamp_h1(2.0 * atr)
            if (h4_e20 < h4_e50) and (c < prev_20_l):
                return "SELL", clamp_h1(2.0 * atr)
            return None, 0.0

        if model.name == "M6_H1_Trend_D1H4_EMA":
            if (d1_c > d1_e20) and (h4_c > h4_e20 > h4_e50) and (c > e20 > e50) and (45.0 <= rsi <= 68.0):
                return "BUY", clamp_h1(1.8 * atr)
            if (d1_c < d1_e20) and (h4_c < h4_e20 < h4_e50) and (c < e20 < e50) and (32.0 <= rsi <= 55.0):
                return "SELL", clamp_h1(1.8 * atr)
            return None, 0.0

        return None, 0.0

    # === M15 Models ===
    if s < 25:
        return None, 0.0
    h1_idx = data["m15_h1_idx"][i]
    h4_idx = data["m15_h4_idx"][i]
    d1_idx = data["m15_d1_idx"][i]
    if h1_idx < 35 or h4_idx < 55 or d1_idx < 20:
        return None, 0.0

    o = data["m15_o"][s]
    h = data["m15_h"][s]
    l = data["m15_l"][s]
    c = data["m15_c"][s]
    rsi = data["m15_rsi"][s]
    atr = data["m15_atr"][s]
    bb_up = data["m15_bb22_up"][s]
    bb_lo = data["m15_bb22_lo"][s]

    h1_adx = data["h1_adx"][h1_idx]
    h4_e20 = data["h4_ema20"][h4_idx]
    h4_e50 = data["h4_ema50"][h4_idx]
    d1_atr = data["d1_atr"][d1_idx]

    if None in (rsi, atr, h1_adx, h4_e20, h4_e50, d1_atr) or atr <= 0:
        return None, 0.0

    entry_open = data["m15_o"][i]
    dt_wib = data["m15_wib"][i]
    d_wib = dt_wib.date()
    hm = dt_wib.hour * 60 + dt_wib.minute
    min_sl = 8.0 * pip
    max_sl = 35.0 * pip

    def clamp_m15(val: float, cap: float = max_sl) -> float:
        return min(max(val, min_sl), cap)

    if model.name == "M2_M15_BB_RSI_MeanRev":
        prev_rsi = data["m15_rsi"][s - 1]
        if None in (bb_up, bb_lo, prev_rsi) or h1_adx >= 25.0:
            return None, 0.0
        if ((l <= bb_lo) or (prev_rsi < 30.0)) and (c >= bb_lo) and (rsi >= 30.0) and (c > o):
            return "BUY", clamp_m15(max(10.0 * pip, 2.0 * atr))
        if ((h >= bb_up) or (prev_rsi > 70.0)) and (c <= bb_up) and (rsi <= 70.0) and (c < o):
            return "SELL", clamp_m15(max(10.0 * pip, 2.0 * atr))
        return None, 0.0

    if model.name == "M7_London_AsiaBox_H4":
        if dt_wib.hour < 14:
            return None, 0.0
        asia_hl = data["asia_ranges"].get(d_wib)
        if asia_hl is None:
            return None, 0.0
        asia_h, asia_l = asia_hl
        asia_rng = asia_h - asia_l
        if asia_rng < 10.0 * pip or asia_rng > 0.75 * d1_atr:
            return None, 0.0
        rng = h - l
        if rng <= 0 or (abs(c - o) / rng) < 0.45:
            return None, 0.0
        sl_raw = max(1.6 * atr, 0.5 * asia_rng)
        if (h4_e20 > h4_e50) and (c > asia_h):
            return "BUY", clamp_m15(sl_raw, cap=32.0 * pip)
        if (h4_e20 < h4_e50) and (c < asia_l):
            return "SELL", clamp_m15(sl_raw, cap=32.0 * pip)
        return None, 0.0

    if model.name == "M8_London_ORB30_H4":
        if not (14 * 60 + 30 <= hm <= 17 * 60 + 30):
            return None, 0.0
        or_box = data["london_or30"].get(d_wib)
        if or_box is None:
            return None, 0.0
        or_h, or_l, or_mid = or_box
        or_rng = or_h - or_l
        if or_rng < 6.0 * pip or or_rng > 0.5 * d1_atr:
            return None, 0.0
        rng = h - l
        if rng <= 0 or (abs(c - o) / rng) < 0.40:
            return None, 0.0
        if (h4_e20 > h4_e50) and (c > or_h):
            return "BUY", clamp_m15(max(1.5 * atr, abs(entry_open - or_mid)), cap=30.0 * pip)
        if (h4_e20 < h4_e50) and (c < or_l):
            return "SELL", clamp_m15(max(1.5 * atr, abs(or_mid - entry_open)), cap=30.0 * pip)
        return None, 0.0

    if model.name == "M9_NY_ORB30_H4":
        or_box = data["ny_or30"].get(d_wib)
        if or_box is None:
            return None, 0.0
        or_h, or_l, or_mid, ready_hm = or_box
        if not (ready_hm <= hm <= 22 * 60):
            return None, 0.0
        or_rng = or_h - or_l
        if or_rng < 6.0 * pip or or_rng > 0.5 * d1_atr:
            return None, 0.0
        rng = h - l
        if rng <= 0 or (abs(c - o) / rng) < 0.40:
            return None, 0.0
        if (h4_e20 > h4_e50) and (c > or_h):
            return "BUY", clamp_m15(max(1.5 * atr, abs(entry_open - or_mid)), cap=30.0 * pip)
        if (h4_e20 < h4_e50) and (c < or_l):
            return "SELL", clamp_m15(max(1.5 * atr, abs(or_mid - entry_open)), cap=30.0 * pip)
        return None, 0.0

    if model.name == "M10_AsiaSweep_Reclaim":
        if dt_wib.hour < 14 or h1_adx >= 28.0:
            return None, 0.0
        asia_hl = data["asia_ranges"].get(d_wib)
        if asia_hl is None:
            return None, 0.0
        asia_h, asia_l = asia_hl
        if (asia_h - asia_l) < 8.0 * pip:
            return None, 0.0
        if (l < asia_l) and (c > asia_l) and (c > o):
            return "BUY", clamp_m15(max(10.0 * pip, max(1.5 * atr, (entry_open - l) + 0.3 * atr)))
        if (h > asia_h) and (c < asia_h) and (c < o):
            return "SELL", clamp_m15(max(10.0 * pip, max(1.5 * atr, (h - entry_open) + 0.3 * atr)))
        return None, 0.0

    return None, 0.0


def collect_signals(
    data: dict[str, Any],
    model: EntryModel,
    session: str,
) -> list[SignalEvent]:
    """Collect candidate entry triggers (max 1 per WIB date per (pair, session, model))."""
    prefix = "h1_" if model.tf == "H1" else "m15_"
    wib_dts = data[prefix + "wib"]
    n = len(wib_dts)
    signals: list[SignalEvent] = []
    seen_dates: set[date] = set()

    for i in range(25, n - 2):
        dt_wib = wib_dts[i]
        if dt_wib < START_WIB or dt_wib > END_WIB:
            continue
        d_wib = dt_wib.date()
        if d_wib in seen_dates:
            continue
        if not in_session_window(dt_wib, session):
            continue
        direction, sl_dist = evaluate_signal(data, model, session, i)
        if direction is None or sl_dist <= 0:
            continue
        seen_dates.add(d_wib)
        signals.append(
            SignalEvent(
                entry_idx=i,
                direction=direction,
                sl_dist=sl_dist,
                is_oos=(dt_wib >= SPLIT_WIB),
                wib_dt=dt_wib,
            )
        )
    return signals


def simulate_exit(
    data: dict[str, Any],
    model: EntryModel,
    session: str,
    sig: SignalEvent,
    exit_prof: ExitProfile,
    spread_mult: float = 1.0,
) -> tuple[Trade, int]:
    """
    Conservative Bid/Ask trade simulator with partial TP1 + BE support:
    - Before TP1 triggers: if SL and TP1 are both touched on bar j, full -1.0R SL wins.
    - If TP1 triggers cleanly on bar j (no SL):
      * if TP2 also reached on bar j -> full TP2 win
      * else BE activates strictly starting on bar j+1
    - After BE is active (bar k >= j+1): if BE and TP2 are both touched on bar k, BE wins.
    """
    prefix = "h1_" if model.tf == "H1" else "m15_"
    times = data[prefix + "t"]
    opens = data[prefix + "o"]
    highs = data[prefix + "h"]
    lows = data[prefix + "l"]
    closes = data[prefix + "c"]
    wib_dts = data[prefix + "wib"]
    spread = data["base_spread"] * spread_mult
    n = len(times)

    entry_idx = sig.entry_idx
    sl_dist = sig.sl_dist
    open_bid = opens[entry_idx]

    if sig.direction == "BUY":
        entry = open_bid + spread
        sl = entry - sl_dist
        tp1 = entry + exit_prof.tp1_r * sl_dist
        tp2 = entry + exit_prof.tp2_r * sl_dist
    else:
        entry = open_bid
        sl = entry + sl_dist
        tp1 = entry - exit_prof.tp1_r * sl_dist
        tp2 = entry - exit_prof.tp2_r * sl_dist

    max_hold = (24 if session == "ASIA" else 48) if model.tf == "H1" else 48
    last_bar = min(n - 1, entry_idx + max_hold - 1)
    flat_hm = flat_by_hm_for_m15(session) if model.tf == "M15" else None
    entry_date = sig.wib_dt.date()

    tp1_hit = False
    is_partial = exit_prof.tp1_frac < 0.999
    exit_idx = last_bar
    r_mult = 0.0
    outcome = "TIMEOUT"

    for j in range(entry_idx, last_bar + 1):
        bar_h = highs[j]
        bar_l = lows[j]
        dt_j = wib_dts[j]

        if sig.direction == "BUY":
            if not tp1_hit:
                if bar_l <= sl:
                    exit_idx = j
                    r_mult = -1.0
                    outcome = "SL"
                    break
                if bar_h >= tp1:
                    if not is_partial:
                        exit_idx = j
                        r_mult = exit_prof.tp1_r
                        outcome = "TP"
                        break
                    tp1_hit = True
                    if bar_h >= tp2:
                        exit_idx = j
                        r_mult = exit_prof.tp1_frac * exit_prof.tp1_r + (1.0 - exit_prof.tp1_frac) * exit_prof.tp2_r
                        outcome = "TP2"
                        break
                    sl = entry  # BE active starting bar j+1
            else:
                if bar_l <= sl:
                    exit_idx = j
                    r_mult = exit_prof.tp1_frac * exit_prof.tp1_r
                    outcome = "TP1_BE"
                    break
                if bar_h >= tp2:
                    exit_idx = j
                    r_mult = exit_prof.tp1_frac * exit_prof.tp1_r + (1.0 - exit_prof.tp1_frac) * exit_prof.tp2_r
                    outcome = "TP2"
                    break
        else:
            ask_h = bar_h + spread
            ask_l = bar_l + spread
            if not tp1_hit:
                if ask_h >= sl:
                    exit_idx = j
                    r_mult = -1.0
                    outcome = "SL"
                    break
                if ask_l <= tp1:
                    if not is_partial:
                        exit_idx = j
                        r_mult = exit_prof.tp1_r
                        outcome = "TP"
                        break
                    tp1_hit = True
                    if ask_l <= tp2:
                        exit_idx = j
                        r_mult = exit_prof.tp1_frac * exit_prof.tp1_r + (1.0 - exit_prof.tp1_frac) * exit_prof.tp2_r
                        outcome = "TP2"
                        break
                    sl = entry  # BE active starting bar j+1
            else:
                if ask_h >= sl:
                    exit_idx = j
                    r_mult = exit_prof.tp1_frac * exit_prof.tp1_r
                    outcome = "TP1_BE"
                    break
                if ask_l <= tp2:
                    exit_idx = j
                    r_mult = exit_prof.tp1_frac * exit_prof.tp1_r + (1.0 - exit_prof.tp1_frac) * exit_prof.tp2_r
                    outcome = "TP2"
                    break

        # Flat-by session close for M15 intraday strategies
        if flat_hm is not None:
            hm_j = dt_j.hour * 60 + dt_j.minute
            if dt_j.date() > entry_date or hm_j >= flat_hm:
                exit_idx = j
                exit_bid = closes[j]
                raw_r = (exit_bid - entry) / sl_dist if sig.direction == "BUY" else (entry - (exit_bid + spread)) / sl_dist
                if tp1_hit:
                    r_mult = exit_prof.tp1_frac * exit_prof.tp1_r + (1.0 - exit_prof.tp1_frac) * raw_r
                    outcome = "TP1_FLAT"
                else:
                    r_mult = raw_r
                    outcome = "FLAT"
                break
    else:
        exit_bid = closes[last_bar]
        raw_r = (exit_bid - entry) / sl_dist if sig.direction == "BUY" else (entry - (exit_bid + spread)) / sl_dist
        if tp1_hit:
            r_mult = exit_prof.tp1_frac * exit_prof.tp1_r + (1.0 - exit_prof.tp1_frac) * raw_r
            outcome = "TP1_TIMEOUT"
        else:
            r_mult = raw_r
            outcome = "TIMEOUT"

    return (
        Trade(
            pair=data["pair"],
            session=session,
            model=model.name,
            exit_name=exit_prof.name,
            direction=sig.direction,
            entry_time=times[entry_idx],
            exit_time=times[exit_idx],
            entry_wib=wib_dts[entry_idx],
            exit_wib=wib_dts[exit_idx],
            r_mult=r_mult,
            outcome=outcome,
            is_oos=sig.is_oos,
        ),
        exit_idx,
    )


def simulate_cell_trades(
    data: dict[str, Any],
    model: EntryModel,
    session: str,
    signals: list[SignalEvent],
    exit_prof: ExitProfile,
    spread_mult: float = 1.0,
) -> list[Trade]:
    trades: list[Trade] = []
    busy_until_idx = -1
    for sig in signals:
        if sig.entry_idx <= busy_until_idx:
            continue
        tr, exit_idx = simulate_exit(data, model, session, sig, exit_prof, spread_mult=spread_mult)
        trades.append(tr)
        busy_until_idx = exit_idx
    return trades


def compute_metrics(trades: list[Trade]) -> dict[str, float]:
    n = len(trades)
    if n == 0:
        return {"n": 0, "wr": 0.0, "pf": 0.0, "exp_r": 0.0, "tot_r": 0.0, "dd_r": 0.0}
    wins = sum(1 for t in trades if t.r_mult > 0)
    gw = sum(t.r_mult for t in trades if t.r_mult > 0)
    gl = abs(sum(t.r_mult for t in trades if t.r_mult < 0))
    pf = (gw / gl) if gl > 1e-9 else (99.99 if gw > 0 else 0.0)
    tot_r = sum(t.r_mult for t in trades)

    ordered = sorted(trades, key=lambda t: t.exit_time)
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in ordered:
        eq += t.r_mult
        if eq > peak:
            peak = eq
        if peak - eq > max_dd:
            max_dd = peak - eq

    return {
        "n": n,
        "wr": 100.0 * wins / n,
        "pf": pf,
        "exp_r": tot_r / n,
        "tot_r": tot_r,
        "dd_r": max_dd,
    }


def select_combo_matrix_is_only(
    cell_results: dict[tuple[str, str], list[tuple[EntryModel, ExitProfile, list[Trade]]]],
    min_is_n: int,
    min_is_wr: float,
    min_is_pf: float,
) -> dict[tuple[str, str], tuple[EntryModel, ExitProfile]]:
    """
    Strictly In-Sample (IS) combo selector — ZERO OOS peeking!
    Picks best (model, exit) per (pair, session) cell meeting IS thresholds, else skips cell.
    """
    matrix: dict[tuple[str, str], tuple[EntryModel, ExitProfile]] = {}
    for pair in PAIRS:
        for session in SESSIONS:
            candidates = cell_results.get((pair, session), [])
            best_key: tuple[EntryModel, ExitProfile] | None = None
            best_score = -1.0
            for model, exit_prof, trades in candidates:
                is_trades = [t for t in trades if not t.is_oos]
                m = compute_metrics(is_trades)
                if m["n"] < min_is_n:
                    continue
                if m["wr"] < min_is_wr:
                    continue
                if m["pf"] < min_is_pf:
                    continue
                # Plateau-preferring score: PF * sqrt(N) capped so 100% tiny samples don't dominate
                capped_pf = min(m["pf"], 4.0)
                score = capped_pf * math.sqrt(m["n"]) * (0.5 + m["exp_r"])
                if score > best_score:
                    best_score = score
                    best_key = (model, exit_prof)
            if best_key is not None:
                matrix[(pair, session)] = best_key
    return matrix


def build_portfolio_trades(
    matrix: dict[tuple[str, str], tuple[EntryModel, ExitProfile]],
    pair_data: dict[str, dict[str, Any]],
    signal_cache: dict[tuple[str, str, str], list[SignalEvent]],
    spread_mult: float = 1.0,
    daily_loss_circuit_breaker_r: float | None = None,
) -> list[Trade]:
    """
    Execute frozen combo matrix chronologically with realistic single-position-per-pair lock
    and optional daily loss circuit breaker (-2.0R per WIB day).
    """
    raw: list[Trade] = []
    for (pair, session), (model, exit_prof) in matrix.items():
        sigs = signal_cache.get((pair, session, model.name), [])
        raw.extend(simulate_cell_trades(pair_data[pair], model, session, sigs, exit_prof, spread_mult=spread_mult))

    raw.sort(key=lambda t: (t.entry_time, t.pair, t.session))

    accepted: list[Trade] = []
    pair_busy_until: dict[str, int] = defaultdict(lambda: -1)
    daily_closed_r: dict[date, float] = defaultdict(float)
    open_queue: list[Trade] = []

    for tr in raw:
        # Flush already-closed trades before tr.entry_time for accurate daily realized circuit breaker
        still_open: list[Trade] = []
        for ot in open_queue:
            if ot.exit_time <= tr.entry_time:
                daily_closed_r[ot.exit_wib.date()] += ot.r_mult
            else:
                still_open.append(ot)
        open_queue = still_open

        if tr.entry_time <= pair_busy_until[tr.pair]:
            continue
        if daily_loss_circuit_breaker_r is not None:
            if daily_closed_r[tr.entry_wib.date()] <= daily_loss_circuit_breaker_r:
                continue

        accepted.append(tr)
        pair_busy_until[tr.pair] = tr.exit_time
        open_queue.append(tr)

    return accepted


def monte_carlo_bootstrap(trades: list[Trade], iterations: int = 5000, seed: int = 42) -> dict[str, float]:
    """trader-timemachine style 5,000x bootstrap replay on realized trade R-multiples."""
    n = len(trades)
    if n == 0:
        return {"p_profit": 0.0, "med_r": 0.0, "p95_dd": 0.0, "p95_streak": 0.0, "safe_risk_pct": 0.0}
    rng = random.Random(seed)
    rs = [t.r_mult for t in trades]
    final_rs: list[float] = []
    max_dds: list[float] = []
    max_streaks: list[int] = []
    profit_cnt = 0

    for _ in range(iterations):
        eq = 0.0
        peak = 0.0
        dd = 0.0
        streak = 0
        worst_streak = 0
        for _ in range(n):
            r = rs[rng.randrange(n)]
            eq += r
            if eq > peak:
                peak = eq
            if peak - eq > dd:
                dd = peak - eq
            if r < 0:
                streak += 1
                if streak > worst_streak:
                    worst_streak = streak
            else:
                streak = 0
        if eq > 0:
            profit_cnt += 1
        final_rs.append(eq)
        max_dds.append(dd)
        max_streaks.append(worst_streak)

    final_rs.sort()
    max_dds.sort()
    max_streaks.sort()
    p95_dd = max_dds[int(0.95 * iterations)]
    p95_streak = max_streaks[int(0.95 * iterations)]
    safe_risk = (15.0 / p95_dd) if p95_dd > 0 else 2.0

    return {
        "p_profit": 100.0 * profit_cnt / iterations,
        "med_r": final_rs[iterations // 2],
        "p95_dd": p95_dd,
        "p95_streak": float(p95_streak),
        "safe_risk_pct": min(2.0, safe_risk),
    }


def evaluate_5_gates(
    label: str,
    full_trades: list[Trade],
    stress15_trades: list[Trade],
) -> tuple[bool, list[str]]:
    full_m = compute_metrics(full_trades)
    oos_m = compute_metrics([t for t in full_trades if t.is_oos])
    st_full_m = compute_metrics(stress15_trades)
    st_oos_m = compute_metrics([t for t in stress15_trades if t.is_oos])

    checks = [
        (
            "Gate 1 — Win Rate >= 70% (OOS & Full 6M)",
            oos_m["wr"] >= 70.0 and full_m["wr"] >= 70.0,
            f"OOS WR={oos_m['wr']:.1f}%, Full WR={full_m['wr']:.1f}%",
        ),
        (
            "Gate 2 — True Positive Edge (PF >= 1.25 & OOS ExpR >= +0.05)",
            oos_m["pf"] >= 1.25 and full_m["pf"] >= 1.25 and oos_m["exp_r"] >= 0.05,
            f"OOS PF={oos_m['pf']:.2f}, Full PF={full_m['pf']:.2f}, OOS ExpR={oos_m['exp_r']:+.3f}",
        ),
        (
            "Gate 3 — Sample Size (Full N >= 80 & OOS N >= 25)",
            full_m["n"] >= 80 and oos_m["n"] >= 25,
            f"Full N={int(full_m['n'])}, OOS N={int(oos_m['n'])}",
        ),
        (
            "Gate 4 — 1.5x Spread Stress (OOS PF >= 1.10 & Full PF >= 1.15)",
            st_oos_m["pf"] >= 1.10 and st_full_m["pf"] >= 1.15,
            f"1.5x OOS PF={st_oos_m['pf']:.2f}, 1.5x Full PF={st_full_m['pf']:.2f}",
        ),
        (
            "Gate 5 — Drawdown Control (Full MaxDD <= 10.0R)",
            full_m["dd_r"] <= 10.0,
            f"Full MaxDD={full_m['dd_r']:.2f}R",
        ),
    ]

    passed_all = all(ok for _, ok, _ in checks)
    lines = [f"\n--- 5-GATE REAL-ACCOUNT SCORECARD: {label} ---"]
    for title, ok, detail in checks:
        lines.append(f"  [{'PASS' if ok else 'FAIL'}] {title} -> {detail}")
    verdict = "PASS_FOR_REAL (Eligible for small-risk live test)" if passed_all else "HOLD_DEMO_ONLY (BELUM LULUS SYARAT AKUN REAL)"
    lines.append(f"  >>> VERDICT: {verdict}")
    return passed_all, lines


def print_monthly_table(title: str, trades: list[Trade]) -> None:
    print(f"\nMonthly Breakdown — {title}:")
    by_month: dict[str, list[Trade]] = defaultdict(list)
    for t in trades:
        by_month[t.entry_wib.strftime("%Y-%m")].append(t)
    print(f"  {'Month':<8} | {'Phase':<5} | {'N':>4} | {'WR%':>5} | {'PF':>5} | {'ExpR':>6} | {'TotR':>7}")
    print("  " + "-" * 54)
    for ym in sorted(by_month.keys()):
        sub = by_month[ym]
        m = compute_metrics(sub)
        oos_cnt = sum(1 for t in sub if t.is_oos)
        phase = "OOS" if oos_cnt == len(sub) else ("IS" if oos_cnt == 0 else "MIX")
        print(
            f"  {ym:<8} | {phase:<5} | {int(m['n']):>4} | {m['wr']:>5.1f} | "
            f"{m['pf']:>5.2f} | {m['exp_r']:>+6.3f} | {m['tot_r']:>+7.2f}"
        )


def print_combo_matrix(
    title: str,
    matrix: dict[tuple[str, str], tuple[EntryModel, ExitProfile]],
    pair_data: dict[str, dict[str, Any]],
    signal_cache: dict[tuple[str, str, str], list[SignalEvent]],
) -> None:
    print(f"\nPair x Session Combo Matrix — {title} (Selected strictly on IS 2026-06-08..2026-10-08):")
    print(
        f"  {'Pair':<6} | {'Session':<10} | {'Strategy + Exit':<36} | "
        f"{'IS_N':>4} | {'IS_WR':>5} | {'IS_PF':>5} | {'OOS_N':>5} | {'OOS_WR':>6} | {'OOS_PF':>6} | {'OOS_R':>6}"
    )
    print("  " + "-" * 108)
    for pair in PAIRS:
        for session in SESSIONS:
            key = (pair, session)
            if key not in matrix:
                print(f"  {pair:<6} | {session:<10} | {'SKIP (NO_TRADE)':<36} |    - |     - |     - |     - |      - |      - |      -")
                continue
            model, exit_prof = matrix[key]
            sigs = signal_cache.get((pair, session, model.name), [])
            tr = simulate_cell_trades(pair_data[pair], model, session, sigs, exit_prof, spread_mult=1.0)
            ism = compute_metrics([t for t in tr if not t.is_oos])
            oosm = compute_metrics([t for t in tr if t.is_oos])
            strat_label = f"{model.name} [{exit_prof.name}]"
            print(
                f"  {pair:<6} | {session:<10} | {strat_label:<36} | "
                f"{int(ism['n']):>4} | {ism['wr']:>5.1f} | {ism['pf']:>5.2f} | "
                f"{int(oosm['n']):>5} | {oosm['wr']:>6.1f} | {oosm['pf']:>6.2f} | {oosm['tot_r']:>+6.2f}"
            )


def main() -> int:
    t_start = time.time()
    if not mt5.initialize():
        print(f"[ERROR] mt5.initialize() failed: {mt5.last_error()}")
        return 1

    try:
        acc = mt5.account_info()
        winter_offset = detect_winter_broker_offset()
        print("=" * 116)
        print(
            f"1-SEMESTER (6M) COMBO BACKTEST | Server: {acc.server if acc else 'unknown'} | "
            f"IS: 2026-06-08..2026-10-08 | Blind OOS: 2026-10-08..2026-12-08 WIB"
        )
        print("=" * 116)

        pair_data: dict[str, dict[str, Any]] = {}
        for pair in PAIRS:
            d = load_pair_data(pair, winter_offset)
            if d is None:
                continue
            print(
                f"  {pair:<6}: M15={len(d['m15_t']):5d} ({d['m15_wib'][0].strftime('%Y-%m-%d')}..{d['m15_wib'][-1].strftime('%Y-%m-%d')}) | "
                f"H1={len(d['h1_t']):4d} | H4={len(d['h4_c']):4d} | D1={len(d['d1_c']):3d} | Spread={SPREAD_PIPS[pair]:.1f}p"
            )
            pair_data[pair] = d

        if len(pair_data) < 5:
            print(f"[ERROR] Only {len(pair_data)}/5 pairs loaded.")
            return 2

        # Step 1: Collect all closed-bar signals once per (pair, session, model) & evaluate all 4 exits
        signal_cache: dict[tuple[str, str, str], list[SignalEvent]] = {}
        cell_results: dict[tuple[str, str], list[tuple[EntryModel, ExitProfile, list[Trade]]]] = defaultdict(list)

        for pair, d in pair_data.items():
            for model in ENTRY_MODELS:
                for session in model.sessions:
                    sigs = collect_signals(d, model, session)
                    signal_cache[(pair, session, model.name)] = sigs
                    for exit_prof in EXIT_PROFILES:
                        trades = simulate_cell_trades(d, model, session, sigs, exit_prof, spread_mult=1.0)
                        cell_results[(pair, session)].append((model, exit_prof, trades))

        # Step 2: Build 3 strictly IS-selected combo matrices (ZERO OOS peeking!)
        combos = [
            ("COMBO_1_HIGH_WR_70", select_combo_matrix_is_only(cell_results, min_is_n=10, min_is_wr=70.0, min_is_pf=1.25)),
            ("COMBO_2_HIGH_WR_65", select_combo_matrix_is_only(cell_results, min_is_n=10, min_is_wr=65.0, min_is_pf=1.25)),
            ("COMBO_3_BEST_PF_ALL", select_combo_matrix_is_only(cell_results, min_is_n=10, min_is_wr=0.0, min_is_pf=1.30)),
        ]

        print("\n" + "=" * 116)
        print("COMBO PORTFOLIO SUMMARY — IS (4M) vs BLIND OOS (2M) vs FULL 1-SEMESTER (6M)")
        print("=" * 116)
        hdr = (
            f"{'Portfolio':<26} | {'Cells':>5} | {'IS_N':>4} | {'IS_WR':>5} | {'IS_PF':>5} | "
            f"{'OOS_N':>5} | {'OOS_WR':>6} | {'OOS_PF':>6} | {'OOS_R':>7} | "
            f"{'6M_N':>4} | {'6M_WR':>5} | {'6M_PF':>5} | {'6M_R':>7} | {'DD_R':>5}"
        )
        print(hdr)
        print("-" * len(hdr))

        portfolio_trades_1x: dict[str, list[Trade]] = {}
        portfolio_trades_15x: dict[str, list[Trade]] = {}
        portfolio_trades_20x: dict[str, list[Trade]] = {}

        for name, matrix in combos:
            tr_1x = build_portfolio_trades(matrix, pair_data, signal_cache, spread_mult=1.0)
            tr_cb = build_portfolio_trades(matrix, pair_data, signal_cache, spread_mult=1.0, daily_loss_circuit_breaker_r=-2.0)
            tr_15x = build_portfolio_trades(matrix, pair_data, signal_cache, spread_mult=1.5)
            tr_20x = build_portfolio_trades(matrix, pair_data, signal_cache, spread_mult=2.0)

            portfolio_trades_1x[name] = tr_1x
            portfolio_trades_15x[name] = tr_15x
            portfolio_trades_20x[name] = tr_20x

            for tag, tr_set in [(name, tr_1x), (name + "+CB", tr_cb)]:
                ism = compute_metrics([t for t in tr_set if not t.is_oos])
                oosm = compute_metrics([t for t in tr_set if t.is_oos])
                fm = compute_metrics(tr_set)
                print(
                    f"{tag:<26} | {len(matrix):>2}/15 | {int(ism['n']):>4} | {ism['wr']:>5.1f} | {ism['pf']:>5.2f} | "
                    f"{int(oosm['n']):>5} | {oosm['wr']:>6.1f} | {oosm['pf']:>6.2f} | {oosm['tot_r']:>+7.2f} | "
                    f"{int(fm['n']):>4} | {fm['wr']:>5.1f} | {fm['pf']:>5.2f} | {fm['tot_r']:>+7.2f} | {fm['dd_r']:>5.2f}"
                )

        # Print Pair x Session Matrices for best High-WR combo and Best-PF combo
        c1_name, c1_mat = combos[0]
        c2_name, c2_mat = combos[1]
        c3_name, c3_mat = combos[2]
        primary_hw_name, primary_hw_mat = (c1_name, c1_mat) if len(c1_mat) >= 3 else (c2_name, c2_mat)

        print_combo_matrix(primary_hw_name, primary_hw_mat, pair_data, signal_cache)
        if primary_hw_name == c1_name and len(c2_mat) != len(c1_mat):
            print_combo_matrix(c2_name, c2_mat, pair_data, signal_cache)
        print_combo_matrix(c3_name, c3_mat, pair_data, signal_cache)

        # Monthly Consistency
        print("\n" + "=" * 90)
        print("MONTH-BY-MONTH CONSISTENCY (2026-06 .. 2026-12 WIB)")
        print("=" * 90)
        print_monthly_table(primary_hw_name, portfolio_trades_1x[primary_hw_name])
        if primary_hw_name == c1_name:
            print_monthly_table(c2_name, portfolio_trades_1x[c2_name])
        print_monthly_table(c3_name, portfolio_trades_1x[c3_name])

        # Adversarial Spread Stress Test (1.0x, 1.5x, 2.0x)
        print("\n" + "=" * 100)
        print("ADVERSARIAL SPREAD STRESS TEST (1.0x vs 1.5x vs 2.0x Realistic Spread)")
        print("=" * 100)
        print(
            f"  {'Portfolio':<22} | {'Mult':>4} | {'OOS_N':>5} | {'OOS_WR':>6} | {'OOS_PF':>6} | "
            f"{'OOS_R':>7} | {'6M_WR':>5} | {'6M_PF':>5} | {'6M_R':>7} | {'DD_R':>5}"
        )
        print("  " + "-" * 96)
        for name, _ in combos:
            for mult, tr_set in [
                ("1.0x", portfolio_trades_1x[name]),
                ("1.5x", portfolio_trades_15x[name]),
                ("2.0x", portfolio_trades_20x[name]),
            ]:
                oosm = compute_metrics([t for t in tr_set if t.is_oos])
                fm = compute_metrics(tr_set)
                print(
                    f"  {name:<22} | {mult:>4} | {int(oosm['n']):>5} | {oosm['wr']:>6.1f} | {oosm['pf']:>6.2f} | "
                    f"{oosm['tot_r']:>+7.2f} | {fm['wr']:>5.1f} | {fm['pf']:>5.2f} | {fm['tot_r']:>+7.2f} | {fm['dd_r']:>5.2f}"
                )

        # Monte Carlo Bootstrap (5,000 iterations)
        print("\n" + "=" * 100)
        print("MONTE CARLO BOOTSTRAP REPLAY (5,000 iterations — trader-timemachine style)")
        print("=" * 100)
        print(
            f"  {'Portfolio & Split':<30} | {'N':>4} | {'P(Profit)':>9} | {'Med_R':>7} | "
            f"{'95% DD_R':>8} | {'95% Streak':>10} | {'SafeRisk% (DD<=15%)':>19}"
        )
        print("  " + "-" * 100)
        for name, _ in combos:
            tr_full = portfolio_trades_1x[name]
            tr_oos = [t for t in tr_full if t.is_oos]
            for tag, subset in [(f"{name} [OOS 2M]", tr_oos), (f"{name} [Full 6M]", tr_full)]:
                mc = monte_carlo_bootstrap(subset, iterations=5000, seed=42)
                print(
                    f"  {tag:<30} | {len(subset):>4} | {mc['p_profit']:>8.1f}% | {mc['med_r']:>+7.2f} | "
                    f"{mc['p95_dd']:>8.2f} | {int(mc['p95_streak']):>10d} | {mc['safe_risk_pct']:>18.2f}%"
                )

        # 5-Gate Real-Account Readiness Scorecard
        print("\n" + "=" * 100)
        print("BACKTEST-EXPERT 5-GATE REAL-ACCOUNT READINESS SCORECARD")
        print("=" * 100)
        for name, _ in combos:
            _, lines = evaluate_5_gates(name, portfolio_trades_1x[name], portfolio_trades_15x[name])
            for line in lines:
                print(line)

        print(f"\nCompleted in {time.time() - t_start:.2f}s.")
        return 0
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    sys.exit(main())
