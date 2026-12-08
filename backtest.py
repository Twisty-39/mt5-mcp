"""
Historical Zero-Lookahead Multi-Pair MT5 Backtest for mt5-mcp Strategy Diagnostics.

Tests 17 strategy configurations (S0..S16) across EURUSD, AUDUSD, USDCAD, USDJPY, GBPUSD
on ~3 months of M15/H1/H4 MT5 history with realistic Bid/Ask spread simulation,
conservative SL-first intrabar resolution, WIB session breakdown, and 65% IS / 35% OOS split.
"""

from __future__ import annotations

import math
import sys
import time
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import MetaTrader5 as mt5

PAIRS = ["EURUSD", "AUDUSD", "USDCAD", "USDJPY", "GBPUSD"]
M15_BARS = 6500
H1_BARS = int(M15_BARS / 4) + 300
H4_BARS = int(M15_BARS / 16) + 250

SPREAD_PIPS = {
    "EURUSD": 0.5,
    "AUDUSD": 0.6,
    "USDCAD": 0.7,
    "USDJPY": 0.6,
    "GBPUSD": 0.7,
}

MAX_HOLD_BARS = 48
COOLDOWN_BARS = 4
IS_SPLIT_RATIO = 0.65
DEFAULT_WINTER_BROKER_OFFSET = 2
WIB_OFFSET = 7


@dataclass
class Trade:
    pair: str
    strategy: str
    direction: str  # "BUY" | "SELL"
    entry_time: int  # broker timestamp
    exit_time: int
    wib_hour: int
    wib_minute: int
    entry_price: float
    sl: float
    tp: float
    r_mult: float
    outcome: str  # "TP" | "SL" | "BE" | "TIMEOUT"
    is_oos: bool


@dataclass
class StrategyConfig:
    name: str
    mode: str  # "baseline" | "pullback" | "deep_pullback" | "breakout_8" | "asia_sweep" | "mean_rev_rsi"
    rr: float = 1.5
    session: str = "all"  # "all" | "killzone" | "london" | "overlap" | "asia" | "judas"
    require_h4: bool = False
    require_ema200: bool = False
    min_h1_adx: float = 0.0
    max_h1_adx: float = 999.0
    be_at_r: float | None = None
    sl_atr_mult: float = 1.5


STRATEGIES: list[StrategyConfig] = [
    StrategyConfig("S0_Baseline_AllHours_1.5R", mode="baseline", rr=1.5, session="all"),
    StrategyConfig("S1_Baseline_Killzone_1.5R", mode="baseline", rr=1.5, session="killzone"),
    StrategyConfig("S2_Baseline_Killzone_2.0R", mode="baseline", rr=2.0, session="killzone"),
    StrategyConfig("S3_Baseline_Killzone_1.5R_BE1R", mode="baseline", rr=1.5, session="killzone", be_at_r=1.0),
    StrategyConfig("S4_H4_H1_M15_Killzone_1.5R", mode="baseline", rr=1.5, session="killzone", require_h4=True),
    StrategyConfig("S5_H4_H1_M15_Killzone_2.0R", mode="baseline", rr=2.0, session="killzone", require_h4=True),
    StrategyConfig("S6_PullbackReject_H1M15_KZ_1.5R", mode="pullback", rr=1.5, session="killzone"),
    StrategyConfig("S7_PullbackReject_H4H1M15_KZ_1.5R", mode="pullback", rr=1.5, session="killzone", require_h4=True),
    StrategyConfig("S8_PullbackReject_H4H1M15_KZ_2.0R", mode="pullback", rr=2.0, session="killzone", require_h4=True),
    StrategyConfig("S9_Pullback_ADX20_H4H1_KZ_1.5R", mode="pullback", rr=1.5, session="killzone", require_h4=True, min_h1_adx=20.0),
    StrategyConfig("S10_Pullback_ADX25_H4H1_KZ_2.0R", mode="pullback", rr=2.0, session="killzone", require_h4=True, min_h1_adx=25.0),
    StrategyConfig("S11_DeepPullback_EMA200_KZ_1.5R", mode="deep_pullback", rr=1.5, session="killzone", require_h4=True, require_ema200=True),
    StrategyConfig("S12_Breakout8_H4H1_ADX20_KZ_1.5R", mode="breakout_8", rr=1.5, session="killzone", require_h4=True, min_h1_adx=20.0),
    StrategyConfig("S13_AsiaSweep_Judas_1.5R", mode="asia_sweep", rr=1.5, session="judas"),
    StrategyConfig("S14_MeanRev_RSI_Asia_1.5R", mode="mean_rev_rsi", rr=1.5, session="asia", max_h1_adx=22.0),
    StrategyConfig("S15_Pullback_OverlapOnly_1.5R", mode="pullback", rr=1.5, session="overlap", require_h4=True),
    StrategyConfig("S16_Pullback_LondonOnly_1.5R", mode="pullback", rr=1.5, session="london", require_h4=True),
]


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
    """Detect broker winter UTC offset from live tick if possible, else fallback to +2."""
    now_utc = datetime.now(timezone.utc)
    now_ts = time.time()
    for sym in PAIRS:
        tick = mt5.symbol_info_tick(sym)
        if tick is not None and tick.time > 0:
            diff_hours = round((tick.time - now_ts) / 3600.0)
            if -6 <= diff_hours <= 6:
                is_dst = _us_dst_active(now_utc)
                return int(diff_hours - (1 if is_dst else 0))
    return DEFAULT_WINTER_BROKER_OFFSET


