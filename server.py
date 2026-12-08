import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
import MetaTrader5 as mt5
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("mt5-readonly")

# === PENGATURAN ZONA WAKTU ===
DEFAULT_BROKER_UTC_OFFSET = 2
LOCAL_UTC_OFFSET = 7  # Waktu Bandung / WIB (UTC+7)
LOCAL_TZ_LABEL = "WIB"
WIB_TZ = timezone(timedelta(hours=LOCAL_UTC_OFFSET))

NEWS_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
DEFAULT_NEWS_CURRENCIES = ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "All"]
DEFAULT_CALM_PAIRS = ["EURUSD", "AUDUSD", "USDCAD", "USDJPY", "GBPUSD"]
REFERENCE_OFFSET_PAIRS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD"]
CENT_CURRENCIES = {"USC", "EUC", "GBC", "CENT", "USX"}
DEFAULT_RISK_PERCENT = 2.0

# === GUARDRAIL EKSEKUSI ORDER (MODEL A: SEMI-AUTO) ===
ENABLE_TRADING = os.getenv("MT5_ENABLE_TRADING", "true").strip().lower() in ("1", "true", "yes")
ALLOW_REAL_TRADING = os.getenv("MT5_ALLOW_REAL_TRADING", "false").strip().lower() in ("1", "true", "yes")
MAX_OPEN_POSITIONS = max(1, int(os.getenv("MT5_MAX_OPEN_POSITIONS", "3")))
MAX_RISK_PERCENT_HARD_CAP = float(os.getenv("MT5_MAX_RISK_PERCENT", "5.0"))
MAX_MARGIN_UTILIZATION_PCT = float(os.getenv("MT5_MAX_MARGIN_PCT", "60.0"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MT5_MAX_DAILY_LOSS_PCT", "4.0"))
TRADE_MAGIC_NUMBER = int(os.getenv("MT5_MAGIC_NUMBER", "20261207"))
DEFAULT_DEVIATION_POINTS = 20
JOURNAL_FILE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "journal.jsonl")
INVERSE_ECONOMIC_KEYWORDS = ("unemployment", "jobless", "claims", "claimant")
SPEECH_EVENT_KEYWORDS = (
    "speaks",
    "speech",
    "press conference",
    "statement",
    "minutes",
    "testifies",
    "testimony",
    "hearing",
    "projections",
    "assessment",
    "outlook",
)

TIMEFRAMES = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1,
}

# Cache in-memory untuk offset broker & feed berita
_LAST_SERVER_NAME: str | None = None
_OFFSET_CACHE: dict = {"server": None, "offset": None, "method": None, "ts": 0.0}
_NEWS_CACHE: dict = {"data": None, "ts": 0.0}
_OFFSET_TTL_SEC = 1800  # 30 menit
_NEWS_TTL_SEC = 900     # 15 menit


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """Cari tanggal ke-n untuk hari tertentu (0=Senin .. 6=Minggu) di bulan tersebut."""
    first = date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + timedelta(days=delta + (n - 1) * 7)


