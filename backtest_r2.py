"""
Round-2 Historical Zero-Lookahead Multi-Pair MT5 Backtest for mt5-mcp.

Tests 14 lower-noise, higher-timeframe & structural strategy families (R1..R14):
- H1 execution with D1/H4 trend alignment & wider H1 ATR stops (reduces spread drag)
- Donchian(10/20) breakouts with fixed TP and ATR trailing stops
- London Breakout of Asia Box (continuation)
- Previous Day High/Low (PDH/PDL) breakout & liquidity sweep fade
- H1 Bollinger(20, 2.0) / RSI mean reversion in low-ADX ranging regimes
- Refined London-only M15 Breakout8 and fresh H1 EMA20/50 crossover + trailing stop

Uses strictly fast, already-cached bar depths (M15=6500, H1=1925, H4=656, D1=120).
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
H1_BARS = 1925
H4_BARS = 656
D1_BARS = 120

SPREAD_PIPS = {
    "EURUSD": 0.5,
    "AUDUSD": 0.6,
    "USDCAD": 0.7,
    "USDJPY": 0.6,
    "GBPUSD": 0.7,
}

IS_SPLIT_RATIO = 0.65
DEFAULT_WINTER_BROKER_OFFSET = 2
WIB_OFFSET = 7


@dataclass
class Trade:
    pair: str
    strategy: str
    direction: str  # "BUY" | "SELL"
    entry_time: int
    exit_time: int
    entry_price: float
    sl_init: float
    r_mult: float
    outcome: str  # "TP" | "SL" | "TRAIL" | "TIMEOUT"
    is_oos: bool


@dataclass
class StrategyConfig:
    name: str
    tf: str  # "H1" | "M15"
    mode: str
    rr: float = 2.0
    trail_atr_mult: float | None = None
    session: str = "all"
    max_per_day: int = 1


STRATEGIES: list[StrategyConfig] = [
    StrategyConfig("R1_H1_Trend_D1H4_EMA_2.0R", tf="H1", mode="h1_trend_d1h4", rr=2.0, session="13_22"),
    StrategyConfig("R2_H1_Trend_D1H4_Trail2ATR", tf="H1", mode="h1_trend_d1h4", rr=4.0, trail_atr_mult=2.0, session="13_22"),
    StrategyConfig("R3_H1_Pullback_H4D1_2.0R", tf="H1", mode="h1_pullback_d1h4", rr=2.0, session="08_22"),
    StrategyConfig("R4_H1_Donchian20_H4_2.0R", tf="H1", mode="h1_donchian20_h4", rr=2.0, session="08_22"),
    StrategyConfig("R5_H1_Donchian20_H4_Trail2.5", tf="H1", mode="h1_donchian20_h4", rr=5.0, trail_atr_mult=2.5, session="08_22"),
    StrategyConfig("R6_H1_Donchian10_D1H4_1.5R", tf="H1", mode="h1_donchian10_d1h4", rr=1.5, session="13_22"),
    StrategyConfig("R7_London_AsiaBox_Break_1.5R", tf="M15", mode="london_asiabox", rr=1.5, session="14_18"),
    StrategyConfig("R8_London_AsiaBox_Break_H4_2.0R", tf="M15", mode="london_asiabox_h4", rr=2.0, session="14_18"),
    StrategyConfig("R9_H1_PDH_PDL_Break_H4_2.0R", tf="H1", mode="h1_pdh_pdl_break", rr=2.0, session="13_22"),
    StrategyConfig("R10_H1_PDH_PDL_Sweep_Fade_1.5R", tf="H1", mode="h1_pdh_pdl_sweep", rr=1.5, session="13_22"),
    StrategyConfig("R11_H1_BB_MeanRev_LowADX_1.5R", tf="H1", mode="h1_bb_meanrev", rr=1.5, session="08_22"),
    StrategyConfig("R12_H1_BB_MeanRev_RSI_1.2R", tf="H1", mode="h1_bb_rsi_meanrev", rr=1.2, session="07_22"),
    StrategyConfig("R13_M15_Break8_LondonOnly_1.5R", tf="M15", mode="m15_break8_london", rr=1.5, session="14_1830"),
    StrategyConfig("R14_H1_EMA_Cross_D1_Trail2ATR", tf="H1", mode="h1_ema_cross_d1", rr=4.0, trail_atr_mult=2.0, session="08_22"),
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
    for i in range(period - 1, n):
        window = closes[i - period + 1 : i + 1]
        mean = sum(window) / period
        var = sum((x - mean) ** 2 for x in window) / period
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
    spread_price = SPREAD_PIPS.get(pair, 0.7) * pip_size

    m15 = mt5.copy_rates_from_pos(pair, mt5.TIMEFRAME_M15, 1, M15_BARS)
    h1 = mt5.copy_rates_from_pos(pair, mt5.TIMEFRAME_H1, 1, H1_BARS)
    h4 = mt5.copy_rates_from_pos(pair, mt5.TIMEFRAME_H4, 1, H4_BARS)
    d1 = mt5.copy_rates_from_pos(pair, mt5.TIMEFRAME_D1, 1, D1_BARS)
    if any(r is None or len(r) == 0 for r in (m15, h1, h4, d1)):
        print(f"[WARN] Missing bars for {pair}")
        return None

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

    # Precompute Asia range (07:00..13:45 WIB) strictly per WIB date
    asia_acc: dict[date, list[float]] = {}
    asia_cnt: dict[date, int] = {}
    for idx, dt in enumerate(m15_wib):
        if 7 <= dt.hour < 14:
            d = dt.date()
            if d not in asia_acc:
                asia_acc[d] = [m15_h[idx], m15_l[idx]]
                asia_cnt[d] = 1
            else:
                if m15_h[idx] > asia_acc[d][0]:
                    asia_acc[d][0] = m15_h[idx]
                if m15_l[idx] < asia_acc[d][1]:
                    asia_acc[d][1] = m15_l[idx]
                asia_cnt[d] += 1
    asia_ranges: dict[date, tuple[float, float]] = {
        d: (hl[0], hl[1]) for d, hl in asia_acc.items() if asia_cnt[d] >= 16
    }

    h1_bb_mid, h1_bb_up, h1_bb_lo = bollinger_series(h1_c, 20, 2.0)

    return {
        "pair": pair,
        "pip_size": pip_size,
        "spread_price": spread_price,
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
        "h1_t": h1_t,
        "h1_o": h1_o,
        "h1_h": h1_h,
        "h1_l": h1_l,
        "h1_c": h1_c,
        "h1_close_t": h1_close_t,
        "h1_wib": h1_wib,
        "h1_ema20": ema_series(h1_c, 20),
        "h1_ema50": ema_series(h1_c, 50),
        "h1_rsi": rsi_series(h1_c, 14),
        "h1_atr": atr_series(h1_h, h1_l, h1_c, 14),
        "h1_adx": adx_series(h1_h, h1_l, h1_c, 14),
        "h1_bb_mid": h1_bb_mid,
        "h1_bb_up": h1_bb_up,
        "h1_bb_lo": h1_bb_lo,
        "h4_close_t": h4_close_t,
        "h4_c": h4_c,
        "h4_ema20": ema_series(h4_c, 20),
        "h4_ema50": ema_series(h4_c, 50),
        "h4_ema200": ema_series(h4_c, 200),
        "d1_close_t": d1_close_t,
        "d1_h": d1_h,
        "d1_l": d1_l,
        "d1_c": d1_c,
        "d1_ema20": ema_series(d1_c, 20),
        "d1_ema50": ema_series(d1_c, 50),
        "d1_atr": atr_series(d1_h, d1_l, d1_c, 14),
        "asia_ranges": asia_ranges,
    }


def in_session(dt_wib: datetime, session: str) -> bool:
    hm = dt_wib.hour * 60 + dt_wib.minute
    if session == "all":
        return True
    if session == "13_22":
        return 13 * 60 <= hm <= 22 * 60
    if session == "08_22":
        return 8 * 60 <= hm <= 22 * 60
    if session == "07_22":
        return 7 * 60 <= hm <= 22 * 60
    if session == "14_18":
        return 14 * 60 <= hm <= 18 * 60
    if session == "14_1830":
        return 14 * 60 <= hm <= 18 * 60 + 30
    return True


def simulate_trade(
    data: dict[str, Any],
    entry_idx: int,
    direction: str,
    sl_dist: float,
    cfg: StrategyConfig,
    is_oos: bool,
) -> tuple[Trade, int]:
    """Conservative Bid/Ask trade simulator supporting H1 or M15 bars and zero-lookahead ATR trailing stop."""
    prefix = "h1_" if cfg.tf == "H1" else "m15_"
    times = data[prefix + "t"]
    opens = data[prefix + "o"]
    highs = data[prefix + "h"]
    lows = data[prefix + "l"]
    closes = data[prefix + "c"]
    atrs = data[prefix + "atr"]
    spread = data["spread_price"]
    max_hold = 72 if cfg.tf == "H1" else 48
    n = len(times)

    open_bid = opens[entry_idx]
    if direction == "BUY":
        entry = open_bid + spread
        sl_init = entry - sl_dist
        sl = sl_init
        tp = entry + cfg.rr * sl_dist
    else:
        entry = open_bid
        sl_init = entry + sl_dist
        sl = sl_init
        tp = entry - cfg.rr * sl_dist

    last_bar = min(n - 1, entry_idx + max_hold - 1)
    exit_idx = last_bar
    r_mult = 0.0
    outcome = "TIMEOUT"

    for j in range(entry_idx, last_bar + 1):
        bar_h = highs[j]
        bar_l = lows[j]

        if direction == "BUY":
            if bar_l <= sl:
                exit_idx = j
                r_mult = (sl - entry) / sl_dist
                outcome = "SL" if abs(sl - sl_init) < 1e-12 else "TRAIL"
                break
            if bar_h >= tp:
                exit_idx = j
                r_mult = cfg.rr
                outcome = "TP"
                break
            if cfg.trail_atr_mult is not None:
                atr_j = atrs[j]
                if atr_j is not None and atr_j > 0:
                    cand_sl = bar_h - cfg.trail_atr_mult * atr_j
                    if cand_sl > sl:
                        sl = cand_sl
        else:
            ask_h = bar_h + spread
            ask_l = bar_l + spread
            if ask_h >= sl:
                exit_idx = j
                r_mult = (entry - sl) / sl_dist
                outcome = "SL" if abs(sl - sl_init) < 1e-12 else "TRAIL"
                break
            if ask_l <= tp:
                exit_idx = j
                r_mult = cfg.rr
                outcome = "TP"
                break
            if cfg.trail_atr_mult is not None:
                atr_j = atrs[j]
                if atr_j is not None and atr_j > 0:
                    cand_sl = ask_l + cfg.trail_atr_mult * atr_j
                    if cand_sl < sl:
                        sl = cand_sl
    else:
        exit_bid = closes[last_bar]
        if direction == "BUY":
            r_mult = (exit_bid - entry) / sl_dist
        else:
            r_mult = (entry - (exit_bid + spread)) / sl_dist
        outcome = "TIMEOUT"

    trade = Trade(
        pair=data["pair"],
        strategy=cfg.name,
        direction=direction,
        entry_time=times[entry_idx],
        exit_time=times[exit_idx],
        entry_price=entry,
        sl_init=sl_init,
        r_mult=r_mult,
        outcome=outcome,
        is_oos=is_oos,
    )
    return trade, exit_idx


def evaluate_h1_signal(
    data: dict[str, Any],
    i: int,
    h4_idx: int,
    d1_idx: int,
    cfg: StrategyConfig,
) -> tuple[str | None, float]:
    s = i - 1
    if s < 25:
        return None, 0.0

    pip = data["pip_size"]
    min_sl = 12.0 * pip
    max_sl = 70.0 * pip

    def clamp(val: float) -> float:
        return min(max(val, min_sl), max_sl)

    o = data["h1_o"][s]
    h = data["h1_h"][s]
    l = data["h1_l"][s]
    c = data["h1_c"][s]
    e20 = data["h1_ema20"][s]
    e50 = data["h1_ema50"][s]
    rsi = data["h1_rsi"][s]
    atr = data["h1_atr"][s]
    adx = data["h1_adx"][s]
    bb_up = data["h1_bb_up"][s]
    bb_lo = data["h1_bb_lo"][s]

    h4_c = data["h4_c"][h4_idx]
    h4_e20 = data["h4_ema20"][h4_idx]
    h4_e50 = data["h4_ema50"][h4_idx]

    d1_c = data["d1_c"][d1_idx]
    d1_h = data["d1_h"][d1_idx]
    d1_l = data["d1_l"][d1_idx]
    d1_e20 = data["d1_ema20"][d1_idx]
    d1_e50 = data["d1_ema50"][d1_idx]

    if None in (e20, e50, rsi, atr, adx, h4_e20, h4_e50, d1_e20, d1_e50) or atr <= 0:
        return None, 0.0

    entry_open = data["h1_o"][i]
    h4_bull = h4_c > h4_e20 > h4_e50
    h4_bear = h4_c < h4_e20 < h4_e50
    h4_ema_bull = h4_e20 > h4_e50
    h4_ema_bear = h4_e20 < h4_e50
    d1_bull = d1_c > d1_e20
    d1_bear = d1_c < d1_e20

    if cfg.mode == "h1_trend_d1h4":
        if d1_bull and h4_bull and (c > e20 > e50) and (45.0 <= rsi <= 68.0):
            return "BUY", clamp(1.8 * atr)
        if d1_bear and h4_bear and (c < e20 < e50) and (32.0 <= rsi <= 55.0):
            return "SELL", clamp(1.8 * atr)
        return None, 0.0

    if cfg.mode == "h1_pullback_d1h4":
        if d1_bull and h4_bull and (e20 > e50) and (l <= e20) and (c > e20) and (c > o):
            return "BUY", clamp(max(1.5 * atr, (entry_open - l) + 0.3 * atr))
        if d1_bear and h4_bear and (e20 < e50) and (h >= e20) and (c < e20) and (c < o):
            return "SELL", clamp(max(1.5 * atr, (h - entry_open) + 0.3 * atr))
        return None, 0.0

    if cfg.mode == "h1_donchian20_h4":
        if adx < 20.0:
            return None, 0.0
        prev_20_h = max(data["h1_h"][s - 20 : s])
        prev_20_l = min(data["h1_l"][s - 20 : s])
        if h4_ema_bull and c > prev_20_h:
            return "BUY", clamp(2.0 * atr)
        if h4_ema_bear and c < prev_20_l:
            return "SELL", clamp(2.0 * atr)
        return None, 0.0

    if cfg.mode == "h1_donchian10_d1h4":
        prev_10_h = max(data["h1_h"][s - 10 : s])
        prev_10_l = min(data["h1_l"][s - 10 : s])
        if d1_bull and h4_bull and c > prev_10_h:
            return "BUY", clamp(1.8 * atr)
        if d1_bear and h4_bear and c < prev_10_l:
            return "SELL", clamp(1.8 * atr)
        return None, 0.0

    if cfg.mode == "h1_pdh_pdl_break":
        prev_c = data["h1_c"][s - 1]
        if h4_ema_bull and (c > d1_h) and (prev_c <= d1_h):
            return "BUY", clamp(1.8 * atr)
        if h4_ema_bear and (c < d1_l) and (prev_c >= d1_l):
            return "SELL", clamp(1.8 * atr)
        return None, 0.0

    if cfg.mode == "h1_pdh_pdl_sweep":
        if (h > d1_h) and (c < d1_h) and (c < o):
            return "SELL", clamp(max(1.5 * atr, (h - entry_open) + 0.3 * atr))
        if (l < d1_l) and (c > d1_l) and (c > o):
            return "BUY", clamp(max(1.5 * atr, (entry_open - l) + 0.3 * atr))
        return None, 0.0

    if cfg.mode == "h1_bb_meanrev":
        prev_c = data["h1_c"][s - 1]
        prev_up = data["h1_bb_up"][s - 1]
        prev_lo = data["h1_bb_lo"][s - 1]
        if None in (bb_up, bb_lo, prev_up, prev_lo) or adx >= 22.0:
            return None, 0.0
        if (prev_c < prev_lo) and (c >= bb_lo) and (c > o):
            return "BUY", clamp(1.5 * atr)
        if (prev_c > prev_up) and (c <= bb_up) and (c < o):
            return "SELL", clamp(1.5 * atr)
        return None, 0.0

    if cfg.mode == "h1_bb_rsi_meanrev":
        prev_rsi = data["h1_rsi"][s - 1]
        if None in (bb_up, bb_lo, prev_rsi) or adx >= 25.0:
            return None, 0.0
        if ((l <= bb_lo) or (prev_rsi < 32.0)) and (c >= bb_lo) and (rsi >= 32.0) and (c > o):
            return "BUY", clamp(1.8 * atr)
        if ((h >= bb_up) or (prev_rsi > 68.0)) and (c <= bb_up) and (rsi <= 68.0) and (c < o):
            return "SELL", clamp(1.8 * atr)
        return None, 0.0

    if cfg.mode == "h1_ema_cross_d1":
        prev_e20 = data["h1_ema20"][s - 1]
        prev_e50 = data["h1_ema50"][s - 1]
        if None in (prev_e20, prev_e50):
            return None, 0.0
        if (d1_c > d1_e50) and (prev_e20 <= prev_e50) and (e20 > e50):
            return "BUY", clamp(2.0 * atr)
        if (d1_c < d1_e50) and (prev_e20 >= prev_e50) and (e20 < e50):
            return "SELL", clamp(2.0 * atr)
        return None, 0.0

    return None, 0.0


def evaluate_m15_signal(
    data: dict[str, Any],
    i: int,
    h1_idx: int,
    h4_idx: int,
    d1_idx: int,
    cfg: StrategyConfig,
) -> tuple[str | None, float]:
    s = i - 1
    if s < 15:
        return None, 0.0

    pip = data["pip_size"]
    min_sl = 6.0 * pip
    max_sl = 40.0 * pip

    def clamp(val: float, cap: float = max_sl) -> float:
        return min(max(val, min_sl), cap)

    o = data["m15_o"][s]
    h = data["m15_h"][s]
    l = data["m15_l"][s]
    c = data["m15_c"][s]
    e20 = data["m15_ema20"][s]
    e50 = data["m15_ema50"][s]
    rsi = data["m15_rsi"][s]
    atr = data["m15_atr"][s]

    h1_c = data["h1_c"][h1_idx]
    h1_e20 = data["h1_ema20"][h1_idx]
    h1_e50 = data["h1_ema50"][h1_idx]
    h1_adx = data["h1_adx"][h1_idx]

    h4_c = data["h4_c"][h4_idx]
    h4_e20 = data["h4_ema20"][h4_idx]
    h4_e50 = data["h4_ema50"][h4_idx]
    d1_atr = data["d1_atr"][d1_idx]

    if None in (e20, e50, rsi, atr, h1_e20, h1_e50, h4_e20, h4_e50, d1_atr) or atr <= 0:
        return None, 0.0

    if cfg.mode in ("london_asiabox", "london_asiabox_h4"):
        dt_wib = data["m15_wib"][i]
        if dt_wib.hour < 14:
            return None, 0.0
        asia_hl = data["asia_ranges"].get(dt_wib.date())
        if asia_hl is None:
            return None, 0.0
        asia_h, asia_l = asia_hl
        asia_rng = asia_h - asia_l
        if asia_rng < 10.0 * pip or asia_rng > 0.75 * d1_atr:
            return None, 0.0

        rng = h - l
        body = abs(c - o)
        strong_body = rng > 0 and (body / rng) >= 0.45
        if not strong_body:
            return None, 0.0

        need_h4 = cfg.mode == "london_asiabox_h4"
        h4_bull = (h4_e20 > h4_e50) if need_h4 else True
        h4_bear = (h4_e20 < h4_e50) if need_h4 else True
        sl_raw = max(1.5 * atr, 0.5 * asia_rng)

        if h4_bull and c > asia_h:
            return "BUY", clamp(sl_raw, cap=30.0 * pip)
        if h4_bear and c < asia_l:
            return "SELL", clamp(sl_raw, cap=30.0 * pip)
        return None, 0.0

    if cfg.mode == "m15_break8_london":
        if h1_adx is None or h1_adx < 20.0:
            return None, 0.0
        prev_8_h = max(data["m15_h"][s - 8 : s])
        prev_8_l = min(data["m15_l"][s - 8 : s])
        rng = h - l
        body = abs(c - o)
        strong_body = rng > 0 and (body / rng) >= 0.45
        h1_bull = h1_c > h1_e20 > h1_e50
        h1_bear = h1_c < h1_e20 < h1_e50
        h4_bull = h4_c > h4_e20 > h4_e50
        h4_bear = h4_c < h4_e20 < h4_e50

        if (
            h1_bull and h4_bull and (e20 > e50) and (c > prev_8_h)
            and strong_body and (c - e20) <= 2.2 * atr and (50.0 <= rsi <= 74.0)
        ):
            return "BUY", clamp(2.0 * atr)
        if (
            h1_bear and h4_bear and (e20 < e50) and (c < prev_8_l)
            and strong_body and (e20 - c) <= 2.2 * atr and (26.0 <= rsi <= 50.0)
        ):
            return "SELL", clamp(2.0 * atr)
        return None, 0.0

    return None, 0.0


def run_strategy_on_pair(
    data: dict[str, Any],
    cfg: StrategyConfig,
    start_ts: int,
    split_ts: int,
) -> list[Trade]:
    trades: list[Trade] = []
    h4_close_t = data["h4_close_t"]
    d1_close_t = data["d1_close_t"]
    last_trade_date: date | None = None

    if cfg.tf == "H1":
        times = data["h1_t"]
        wib_dts = data["h1_wib"]
        cooldown = 2
        i = 60
        n = len(times)
        while i < n - 2:
            t_now = times[i]
            if t_now < start_ts:
                i += 1
                continue
            dt_wib = wib_dts[i]
            if not in_session(dt_wib, cfg.session):
                i += 1
                continue
            if cfg.max_per_day == 1 and last_trade_date == dt_wib.date():
                i += 1
                continue
            h4_idx = bisect_right(h4_close_t, t_now) - 1
            d1_idx = bisect_right(d1_close_t, t_now) - 1
            if h4_idx < 55 or d1_idx < 50:
                i += 1
                continue
            direction, sl_dist = evaluate_h1_signal(data, i, h4_idx, d1_idx, cfg)
            if direction is None or sl_dist <= 0:
                i += 1
                continue
            trade, exit_idx = simulate_trade(data, i, direction, sl_dist, cfg, t_now >= split_ts)
            trades.append(trade)
            last_trade_date = dt_wib.date()
            i = exit_idx + cooldown
    else:
        times = data["m15_t"]
        wib_dts = data["m15_wib"]
        h1_close_t = data["h1_close_t"]
        cooldown = 4
        i = 210
        n = len(times)
        while i < n - 2:
            t_now = times[i]
            if t_now < start_ts:
                i += 1
                continue
            dt_wib = wib_dts[i]
            if not in_session(dt_wib, cfg.session):
                i += 1
                continue
            if cfg.max_per_day == 1 and last_trade_date == dt_wib.date():
                i += 1
                continue
            h1_idx = bisect_right(h1_close_t, t_now) - 1
            h4_idx = bisect_right(h4_close_t, t_now) - 1
            d1_idx = bisect_right(d1_close_t, t_now) - 1
            if h1_idx < 60 or h4_idx < 55 or d1_idx < 50:
                i += 1
                continue
            direction, sl_dist = evaluate_m15_signal(data, i, h1_idx, h4_idx, d1_idx, cfg)
            if direction is None or sl_dist <= 0:
                i += 1
                continue
            trade, exit_idx = simulate_trade(data, i, direction, sl_dist, cfg, t_now >= split_ts)
            trades.append(trade)
            last_trade_date = dt_wib.date()
            i = exit_idx + cooldown

    return trades


def compute_metrics(trades: list[Trade]) -> dict[str, float]:
    n = len(trades)
    if n == 0:
        return {
            "n": 0, "wr": 0.0, "pf": 0.0, "exp_r": 0.0, "tot_r": 0.0,
            "dd_r": 0.0, "is_n": 0, "is_pf": 0.0, "oos_n": 0, "oos_pf": 0.0, "oos_r": 0.0,
        }
    wins = sum(1 for t in trades if t.r_mult > 0)
    gw = sum(t.r_mult for t in trades if t.r_mult > 0)
    gl = abs(sum(t.r_mult for t in trades if t.r_mult < 0))
    pf = (gw / gl) if gl > 1e-9 else (99.99 if gw > 0 else 0.0)
    tot_r = sum(t.r_mult for t in trades)
    exp_r = tot_r / n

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

    is_t = [t for t in trades if not t.is_oos]
    oos_t = [t for t in trades if t.is_oos]

    def sub_pf(sub: list[Trade]) -> float:
        if not sub:
            return 0.0
        sgw = sum(t.r_mult for t in sub if t.r_mult > 0)
        sgl = abs(sum(t.r_mult for t in sub if t.r_mult < 0))
        return (sgw / sgl) if sgl > 1e-9 else (99.99 if sgw > 0 else 0.0)

    return {
        "n": n,
        "wr": 100.0 * wins / n,
        "pf": pf,
        "exp_r": exp_r,
        "tot_r": tot_r,
        "dd_r": max_dd,
        "is_n": len(is_t),
        "is_pf": sub_pf(is_t),
        "oos_n": len(oos_t),
        "oos_pf": sub_pf(oos_t),
        "oos_r": sum(t.r_mult for t in oos_t),
    }


def main() -> int:
    if not mt5.initialize():
        print(f"[ERROR] mt5.initialize() failed: {mt5.last_error()}")
        return 1

    try:
        acc = mt5.account_info()
        winter_offset = detect_winter_broker_offset()
        print("=" * 110)
        print(f"MT5 BACKTEST ROUND-2 (H1/H4/D1 + Structural) | Server: {acc.server if acc else 'unknown'} | Display: WIB")
        print("=" * 110)

        pair_data: dict[str, dict[str, Any]] = {}
        for pair in PAIRS:
            d = load_pair_data(pair, winter_offset)
            if d is None:
                continue
            print(
                f"  {pair:6s}: M15={len(d['m15_t']):4d} | H1={len(d['h1_t']):4d} | "
                f"H4={len(d['h4_c']):3d} | D1={len(d['d1_c']):3d} | "
                f"M15 window: {d['m15_wib'][0].strftime('%Y-%m-%d')} .. {d['m15_wib'][-1].strftime('%Y-%m-%d')} WIB"
            )
            pair_data[pair] = d

        if len(pair_data) < 3:
            print("[ERROR] Too few pairs loaded.")
            return 2

        common_start = max(d["m15_t"][210] for d in pair_data.values())
        common_end = min(d["m15_t"][-1] for d in pair_data.values())
        split_ts = int(common_start + (common_end - common_start) * IS_SPLIT_RATIO)
        print(
            f"\nActive Window: {broker_ts_to_wib(common_start, winter_offset).strftime('%Y-%m-%d %H:%M')} .. "
            f"{broker_ts_to_wib(common_end, winter_offset).strftime('%Y-%m-%d %H:%M')} WIB"
        )
        print(f"Split 65% IS / 35% OOS at: {broker_ts_to_wib(split_ts, winter_offset).strftime('%Y-%m-%d %H:%M WIB')}\n")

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
                strat_trades.extend(run_strategy_on_pair(pair_data[pair], cfg, common_start, split_ts))
            results[cfg.name] = strat_trades
            m = compute_metrics(strat_trades)
            metrics_by_strat[cfg.name] = m
            print(
                f"{cfg.name:<34} | {int(m['n']):>4} | {m['wr']:>5.1f} | {m['pf']:>5.2f} | "
                f"{m['exp_r']:>+6.3f} | {m['tot_r']:>+7.2f} | {m['dd_r']:>5.2f} | "
                f"{m['is_pf']:>5.2f} | {int(m['oos_n']):>5} | {m['oos_pf']:>6.2f} | {m['oos_r']:>+7.2f}"
            )

        print("\n" + "=" * 102)
        print("TOP-3 CONSISTENT ROUND-2 STRATEGIES (N >= 20, OOS_N >= 8, ranked by min(IS_PF, OOS_PF)) — PER-PAIR")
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
            print("No strategy met N>=20 and OOS_N>=8.")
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