def broker_ts_to_wib(ts: int, winter_offset: int) -> datetime:
    approx_utc = datetime.fromtimestamp(ts - winter_offset * 3600, tz=timezone.utc)
    exact_offset = winter_offset + (1 if _us_dst_active(approx_utc) else 0)
    utc_dt = datetime.fromtimestamp(ts - exact_offset * 3600, tz=timezone.utc)
    return utc_dt + timedelta(hours=WIB_OFFSET)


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
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs[i] = tr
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
    seed_slice = [dx_vals[j] for j in range(period, first_adx_idx + 1) if dx_vals[j] is not None]
    if len(seed_slice) < period:
        return out
    adx = sum(seed_slice) / period
    out[first_adx_idx] = adx
    for i in range(first_adx_idx + 1, n):
        dx = dx_vals[i]
        if dx is None:
            continue
        adx = (adx * (period - 1) + dx) / period
        out[i] = adx
    return out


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
    spread_price = SPREAD_PIPS.get(pair, 0.7) * pip_size

    # Start at pos=1 so we strictly exclude the currently forming bar
    m15 = mt5.copy_rates_from_pos(pair, mt5.TIMEFRAME_M15, 1, M15_BARS)
    h1 = mt5.copy_rates_from_pos(pair, mt5.TIMEFRAME_H1, 1, H1_BARS)
    h4 = mt5.copy_rates_from_pos(pair, mt5.TIMEFRAME_H4, 1, H4_BARS)
    if m15 is None or h1 is None or h4 is None or len(m15) == 0:
        print(f"[WARN] Missing bars for {pair}: M15={0 if m15 is None else len(m15)}")
        return None

    m15_t = [int(r["time"]) for r in m15]
    m15_o = [float(r["open"]) for r in m15]
    m15_h = [float(r["high"]) for r in m15]
    m15_l = [float(r["low"]) for r in m15]
    m15_c = [float(r["close"]) for r in m15]

    h1_t = [int(r["time"]) for r in h1]
    h1_h = [float(r["high"]) for r in h1]
    h1_l = [float(r["low"]) for r in h1]
    h1_c = [float(r["close"]) for r in h1]
    h1_close_t = [t + 3600 for t in h1_t]

    h4_t = [int(r["time"]) for r in h4]
    h4_c = [float(r["close"]) for r in h4]
    h4_close_t = [t + 14400 for t in h4_t]

    wib_dts = [broker_ts_to_wib(t, winter_offset) for t in m15_t]

    # Precompute Asia range (07:00..13:45 WIB) strictly per WIB date for zero-lookahead usage at >= 14:00 WIB
    asia_acc: dict[date, list[float]] = {}
    asia_counts: dict[date, int] = {}
    for idx, dt in enumerate(wib_dts):
        if 7 <= dt.hour < 14:
            d = dt.date()
            if d not in asia_acc:
                asia_acc[d] = [m15_h[idx], m15_l[idx]]
                asia_counts[d] = 1
            else:
                if m15_h[idx] > asia_acc[d][0]:
                    asia_acc[d][0] = m15_h[idx]
                if m15_l[idx] < asia_acc[d][1]:
                    asia_acc[d][1] = m15_l[idx]
                asia_counts[d] += 1

    asia_ranges: dict[date, tuple[float, float]] = {
        d: (hl[0], hl[1]) for d, hl in asia_acc.items() if asia_counts[d] >= 16
    }

    return {
        "pair": pair,
        "pip_size": pip_size,
        "spread_price": spread_price,
        "m15_t": m15_t,
        "m15_o": m15_o,
        "m15_h": m15_h,
        "m15_l": m15_l,
        "m15_c": m15_c,
        "wib_dts": wib_dts,
        "m15_ema20": ema_series(m15_c, 20),
        "m15_ema50": ema_series(m15_c, 50),
        "m15_ema200": ema_series(m15_c, 200),
        "m15_rsi": rsi_series(m15_c, 14),
        "m15_atr": atr_series(m15_h, m15_l, m15_c, 14),
        "h1_close_t": h1_close_t,
        "h1_c": h1_c,
        "h1_ema20": ema_series(h1_c, 20),
        "h1_ema50": ema_series(h1_c, 50),
        "h1_ema200": ema_series(h1_c, 200),
        "h1_adx": adx_series(h1_h, h1_l, h1_c, 14),
        "h4_close_t": h4_close_t,
        "h4_c": h4_c,
        "h4_ema20": ema_series(h4_c, 20),
        "h4_ema50": ema_series(h4_c, 50),
        "h4_ema200": ema_series(h4_c, 200),
        "asia_ranges": asia_ranges,
    }