def _us_dst_active(dt_utc: datetime) -> bool:
    """True jika waktu UTC berada dalam periode US Daylight Saving Time (EDT)."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    else:
        dt_utc = dt_utc.astimezone(timezone.utc)
    year = dt_utc.year
    # Mulai: Minggu ke-2 Maret pukul 02:00 EST (07:00 UTC)
    dst_start_date = _nth_weekday_of_month(year, 3, 6, 2)
    dst_start = datetime(year, 3, dst_start_date.day, 7, 0, 0, tzinfo=timezone.utc)
    # Berakhir: Minggu ke-1 November pukul 02:00 EDT (06:00 UTC)
    dst_end_date = _nth_weekday_of_month(year, 11, 6, 1)
    dst_end = datetime(year, 11, dst_end_date.day, 6, 0, 0, tzinfo=timezone.utc)
    return dst_start <= dt_utc < dst_end


def _ny_utc_offset(dt_utc: datetime) -> int:
    return -4 if _us_dst_active(dt_utc) else -5


def _is_forex_market_open(dt_utc: datetime | None = None) -> bool:
    """Cek apakah pasar forex global (berbasis waktu New York) sedang buka."""
    now_utc = dt_utc or datetime.now(timezone.utc)
    ny_offset = _ny_utc_offset(now_utc)
    dt_ny = now_utc + timedelta(hours=ny_offset)
    wd = dt_ny.weekday()  # 0=Mon .. 6=Sun
    hm = (dt_ny.hour, dt_ny.minute)
    if wd in (0, 1, 2, 3):
        return True
    if wd == 4:
        return hm < (16, 55)
    if wd == 6:
        return hm >= (17, 5)
    return False


def _last_friday_forex_close_utc(dt_utc: datetime) -> datetime:
    """Cari waktu penutupan pasar forex Jumat terakhir (17:00 NY) dalam UTC."""
    ny_offset = _ny_utc_offset(dt_utc)
    dt_ny = dt_utc + timedelta(hours=ny_offset)
    days_since_fri = (dt_ny.weekday() - 4) % 7
    cand_date = dt_ny.date() - timedelta(days=days_since_fri)
    if days_since_fri == 0 and (dt_ny.hour, dt_ny.minute) < (17, 0):
        cand_date -= timedelta(days=7)

    # Estimasi awal UTC, lalu pastikan offset NY akurat untuk tanggal Jumat tersebut
    approx_utc = datetime(cand_date.year, cand_date.month, cand_date.day, 17, 0, tzinfo=timezone.utc) - timedelta(hours=ny_offset)
    exact_ny_offset = _ny_utc_offset(approx_utc)
    return datetime(cand_date.year, cand_date.month, cand_date.day, 17, 0, tzinfo=timezone.utc) - timedelta(hours=exact_ny_offset)


def _reset_offset_cache() -> None:
    _OFFSET_CACHE.update({"server": None, "offset": None, "method": None, "ts": 0.0})


def _ensure_mt5() -> str | None:
    """Pastikan koneksi ke MT5 Terminal aktif dan otomatis reconnect bila perlu."""
    global _LAST_SERVER_NAME
    term = mt5.terminal_info()
    acc = mt5.account_info()
    if term is None or acc is None:
        mt5.shutdown()
        if not mt5.initialize():
            return f"Gagal konek ke MT5: {mt5.last_error()}. Pastikan aplikasi MT5 sedang terbuka."
        acc = mt5.account_info()

    server_name = acc.server if acc else None
    if server_name != _LAST_SERVER_NAME:
        _LAST_SERVER_NAME = server_name
        _reset_offset_cache()
    return None


def _resolve_symbol(symbol: str) -> str | None:
    """Cari nama simbol persis di broker (mendukung suffix Cent seperti EURUSDc / EURUSDm)."""
    if mt5.symbol_info(symbol) is not None:
        return symbol
    matches = mt5.symbols_get(group=f"*{symbol}*") or []
    if not matches:
        return None
    sym_upper = symbol.upper()
    prefix_matches = [s for s in matches if s.name.upper().startswith(sym_upper)]
    pool = prefix_matches if prefix_matches else list(matches)
    pool.sort(
        key=lambda s: (
            0 if s.trade_mode != mt5.SYMBOL_TRADE_MODE_DISABLED else 1,
            len(s.name),
            s.name,
        )
    )
    return pool[0].name


def _select_symbol(resolved: str) -> str | None:
    """Pastikan simbol aktif di Market Watch tanpa memicu error bila sudah visible."""
    info = mt5.symbol_info(resolved)
    if info is not None and info.visible:
        return None
    if not mt5.symbol_select(resolved, True):
        return (
            f"Gagal mengaktifkan simbol '{resolved}' di Market Watch (err={mt5.last_error()}). "
            "Pastikan koneksi MT5 hijau; jika Market Watch penuh karena 'Show All', klik kanan -> Hide All lalu tambah pair utama saja."
        )
    return None


def _get_valid_tick(symbol: str, retries: int = 5, delay: float = 0.15):
    resolved = _resolve_symbol(symbol)
    if resolved is None:
        return None, None, None, f"Simbol '{symbol}' tidak ditemukan. Cek nama pastinya dengan search_symbols."
    if err := _select_symbol(resolved):
        return None, None, resolved, err
    tick = None
    for _ in range(retries):
        tick = mt5.symbol_info_tick(resolved)
        if tick is not None and tick.bid > 0 and tick.ask > 0:
            break
        time.sleep(delay)
    info = mt5.symbol_info(resolved)
    if tick is None or info is None or tick.bid == 0:
        return None, None, resolved, f"Tick untuk '{resolved}' belum tersedia (0.0). Pastikan simbol tampil di Market Watch MT5."
    return tick, info, resolved, None


def _detect_broker_utc_offset(force: bool = False) -> tuple[int, str]:
    """Deteksi otomatis selisih jam server MT5 broker terhadap UTC (tanpa perlu menunggu hari Senin)."""
    acc = mt5.account_info()
    server_name = acc.server if acc else None
    now_ts = time.time()

    if (
        not force
        and _OFFSET_CACHE["offset"] is not None
        and _OFFSET_CACHE["server"] == server_name
        and (now_ts - _OFFSET_CACHE["ts"]) < _OFFSET_TTL_SEC
    ):
        return _OFFSET_CACHE["offset"], _OFFSET_CACHE["method"]

    now_utc = datetime.now(timezone.utc)
    market_open = _is_forex_market_open(now_utc)
    close_utc = _last_friday_forex_close_utc(now_utc)

    detected_offset = DEFAULT_BROKER_UTC_OFFSET
    method = "default_fallback"

    for base in REFERENCE_OFFSET_PAIRS:
        sym = _resolve_symbol(base)
        if not sym:
            continue
        if _select_symbol(sym) is not None:
            continue
        tick = mt5.symbol_info_tick(sym)
        if tick is None or tick.time <= 0:
            time.sleep(0.1)
            tick = mt5.symbol_info_tick(sym)
        if tick is None or tick.time <= 0:
            continue

        if market_open:
            diff_hours = (tick.time - now_utc.timestamp()) / 3600.0
            cand = round(diff_hours)
            if -12 <= cand <= 14 and abs(diff_hours - cand) < 0.25:
                detected_offset = cand
                method = f"auto_live_tick ({sym})"
                break
        else:
            diff_hours = (tick.time - close_utc.timestamp()) / 3600.0
            cand = round(diff_hours)
            if -12 <= cand <= 14 and abs(diff_hours - cand) < 0.35:
                detected_offset = cand
                method = f"auto_friday_close ({sym})"
                break

    _OFFSET_CACHE.update(
        {"server": server_name, "offset": detected_offset, "method": method, "ts": now_ts}
    )
    return detected_offset, method


def _to_utc(mt5_timestamp: int, broker_offset: int | None = None) -> datetime:
    if broker_offset is None:
        broker_offset, _ = _detect_broker_utc_offset()
    return datetime.fromtimestamp(int(mt5_timestamp), tz=timezone.utc) - timedelta(hours=broker_offset)


def _to_local_str(mt5_timestamp: int, fmt: str = "%Y-%m-%d %H:%M", broker_offset: int | None = None) -> str:
    dt_local = _to_utc(mt5_timestamp, broker_offset) + timedelta(hours=LOCAL_UTC_OFFSET)
    return f"{dt_local.strftime(fmt)} {LOCAL_TZ_LABEL}"


def _calc_ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return round(ema, 5)


def _calc_rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 2)


def _calc_atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float | None:
    if len(closes) <= period:
        return None
    trs = [
        max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        for i in range(1, len(closes))
    ]
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return round(atr, 5)


def _calc_adx(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float | None:
    n = len(closes)
    if n <= 2 * period:
        return None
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

    dx_vals: list[float] = []
    if sm_tr > 0:
        pdi = 100.0 * sm_pdm / sm_tr
        mdi = 100.0 * sm_mdm / sm_tr
        denom = pdi + mdi
        dx_vals.append(100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0)
    else:
        dx_vals.append(0.0)

    for i in range(period + 1, n):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_pdm = sm_pdm - (sm_pdm / period) + pdm_list[i]
        sm_mdm = sm_mdm - (sm_mdm / period) + mdm_list[i]
        if sm_tr > 0:
            pdi = 100.0 * sm_pdm / sm_tr
            mdi = 100.0 * sm_mdm / sm_tr
            denom = pdi + mdi
            dx_vals.append(100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0)
        else:
            dx_vals.append(0.0)

    if len(dx_vals) < period:
        return None
    adx = sum(dx_vals[:period]) / period
    for dx in dx_vals[period:]:
        adx = (adx * (period - 1) + dx) / period
    return round(adx, 2)


def _get_trading_session_gate(now_wib: datetime) -> dict:
    """Filter sesi WIB v2.0 berbasis backtest 1 semester (London Prime & Asia Selective; hindari Overlap NY & Rollover)."""
    hm = now_wib.hour * 60 + now_wib.minute
    if 7 * 60 + 30 <= hm <= 13 * 60 + 59:
        return {
            "session": "ASIA_SELECTIVE",
            "allow_regular_entry": True,
            "allowed_engines": ["H1_DONCHIAN20_SCALE"],
            "note": "Sesi Asia: hanya H1 Donchian(20) + ADX>=20 searah H4.",
        }
    if 14 * 60 <= hm <= 18 * 60 + 15:
        return {
            "session": "LONDON_PRIME",
            "allow_regular_entry": True,
            "allowed_engines": ["H1_DONCHIAN20_SCALE", "LONDON_ASIABOX_2R"],
            "note": "Sesi terbaik (London Prime): Dual-Engine aktif.",
        }
    if 18 * 60 + 16 <= hm <= 22 * 60 + 59:
        return {
            "session": "AVOID_OVERLAP_NY",
            "allow_regular_entry": False,
            "allowed_engines": [],
            "note": "Overlap NY rawan whipsaw (backtest OOS rugi di semua pair). Skip setup reguler kecuali news OPPORTUNITY_HIGH.",
        }
    return {
        "session": "AVOID_ROLLOVER",
        "allow_regular_entry": False,
        "allowed_engines": [],
        "note": "Jam rollover / likuiditas tipis. NO TRADE.",
    }


def _get_daily_circuit_breaker_status(acc, broker_offset: int, now_wib: datetime) -> dict:
    """Hitung realized P/L hari ini (WIB) untuk menghentikan entry baru bila rugi mencapai MAX_DAILY_LOSS_PCT."""
    now_utc = now_wib.astimezone(timezone.utc)
    fetch_from = (now_utc - timedelta(days=2)).replace(tzinfo=None)
    fetch_to = (now_utc + timedelta(days=2)).replace(tzinfo=None)
    deals = mt5.history_deals_get(fetch_from, fetch_to) or []

    closing_entries = {
        mt5.DEAL_ENTRY_OUT,
        getattr(mt5, "DEAL_ENTRY_OUT_BY", 3),
        mt5.DEAL_ENTRY_INOUT,
    }
    trade_types = {mt5.DEAL_TYPE_BUY, mt5.DEAL_TYPE_SELL}

    daily_net_pnl = 0.0
    closed_count = 0
    today_wib = now_wib.date()

    for d in deals:
        if d.entry not in closing_entries or d.type not in trade_types:
            continue
        if not d.symbol:
            continue
        dt_wib = _to_utc(d.time, broker_offset) + timedelta(hours=LOCAL_UTC_OFFSET)
        if dt_wib.date() != today_wib:
            continue
        net_pnl = (
            float(d.profit)
            + float(getattr(d, "commission", 0.0) or 0.0)
            + float(getattr(d, "swap", 0.0) or 0.0)
            + float(getattr(d, "fee", 0.0) or 0.0)
        )
        daily_net_pnl += net_pnl
        closed_count += 1

    balance_now = float(acc.balance) if acc is not None else 0.0
    day_start_balance = balance_now - daily_net_pnl
    if day_start_balance <= 0:
        day_start_balance = balance_now

    daily_loss_pct = (
        round((-daily_net_pnl / day_start_balance) * 100.0, 2)
        if (daily_net_pnl < 0 and day_start_balance > 0)
        else 0.0
    )
    tripped = daily_loss_pct >= MAX_DAILY_LOSS_PCT

    return {
        "tripped": tripped,
        "daily_net_pnl": round(daily_net_pnl, 2),
        "daily_loss_pct": daily_loss_pct,
        "max_daily_loss_pct": MAX_DAILY_LOSS_PCT,
        "closed_trades_today": closed_count,
        "date_wib": today_wib.strftime("%Y-%m-%d"),
    }


def _is_cent_account(acc) -> bool:
    if acc is None:
        return False
    cur = (acc.currency or "").upper()
    srv = (acc.server or "").lower()
    return cur in CENT_CURRENCIES or "cent" in srv


def _fetch_raw_news() -> tuple[list[dict] | None, str | None]:
    """Ambil data kalender ekonomi mingguan dengan cache 15 menit agar aman dari rate limit."""
    now_ts = time.time()
    if _NEWS_CACHE["data"] is not None and (now_ts - _NEWS_CACHE["ts"]) < _NEWS_TTL_SEC:
        return _NEWS_CACHE["data"], None

    try:
        req = urllib.request.Request(NEWS_FEED_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, list):
            raise ValueError("Format feed kalender tidak berupa list JSON.")
        _NEWS_CACHE.update({"data": data, "ts": now_ts})
        return data, None
    except Exception as exc:
        if _NEWS_CACHE["data"] is not None:
            return _NEWS_CACHE["data"], f"Menggunakan cache berita lama karena gagal refresh: {exc}"
        return None, f"Gagal mengambil kalender ekonomi: {exc}"


def _classify_trend(price: float, ema20: float | None, ema50: float | None) -> str:
    if ema20 is None or ema50 is None:
        return "UNKNOWN"
    if price > ema20 > ema50:
        return "BULLISH"
    if price < ema20 < ema50:
        return "BEARISH"
    return "SIDEWAYS"


def _trade_mode_label(mode: int) -> str:
    if mode == mt5.ACCOUNT_TRADE_MODE_DEMO:
        return "DEMO"
    if mode == mt5.ACCOUNT_TRADE_MODE_CONTEST:
        return "CONTEST"
    if mode == mt5.ACCOUNT_TRADE_MODE_REAL:
        return "REAL"
    return str(mode)


def _extract_symbol_currencies(symbol: str) -> tuple[str, str]:
    """Ekstrak pasangan mata uang (base, quote) dari nama simbol broker."""
    cleaned = re.sub(r"[^A-Za-z]", "", (symbol or "").upper())
    if cleaned.startswith("GOLD"):
        return "XAU", "USD"
    if cleaned.startswith("SILVER"):
        return "XAG", "USD"
    if len(cleaned) >= 6:
        return cleaned[:3], cleaned[3:6]
    if len(cleaned) >= 3:
        return cleaned[:3], "USD"
    return cleaned, "USD"


def _parse_numeric_value(val: str | None) -> float | None:
    """Parse angka kalender ekonomi seperti '4.25%', '-0.1%', '185K', '1.2M', '3.4B'."""
    if not val:
        return None
    s = str(val).strip().replace(",", "").replace("$", "").replace("%", "").replace("<", "").replace(">", "")
    if not s:
        return None
    mult = 1.0
    suffix = s[-1].upper()
    if suffix in ("K", "M", "B", "T"):
        mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[suffix]
        s = s[:-1].strip()
    try:
        return float(s) * mult
    except ValueError:
        return None


def _classify_news_event(ev: dict, now_wib: datetime) -> dict | None:
    """Klasifikasikan satu item berita ekonomi (tipe, bias ekspektasi, fase waktu, zona bahaya)."""
    date_str = ev.get("date")
    if not date_str:
        return None
    try:
        dt_parsed = datetime.fromisoformat(date_str)
    except ValueError:
        return None
    if dt_parsed.tzinfo is None:
        dt_parsed = dt_parsed.replace(tzinfo=timezone.utc)
    dt_wib = dt_parsed.astimezone(WIB_TZ)
    dt_utc = dt_wib.astimezone(timezone.utc)

    currency = (ev.get("country") or "").strip()
    impact = (ev.get("impact") or "").strip().capitalize()
    title = (ev.get("title") or "").strip()
    forecast_str = (ev.get("forecast") or "").strip()
    previous_str = (ev.get("previous") or "").strip()

    minutes_from_now = round((dt_wib - now_wib).total_seconds() / 60.0)
    forecast_num = _parse_numeric_value(forecast_str)
    prev_num = _parse_numeric_value(previous_str)

    title_lower = title.lower()
    if forecast_num is not None or prev_num is not None:
        event_type = "NUMERIC"
    elif any(kw in title_lower for kw in SPEECH_EVENT_KEYWORDS):
        event_type = "SPEECH"
    else:
        event_type = "QUALITATIVE"

    if forecast_num is not None and prev_num is not None:
        diff = forecast_num - prev_num
        if abs(diff) < 1e-9:
            expected_currency_bias = "NEUTRAL"
        else:
            is_inverse = any(kw in title_lower for kw in INVERSE_ECONOMIC_KEYWORDS)
            bullish = (diff < 0) if is_inverse else (diff > 0)
            expected_currency_bias = "BULLISH" if bullish else "BEARISH"
    else:
        expected_currency_bias = "UNKNOWN"

    if -5 <= minutes_from_now <= 5:
        phase = "RELEASE_SHOCK"
    elif 5 < minutes_from_now <= 90:
        phase = "PRE_NEWS"
    elif -60 <= minutes_from_now < -5:
        phase = "POST_NEWS_WINDOW"
    elif 90 < minutes_from_now <= 240:
        phase = "UPCOMING_SOON"
    else:
        phase = "DISTANT"

    return {
        "time_wib": dt_wib.strftime("%Y-%m-%d %H:%M WIB"),
        "dt_utc": dt_utc,
        "dt_wib": dt_wib,
        "currency": currency,
        "impact": impact,
        "title": title,
        "event_type": event_type,
        "forecast": forecast_str,
        "previous": previous_str,
        "expected_currency_bias": expected_currency_bias,
        "minutes_from_now": minutes_from_now,
        "phase": phase,
        "shock_zone": impact == "High" and -5 <= minutes_from_now <= 5,
        "danger_zone": impact == "High" and -5 <= minutes_from_now <= 15,
    }


def _public_news_item(item: dict) -> dict:
    """Buang field datetime internal agar aman diserialisasi menjadi JSON oleh FastMCP."""
    return {k: v for k, v in item.items() if k not in ("dt_utc", "dt_wib")}


def _map_currency_bias_to_pair(currency: str, ccy_bias: str, base_ccy: str, quote_ccy: str) -> str:
    """Konversi bias mata uang tunggal (BULLISH/BEARISH) ke arah pair (base/quote)."""
    if ccy_bias not in ("BULLISH", "BEARISH"):
        return "NEUTRAL"
    ccy = (currency or "").upper()
    if ccy == base_ccy.upper():
        return ccy_bias
    if ccy == quote_ccy.upper():
        return "BEARISH" if ccy_bias == "BULLISH" else "BULLISH"
    return "NEUTRAL"


def _calc_max_lot_by_margin(
    resolved: str,
    direction: str,
    price: float,
    info,
    acc,
    max_margin_pct: float = MAX_MARGIN_UTILIZATION_PCT,
) -> tuple[float | None, float | None]:
    """Hitung batas lot maksimal yang muat dalam % tertentu dari free margin akun."""
    margin_free = getattr(acc, "margin_free", None) if acc is not None else None
    if margin_free is None or float(margin_free) <= 0:
        return None, None
    order_type = mt5.ORDER_TYPE_BUY if direction.upper() == "BUY" else mt5.ORDER_TYPE_SELL
    try:
        margin_per_lot = mt5.order_calc_margin(order_type, resolved, 1.0, float(price))
    except Exception:
        return None, None
    if margin_per_lot is None or float(margin_per_lot) <= 0:
        return None, None

    margin_budget = float(margin_free) * (max_margin_pct / 100.0)
    raw_max = margin_budget / float(margin_per_lot)
    step = info.volume_step
    step_str = f"{step:.8f}".rstrip("0")
    vol_decimals = len(step_str.split(".")[1]) if "." in step_str else 0
    max_lot = round(math.floor((raw_max + 1e-9) / step) * step, vol_decimals)
    max_lot = min(max_lot, info.volume_max)
    if max_lot < info.volume_min:
        max_lot = 0.0
    return max_lot, round(float(margin_per_lot), 2)


def _append_trade_journal(record: dict) -> None:
    """Catat eksekusi/modifikasi/penutupan posisi ke file lokal journal.jsonl (best-effort)."""
    try:
        with open(JOURNAL_FILE_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _compute_position_sizing(
    resolved: str,
    info,
    acc,
    entry_price: float,
    stop_loss: float,
    risk_percent: float,
    balance: float | None = None,
) -> dict:
    """Hitung lot, risiko aktual, batas margin, dan target R:R sesuai kontrak broker."""
    if entry_price == stop_loss:
        return {"error": "entry_price dan stop_loss tidak boleh sama."}
    if risk_percent <= 0 or risk_percent > 100:
        return {"error": "risk_percent harus di antara 0 dan 100."}

    currency = acc.currency if acc else "USD"
    is_cent = _is_cent_account(acc)
    acc_balance = float(acc.balance) if acc else None
    acc_equity = float(acc.equity) if acc else None

    if balance is not None:
        used_balance = float(balance)
    elif acc is not None:
        used_balance = min(acc_balance, acc_equity)
    else:
        used_balance = None

    if used_balance is None or used_balance <= 0:
        return {"error": "Saldo akun MT5 tidak terbaca atau 0. Masukkan parameter 'balance' secara manual."}

    if info.trade_tick_value <= 0 or info.trade_tick_size <= 0:
        return {"error": f"Nilai tick broker untuk '{resolved}' belum tersedia."}

    sl_distance = abs(entry_price - stop_loss)
    loss_per_lot = (sl_distance / info.trade_tick_size) * info.trade_tick_value
    risk_budget = used_balance * (risk_percent / 100.0)
    raw_lot = risk_budget / loss_per_lot

    step = info.volume_step
    step_str = f"{step:.8f}".rstrip("0")
    vol_decimals = len(step_str.split(".")[1]) if "." in step_str else 0
    lots = round(math.floor((raw_lot + 1e-9) / step) * step, vol_decimals)
    risk_based_lot = lots

    direction = "BUY" if entry_price > stop_loss else "SELL"
    sign = 1 if direction == "BUY" else -1

    warning = None
    if lots < info.volume_min:
        min_risk = round(info.volume_min * loss_per_lot, 2)
        warning = (
            f"Budget risiko ({round(risk_budget, 2)} {currency}) terlalu kecil untuk lot minimal "
            f"{info.volume_min} (risiko minimal = {min_risk} {currency} / {round(min_risk / used_balance * 100, 2)}%)."
        )
        lots = 0.0
    elif lots > info.volume_max:
        lots = info.volume_max
        warning = f"Lot dibatasi pada volume_max broker ({info.volume_max})."

    max_lot_by_margin, margin_per_lot = (None, None)
    if balance is None:
        max_lot_by_margin, margin_per_lot = _calc_max_lot_by_margin(resolved, direction, entry_price, info, acc)

    margin_capped = False
    if max_lot_by_margin is not None and lots > max_lot_by_margin:
        margin_capped = True
        lots = max_lot_by_margin
        margin_note = (
            f"Lot disesuaikan dari {risk_based_lot} menjadi {lots} lot agar tidak melebihi "
            f"{MAX_MARGIN_UTILIZATION_PCT:.0f}% free margin (max_lot_by_margin={max_lot_by_margin}, "
            f"margin/lot={margin_per_lot} {currency})."
        )
        warning = f"{warning} {margin_note}".strip() if warning else margin_note

    actual_risk = round(lots * loss_per_lot, 2)

    out = {
        "symbol": resolved,
        "direction": direction,
        "account_balance": round(used_balance, 2),
        "account_equity": round(acc_equity, 2) if acc_equity is not None else None,
        "currency": currency,
        "is_cent_account": is_cent,
        "risk_percent_target": risk_percent,
        "risk_budget": round(risk_budget, 2),
        "entry_price": entry_price,
        "stop_loss": stop_loss,
        "sl_distance_price": round(sl_distance, info.digits),
        "risk_based_lot": risk_based_lot,
        "recommended_lot": lots,
        "margin_capped": margin_capped,
        "max_lot_by_margin": max_lot_by_margin,
        "margin_per_lot": margin_per_lot,
        "actual_risk_amount": actual_risk,
        "actual_risk_percent": round((actual_risk / used_balance) * 100, 2) if lots > 0 else 0.0,
        "tp_references": {
            "rr_1_5": round(entry_price + sign * sl_distance * 1.5, info.digits),
            "rr_2_0": round(entry_price + sign * sl_distance * 2.0, info.digits),
            "rr_3_0": round(entry_price + sign * sl_distance * 3.0, info.digits),
        },
        "broker_limits": {
            "min_lot": info.volume_min,
            "step": info.volume_step,
            "max_lot": info.volume_max,
        },
        "warning": warning,
    }
    if is_cent:
        out["actual_risk_usd_approx"] = round(actual_risk / 100.0, 2)
    return out


def _check_trading_allowed(acc, term) -> str | None:
    """Validasi keras sebelum mengirim/mengubah/menutup order di MT5."""
    if not ENABLE_TRADING:
        return "Eksekusi order dinonaktifkan (MT5_ENABLE_TRADING=false)."
    if term is None or acc is None:
        return "Info terminal atau akun MT5 tidak tersedia."
    if not getattr(term, "trade_allowed", False):
        return (
            "Algo Trading di aplikasi MT5 belum aktif! "
            "Klik tombol 'Algo Trading' (hijau) di toolbar atas MT5 lalu coba lagi."
        )
    if not getattr(acc, "trade_allowed", False):
        return "Akun MT5 ini tidak mengizinkan trading otomatis (account.trade_allowed=False)."
    if acc.trade_mode == mt5.ACCOUNT_TRADE_MODE_REAL and not ALLOW_REAL_TRADING:
        return (
            "BLOCKED: Akun REAL terdeteksi. Eksekusi order dikunci hanya untuk akun DEMO secara default. "
            "Set env MT5_ALLOW_REAL_TRADING=true jika benar-benar ingin mengaktifkan eksekusi di akun REAL."
        )
    return None


def _candidate_filling_modes(info) -> list[int]:
    """Susun daftar filling mode broker yang didukung (prioritas IOC -> FOK -> RETURN)."""
    fm = getattr(info, "filling_mode", 0) or 0
    modes: list[int] = []
    if fm & 2:
        modes.append(mt5.ORDER_FILLING_IOC)
    if fm & 1:
        modes.append(mt5.ORDER_FILLING_FOK)
    for fallback in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
        if fallback not in modes:
            modes.append(fallback)
    return modes


def _validate_stops_level(info, direction: str, ref_price: float, sl: float | None, tp: float | None) -> str | None:
    """Pastikan posisi dan jarak SL/TP valid sesuai sisi arah dan trade_stops_level broker."""
    min_stop = float(getattr(info, "trade_stops_level", 0) or 0) * float(info.point)
    d = direction.upper()

    if sl is not None and sl > 0:
        if d == "BUY" and sl >= ref_price:
            return f"Stop Loss BUY ({sl}) harus di bawah harga acuan ({ref_price})."
        if d == "SELL" and sl <= ref_price:
            return f"Stop Loss SELL ({sl}) harus di atas harga acuan ({ref_price})."
        if min_stop > 0 and abs(ref_price - sl) + 1e-12 < min_stop:
            return f"Jarak SL terlalu dekat (min broker {round(min_stop, info.digits)})."

    if tp is not None and tp > 0:
        if d == "BUY" and tp <= ref_price:
            return f"Take Profit BUY ({tp}) harus di atas harga acuan ({ref_price})."
        if d == "SELL" and tp >= ref_price:
            return f"Take Profit SELL ({tp}) harus di bawah harga acuan ({ref_price})."
        if min_stop > 0 and abs(tp - ref_price) + 1e-12 < min_stop:
            return f"Jarak TP terlalu dekat (min broker {round(min_stop, info.digits)})."

    return None


def _send_order_with_filling_fallback(request: dict, info, dry_run: bool = False) -> tuple[dict, object | None, str | None]:
    """Kirim order_check / order_send dengan fallback otomatis jika retcode INVALID_FILL (10030)."""
    invalid_fill_code = getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
    last_result = None
    used_request = dict(request)

    for fill_mode in _candidate_filling_modes(info):
        used_request = dict(request)
        used_request["type_filling"] = fill_mode
        check = mt5.order_check(used_request)
        if check is None:
            return used_request, None, f"mt5.order_check gagal: {mt5.last_error()}"
        if check.retcode == invalid_fill_code:
            last_result = check
            continue
        if check.retcode != mt5.TRADE_RETCODE_DONE and check.retcode != 0:
            return used_request, check, f"Validasi order ditolak broker (retcode={check.retcode}): {check.comment}"
        if dry_run:
            return used_request, check, None

        res = mt5.order_send(used_request)
        if res is None:
            return used_request, None, f"mt5.order_send gagal: {mt5.last_error()}"
        if res.retcode == invalid_fill_code:
            last_result = res
            continue
        return used_request, res, None

    return used_request, last_result, f"Semua filling mode ditolak broker (retcode={getattr(last_result, 'retcode', None)})."


def _pending_order_type_label(order_type: int) -> str:
    labels = {
        mt5.ORDER_TYPE_BUY_LIMIT: "BUY_LIMIT",
        mt5.ORDER_TYPE_SELL_LIMIT: "SELL_LIMIT",
        mt5.ORDER_TYPE_BUY_STOP: "BUY_STOP",
        mt5.ORDER_TYPE_SELL_STOP: "SELL_STOP",
    }
    return labels.get(order_type, str(order_type))


@mcp.tool()
def search_symbols(keyword: str) -> dict:
    """Cari nama simbol persis di broker MT5 (contoh keyword: 'XAU', 'BTC', 'EUR')."""
    if err := _ensure_mt5():
        return {"error": err}
    symbols = mt5.symbols_get(group=f"*{keyword}*") or []
    return {
        "keyword": keyword,
        "matches": [{"name": s.name, "description": s.description} for s in symbols[:20]],
    }


@mcp.tool()
def get_live_price(symbol: str) -> dict:
    """Ambil harga Bid, Ask, dan Spread real-time dari MT5 dalam waktu WIB."""
    if err := _ensure_mt5():
        return {"error": err}
    tick, info, resolved, err = _get_valid_tick(symbol)
    if err:
        return {"error": err}
    broker_offset, _ = _detect_broker_utc_offset()
    return {
        "symbol": resolved,
        "requested_symbol": symbol,
        "bid": tick.bid,
        "ask": tick.ask,
        "spread_points": info.spread,
        "spread_price": round(tick.ask - tick.bid, info.digits),
        "digits": info.digits,
        "broker_utc_offset": broker_offset,
        "time_wib": _to_local_str(tick.time, "%Y-%m-%d %H:%M:%S", broker_offset),
    }


@mcp.tool()
def get_candles(symbol: str, timeframe: str = "M15", count: int = 30) -> dict:
    """Ambil data OHLCV real-time (waktu WIB) + EMA20, EMA50, EMA200, RSI14, ATR14. Timeframe: M1, M5, M15, M30, H1, H4, D1."""
    if err := _ensure_mt5():
        return {"error": err}
    tf = TIMEFRAMES.get(timeframe.upper())
    if tf is None:
        return {"error": f"Timeframe tidak valid. Pilih dari: {', '.join(TIMEFRAMES.keys())}"}

    resolved = _resolve_symbol(symbol)
    if resolved is None:
        return {"error": f"Simbol '{symbol}' tidak ditemukan. Cek dengan search_symbols."}
    if err := _select_symbol(resolved):
        return {"error": err}

    count = max(5, min(count, 100))
    fetch_count = max(count, 300)
    rates = mt5.copy_rates_from_pos(resolved, tf, 0, fetch_count)
    if rates is None or len(rates) == 0:
        return {"error": f"Data candle {resolved} ({timeframe}) kosong. Buka chart-nya sekali di MT5 agar history terunduh."}

    broker_offset, _ = _detect_broker_utc_offset()
    highs = [float(r["high"]) for r in rates]
    lows = [float(r["low"]) for r in rates]
    closes = [float(r["close"]) for r in rates]
    recent = rates[-count:]
    candles = [
        {
            "time_wib": _to_local_str(r["time"], "%Y-%m-%d %H:%M", broker_offset),
            "o": float(r["open"]),
            "h": float(r["high"]),
            "l": float(r["low"]),
            "c": float(r["close"]),
            "vol": int(r["tick_volume"]),
        }
        for r in recent
    ]

    out = {
        "symbol": resolved,
        "timeframe": timeframe.upper(),
        "timezone": f"{LOCAL_TZ_LABEL} (UTC+{LOCAL_UTC_OFFSET})",
        "broker_utc_offset": broker_offset,
        "bars_analyzed": len(rates),
        "indicators": {
            "ema20": _calc_ema(closes, 20),
            "ema50": _calc_ema(closes, 50),
            "ema200": _calc_ema(closes, 200),
            "rsi14": _calc_rsi(closes, 14),
            "atr14": _calc_atr(highs, lows, closes, 14),
            "period_high": max(c["h"] for c in candles),
            "period_low": min(c["l"] for c in candles),
        },
        "candles": candles,
    }
    if resolved != symbol:
        out["resolved_symbol"] = resolved
        out["requested_symbol"] = symbol
    return out


@mcp.tool()
def get_session_levels(symbol: str, server_utc_offset: int | None = None) -> dict:
    """Ambil PDH/PDL, Today Open/High/Low, dan High/Low sesi Asia (07-15 WIB), London (14-23 WIB), NY (19-04 WIB)."""
    if err := _ensure_mt5():
        return {"error": err}
    resolved = _resolve_symbol(symbol)
    if resolved is None:
        return {"error": f"Simbol '{symbol}' tidak ditemukan. Cek dengan search_symbols."}
    if err := _select_symbol(resolved):
        return {"error": err}

    if server_utc_offset is None:
        effective_offset, offset_method = _detect_broker_utc_offset()
    else:
        effective_offset = server_utc_offset
        offset_method = "manual_override"

    d1_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_D1, 0, 3)
    m15_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_M15, 0, 120)
    if d1_rates is None or len(d1_rates) < 2 or m15_rates is None or len(m15_rates) == 0:
        return {"error": f"Data history D1/M15 untuk '{resolved}' belum cukup. Buka chart-nya sekali di MT5."}

    today_d1 = d1_rates[-1]
    prev_d1 = d1_rates[-2]
    last_utc_dt = _to_utc(m15_rates[-1]["time"], effective_offset)
    target_date = last_utc_dt.date()

    sessions_spec = {
        "asia_07_15_wib": (0, 8),
        "london_14_23_wib": (7, 16),
        "new_york_19_04_wib": (12, 21),
    }
    sessions_out = {}
    for name, (start_h, end_h) in sessions_spec.items():
        bars = [
            r for r in m15_rates
            if (dt_u := _to_utc(r["time"], effective_offset)).date() == target_date
            and start_h <= dt_u.hour < end_h
        ]
        if bars:
            sessions_out[name] = {
                "high": max(float(b["high"]) for b in bars),
                "low": min(float(b["low"]) for b in bars),
                "range_wib": f"{_to_local_str(bars[0]['time'], '%H:%M', effective_offset)} - {_to_local_str(bars[-1]['time'], '%H:%M', effective_offset)}",
                "bars": len(bars),
            }
        else:
            sessions_out[name] = None

    return {
        "symbol": resolved,
        "trading_date": str(target_date),
        "display_timezone": f"{LOCAL_TZ_LABEL} (UTC+{LOCAL_UTC_OFFSET})",
        "broker_utc_offset": effective_offset,
        "offset_detection_method": offset_method,
        "previous_day": {
            "pdh": float(prev_d1["high"]),
            "pdl": float(prev_d1["low"]),
            "pdc": float(prev_d1["close"]),
        },
        "current_day": {
            "open": float(today_d1["open"]),
            "high": float(today_d1["high"]),
            "low": float(today_d1["low"]),
            "close": float(today_d1["close"]),
        },
        "sessions": sessions_out,
    }


@mcp.tool()
def calculate_position_size(
    symbol: str,
    entry_price: float,
    stop_loss: float,
    risk_percent: float = DEFAULT_RISK_PERCENT,
    balance: float | None = None,
) -> dict:
    """Hitung ukuran lot aman (read-only) sesuai spek kontrak broker, % risiko (default 5%), dan jarak SL + target R:R."""
    if err := _ensure_mt5():
        return {"error": err}
    if entry_price == stop_loss:
        return {"error": "entry_price dan stop_loss tidak boleh sama."}
    if risk_percent <= 0 or risk_percent > 100:
        return {"error": "risk_percent harus di antara 0 dan 100."}

    _, info, resolved, err = _get_valid_tick(symbol)
    if err:
        return {"error": err}

    acc = mt5.account_info()
    return _compute_position_sizing(resolved, info, acc, entry_price, stop_loss, risk_percent, balance)


@mcp.tool()
def get_account_status() -> dict:
    """Cek saldo, equity, tipe akun (Demo/Real/Cent), posisi aktif, dan status jam market + WIB otomatis (read-only)."""
    if err := _ensure_mt5():
        return {"error": err}
    acc = mt5.account_info()
    if acc is None:
        return {"error": "Info akun MT5 tidak tersedia."}

    term = mt5.terminal_info()
    broker_offset, offset_method = _detect_broker_utc_offset()
    now_utc = datetime.now(timezone.utc)
    now_wib = now_utc.astimezone(WIB_TZ)
    is_cent = _is_cent_account(acc)

    positions_raw = mt5.positions_get() or []
    open_positions = [
        {
            "ticket": p.ticket,
            "symbol": p.symbol,
            "type": "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
            "volume": p.volume,
            "price_open": p.price_open,
            "sl": p.sl,
            "tp": p.tp,
            "profit": round(p.profit, 2),
            "magic": p.magic,
            "comment": p.comment,
            "time_wib": _to_local_str(p.time, "%Y-%m-%d %H:%M", broker_offset),
        }
        for p in positions_raw
    ]

    orders_raw = mt5.orders_get() or []
    pending_orders = [
        {
            "ticket": o.ticket,
            "symbol": o.symbol,
            "type": _pending_order_type_label(o.type),
            "volume": o.volume_current,
            "price_open": o.price_open,
            "sl": o.sl,
            "tp": o.tp,
            "magic": o.magic,
            "comment": o.comment,
            "time_wib": _to_local_str(o.time_setup, "%Y-%m-%d %H:%M", broker_offset),
        }
        for o in orders_raw
    ]

    out = {
        "server": acc.server,
        "company": acc.company,
        "trade_mode": _trade_mode_label(acc.trade_mode),
        "currency": acc.currency,
        "is_cent_account": is_cent,
        "balance": round(float(acc.balance), 2),
        "equity": round(float(acc.equity), 2),
        "margin_free": round(float(acc.margin_free), 2),
        "floating_profit": round(float(acc.profit), 2),
        "open_positions_count": len(open_positions),
        "open_positions": open_positions,
        "pending_orders_count": len(pending_orders),
        "pending_orders": pending_orders,
        "trading_guardrails": {
            "trading_enabled": ENABLE_TRADING,
            "algo_trading_enabled_in_mt5": bool(getattr(term, "trade_allowed", False)),
            "account_trade_allowed": bool(getattr(acc, "trade_allowed", False)),
            "allow_real_trading": ALLOW_REAL_TRADING,
            "max_open_positions": MAX_OPEN_POSITIONS,
            "max_risk_percent_cap": MAX_RISK_PERCENT_HARD_CAP,
        },
        "current_time_wib": now_wib.strftime("%Y-%m-%d %H:%M:%S WIB"),
        "forex_market_open": _is_forex_market_open(now_utc),
        "broker_utc_offset": broker_offset,
        "offset_detection_method": offset_method,
    }
    if is_cent:
        out["balance_usd_approx"] = round(float(acc.balance) / 100.0, 2)
        out["equity_usd_approx"] = round(float(acc.equity) / 100.0, 2)
    return out


@mcp.tool()
def get_economic_news(
    days_ahead: int = 2,
    currencies: list[str] | None = None,
    min_impact: str = "Medium",
) -> dict:
    """Ambil jadwal berita ekonomi High/Medium impact dalam waktu WIB lengkap dengan fase, tipe event, dan zona shock/opportunity."""
    raw_events, fetch_warn = _fetch_raw_news()
    if raw_events is None:
        return {"error": fetch_warn or "Kalender ekonomi tidak tersedia."}

    allowed_currencies = {c.upper() for c in (currencies or DEFAULT_NEWS_CURRENCIES)}
    impact_level = min_impact.strip().capitalize()
    if impact_level == "High":
        allowed_impacts = {"High"}
    elif impact_level == "Low":
        allowed_impacts = {"High", "Medium", "Low"}
    else:
        allowed_impacts = {"High", "Medium"}

    now_wib = datetime.now(WIB_TZ)
    window_start = now_wib - timedelta(hours=2)
    window_end = now_wib + timedelta(days=max(0, days_ahead))

    all_wib_dates: list[datetime] = []
    filtered_events: list[dict] = []
    danger_currencies: set[str] = set()
    post_news_opportunity_currencies: set[str] = set()
    high_today: list[dict] = []

    for ev in raw_events:
        classified = _classify_news_event(ev, now_wib)
        if classified is None:
            continue
        dt_wib = classified["dt_wib"]
        all_wib_dates.append(dt_wib)

        ccy_upper = classified["currency"].upper()
        impact = classified["impact"]
        if ccy_upper not in allowed_currencies or impact not in allowed_impacts:
            continue

        mins_from_now = classified["minutes_from_now"]
        if classified["danger_zone"]:
            danger_currencies.add(ccy_upper)
        if impact in ("High", "Medium") and -60 <= mins_from_now < -5:
            post_news_opportunity_currencies.add(ccy_upper)

        item = _public_news_item(classified)
        if impact == "High" and dt_wib.date() == now_wib.date():
            high_today.append(item)
        if window_start <= dt_wib <= window_end:
            filtered_events.append(item)

    filtered_events.sort(key=lambda x: x["time_wib"])
    high_today.sort(key=lambda x: x["time_wib"])

    feed_range = None
    if all_wib_dates:
        feed_range = f"{min(all_wib_dates).strftime('%Y-%m-%d %H:%M WIB')} - {max(all_wib_dates).strftime('%Y-%m-%d %H:%M WIB')}"

    out = {
        "current_time_wib": now_wib.strftime("%Y-%m-%d %H:%M:%S WIB"),
        "min_impact": impact_level,
        "days_ahead": days_ahead,
        "feed_range_wib": feed_range,
        "danger_currencies_now": sorted(danger_currencies),
        "post_news_opportunity_currencies": sorted(post_news_opportunity_currencies),
        "upcoming_high_impact_today": high_today,
        "events_count": len(filtered_events),
        "events": filtered_events,
    }
    if fetch_warn:
        out["warning"] = fetch_warn
    return out


@mcp.tool()
def scan_calm_pairs(
    pairs: list[str] | None = None,
    risk_percent: float = DEFAULT_RISK_PERCENT,
    mode: str = "opportunity",
) -> dict:
    """Pindai pair forex intraday (mode='opportunity' untuk mencari peluang post-news + tren, atau 'calm' untuk pair paling tenang)."""
    if err := _ensure_mt5():
        return {"error": err}

    mode_norm = (mode or "opportunity").strip().lower()
    if mode_norm not in ("opportunity", "calm"):
        return {"error": "Parameter 'mode' harus 'opportunity' atau 'calm'."}

    target_pairs = pairs or DEFAULT_CALM_PAIRS
    broker_offset, offset_method = _detect_broker_utc_offset()
    now_utc = datetime.now(timezone.utc)
    now_wib = now_utc.astimezone(WIB_TZ)
    market_open = _is_forex_market_open(now_utc)
    acc = mt5.account_info()
    session_gate = _get_trading_session_gate(now_wib)
    circuit_breaker = _get_daily_circuit_breaker_status(acc, broker_offset, now_wib)

    raw_news, _ = _fetch_raw_news()
    active_news_by_ccy: dict[str, list[dict]] = {}
    if raw_news:
        for ev in raw_news:
            classified = _classify_news_event(ev, now_wib)
            if classified is None or classified["impact"] not in ("High", "Medium"):
                continue
            mins = classified["minutes_from_now"]
            if -60 <= mins <= 90:
                ccy = classified["currency"].upper()
                if ccy:
                    active_news_by_ccy.setdefault(ccy, []).append(_public_news_item(classified))

    scanned: list[dict] = []
    for base_pair in target_pairs:
        tick, info, resolved, err = _get_valid_tick(base_pair)
        if err:
            scanned.append({"pair": base_pair, "error": err})
            continue

        h1_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_H1, 0, 300)
        m15_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_M15, 0, 300)
        h4_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_H4, 0, 100)
        d1_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_D1, 0, 40)
        if h1_rates is None or len(h1_rates) < 55 or m15_rates is None or len(m15_rates) < 55:
            scanned.append({"pair": resolved, "error": "Data candle H1/M15 belum cukup. Buka chart di MT5 sekali."})
            continue

        h1_closes = [float(r["close"]) for r in h1_rates]
        m15_highs = [float(r["high"]) for r in m15_rates]
        m15_lows = [float(r["low"]) for r in m15_rates]
        m15_closes = [float(r["close"]) for r in m15_rates]

        h1_ema20 = _calc_ema(h1_closes, 20)
        h1_ema50 = _calc_ema(h1_closes, 50)
        h1_rsi14 = _calc_rsi(h1_closes, 14)

        m15_ema20 = _calc_ema(m15_closes, 20)
        m15_ema50 = _calc_ema(m15_closes, 50)
        m15_rsi14 = _calc_rsi(m15_closes, 14)
        m15_atr14 = _calc_atr(m15_highs, m15_lows, m15_closes, 14)

        h1_trend = _classify_trend(tick.bid, h1_ema20, h1_ema50)
        m15_trend = _classify_trend(tick.bid, m15_ema20, m15_ema50)
        if h1_trend == "BULLISH" and m15_trend == "BULLISH":
            alignment = "ALIGNED_BULL"
        elif h1_trend == "BEARISH" and m15_trend == "BEARISH":
            alignment = "ALIGNED_BEAR"
        else:
            alignment = "MIXED"

        spread_price = round(tick.ask - tick.bid, info.digits)
        pip_size = info.point * (10 if info.digits in (3, 5) else 1)
        spread_pips = round(spread_price / pip_size, 1) if pip_size > 0 else 0.0
        spread_to_atr_pct = round((spread_price / m15_atr14) * 100, 1) if m15_atr14 and m15_atr14 > 0 else 999.0

        # === v2.0 Closed-Bar HTF & Dual-Engine Signal Evaluation (Zero Repainting) ===
        h4_bias = "UNKNOWN"
        if h4_rates is not None and len(h4_rates) >= 55:
            h4_closed_closes = [float(r["close"]) for r in h4_rates[:-1]]
            h4_ema20 = _calc_ema(h4_closed_closes, 20)
            h4_ema50 = _calc_ema(h4_closed_closes, 50)
            if h4_ema20 is not None and h4_ema50 is not None:
                if h4_ema20 > h4_ema50:
                    h4_bias = "BULLISH"
                elif h4_ema20 < h4_ema50:
                    h4_bias = "BEARISH"
                else:
                    h4_bias = "SIDEWAYS"

        h1_closed = h1_rates[:-1]
        h1_c_highs = [float(r["high"]) for r in h1_closed]
        h1_c_lows = [float(r["low"]) for r in h1_closed]
        h1_c_closes = [float(r["close"]) for r in h1_closed]
        h1_atr14 = _calc_atr(h1_c_highs, h1_c_lows, h1_c_closes, 14)
        h1_adx14 = _calc_adx(h1_c_highs, h1_c_lows, h1_c_closes, 14)
        h1_donch20_high = max(h1_c_highs[-21:-1]) if len(h1_c_highs) >= 21 else None
        h1_donch20_low = min(h1_c_lows[-21:-1]) if len(h1_c_lows) >= 21 else None
        h1_last_close = h1_c_closes[-1] if h1_c_closes else None

        d1_atr14 = None
        if d1_rates is not None and len(d1_rates) >= 20:
            d1_closed = d1_rates[:-1]
            d1_atr14 = _calc_atr(
                [float(r["high"]) for r in d1_closed],
                [float(r["low"]) for r in d1_closed],
                [float(r["close"]) for r in d1_closed],
                14,
            )

        # Today's completed Asia Box (07:00..13:45 WIB) from closed M15 bars
        asia_high: float | None = None
        asia_low: float | None = None
        asia_bars_count = 0
        today_wib = now_wib.date()
        for r in m15_rates[:-1]:
            dt_r = _to_utc(r["time"], broker_offset) + timedelta(hours=LOCAL_UTC_OFFSET)
            if dt_r.date() == today_wib and 7 <= dt_r.hour < 14:
                rh = float(r["high"])
                rl = float(r["low"])
                asia_high = rh if asia_high is None else max(asia_high, rh)
                asia_low = rl if asia_low is None else min(asia_low, rl)
                asia_bars_count += 1

        asia_range = (asia_high - asia_low) if (asia_high is not None and asia_low is not None) else None
        asia_range_pips = round(asia_range / pip_size, 1) if (asia_range is not None and pip_size > 0) else None
        asia_box_valid = bool(
            now_wib.hour >= 14
            and asia_bars_count >= 16
            and asia_range is not None
            and d1_atr14 is not None
            and (10.0 * pip_size <= asia_range <= 0.75 * d1_atr14)
        )
        asia_box = {
            "high": round(asia_high, info.digits) if asia_high is not None else None,
            "low": round(asia_low, info.digits) if asia_low is not None else None,
            "range_pips": asia_range_pips,
            "bars_count": asia_bars_count,
            "valid": asia_box_valid,
        }

        ccy1, ccy2 = _extract_symbol_currencies(base_pair)
        news_warnings = (
            active_news_by_ccy.get(ccy1, [])
            + active_news_by_ccy.get(ccy2, [])
            + active_news_by_ccy.get("ALL", [])
        )

        has_release_shock = any(
            ev["impact"] == "High" and -5 <= ev["minutes_from_now"] <= 5
            for ev in news_warnings
        )
        has_post_news = any(-60 <= ev["minutes_from_now"] < -5 for ev in news_warnings)
        has_pre_news = any(5 < ev["minutes_from_now"] <= 90 for ev in news_warnings)

        if has_release_shock:
            news_status = "RELEASE_SHOCK"
        elif has_post_news:
            if alignment.startswith("ALIGNED_") and spread_to_atr_pct <= 25.0:
                news_status = "POST_NEWS_OPPORTUNITY"
            else:
                news_status = "NEWS_UNCERTAIN"
        elif has_pre_news:
            news_status = "PRE_NEWS_WATCH"
        elif news_warnings:
            news_status = "NEWS_UNCERTAIN"
        else:
            news_status = "CLEAR"

        v2_signal = "WAIT"
        v2_engine = "NONE"
        v2_plan: dict | None = None

        can_eval_v2 = (
            market_open
            and not circuit_breaker["tripped"]
            and session_gate["allow_regular_entry"]
            and news_status not in ("RELEASE_SHOCK", "NEWS_UNCERTAIN")
            and spread_to_atr_pct <= 25.0
        )

        # Engine A: H1_DONCHIAN20_SCALE (allowed in ASIA_SELECTIVE & LONDON_PRIME)
        if (
            can_eval_v2
            and "H1_DONCHIAN20_SCALE" in session_gate["allowed_engines"]
            and None not in (h1_adx14, h1_atr14, h1_donch20_high, h1_donch20_low, h1_last_close)
            and h1_adx14 >= 20.0
            and h1_atr14 > 0
        ):
            eng_a_dir: str | None = None
            if h4_bias == "BULLISH" and h1_last_close > h1_donch20_high:
                eng_a_dir = "BUY"
            elif h4_bias == "BEARISH" and h1_last_close < h1_donch20_low:
                eng_a_dir = "SELL"

            if eng_a_dir is not None:
                sl_dist = min(max(2.0 * h1_atr14, 12.0 * pip_size), 70.0 * pip_size)
                entry_ref = float(tick.ask if eng_a_dir == "BUY" else tick.bid)
                sign = 1.0 if eng_a_dir == "BUY" else -1.0
                v2_signal = eng_a_dir
                v2_engine = "H1_DONCHIAN20_SCALE"
                v2_plan = {
                    "direction": eng_a_dir,
                    "entry_ref": round(entry_ref, info.digits),
                    "stop_loss": round(entry_ref - sign * sl_dist, info.digits),
                    "sl_pips": round(sl_dist / pip_size, 1) if pip_size > 0 else 0.0,
                    "tp1_scale_60pct": round(entry_ref + sign * 0.65 * sl_dist, info.digits),
                    "tp2_runner_1_8r": round(entry_ref + sign * 1.80 * sl_dist, info.digits),
                    "tp_classic_2r": round(entry_ref + sign * 2.00 * sl_dist, info.digits),
                    "management_hint": "Partial close 60% di TP1 (+0.65R) lalu geser SL sisa 40% ke Breakeven menuju TP2 (+1.8R).",
                }

        # Engine B: LONDON_ASIABOX_2R (allowed in LONDON_PRIME only, if Engine A did not trigger)
        if (
            can_eval_v2
            and v2_signal == "WAIT"
            and "LONDON_ASIABOX_2R" in session_gate["allowed_engines"]
            and asia_box_valid
            and asia_high is not None
            and asia_low is not None
            and asia_range is not None
            and m15_atr14 is not None
            and m15_atr14 > 0
            and len(m15_rates) >= 2
        ):
            last_closed_m15 = m15_rates[-2]
            mo = float(last_closed_m15["open"])
            mh = float(last_closed_m15["high"])
            ml = float(last_closed_m15["low"])
            mc = float(last_closed_m15["close"])
            mrng = mh - ml
            strong_body = mrng > 0 and (abs(mc - mo) / mrng) >= 0.45
            eng_b_dir: str | None = None
            if strong_body:
                if h4_bias == "BULLISH" and mc > asia_high:
                    eng_b_dir = "BUY"
                elif h4_bias == "BEARISH" and mc < asia_low:
                    eng_b_dir = "SELL"

            if eng_b_dir is not None:
                sl_dist = min(max(max(1.6 * m15_atr14, 0.5 * asia_range), 8.0 * pip_size), 32.0 * pip_size)
                entry_ref = float(tick.ask if eng_b_dir == "BUY" else tick.bid)
                sign = 1.0 if eng_b_dir == "BUY" else -1.0
                v2_signal = eng_b_dir
                v2_engine = "LONDON_ASIABOX_2R"
                v2_plan = {
                    "direction": eng_b_dir,
                    "entry_ref": round(entry_ref, info.digits),
                    "stop_loss": round(entry_ref - sign * sl_dist, info.digits),
                    "sl_pips": round(sl_dist / pip_size, 1) if pip_size > 0 else 0.0,
                    "tp1_be_ref_1r": round(entry_ref + sign * 1.00 * sl_dist, info.digits),
                    "tp2_target_2r": round(entry_ref + sign * 2.00 * sl_dist, info.digits),
                    "management_hint": "Target 1:2 (TP2). Opsional geser SL ke Breakeven setelah menyentuh +1.0R; tutup sebelum rollover.",
                }

        scanned.append(
            {
                "pair": resolved,
                "requested_pair": base_pair,
                "bid": tick.bid,
                "ask": tick.ask,
                "spread_points": info.spread,
                "spread_pips": spread_pips,
                "spread_price": spread_price,
                "spread_to_atr_pct": spread_to_atr_pct,
                "h4_bias": h4_bias,
                "h1_trend": h1_trend,
                "h1_rsi14": h1_rsi14,
                "h1_adx14": h1_adx14,
                "h1_atr14": h1_atr14,
                "m15_trend": m15_trend,
                "m15_rsi14": m15_rsi14,
                "m15_atr14": m15_atr14,
                "alignment": alignment,
                "asia_box": asia_box,
                "v2_signal": v2_signal,
                "v2_engine": v2_engine,
                "v2_plan": v2_plan,
                "news_status": news_status,
                "last_candle_time_wib": _to_local_str(m15_rates[-1]["time"], "%Y-%m-%d %H:%M", broker_offset),
                "news_warnings": news_warnings,
            }
        )

    def _sort_key(item: dict):
        if "error" in item:
            return (6, 999.0)
        has_v2 = item.get("v2_signal") in ("BUY", "SELL")
        is_aligned = item["alignment"].startswith("ALIGNED_")
        ns = item["news_status"]
        if mode_norm == "calm":
            if has_v2 and ns == "CLEAR":
                rank = 0
            elif is_aligned and ns == "CLEAR":
                rank = 1
            elif is_aligned:
                rank = 2
            else:
                rank = 3
            return (rank, item["spread_to_atr_pct"])

        if has_v2:
            rank = 0
        elif ns == "POST_NEWS_OPPORTUNITY":
            rank = 1
        elif is_aligned and ns == "CLEAR":
            rank = 2
        elif is_aligned and ns == "PRE_NEWS_WATCH":
            rank = 3
        elif is_aligned:
            rank = 4
        else:
            rank = 5
        return (rank, item["spread_to_atr_pct"])

    scanned.sort(key=_sort_key)

    return {
        "current_time_wib": now_wib.strftime("%Y-%m-%d %H:%M:%S WIB"),
        "mode": mode_norm,
        "forex_market_open": market_open,
        "broker_utc_offset": broker_offset,
        "offset_detection_method": offset_method,
        "risk_percent_reference": risk_percent,
        "session_gate": session_gate,
        "daily_circuit_breaker": circuit_breaker,
        "scanned_pairs": scanned,
    }


def _evaluate_post_news_reaction(
    primary_event: dict,
    m5_rates,
    broker_offset: int,
    tick,
    info,
    acc,
    h1_trend: str,
    m15_atr14: float | None,
    m5_atr14: float | None,
    spread_to_atr_pct: float,
    risk_percent: float,
    resolved: str,
) -> dict:
    """Evaluasi reaksi candle post-news terhadap pre-news box dan hitung confidence + trade plan."""
    event_utc = primary_event["dt_utc"]
    pre_start_utc = event_utc - timedelta(hours=2)

    pre_bars = [
        r for r in m5_rates
        if pre_start_utc <= _to_utc(r["time"], broker_offset) < event_utc
    ]
    post_bars = [
        r for r in m5_rates
        if _to_utc(r["time"], broker_offset) >= event_utc
    ]
    if not post_bars:
        post_bars = list(m5_rates[-3:])
    if not pre_bars:
        first_post_time = post_bars[0]["time"]
        before_post = [r for r in m5_rates if r["time"] < first_post_time]
        pre_bars = before_post[-24:] if before_post else list(m5_rates[:max(1, len(m5_rates) - len(post_bars))])
    if not pre_bars:
        pre_bars = list(m5_rates[:1])

    box_high = max(float(r["high"]) for r in pre_bars)
    box_low = min(float(r["low"]) for r in pre_bars)
    pre_close = float(pre_bars[-1]["close"])

    post_high = max(float(r["high"]) for r in post_bars)
    post_low = min(float(r["low"]) for r in post_bars)
    swept_both_sides = (post_high > box_high) and (post_low < box_low)

    dom_bar = max(post_bars, key=lambda r: float(r["high"]) - float(r["low"]))
    dom_range = float(dom_bar["high"]) - float(dom_bar["low"])
    dom_body = abs(float(dom_bar["close"]) - float(dom_bar["open"]))
    high_wick_rejection = (
        dom_range > 0
        and m5_atr14 is not None
        and m5_atr14 > 0
        and dom_range > 1.2 * m5_atr14
        and (dom_body / dom_range) < 0.35
    )
    whipsaw_detected = swept_both_sides or high_wick_rejection

    net_move = tick.bid - pre_close
    reaction_direction = "BUY" if net_move >= 0 else "SELL"
    breakout_clean = (tick.bid > box_high) if reaction_direction == "BUY" else (tick.bid < box_low)
    impulse_atr_ratio = round(abs(net_move) / m15_atr14, 2) if (m15_atr14 and m15_atr14 > 0) else 0.0
    aligned_with_h1 = (
        (reaction_direction == "BUY" and h1_trend == "BULLISH")
        or (reaction_direction == "SELL" and h1_trend == "BEARISH")
    )
    spread_ok = spread_to_atr_pct <= 25.0

    score = 0
    if breakout_clean:
        score += 30
    if aligned_with_h1:
        score += 25
    if not whipsaw_detected:
        score += 15
    if spread_ok:
        score += 15
    if primary_event["event_type"] == "NUMERIC":
        score += 10
    if impulse_atr_ratio >= 0.8:
        score += 5
    if whipsaw_detected:
        score -= 25
    if not spread_ok:
        score -= 20
    if primary_event["event_type"] == "SPEECH" and primary_event["impact"] == "High":
        score -= 15
    score = max(0, min(100, score))

    if not spread_ok or whipsaw_detected or score < 50:
        verdict = "AVOID_UNCERTAIN"
    elif score >= 75 and breakout_clean:
        verdict = "OPPORTUNITY_HIGH"
    else:
        verdict = "OPPORTUNITY_MODERATE"

    trade_plan = None
    if verdict in ("OPPORTUNITY_HIGH", "OPPORTUNITY_MODERATE"):
        atr_ref = m15_atr14 if (m15_atr14 and m15_atr14 > 0) else max(box_high - box_low, info.point * 100)
        if reaction_direction == "BUY":
            if not breakout_clean:
                entry_price = round(box_high, info.digits)
                entry_mode = "WAIT_BREAKOUT_CONFIRMATION"
            elif abs(tick.ask - box_high) <= 0.5 * atr_ref:
                entry_price = round(tick.ask, info.digits)
                entry_mode = "MARKET_OR_IMMEDIATE_RETEST"
            else:
                entry_price = round(box_high, info.digits)
                entry_mode = "WAIT_RETEST_BREAKOUT_LEVEL"
            stop_loss = round(entry_price - 1.3 * atr_ref, info.digits)
            sl_vs_box_note = f"Jarak SL ke box_low ({round(box_low, info.digits)}): {round(stop_loss - box_low, info.digits)}"
        else:
            if not breakout_clean:
                entry_price = round(box_low, info.digits)
                entry_mode = "WAIT_BREAKOUT_CONFIRMATION"
            elif abs(box_low - tick.bid) <= 0.5 * atr_ref:
                entry_price = round(tick.bid, info.digits)
                entry_mode = "MARKET_OR_IMMEDIATE_RETEST"
            else:
                entry_price = round(box_low, info.digits)
                entry_mode = "WAIT_RETEST_BREAKOUT_LEVEL"
            stop_loss = round(entry_price + 1.3 * atr_ref, info.digits)
            sl_vs_box_note = f"Jarak SL ke box_high ({round(box_high, info.digits)}): {round(box_high - stop_loss, info.digits)}"

        used_risk = risk_percent if verdict == "OPPORTUNITY_HIGH" else round(risk_percent * 0.5, 2)
        sizing = _compute_position_sizing(resolved, info, acc, entry_price, stop_loss, used_risk)
        trade_plan = {
            "direction": reaction_direction,
            "entry_mode": entry_mode,
            "entry_price": entry_price,
            "stop_loss": stop_loss,
            "used_risk_percent": used_risk,
            "sl_vs_box_note": sl_vs_box_note,
            "position_sizing": sizing,
        }

    return {
        "verdict": verdict,
        "confidence_score": score,
        "pre_news_box": {
            "high": round(box_high, info.digits),
            "low": round(box_low, info.digits),
            "range": round(box_high - box_low, info.digits),
            "pre_close": round(pre_close, info.digits),
            "bars": len(pre_bars),
        },
        "reaction_metrics": {
            "reaction_direction": reaction_direction,
            "net_move": round(net_move, info.digits),
            "impulse_atr_ratio": impulse_atr_ratio,
            "breakout_clean": breakout_clean,
            "swept_both_sides": swept_both_sides,
            "high_wick_rejection": high_wick_rejection,
            "whipsaw_detected": whipsaw_detected,
            "aligned_with_h1": aligned_with_h1,
            "spread_ok": spread_ok,
            "post_bars_count": len(post_bars),
        },
        "trade_plan": trade_plan,
    }


@mcp.tool()
def analyze_news_opportunity(
    symbol: str,
    risk_percent: float = DEFAULT_RISK_PERCENT,
    window_before_min: int = 90,
    window_after_min: int = 60,
) -> dict:
    """Analisa peluang vs risiko news untuk 1 simbol (PRE_NEWS, RELEASE_SHOCK, POST_NEWS_WINDOW) lengkap dengan confidence score & sizing (default risk 5%)."""
    if err := _ensure_mt5():
        return {"error": err}
    if risk_percent <= 0 or risk_percent > 100:
        return {"error": "risk_percent harus di antara 0 dan 100."}

    tick, info, resolved, err = _get_valid_tick(symbol)
    if err:
        return {"error": err}

    h1_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_H1, 0, 300)
    m15_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_M15, 0, 300)
    m5_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_M5, 0, 100)
    d1_rates = mt5.copy_rates_from_pos(resolved, mt5.TIMEFRAME_D1, 0, 3)

    if (
        h1_rates is None or len(h1_rates) < 55
        or m15_rates is None or len(m15_rates) < 55
        or m5_rates is None or len(m5_rates) < 24
        or d1_rates is None or len(d1_rates) < 2
    ):
        return {"error": f"Data history H1/M15/M5/D1 untuk '{resolved}' belum cukup. Buka chart-nya sekali di MT5."}

    broker_offset, offset_method = _detect_broker_utc_offset()
    now_utc = datetime.now(timezone.utc)
    now_wib = now_utc.astimezone(WIB_TZ)
    market_open = _is_forex_market_open(now_utc)
    base_ccy, quote_ccy = _extract_symbol_currencies(resolved)

    h1_closes = [float(r["close"]) for r in h1_rates]
    m15_highs = [float(r["high"]) for r in m15_rates]
    m15_lows = [float(r["low"]) for r in m15_rates]
    m15_closes = [float(r["close"]) for r in m15_rates]
    m5_highs = [float(r["high"]) for r in m5_rates]
    m5_lows = [float(r["low"]) for r in m5_rates]
    m5_closes = [float(r["close"]) for r in m5_rates]

    h1_ema20 = _calc_ema(h1_closes, 20)
    h1_ema50 = _calc_ema(h1_closes, 50)
    h1_ema200 = _calc_ema(h1_closes, 200)
    h1_rsi14 = _calc_rsi(h1_closes, 14)
    h1_trend = _classify_trend(tick.bid, h1_ema20, h1_ema50)

    m15_ema20 = _calc_ema(m15_closes, 20)
    m15_ema50 = _calc_ema(m15_closes, 50)
    m15_rsi14 = _calc_rsi(m15_closes, 14)
    m15_atr14 = _calc_atr(m15_highs, m15_lows, m15_closes, 14)
    m15_trend = _classify_trend(tick.bid, m15_ema20, m15_ema50)

    m5_atr14 = _calc_atr(m5_highs, m5_lows, m5_closes, 14)

    prev_d1 = d1_rates[-2]
    pdh = float(prev_d1["high"])
    pdl = float(prev_d1["low"])

    spread_price = round(tick.ask - tick.bid, info.digits)
    pip_size = info.point * (10 if info.digits in (3, 5) else 1)
    spread_pips = round(spread_price / pip_size, 1) if pip_size > 0 else 0.0
    spread_to_atr_pct = round((spread_price / m15_atr14) * 100, 1) if m15_atr14 and m15_atr14 > 0 else 999.0

    technical_snapshot = {
        "bid": tick.bid,
        "ask": tick.ask,
        "spread_pips": spread_pips,
        "spread_to_atr_pct": spread_to_atr_pct,
        "h1_trend": h1_trend,
        "h1_ema20": h1_ema20,
        "h1_ema50": h1_ema50,
        "h1_ema200": h1_ema200,
        "h1_rsi14": h1_rsi14,
        "m15_trend": m15_trend,
        "m15_ema20": m15_ema20,
        "m15_ema50": m15_ema50,
        "m15_rsi14": m15_rsi14,
        "m15_atr14": m15_atr14,
        "m5_atr14": m5_atr14,
        "pdh": pdh,
        "pdl": pdl,
    }

    raw_news, fetch_warn = _fetch_raw_news()
    relevant_currencies = {base_ccy.upper(), quote_ccy.upper(), "ALL"}
    active_events: list[dict] = []
    upcoming_24h: list[dict] = []

    if raw_news:
        for ev in raw_news:
            classified = _classify_news_event(ev, now_wib)
            if classified is None or classified["impact"] not in ("High", "Medium"):
                continue
            if classified["currency"].upper() not in relevant_currencies:
                continue
            mins = classified["minutes_from_now"]
            if -window_after_min <= mins <= window_before_min:
                active_events.append(classified)
            if 0 < mins <= 1440:
                upcoming_24h.append(_public_news_item(classified))

    active_events.sort(key=lambda e: (0 if e["impact"] == "High" else 1, abs(e["minutes_from_now"])))
    upcoming_24h.sort(key=lambda e: e["minutes_from_now"])

    base_response = {
        "symbol": resolved,
        "currencies": [base_ccy, quote_ccy],
        "current_time_wib": now_wib.strftime("%Y-%m-%d %H:%M:%S WIB"),
        "forex_market_open": market_open,
        "broker_utc_offset": broker_offset,
        "offset_detection_method": offset_method,
        "risk_percent_default": risk_percent,
        "technical_snapshot": technical_snapshot,
        "active_events": [_public_news_item(e) for e in active_events],
        "upcoming_24h": upcoming_24h,
    }
    if fetch_warn:
        base_response["news_warning"] = fetch_warn

    if not market_open:
        base_response.update(
            {
                "verdict": "MARKET_CLOSED",
                "confidence_score": 0,
                "reason": "Pasar forex global sedang tutup. Analisa news ditunda sampai pasar buka kembali.",
            }
        )
        return base_response

    if not active_events:
        base_response.update(
            {
                "verdict": "NO_ACTIVE_NEWS",
                "confidence_score": 0,
                "reason": f"Tidak ada berita High/Medium untuk {base_ccy}/{quote_ccy} dalam rentang -{window_after_min} s/d +{window_before_min} menit.",
            }
        )
        return base_response

    primary_event = active_events[0]
    base_response["primary_event"] = _public_news_item(primary_event)
    expected_pair_bias = _map_currency_bias_to_pair(
        primary_event["currency"],
        primary_event["expected_currency_bias"],
        base_ccy,
        quote_ccy,
    )
    base_response["expected_pair_bias"] = expected_pair_bias

    mins_to_event = primary_event["minutes_from_now"]
    recent_24_m5 = m5_rates[-24:]
    recent_box_high = round(max(float(r["high"]) for r in recent_24_m5), info.digits)
    recent_box_low = round(min(float(r["low"]) for r in recent_24_m5), info.digits)

    if -5 <= mins_to_event <= 5:
        base_response.update(
            {
                "verdict": "WAIT_SHOCK",
                "confidence_score": 0,
                "pre_news_box": {
                    "high": recent_box_high,
                    "low": recent_box_low,
                    "range": round(recent_box_high - recent_box_low, info.digits),
                    "bars": len(recent_24_m5),
                },
                "reason": "Sedang berada di jendela rilis (-5 s/d +5 menit). Tunggu 1 candle M5 selesai untuk menghindari whipsaw dan pelebaran spread.",
            }
        )
        return base_response

    if mins_to_event > 5:
        score = 0
        if primary_event["event_type"] == "NUMERIC":
            score += 25
        if expected_pair_bias != "NEUTRAL":
            score += 20
        if (expected_pair_bias == "BULLISH" and h1_trend == "BULLISH") or (
            expected_pair_bias == "BEARISH" and h1_trend == "BEARISH"
        ):
            score += 25
        if (expected_pair_bias == "BULLISH" and m15_trend == "BULLISH") or (
            expected_pair_bias == "BEARISH" and m15_trend == "BEARISH"
        ):
            score += 15
        if spread_to_atr_pct <= 25.0:
            score += 15
        if primary_event["event_type"] == "SPEECH":
            score = min(score, 55)

        if primary_event["event_type"] == "SPEECH" and primary_event["impact"] == "High":
            verdict = "AVOID_UNCERTAIN"
            reason = "Event berupa pidato/press conference berdampak tinggi tanpa angka pasti. Rawan whipsaw dua arah; tunggu hingga reaksi pasar selesai."
        else:
            verdict = "WATCHLIST_PRE_NEWS"
            reason = "Menjelang rilis berita. Siapkan level Pre-News Box dan tunggu konfirmasi breakout M5 setelah shock awal reda."

        preferred_dir = (
            "BUY"
            if (expected_pair_bias == "BULLISH" or (expected_pair_bias == "NEUTRAL" and h1_trend == "BULLISH"))
            else ("SELL" if (expected_pair_bias == "BEARISH" or (expected_pair_bias == "NEUTRAL" and h1_trend == "BEARISH")) else "WAIT_DIRECTION")
        )
        base_response.update(
            {
                "verdict": verdict,
                "confidence_score": score,
                "pre_news_box": {
                    "high": recent_box_high,
                    "low": recent_box_low,
                    "range": round(recent_box_high - recent_box_low, info.digits),
                    "bars": len(recent_24_m5),
                },
                "watchlist_triggers": {
                    "preferred_direction": preferred_dir,
                    "buy_if_m5_close_above": recent_box_high,
                    "sell_if_m5_close_below": recent_box_low,
                },
                "reason": reason,
            }
        )
        return base_response

    acc = mt5.account_info()
    post_eval = _evaluate_post_news_reaction(
        primary_event=primary_event,
        m5_rates=m5_rates,
        broker_offset=broker_offset,
        tick=tick,
        info=info,
        acc=acc,
        h1_trend=h1_trend,
        m15_atr14=m15_atr14,
        m5_atr14=m5_atr14,
        spread_to_atr_pct=spread_to_atr_pct,
        risk_percent=risk_percent,
        resolved=resolved,
    )
    base_response.update(post_eval)
    if post_eval["verdict"] == "OPPORTUNITY_HIGH":
        base_response["reason"] = "Reaksi post-news breakout bersih, searah tren H1, tanpa whipsaw, dan spread normal. Layak ambil peluang."
    elif post_eval["verdict"] == "OPPORTUNITY_MODERATE":
        base_response["reason"] = "Peluang post-news cukup baik namun konfirmasi belum penuh; gunakan retest level breakout dan risiko setengah."
    else:
        base_response["reason"] = "Reaksi news tidak meyakinkan (terdeteksi whipsaw, spread lebar, atau skor keyakinan < 50). Sebaiknya menjauh."
    return base_response


@mcp.tool()
def place_order(
    symbol: str,
    direction: str,
    stop_loss: float,
    take_profit: float | None = None,
    volume: float | None = None,
    risk_percent: float = DEFAULT_RISK_PERCENT,
    entry_price: float | None = None,
    comment: str = "mt5-mcp",
    dry_run: bool = False,
) -> dict:
    """Buka posisi Market atau Pending Order di MT5 dengan pengaman ketat (wajib SL, Demo-only default, default risk 2% hard-cap 5%, Daily Circuit Breaker 4%)."""
    if err := _ensure_mt5():
        return {"error": err}

    acc = mt5.account_info()
    term = mt5.terminal_info()
    if err := _check_trading_allowed(acc, term):
        return {"error": err}

    broker_offset, _ = _detect_broker_utc_offset()
    cb = _get_daily_circuit_breaker_status(acc, broker_offset, datetime.now(WIB_TZ))
    if cb["tripped"]:
        return {
            "error": (
                f"BLOCKED: Daily Circuit Breaker aktif — rugi hari ini {cb['daily_loss_pct']}% "
                f"({cb['daily_net_pnl']} {acc.currency}) sudah mencapai batas harian {MAX_DAILY_LOSS_PCT}%. "
                "Istirahat dulu sampai besok."
            ),
            "daily_circuit_breaker": cb,
        }

    dir_upper = (direction or "").strip().upper()
    if dir_upper not in ("BUY", "SELL"):
        return {"error": "Parameter 'direction' harus 'BUY' atau 'SELL'."}
    if stop_loss is None or stop_loss <= 0:
        return {"error": "BLOCKED: stop_loss wajib diisi (> 0) untuk keamanan modal."}
    if volume is None and (risk_percent <= 0 or risk_percent > MAX_RISK_PERCENT_HARD_CAP):
        return {
            "error": f"BLOCKED: risk_percent ({risk_percent}%) melewati batas aman maksimal ({MAX_RISK_PERCENT_HARD_CAP}%)."
        }

    tick, info, resolved, err = _get_valid_tick(symbol)
    if err:
        return {"error": err}

    positions = mt5.positions_get() or []
    pending_orders = mt5.orders_get() or []
    total_exposure_count = len(positions) + len(pending_orders)
    if total_exposure_count >= MAX_OPEN_POSITIONS:
        return {
            "error": (
                f"BLOCKED: Total posisi aktif ({len(positions)}) + pending order ({len(pending_orders)}) = "
                f"{total_exposure_count}, sudah mencapai batas MAX_OPEN_POSITIONS ({MAX_OPEN_POSITIONS})."
            )
        }

    for pos in positions:
        pos_dir = "BUY" if pos.type == mt5.POSITION_TYPE_BUY else "SELL"
        if pos.symbol == resolved and pos_dir == dir_upper:
            return {
                "error": f"BLOCKED: Sudah ada posisi {dir_upper} terbuka pada {resolved} (ticket={pos.ticket}). Hindari double entry."
            }

    for pending in pending_orders:
        pend_dir = "BUY" if pending.type in (mt5.ORDER_TYPE_BUY_LIMIT, mt5.ORDER_TYPE_BUY_STOP) else "SELL"
        if pending.symbol == resolved and pend_dir == dir_upper:
            return {
                "error": f"BLOCKED: Sudah ada pending order {dir_upper} pada {resolved} (ticket={pending.ticket}). Hindari double entry."
            }

    is_pending = entry_price is not None
    if is_pending:
        exec_price = round(float(entry_price), info.digits)
        market_ref = tick.ask if dir_upper == "BUY" else tick.bid
        if abs(exec_price - market_ref) < info.point:
            return {
                "error": f"entry_price ({exec_price}) sama dengan harga pasar ({market_ref}). Kosongkan entry_price untuk Market Order."
            }
        min_stop = float(getattr(info, "trade_stops_level", 0) or 0) * float(info.point)
        if min_stop > 0 and abs(exec_price - market_ref) + 1e-12 < min_stop:
            return {"error": f"Jarak pending entry terlalu dekat dari harga pasar (min broker {round(min_stop, info.digits)})."}
        if dir_upper == "BUY":
            order_type = mt5.ORDER_TYPE_BUY_LIMIT if exec_price < tick.ask else mt5.ORDER_TYPE_BUY_STOP
        else:
            order_type = mt5.ORDER_TYPE_SELL_LIMIT if exec_price > tick.bid else mt5.ORDER_TYPE_SELL_STOP
        action = mt5.TRADE_ACTION_PENDING
    else:
        exec_price = round(float(tick.ask if dir_upper == "BUY" else tick.bid), info.digits)
        order_type = mt5.ORDER_TYPE_BUY if dir_upper == "BUY" else mt5.ORDER_TYPE_SELL
        action = mt5.TRADE_ACTION_DEAL

    sl_rounded = round(float(stop_loss), info.digits)
    tp_rounded = round(float(take_profit), info.digits) if (take_profit is not None and take_profit > 0) else 0.0

    if stop_err := _validate_stops_level(info, dir_upper, exec_price, sl_rounded, tp_rounded if tp_rounded > 0 else None):
        return {"error": stop_err}

    effective_risk_for_sizing = min(risk_percent, MAX_RISK_PERCENT_HARD_CAP) if volume is not None else risk_percent
    sizing = _compute_position_sizing(resolved, info, acc, exec_price, sl_rounded, effective_risk_for_sizing)
    if "error" in sizing:
        return sizing

    if volume is not None:
        step = info.volume_step
        step_str = f"{step:.8f}".rstrip("0")
        vol_decimals = len(step_str.split(".")[1]) if "." in step_str else 0
        lot = round(math.floor((float(volume) + 1e-9) / step) * step, vol_decimals)
        if lot < info.volume_min or lot > info.volume_max:
            return {"error": f"Volume ({lot}) di luar batas broker ({info.volume_min} - {info.volume_max})."}
        sl_distance = abs(exec_price - sl_rounded)
        loss_per_lot = (sl_distance / info.trade_tick_size) * info.trade_tick_value
        used_balance = min(float(acc.balance), float(acc.equity))
        manual_risk_amount = round(lot * loss_per_lot, 2)
        manual_risk_pct = round((manual_risk_amount / used_balance) * 100, 2) if used_balance > 0 else 999.0
        if manual_risk_pct > MAX_RISK_PERCENT_HARD_CAP + 0.25:
            return {
                "error": (
                    f"BLOCKED: Volume manual ({lot} lot) menghasilkan risiko {manual_risk_pct}% "
                    f"({manual_risk_amount} {acc.currency}), melebihi batas maksimal {MAX_RISK_PERCENT_HARD_CAP}%."
                )
            }
        actual_risk_amount = manual_risk_amount
        actual_risk_pct = manual_risk_pct
    else:
        lot = sizing["recommended_lot"]
        if lot <= 0:
            return {"error": sizing.get("warning") or "Lot hasil kalkulasi 0.0; order dibatalkan."}
        actual_risk_amount = sizing["actual_risk_amount"]
        actual_risk_pct = sizing["actual_risk_percent"]

    comment_clean = re.sub(r"[^\x20-\x7E]", "", (comment or "mt5-mcp"))[:31] or "mt5-mcp"
    request = {
        "action": action,
        "symbol": resolved,
        "volume": float(lot),
        "type": order_type,
        "price": exec_price,
        "sl": sl_rounded,
        "tp": tp_rounded,
        "deviation": DEFAULT_DEVIATION_POINTS,
        "magic": TRADE_MAGIC_NUMBER,
        "comment": comment_clean,
        "type_time": mt5.ORDER_TIME_GTC,
    }

    used_req, res, send_err = _send_order_with_filling_fallback(request, info, dry_run=dry_run)
    if send_err:
        return {
            "error": send_err,
            "symbol": resolved,
            "direction": dir_upper,
            "requested_volume": lot,
            "entry_price": exec_price,
            "stop_loss": sl_rounded,
            "take_profit": tp_rounded,
        }

    broker_offset, _ = _detect_broker_utc_offset()
    now_wib = datetime.now(WIB_TZ).strftime("%Y-%m-%d %H:%M:%S WIB")

    if dry_run:
        return {
            "status": "DRY_RUN_VALID",
            "symbol": resolved,
            "order_mode": "PENDING" if is_pending else "MARKET",
            "order_type": _pending_order_type_label(order_type) if is_pending else dir_upper,
            "volume": lot,
            "entry_price": exec_price,
            "stop_loss": sl_rounded,
            "take_profit": tp_rounded if tp_rounded > 0 else None,
            "tp_references": sizing["tp_references"],
            "estimated_risk_amount": actual_risk_amount,
            "estimated_risk_percent": actual_risk_pct,
            "currency": acc.currency,
            "trade_mode": _trade_mode_label(acc.trade_mode),
            "check_retcode": getattr(res, "retcode", None),
            "check_comment": getattr(res, "comment", ""),
            "margin_required": round(float(getattr(res, "margin", 0.0)), 2),
            "margin_free_after": round(float(getattr(res, "margin_free", 0.0)), 2),
            "time_wib": now_wib,
        }

    success_codes = {mt5.TRADE_RETCODE_DONE, getattr(mt5, "TRADE_RETCODE_PLACED", 10008)}
    ok = res.retcode in success_codes
    result = {
        "status": "EXECUTED" if ok else "REJECTED",
        "symbol": resolved,
        "order_mode": "PENDING" if is_pending else "MARKET",
        "order_type": _pending_order_type_label(order_type) if is_pending else dir_upper,
        "trade_mode": _trade_mode_label(acc.trade_mode),
        "retcode": res.retcode,
        "broker_comment": res.comment,
        "order_ticket": res.order,
        "deal_ticket": res.deal,
        "volume": res.volume if getattr(res, "volume", 0) else lot,
        "executed_price": res.price if getattr(res, "price", 0) else exec_price,
        "stop_loss": sl_rounded,
        "take_profit": tp_rounded if tp_rounded > 0 else None,
        "tp_references": sizing["tp_references"],
        "margin_capped": sizing.get("margin_capped", False) if volume is None else False,
        "max_lot_by_margin": sizing.get("max_lot_by_margin"),
        "estimated_risk_amount": actual_risk_amount,
        "estimated_risk_percent": actual_risk_pct,
        "currency": acc.currency,
        "magic": TRADE_MAGIC_NUMBER,
        "filling_mode_used": used_req.get("type_filling"),
        "broker_utc_offset": broker_offset,
        "time_wib": now_wib,
    }
    if ok:
        _append_trade_journal({"event": "PLACE_ORDER", **result})
    return result


@mcp.tool()
def modify_position(
    ticket: int,
    stop_loss: float | None = None,
    take_profit: float | None = None,
    move_sl_to_breakeven: bool = False,
    breakeven_offset_points: int = 0,
) -> dict:
    """Ubah SL/TP posisi terbuka berdasarkan ticket, atau geser SL otomatis ke Breakeven (BE)."""
    if err := _ensure_mt5():
        return {"error": err}

    acc = mt5.account_info()
    term = mt5.terminal_info()
    if err := _check_trading_allowed(acc, term):
        return {"error": err}

    positions = mt5.positions_get(ticket=int(ticket))
    if not positions:
        return {"error": f"Posisi terbuka dengan ticket {ticket} tidak ditemukan."}
    pos = positions[0]

    tick, info, resolved, err = _get_valid_tick(pos.symbol)
    if err:
        return {"error": err}

    direction = "BUY" if pos.type == mt5.POSITION_TYPE_BUY else "SELL"
    sign = 1 if direction == "BUY" else -1
    market_ref = tick.bid if direction == "BUY" else tick.ask

    if move_sl_to_breakeven:
        new_sl = round(pos.price_open + sign * int(breakeven_offset_points) * info.point, info.digits)
    elif stop_loss is not None:
        new_sl = round(float(stop_loss), info.digits)
    else:
        new_sl = round(float(pos.sl), info.digits)

    if take_profit is not None:
        new_tp = round(float(take_profit), info.digits)
    else:
        new_tp = round(float(pos.tp), info.digits)

    if new_sl <= 0:
        return {"error": "BLOCKED: Stop Loss tidak boleh dihapus (0). Posisi wajib tetap memiliki SL."}

    if stop_err := _validate_stops_level(info, direction, market_ref, new_sl, new_tp if new_tp > 0 else None):
        if move_sl_to_breakeven:
            return {
                "error": f"Belum bisa geser SL ke Breakeven ({new_sl}): harga saat ini ({market_ref}) belum cukup profit. ({stop_err})"
            }
        return {"error": stop_err}

    request = {
        "action": mt5.TRADE_ACTION_SLTP,
        "position": int(pos.ticket),
        "symbol": resolved,
        "sl": new_sl,
        "tp": new_tp,
    }
    res = mt5.order_send(request)
    if res is None:
        return {"error": f"mt5.order_send gagal: {mt5.last_error()}"}

    ok = res.retcode == mt5.TRADE_RETCODE_DONE
    result = {
        "status": "MODIFIED" if ok else "REJECTED",
        "ticket": pos.ticket,
        "symbol": resolved,
        "direction": direction,
        "price_open": pos.price_open,
        "old_sl": pos.sl,
        "new_sl": new_sl,
        "old_tp": pos.tp,
        "new_tp": new_tp if new_tp > 0 else None,
        "moved_to_breakeven": move_sl_to_breakeven,
        "retcode": res.retcode,
        "broker_comment": res.comment,
        "time_wib": datetime.now(WIB_TZ).strftime("%Y-%m-%d %H:%M:%S WIB"),
    }
    if ok:
        _append_trade_journal({"event": "MODIFY_POSITION", **result})
    return result


@mcp.tool()
def close_position(
    ticket: int,
    volume: float | None = None,
    comment: str = "mt5-mcp-close",
) -> dict:
    """Tutup posisi terbuka (penuh atau partial close) berdasarkan ticket."""
    if err := _ensure_mt5():
        return {"error": err}

    acc = mt5.account_info()
    term = mt5.terminal_info()
    if err := _check_trading_allowed(acc, term):
        return {"error": err}

    positions = mt5.positions_get(ticket=int(ticket))
    if not positions:
        return {"error": f"Posisi terbuka dengan ticket {ticket} tidak ditemukan."}
    pos = positions[0]

    tick, info, resolved, err = _get_valid_tick(pos.symbol)
    if err:
        return {"error": err}

    if volume is None:
        close_vol = float(pos.volume)
    else:
        step = info.volume_step
        step_str = f"{step:.8f}".rstrip("0")
        vol_decimals = len(step_str.split(".")[1]) if "." in step_str else 0
        close_vol = round(math.floor((float(volume) + 1e-9) / step) * step, vol_decimals)
        if close_vol < info.volume_min or close_vol > float(pos.volume) + 1e-9:
            return {"error": f"Volume close ({close_vol}) harus di antara {info.volume_min} dan volume posisi ({pos.volume})."}
        remaining_vol = round(float(pos.volume) - close_vol, vol_decimals)
        if 0 < remaining_vol < info.volume_min:
            return {
                "error": (
                    f"Partial close ({close_vol} lot) akan menyisakan {remaining_vol} lot yang lebih kecil dari "
                    f"lot minimal broker ({info.volume_min}). Tutup penuh atau kurangi volume partial close."
                )
            }

    is_buy = pos.type == mt5.POSITION_TYPE_BUY
    close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
    close_price = round(float(tick.bid if is_buy else tick.ask), info.digits)
    comment_clean = re.sub(r"[^\x20-\x7E]", "", (comment or "mt5-mcp-close"))[:31] or "mt5-mcp-close"

    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "position": int(pos.ticket),
        "symbol": resolved,
        "volume": float(close_vol),
        "type": close_type,
        "price": close_price,
        "deviation": DEFAULT_DEVIATION_POINTS,
        "magic": pos.magic or TRADE_MAGIC_NUMBER,
        "comment": comment_clean,
        "type_time": mt5.ORDER_TIME_GTC,
    }

    _, res, send_err = _send_order_with_filling_fallback(request, info, dry_run=False)
    if send_err:
        return {"error": send_err, "ticket": pos.ticket, "symbol": resolved}

    ok = res.retcode == mt5.TRADE_RETCODE_DONE
    result = {
        "status": "CLOSED" if ok else "REJECTED",
        "ticket": pos.ticket,
        "symbol": resolved,
        "original_type": "BUY" if is_buy else "SELL",
        "closed_volume": close_vol,
        "remaining_volume": round(max(0.0, float(pos.volume) - close_vol), 4),
        "close_price": res.price if getattr(res, "price", 0) else close_price,
        "floating_profit_before_close": round(float(pos.profit), 2),
        "deal_ticket": res.deal,
        "retcode": res.retcode,
        "broker_comment": res.comment,
        "time_wib": datetime.now(WIB_TZ).strftime("%Y-%m-%d %H:%M:%S WIB"),
    }
    if ok:
        _append_trade_journal({"event": "CLOSE_POSITION", **result})
    return result


@mcp.tool()
def cancel_pending_order(ticket: int) -> dict:
    """Batalkan pending order (BUY_LIMIT/SELL_LIMIT/BUY_STOP/SELL_STOP) berdasarkan ticket."""
    if err := _ensure_mt5():
        return {"error": err}

    acc = mt5.account_info()
    term = mt5.terminal_info()
    if err := _check_trading_allowed(acc, term):
        return {"error": err}

    orders = mt5.orders_get(ticket=int(ticket))
    if not orders:
        return {"error": f"Pending order dengan ticket {ticket} tidak ditemukan."}
    order = orders[0]

    request = {
        "action": mt5.TRADE_ACTION_REMOVE,
        "order": int(order.ticket),
        "symbol": order.symbol,
    }
    res = mt5.order_send(request)
    if res is None:
        return {"error": f"mt5.order_send gagal: {mt5.last_error()}"}

    ok = res.retcode == mt5.TRADE_RETCODE_DONE
    return {
        "status": "CANCELLED" if ok else "REJECTED",
        "ticket": order.ticket,
        "symbol": order.symbol,
        "order_type": _pending_order_type_label(order.type),
        "retcode": res.retcode,
        "broker_comment": res.comment,
        "time_wib": datetime.now(WIB_TZ).strftime("%Y-%m-%d %H:%M:%S WIB"),
    }


def _wib_session_bucket(hour_wib: int) -> str:
    if 4 <= hour_wib < 7:
        return "Sydney (04-07 WIB)"
    if 7 <= hour_wib < 14:
        return "Asia (07-14 WIB)"
    if 14 <= hour_wib < 19:
        return "London (14-19 WIB)"
    if 19 <= hour_wib < 23:
        return "London-NY Overlap (19-23 WIB)"
    return "NY Late (23-04 WIB)"


@mcp.tool()
def check_positions_health() -> dict:
    """Pantau kesehatan semua posisi terbuka: R-multiple, status SL/Breakeven, rekomendasi aksi, korelasi USD, dan peringatan news."""
    if err := _ensure_mt5():
        return {"error": err}
    acc = mt5.account_info()
    if acc is None:
        return {"error": "Info akun MT5 tidak tersedia."}

    broker_offset, offset_method = _detect_broker_utc_offset()
    now_utc = datetime.now(timezone.utc)
    now_wib = now_utc.astimezone(WIB_TZ)
    circuit_breaker = _get_daily_circuit_breaker_status(acc, broker_offset, now_wib)
    positions_raw = mt5.positions_get() or []

    raw_news, _ = _fetch_raw_news()
    imminent_news_by_ccy: dict[str, list[dict]] = {}
    if raw_news:
        for ev in raw_news:
            classified = _classify_news_event(ev, now_wib)
            if classified is None or classified["impact"] not in ("High", "Medium"):
                continue
            mins = classified["minutes_from_now"]
            if -30 <= mins <= 120:
                ccy = classified["currency"].upper()
                if ccy:
                    imminent_news_by_ccy.setdefault(ccy, []).append(_public_news_item(classified))

    items: list[dict] = []
    long_usd_total = 0
    short_usd_total = 0
    long_usd_active_risk = 0
    short_usd_active_risk = 0
    be_ready_tickets: list[int] = []
    tp1_scale_ready_tickets: list[int] = []

    for pos in positions_raw:
        direction = "BUY" if pos.type == mt5.POSITION_TYPE_BUY else "SELL"
        sign = 1 if direction == "BUY" else -1
        tick, info, resolved, tick_err = _get_valid_tick(pos.symbol)
        sym_name = resolved or pos.symbol
        base_ccy, quote_ccy = _extract_symbol_currencies(sym_name)

        imminent_news = (
            imminent_news_by_ccy.get(base_ccy, [])
            + imminent_news_by_ccy.get(quote_ccy, [])
            + imminent_news_by_ccy.get("ALL", [])
        )

        if tick_err or tick is None or info is None:
            items.append(
                {
                    "ticket": pos.ticket,
                    "symbol": sym_name,
                    "direction": direction,
                    "volume": pos.volume,
                    "price_open": pos.price_open,
                    "sl": pos.sl,
                    "tp": pos.tp,
                    "profit": round(float(pos.profit), 2),
                    "error": tick_err or "Tick tidak tersedia.",
                    "imminent_news": imminent_news,
                }
            )
            continue

        current_price = float(tick.bid if direction == "BUY" else tick.ask)
        pip_size = info.point * (10 if info.digits in (3, 5) else 1)
        price_move = (current_price - float(pos.price_open)) * sign
        pips_pnl = round(price_move / pip_size, 1) if pip_size > 0 else 0.0

        sl_val = float(pos.sl)
        tp_val = float(pos.tp)
        open_val = float(pos.price_open)

        if sl_val <= 0:
            sl_status = "NO_SL_DANGER"
            r_multiple = None
        elif (direction == "BUY" and sl_val >= open_val - info.point) or (
            direction == "SELL" and sl_val <= open_val + info.point
        ):
            sl_status = "BREAKEVEN_OR_PROFIT_LOCKED"
            r_multiple = None
        else:
            sl_status = "ACTIVE_RISK"
            sl_dist = abs(open_val - sl_val)
            r_multiple = round(price_move / sl_dist, 2) if sl_dist > 0 else None

        if base_ccy == "USD":
            usd_side = "LONG_USD" if direction == "BUY" else "SHORT_USD"
        elif quote_ccy == "USD":
            usd_side = "SHORT_USD" if direction == "BUY" else "LONG_USD"
        else:
            usd_side = "NON_USD"

        if usd_side == "LONG_USD":
            long_usd_total += 1
            if sl_status != "BREAKEVEN_OR_PROFIT_LOCKED":
                long_usd_active_risk += 1
        elif usd_side == "SHORT_USD":
            short_usd_total += 1
            if sl_status != "BREAKEVEN_OR_PROFIT_LOCKED":
                short_usd_active_risk += 1

        if sl_status == "NO_SL_DANGER":
            action_hint = "URGENT: Pasang Stop Loss segera dengan modify_position!"
        elif sl_status == "BREAKEVEN_OR_PROFIT_LOCKED":
            action_hint = "Aman (SL sudah di BE/profit). Biarkan menuju TP atau pertimbangkan partial close."
        elif r_multiple is not None and r_multiple >= 1.0:
            action_hint = "Sudah profit >= +1.0R! Pertimbangkan geser SL ke Breakeven (modify_position) atau partial close."
            be_ready_tickets.append(pos.ticket)
        elif r_multiple is not None and r_multiple >= 0.65:
            action_hint = "Sudah profit >= +0.65R (TP1 Scale-Out)! Pertimbangkan partial close 60% + geser SL sisa 40% ke Breakeven."
            tp1_scale_ready_tickets.append(pos.ticket)
        elif imminent_news:
            action_hint = "WASPADA: Ada news High/Medium mendekat (-30 s/d +120 menit) pada pair ini."
        elif r_multiple is not None and r_multiple <= -0.7:
            action_hint = "Mendekati SL (<= -0.7R). Disiplin biarkan SL bekerja, jangan geser SL menjauh."
        else:
            action_hint = "Pantau normal sesuai rencana SL/TP."

        items.append(
            {
                "ticket": pos.ticket,
                "symbol": sym_name,
                "direction": direction,
                "volume": pos.volume,
                "price_open": open_val,
                "current_price": round(current_price, info.digits),
                "sl": sl_val if sl_val > 0 else None,
                "tp": tp_val if tp_val > 0 else None,
                "pips_pnl": pips_pnl,
                "profit": round(float(pos.profit), 2),
                "r_multiple": r_multiple,
                "sl_status": sl_status,
                "usd_exposure": usd_side,
                "action_hint": action_hint,
                "imminent_news": imminent_news,
                "time_wib": _to_local_str(pos.time, "%Y-%m-%d %H:%M", broker_offset),
            }
        )

    usd_warning = None
    if long_usd_active_risk >= 2:
        usd_warning = f"Eksposur USD menumpuk: {long_usd_active_risk} posisi berisiko aktif searah LONG USD."
    elif short_usd_active_risk >= 2:
        usd_warning = f"Eksposur USD menumpuk: {short_usd_active_risk} posisi berisiko aktif searah SHORT USD."

    margin_val = float(getattr(acc, "margin", 0.0) or 0.0)
    margin_level = round(float(getattr(acc, "margin_level", 0.0) or 0.0), 2) if margin_val > 0 else None

    return {
        "current_time_wib": now_wib.strftime("%Y-%m-%d %H:%M:%S WIB"),
        "broker_utc_offset": broker_offset,
        "offset_detection_method": offset_method,
        "total_positions": len(items),
        "total_floating_profit": round(float(acc.profit), 2),
        "balance": round(float(acc.balance), 2),
        "equity": round(float(acc.equity), 2),
        "margin_used": round(margin_val, 2),
        "margin_free": round(float(acc.margin_free), 2),
        "margin_level_pct": margin_level,
        "breakeven_ready_tickets": be_ready_tickets,
        "tp1_scale_ready_tickets": tp1_scale_ready_tickets,
        "daily_circuit_breaker": circuit_breaker,
        "usd_exposure_summary": {
            "long_usd_total": long_usd_total,
            "short_usd_total": short_usd_total,
            "long_usd_active_risk": long_usd_active_risk,
            "short_usd_active_risk": short_usd_active_risk,
            "warning": usd_warning,
        },
        "positions": items,
        "summary": "Tidak ada posisi terbuka saat ini." if not items else f"{len(items)} posisi aktif dipantau.",
    }


@mcp.tool()
def get_trade_history(days: int = 7, only_bot_magic: bool = False) -> dict:
    """Evaluasi performa riwayat trade yang sudah tutup: Win Rate, Profit Factor, Expectancy, Max Drawdown, breakdown per pair & sesi WIB."""
    if err := _ensure_mt5():
        return {"error": err}
    acc = mt5.account_info()
    if acc is None:
        return {"error": "Info akun MT5 tidak tersedia."}

    days_clamped = max(1, min(int(days), 365))
    broker_offset, offset_method = _detect_broker_utc_offset()
    now_utc = datetime.now(timezone.utc)
    now_wib = now_utc.astimezone(WIB_TZ)
    cutoff_utc = now_utc - timedelta(days=days_clamped)

    fetch_from = (cutoff_utc - timedelta(days=1)).replace(tzinfo=None)
    fetch_to = (now_utc + timedelta(days=2)).replace(tzinfo=None)
    deals_raw = mt5.history_deals_get(fetch_from, fetch_to) or []

    closing_entries = {
        mt5.DEAL_ENTRY_OUT,
        getattr(mt5, "DEAL_ENTRY_OUT_BY", 3),
        mt5.DEAL_ENTRY_INOUT,
    }
    trade_types = {mt5.DEAL_TYPE_BUY, mt5.DEAL_TYPE_SELL}

    closed_trades: list[dict] = []
    for d in deals_raw:
        if d.entry not in closing_entries or d.type not in trade_types:
            continue
        if not d.symbol:
            continue
        if only_bot_magic and d.magic != TRADE_MAGIC_NUMBER:
            continue
        dt_utc = _to_utc(d.time, broker_offset)
        if dt_utc < cutoff_utc:
            continue

        dt_wib = dt_utc + timedelta(hours=LOCAL_UTC_OFFSET)
        net_pnl = round(
            float(d.profit)
            + float(getattr(d, "commission", 0.0) or 0.0)
            + float(getattr(d, "swap", 0.0) or 0.0)
            + float(getattr(d, "fee", 0.0) or 0.0),
            2,
        )
        closed_trades.append(
            {
                "ticket": d.ticket,
                "position_id": getattr(d, "position_id", 0),
                "symbol": d.symbol,
                "close_deal_type": "BUY" if d.type == mt5.DEAL_TYPE_BUY else "SELL",
                "volume": float(d.volume),
                "price": float(d.price),
                "net_pnl": net_pnl,
                "magic": d.magic,
                "comment": d.comment,
                "session_wib": _wib_session_bucket(dt_wib.hour),
                "time_wib": dt_wib.strftime("%Y-%m-%d %H:%M WIB"),
                "_sort_ts": d.time,
            }
        )

    closed_trades.sort(key=lambda x: x["_sort_ts"])

    wins = [t["net_pnl"] for t in closed_trades if t["net_pnl"] > 0]
    losses = [t["net_pnl"] for t in closed_trades if t["net_pnl"] < 0]
    breakevens = [t["net_pnl"] for t in closed_trades if t["net_pnl"] == 0]

    total_trades = len(closed_trades)
    total_net_pnl = round(sum(t["net_pnl"] for t in closed_trades), 2)
    gross_profit = round(sum(wins), 2)
    gross_loss = round(abs(sum(losses)), 2)

    win_rate_pct = round((len(wins) / total_trades) * 100, 1) if total_trades > 0 else 0.0
    if gross_loss > 0:
        profit_factor: float | str | None = round(gross_profit / gross_loss, 2)
    elif gross_profit > 0:
        profit_factor = "INF"
    else:
        profit_factor = 0.0

    avg_win = round(gross_profit / len(wins), 2) if wins else 0.0
    avg_loss = round(-gross_loss / len(losses), 2) if losses else 0.0
    expectancy = round(total_net_pnl / total_trades, 2) if total_trades > 0 else 0.0

    cum_pnl = 0.0
    peak_pnl = 0.0
    max_dd = 0.0
    by_symbol_acc: dict[str, dict] = {}
    by_session_acc: dict[str, dict] = {}

    for t in closed_trades:
        pnl = t["net_pnl"]
        cum_pnl += pnl
        if cum_pnl > peak_pnl:
            peak_pnl = cum_pnl
        dd = peak_pnl - cum_pnl
        if dd > max_dd:
            max_dd = dd

        sym_stat = by_symbol_acc.setdefault(t["symbol"], {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0})
        sym_stat["trades"] += 1
        sym_stat["wins"] += 1 if pnl > 0 else 0
        sym_stat["losses"] += 1 if pnl < 0 else 0
        sym_stat["net_pnl"] = round(sym_stat["net_pnl"] + pnl, 2)

        ses_stat = by_session_acc.setdefault(t["session_wib"], {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0})
        ses_stat["trades"] += 1
        ses_stat["wins"] += 1 if pnl > 0 else 0
        ses_stat["losses"] += 1 if pnl < 0 else 0
        ses_stat["net_pnl"] = round(ses_stat["net_pnl"] + pnl, 2)

    for bucket in (by_symbol_acc, by_session_acc):
        for stat in bucket.values():
            stat["win_rate_pct"] = round((stat["wins"] / stat["trades"]) * 100, 1) if stat["trades"] > 0 else 0.0

    recent_public = [
        {k: v for k, v in t.items() if k != "_sort_ts"}
        for t in reversed(closed_trades[-30:])
    ]

    return {
        "current_time_wib": now_wib.strftime("%Y-%m-%d %H:%M:%S WIB"),
        "days_analyzed": days_clamped,
        "only_bot_magic": only_bot_magic,
        "bot_magic_number": TRADE_MAGIC_NUMBER,
        "currency": acc.currency,
        "broker_utc_offset": broker_offset,
        "offset_detection_method": offset_method,
        "performance": {
            "total_trades": total_trades,
            "wins": len(wins),
            "losses": len(losses),
            "breakeven_trades": len(breakevens),
            "win_rate_pct": win_rate_pct,
            "total_net_pnl": total_net_pnl,
            "gross_profit": gross_profit,
            "gross_loss": round(-gross_loss, 2),
            "profit_factor": profit_factor,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "expectancy_per_trade": expectancy,
            "max_drawdown_amount": round(max_dd, 2),
        },
        "by_symbol": by_symbol_acc,
        "by_session_wib": by_session_acc,
        "recent_trades": recent_public,
    }


if __name__ == "__main__":
    mcp.run()