def in_session(dt_wib: datetime, session: str) -> bool:
    hm = dt_wib.hour * 60 + dt_wib.minute
    if session == "all":
        return True
    if session == "killzone":
        return 14 * 60 <= hm <= 22 * 60 + 30
    if session == "london":
        return 14 * 60 <= hm < 18 * 60 + 30
    if session == "overlap":
        return 18 * 60 + 30 <= hm <= 22 * 60 + 30
    if session == "asia":
        return 8 * 60 <= hm < 14 * 60
    if session == "judas":
        return 14 * 60 <= hm < 21 * 60
    return True


def wib_session_bucket(hour: int, minute: int) -> str:
    hm = hour * 60 + minute
    if 7 * 60 <= hm < 14 * 60:
        return "Asia (07:00-13:59 WIB)"
    if 14 * 60 <= hm < 18 * 60 + 30:
        return "London (14:00-18:29 WIB)"
    if 18 * 60 + 30 <= hm < 23 * 60:
        return "Overlap NY (18:30-22:59 WIB)"
    return "Late NY/Rollover (23:00-06:59 WIB)"


def simulate_trade(
    data: dict[str, Any],
    entry_idx: int,
    direction: str,
    sl_dist: float,
    cfg: StrategyConfig,
    is_oos: bool,
) -> tuple[Trade, int]:
    """
    Conservative Bid/Ask trade simulator on MT5 BID OHLC bars:
    - BUY enters at Ask (open + spread), SL/TP evaluated on Bid (low/high).
    - SELL enters at Bid (open), SL/TP evaluated on Ask (high + spread / low + spread).
    - If both SL and TP are hit on the same M15 bar, SL wins (worst-case).
    - Optional BE activates only after a bar closes having reached >= +be_at_r without hitting SL.
    """
    m15_t = data["m15_t"]
    m15_o = data["m15_o"]
    m15_h = data["m15_h"]
    m15_l = data["m15_l"]
    m15_c = data["m15_c"]
    spread = data["spread_price"]
    n = len(m15_t)

    open_bid = m15_o[entry_idx]
    if direction == "BUY":
        entry = open_bid + spread
        sl = entry - sl_dist
        tp = entry + cfg.rr * sl_dist
    else:
        entry = open_bid
        sl = entry + sl_dist
        tp = entry - cfg.rr * sl_dist

    be_active = False
    be_trigger = (
        (entry + cfg.be_at_r * sl_dist if direction == "BUY" else entry - cfg.be_at_r * sl_dist)
        if cfg.be_at_r is not None
        else None
    )

    last_bar = min(n - 1, entry_idx + MAX_HOLD_BARS - 1)
    exit_idx = last_bar
    r_mult = 0.0
    outcome = "TIMEOUT"

    for j in range(entry_idx, last_bar + 1):
        bar_h = m15_h[j]
        bar_l = m15_l[j]

        if direction == "BUY":
            hit_sl = bar_l <= sl
            hit_tp = bar_h >= tp
            if hit_sl:
                exit_idx = j
                if be_active:
                    r_mult = 0.0
                    outcome = "BE"
                else:
                    r_mult = -1.0
                    outcome = "SL"
                break
            if hit_tp:
                exit_idx = j
                r_mult = cfg.rr
                outcome = "TP"
                break
            if be_trigger is not None and not be_active and bar_h >= be_trigger:
                be_active = True
                sl = entry
        else:
            ask_h = bar_h + spread
            ask_l = bar_l + spread
            hit_sl = ask_h >= sl
            hit_tp = ask_l <= tp
            if hit_sl:
                exit_idx = j
                if be_active:
                    r_mult = 0.0
                    outcome = "BE"
                else:
                    r_mult = -1.0
                    outcome = "SL"
                break
            if hit_tp:
                exit_idx = j
                r_mult = cfg.rr
                outcome = "TP"
                break
            if be_trigger is not None and not be_active and ask_l <= be_trigger:
                be_active = True
                sl = entry
    else:
        # Timeout at close of last_bar
        exit_bid = m15_c[last_bar]
        if direction == "BUY":
            r_mult = (exit_bid - entry) / sl_dist
        else:
            r_mult = (entry - (exit_bid + spread)) / sl_dist
        outcome = "TIMEOUT"

    wib_dt = data["wib_dts"][entry_idx]
    trade = Trade(
        pair=data["pair"],
        strategy=cfg.name,
        direction=direction,
        entry_time=m15_t[entry_idx],
        exit_time=m15_t[exit_idx],
        wib_hour=wib_dt.hour,
        wib_minute=wib_dt.minute,
        entry_price=entry,
        sl=sl,
        tp=tp,
        r_mult=r_mult,
        outcome=outcome,
        is_oos=is_oos,
    )
    return trade, exit_idx


def evaluate_signal(
    data: dict[str, Any],
    i: int,
    h1_idx: int,
    h4_idx: int,
    cfg: StrategyConfig,
) -> tuple[str | None, float]:
    """
    Strictly zero-lookahead signal generator at entry bar index `i`:
    - Uses M15 closed bar `s = i - 1` (and `s - 1` if needed).
    - Uses closed H1 bar `h1_idx` and closed H4 bar `h4_idx`.
    Returns (direction, sl_dist) or (None, 0.0).
    """
    s = i - 1
    if s < 10:
        return None, 0.0

    pip = data["pip_size"]
    m_o = data["m15_o"][s]
    m_h = data["m15_h"][s]
    m_l = data["m15_l"][s]
    m_c = data["m15_c"][s]
    m_e20 = data["m15_ema20"][s]
    m_e50 = data["m15_ema50"][s]
    m_rsi = data["m15_rsi"][s]
    m_atr = data["m15_atr"][s]

    h1_c = data["h1_c"][h1_idx]
    h1_e20 = data["h1_ema20"][h1_idx]
    h1_e50 = data["h1_ema50"][h1_idx]
    h1_e200 = data["h1_ema200"][h1_idx]
    h1_adx = data["h1_adx"][h1_idx]

    h4_c = data["h4_c"][h4_idx]
    h4_e20 = data["h4_ema20"][h4_idx]
    h4_e50 = data["h4_ema50"][h4_idx]
    h4_e200 = data["h4_ema200"][h4_idx]

    if None in (m_e20, m_e50, m_rsi, m_atr, h1_e20, h1_e50):
        return None, 0.0
    if m_atr <= 0:
        return None, 0.0

    # ADX filters
    if cfg.min_h1_adx > 0.0:
        if h1_adx is None or h1_adx < cfg.min_h1_adx:
            return None, 0.0
    if cfg.max_h1_adx < 999.0:
        if h1_adx is None or h1_adx >= cfg.max_h1_adx:
            return None, 0.0

    h1_bull = h1_c > h1_e20 > h1_e50
    h1_bear = h1_c < h1_e20 < h1_e50

    h4_bull = True
    h4_bear = True
    if cfg.require_h4:
        if h4_e20 is None or h4_e50 is None:
            return None, 0.0
        h4_bull = h4_c > h4_e20 > h4_e50
        h4_bear = h4_c < h4_e20 < h4_e50

    ema200_bull = True
    ema200_bear = True
    if cfg.require_ema200:
        if h1_e200 is None or h4_e200 is None:
            return None, 0.0
        ema200_bull = (h1_c > h1_e200) and (h4_c > h4_e200)
        ema200_bear = (h1_c < h1_e200) and (h4_c < h4_e200)

    min_sl = 6.0 * pip
    max_sl = 40.0 * pip
    entry_open = data["m15_o"][i]

    def clamp_sl(raw_dist: float) -> float:
        return min(max(raw_dist, min_sl), max_sl)

    if cfg.mode == "baseline":
        m_bull = (m_c > m_e20 > m_e50) and (40.0 <= m_rsi <= 70.0)
        m_bear = (m_c < m_e20 < m_e50) and (30.0 <= m_rsi <= 60.0)
        if h1_bull and h4_bull and m_bull:
            return "BUY", clamp_sl(cfg.sl_atr_mult * m_atr)
        if h1_bear and h4_bear and m_bear:
            return "SELL", clamp_sl(cfg.sl_atr_mult * m_atr)
        return None, 0.0

    if cfg.mode == "pullback":
        # M15 EMA structure aligned + closed candle dipped to EMA20 and rejected cleanly
        m_bull = (
            (m_e20 > m_e50)
            and (m_l <= m_e20)
            and (m_c > m_e20)
            and (m_c > m_o)
            and (42.0 <= m_rsi <= 68.0)
        )
        m_bear = (
            (m_e20 < m_e50)
            and (m_h >= m_e20)
            and (m_c < m_e20)
            and (m_c < m_o)
            and (32.0 <= m_rsi <= 58.0)
        )
        if h1_bull and h4_bull and m_bull:
            sl_d = max(1.2 * m_atr, (entry_open - m_l) + 0.3 * m_atr)
            return "BUY", clamp_sl(sl_d)
        if h1_bear and h4_bear and m_bear:
            sl_d = max(1.2 * m_atr, (m_h - entry_open) + 0.3 * m_atr)
            return "SELL", clamp_sl(sl_d)
        return None, 0.0

    if cfg.mode == "deep_pullback":
        # Deeper pullback into EMA20..EMA50 zone + EMA200 HTF filter + bullish/bearish rejection
        m_bull = (
            (m_e20 > m_e50)
            and (m_l <= m_e20)
            and (m_l >= m_e50 - 0.5 * m_atr)
            and (m_c > m_e20)
            and (m_c > m_o)
            and (40.0 <= m_rsi <= 65.0)
        )
        m_bear = (
            (m_e20 < m_e50)
            and (m_h >= m_e20)
            and (m_h <= m_e50 + 0.5 * m_atr)
            and (m_c < m_e20)
            and (m_c < m_o)
            and (35.0 <= m_rsi <= 60.0)
        )
        if h1_bull and h4_bull and ema200_bull and m_bull:
            sl_d = max(1.2 * m_atr, (entry_open - m_l) + 0.3 * m_atr)
            return "BUY", clamp_sl(sl_d)
        if h1_bear and h4_bear and ema200_bear and m_bear:
            sl_d = max(1.2 * m_atr, (m_h - entry_open) + 0.3 * m_atr)
            return "SELL", clamp_sl(sl_d)
        return None, 0.0

    if cfg.mode == "breakout_8":
        prev_8_high = max(data["m15_h"][s - 8 : s])
        prev_8_low = min(data["m15_l"][s - 8 : s])
        body = abs(m_c - m_o)
        rng = m_h - m_l
        strong_body = rng > 0 and (body / rng) >= 0.45

        if (
            h1_bull
            and h4_bull
            and (m_e20 > m_e50)
            and (m_c > prev_8_high)
            and strong_body
            and (m_c - m_e20) <= 2.2 * m_atr
            and (50.0 <= m_rsi <= 74.0)
        ):
            return "BUY", clamp_sl(1.5 * m_atr)
        if (
            h1_bear
            and h4_bear
            and (m_e20 < m_e50)
            and (m_c < prev_8_low)
            and strong_body
            and (m_e20 - m_c) <= 2.2 * m_atr
            and (26.0 <= m_rsi <= 50.0)
        ):
            return "SELL", clamp_sl(1.5 * m_atr)
        return None, 0.0

    if cfg.mode == "asia_sweep":
        # Judas swing: during London/early NY (>=14:00 WIB), sweep Asia high/low and reclaim back inside
        entry_dt = data["wib_dts"][i]
        if entry_dt.hour < 14:
            return None, 0.0
        asia_hl = data["asia_ranges"].get(entry_dt.date())
        if asia_hl is None:
            return None, 0.0
        asia_high, asia_low = asia_hl
        if (asia_high - asia_low) < 8.0 * pip:
            return None, 0.0

        # Bullish sweep of Asia Low + reclaim close inside range
        if (m_l < asia_low) and (m_c > asia_low) and (m_c > m_o):
            sl_d = max(1.2 * m_atr, (entry_open - m_l) + 0.3 * m_atr)
            return "BUY", clamp_sl(sl_d)
        # Bearish sweep of Asia High + reclaim close inside range
        if (m_h > asia_high) and (m_c < asia_high) and (m_c < m_o):
            sl_d = max(1.2 * m_atr, (m_h - entry_open) + 0.3 * m_atr)
            return "SELL", clamp_sl(sl_d)
        return None, 0.0

    if cfg.mode == "mean_rev_rsi":
        prev_rsi = data["m15_rsi"][s - 1]
        if prev_rsi is None:
            return None, 0.0
        # Oversold turn-up in low-ADX ranging session
        if (prev_rsi < 30.0) and (m_rsi >= 30.0) and (m_c > m_o):
            sl_d = max(1.2 * m_atr, (entry_open - m_l) + 0.3 * m_atr)
            return "BUY", clamp_sl(sl_d)
        # Overbought turn-down in low-ADX ranging session
        if (prev_rsi > 70.0) and (m_rsi <= 70.0) and (m_c < m_o):
            sl_d = max(1.2 * m_atr, (m_h - entry_open) + 0.3 * m_atr)
            return "SELL", clamp_sl(sl_d)
        return None, 0.0

    return None, 0.0


def run_strategy_on_pair(
    data: dict[str, Any],
    cfg: StrategyConfig,
    split_ts: int,
) -> list[Trade]:
    trades: list[Trade] = []
    m15_t = data["m15_t"]
    h1_close_t = data["h1_close_t"]
    h4_close_t = data["h4_close_t"]
    wib_dts = data["wib_dts"]
    n = len(m15_t)

    i = 210  # Ensure M15 EMA200 & indicators are warmed up
    while i < n - 2:
        dt_wib = wib_dts[i]
        if not in_session(dt_wib, cfg.session):
            i += 1
            continue

        t_now = m15_t[i]
        h1_idx = bisect_right(h1_close_t, t_now) - 1
        h4_idx = bisect_right(h4_close_t, t_now) - 1
        if h1_idx < 205 or h4_idx < 205:
            i += 1
            continue

        direction, sl_dist = evaluate_signal(data, i, h1_idx, h4_idx, cfg)
        if direction is None or sl_dist <= 0:
            i += 1
            continue

        is_oos = t_now >= split_ts
        trade, exit_idx = simulate_trade(data, i, direction, sl_dist, cfg, is_oos)
        trades.append(trade)
        i = exit_idx + COOLDOWN_BARS

    return trades


def compute_metrics(trades: list[Trade]) -> dict[str, float]:
    n = len(trades)
    if n == 0:
        return {
            "n": 0,
            "wr": 0.0,
            "pf": 0.0,
            "exp_r": 0.0,
            "tot_r": 0.0,
            "dd_r": 0.0,
            "is_n": 0,
            "is_pf": 0.0,
            "oos_n": 0,
            "oos_pf": 0.0,
            "oos_r": 0.0,
        }

    wins = sum(1 for t in trades if t.r_mult > 0)
    gross_win = sum(t.r_mult for t in trades if t.r_mult > 0)
    gross_loss = abs(sum(t.r_mult for t in trades if t.r_mult < 0))
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (99.99 if gross_win > 0 else 0.0)
    tot_r = sum(t.r_mult for t in trades)
    exp_r = tot_r / n

    # Chronological portfolio drawdown by exit time
    ordered = sorted(trades, key=lambda t: t.exit_time)
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in ordered:
        eq += t.r_mult
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd

    is_trades = [t for t in trades if not t.is_oos]
    oos_trades = [t for t in trades if t.is_oos]

    def sub_pf(sub: list[Trade]) -> float:
        if not sub:
            return 0.0
        gw = sum(t.r_mult for t in sub if t.r_mult > 0)
        gl = abs(sum(t.r_mult for t in sub if t.r_mult < 0))
        return (gw / gl) if gl > 1e-9 else (99.99 if gw > 0 else 0.0)

    return {
        "n": n,
        "wr": 100.0 * wins / n,
        "pf": pf,
        "exp_r": exp_r,
        "tot_r": tot_r,
        "dd_r": max_dd,
        "is_n": len(is_trades),
        "is_pf": sub_pf(is_trades),
        "oos_n": len(oos_trades),
        "oos_pf": sub_pf(oos_trades),
        "oos_r": sum(t.r_mult for t in oos_trades),
    }


def main() -> int:
    if not mt5.initialize():
        print(f"[ERROR] mt5.initialize() failed: {mt5.last_error()}")
        return 1

    try:
        acc = mt5.account_info()
        winter_offset = detect_winter_broker_offset()
        print("=" * 108)
        print(f"MT5 BACKTEST | Server: {acc.server if acc else 'unknown'} | Winter Broker Offset: UTC+{winter_offset} -> Display: WIB (UTC+{WIB_OFFSET})")
        print("=" * 108)

        pair_data: dict[str, dict[str, Any]] = {}
        short_pairs = 0
        for pair in PAIRS:
            d = load_pair_data(pair, winter_offset)
            if d is None:
                short_pairs += 1
                continue
            m15_len = len(d["m15_t"])
            if m15_len < 500:
                short_pairs += 1
            start_wib = d["wib_dts"][0].strftime("%Y-%m-%d %H:%M")
            end_wib = d["wib_dts"][-1].strftime("%Y-%m-%d %H:%M")
            print(
                f"  {pair:6s}: M15={m15_len:4d} bars | H1={len(d['h1_c']):4d} | H4={len(d['h4_c']):3d} | "
                f"Spread={SPREAD_PIPS[pair]:.1f}p | {start_wib} .. {end_wib} WIB"
            )
            pair_data[pair] = d

        if not pair_data or short_pairs >= 3:
            print(f"[ERROR] Insufficient M15 history loaded ({len(pair_data)} pairs loaded, {short_pairs} short/missing).")
            return 2

        # Compute common 65% IS / 35% OOS split timestamp
        all_starts = [d["m15_t"][210] for d in pair_data.values() if len(d["m15_t"]) > 210]
        all_ends = [d["m15_t"][-1] for d in pair_data.values()]
        common_start = max(all_starts)
        common_end = min(all_ends)
        split_ts = int(common_start + (common_end - common_start) * IS_SPLIT_RATIO)
        split_wib = broker_ts_to_wib(split_ts, winter_offset).strftime("%Y-%m-%d %H:%M WIB")
        print(f"\nSplit 65% IS / 35% OOS at: {split_wib}")
        print(f"Sim rules: Bid/Ask exact spread, SL-first intrabar, max_hold={MAX_HOLD_BARS} M15 bars, cooldown={COOLDOWN_BARS} bars\n")

        results: dict[str, list[Trade]] = {}
        metrics_by_strat: dict[str, dict[str, float]] = {}

        header = (
            f"{'Strategy':<34} | {'N':>4} | {'WR%':>5} | {'PF':>5} | {'ExpR':>6} | "
            f"{'TotR':>7} | {'DD_R':>5} | {'IS_PF':>5} | {'OOS_N':>5} | {'OOS_PF':>6} | {'OOS_R':>7}"
        )
        print(header)
        print("-" * len(header))

        for cfg in STRATEGIES:
            strat_trades: list[Trade] = []
            for pair in PAIRS:
                if pair not in pair_data:
                    continue
                strat_trades.extend(run_strategy_on_pair(pair_data[pair], cfg, split_ts))
            results[cfg.name] = strat_trades
            m = compute_metrics(strat_trades)
            metrics_by_strat[cfg.name] = m
            print(
                f"{cfg.name:<34} | {int(m['n']):>4} | {m['wr']:>5.1f} | {m['pf']:>5.2f} | "
                f"{m['exp_r']:>+6.3f} | {m['tot_r']:>+7.2f} | {m['dd_r']:>5.2f} | "
                f"{m['is_pf']:>5.2f} | {int(m['oos_n']):>5} | {m['oos_pf']:>6.2f} | {m['oos_r']:>+7.2f}"
            )

        # WIB Session Breakdown on Baseline S0
        print("\n" + "=" * 90)
        print("WIB SESSION BREAKDOWN — S0_Baseline_AllHours_1.5R (Current Strategy Proxy)")
        print("=" * 90)
        s0_trades = results["S0_Baseline_AllHours_1.5R"]
        buckets = [
            "Asia (07:00-13:59 WIB)",
            "London (14:00-18:29 WIB)",
            "Overlap NY (18:30-22:59 WIB)",
            "Late NY/Rollover (23:00-06:59 WIB)",
        ]
        print(f"{'Session (WIB)':<36} | {'N':>4} | {'WR%':>5} | {'PF':>5} | {'ExpR':>6} | {'TotR':>7}")
        print("-" * 78)
        for b in buckets:
            sub = [t for t in s0_trades if wib_session_bucket(t.wib_hour, t.wib_minute) == b]
            sm = compute_metrics(sub)
            print(
                f"{b:<36} | {int(sm['n']):>4} | {sm['wr']:>5.1f} | {sm['pf']:>5.2f} | "
                f"{sm['exp_r']:>+6.3f} | {sm['tot_r']:>+7.2f}"
            )

        # Top-3 Consistent Strategies (highest min(IS_PF, OOS_PF) with N>=20 and OOS_N>=8)
        print("\n" + "=" * 102)
        print("TOP-3 CONSISTENT STRATEGIES (N >= 20, OOS_N >= 8, ranked by min(IS_PF, OOS_PF)) — PER-PAIR BREAKDOWN")
        print("=" * 102)
        eligible = [
            (cfg.name, metrics_by_strat[cfg.name])
            for cfg in STRATEGIES
            if metrics_by_strat[cfg.name]["n"] >= 20 and metrics_by_strat[cfg.name]["oos_n"] >= 8
        ]
        eligible.sort(
            key=lambda kv: (min(kv[1]["is_pf"], kv[1]["oos_pf"]), kv[1]["oos_r"]),
            reverse=True,
        )

        if not eligible:
            print("No strategy met the N>=20 and OOS_N>=8 threshold.")
        else:
            for rank, (sname, sm) in enumerate(eligible[:3], start=1):
                cons_pf = min(sm["is_pf"], sm["oos_pf"])
                print(
                    f"\n#{rank} {sname} | min(IS_PF,OOS_PF)={cons_pf:.2f} | "
                    f"N={int(sm['n'])}, WR={sm['wr']:.1f}%, PF={sm['pf']:.2f}, TotR={sm['tot_r']:+.2f}, "
                    f"IS_PF={sm['is_pf']:.2f}, OOS_PF={sm['oos_pf']:.2f} (OOS_N={int(sm['oos_n'])}, OOS_R={sm['oos_r']:+.2f})"
                )
                print(f"  {'Pair':<8} | {'N':>4} | {'WR%':>5} | {'PF':>5} | {'TotR':>7} | {'IS_PF':>5} | {'OOS_N':>5} | {'OOS_PF':>6} | {'OOS_R':>7}")
                print("  " + "-" * 72)
                for pair in PAIRS:
                    pt = [t for t in results[sname] if t.pair == pair]
                    pm = compute_metrics(pt)
                    print(
                        f"  {pair:<8} | {int(pm['n']):>4} | {pm['wr']:>5.1f} | {pm['pf']:>5.2f} | "
                        f"{pm['tot_r']:>+7.2f} | {pm['is_pf']:>5.2f} | {int(pm['oos_n']):>5} | "
                        f"{pm['oos_pf']:>6.2f} | {pm['oos_r']:>+7.2f}"
                    )

        return 0
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    sys.exit(main())
