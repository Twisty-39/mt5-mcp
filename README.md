# mt5-mcp (MT5 Analysis & Guarded Semi-Auto MCP Server)

[Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server built with **FastMCP** and the official **MetaTrader 5 Python SDK**. Designed for intraday forex/commodity analysis in **WIB (UTC+7)** with automatic broker UTC offset detection, session level mapping, news opportunity gating, broker-accurate position sizing, and **hard-guarded Model A (semi-auto) order execution**.

> **Safety First (Demo-Locked by Default):** Order execution tools (`place_order`, `modify_position`, `close_position`, `cancel_pending_order`) are strictly **locked to DEMO accounts by default** (`MT5_ALLOW_REAL_TRADING=false`), require a mandatory Stop Loss, default to **2.0% risk** (hard cap `5.0%`), enforce a **Daily Drawdown Circuit Breaker (`-4.0%/day`)**, limit max open positions (`3`), block duplicate same-direction positions on the same symbol, and support `dry_run=True`.

## Features

- **Auto Broker UTC Offset & WIB Conversion:** Automatically detects your broker's UTC offset (both during live sessions and weekend close) and formats all candle, tick, session, and news timestamps in WIB (`UTC+7`).
- **Multi-Timeframe Technical Indicators:** Calculates `EMA20`, `EMA50`, `EMA200`, `RSI(14)`, and `ATR(14)` across `M1`, `M5`, `M15`, `M30`, `H1`, `H4`, and `D1`.
- **Session & Daily Key Levels:** Maps `PDH`, `PDL`, `PDC`, Today Open/High/Low, and Asia (`07–15 WIB`), London (`14–23 WIB`), and New York (`19–04 WIB`) session ranges.
- **News Opportunity Gate (Not Blind Avoidance):** Classifies ForexFactory economic calendar events (`NUMERIC`, `SPEECH`, `QUALITATIVE`), derives expected currency/pair bias (`forecast` vs `previous`, including inverse indicators like Unemployment/Claims), separates `PRE_NEWS`, `RELEASE_SHOCK` (`-5` to `+5` min), and `POST_NEWS_WINDOW` (`-60` to `-5` min), measures post-release M5 breakout vs whipsaw, and scores setups (`OPPORTUNITY_HIGH`, `OPPORTUNITY_MODERATE`, `WATCHLIST_PRE_NEWS`, `WAIT_SHOCK`, `AVOID_UNCERTAIN`).
- **v2.0 Dual-Engine Scanner & Session Gate:** Backtested across 6 months (zero-lookahead IS/OOS + 1.5x spread stress): combines **Engine A (`H1_DONCHIAN20_SCALE` — H4 bias + H1 ADX ≥ 20 + closed-bar Donchian(20) with Partial TP1 60% @ +0.65R + BE)** and **Engine B (`LONDON_ASIABOX_2R` — M15 London breakout of Asia Box aligned with H4)** with automatic WIB session gating (`LONDON_PRIME 14:00–18:15`, `ASIA_SELECTIVE 07:30–13:59`, `AVOID_OVERLAP_NY`, `AVOID_ROLLOVER`).
- **Broker-Aware Position Sizing (Default 2% Risk + Daily Circuit Breaker):** Uses `min(balance, equity)` and live broker contract specs (`trade_tick_value`, `trade_tick_size`, `volume_min/step/max`), supports Cent accounts (`USC`, `CENT`, etc.), caps margin usage at `60%`, and blocks new entries if realized daily loss reaches `MT5_MAX_DAILY_LOSS_PCT` (`4.0%`).
- **Guarded Semi-Auto Order Execution (Model A):** Place Market or Pending orders (`BUY_LIMIT`/`SELL_LIMIT`/`BUY_STOP`/`SELL_STOP`) on explicit user command, move SL to Breakeven in one call, partial/full close positions, or cancel pending orders — with automatic broker filling-mode fallback (`IOC` / `FOK` / `RETURN`).

## Available MCP Tools (15 Tools)

### Analysis, Monitoring & Performance Tools
| Tool | Description |
| :--- | :--- |
| `search_symbols` | Find exact broker symbol names (e.g., `EURUSD`, `EURUSDc`, `XAUUSD`). |
| `get_live_price` | Fetch real-time Bid, Ask, spread (points & price), and WIB timestamp. |
| `get_candles` | Fetch OHLCV candles in WIB plus `EMA20/50/200`, `RSI14`, `ATR14`, and period High/Low. |
| `get_session_levels` | Get `PDH`/`PDL`/`PDC`, current day OHLC, and Asia/London/NY High/Low in WIB. |
| `calculate_position_size` | Calculate margin-aware safe lot size (auto-capped at 60% free margin), actual risk, and R:R TP targets (default `risk_percent=2.0`). |
| `get_account_status` | Read balance, equity, free margin, Demo/Real/Cent mode, open positions, pending orders, trading guardrails, and forex market open status. |
| `get_economic_news` | Fetch High/Medium impact calendar events in WIB with event type, forecast bias, phase, shock zone, and post-news currencies. |
| `scan_calm_pairs` | v2.0 Dual-Engine scanner (`H1_DONCHIAN20_SCALE` + `LONDON_ASIABOX_2R`) with WIB Session Gate, Daily Circuit Breaker, H4 bias, H1 ADX14, Asia Box, and `spread_to_atr_pct`. |
| `analyze_news_opportunity` | Evaluate a single symbol's active news catalyst, pre-news box, post-news reaction/whipsaw, confidence score (0–100), and indicative trade plan. |
| `check_positions_health` | Monitor open positions with live R-multiple, Partial TP1 (`+0.65R`) & Breakeven (`+1.0R`) readiness, Daily Circuit Breaker status, USD correlation exposure warning, and imminent news alerts. |
| `get_trade_history` | Evaluate closed-trade performance (`Win Rate`, `Profit Factor`, `Expectancy`, `Max Drawdown`, and breakdown by symbol & WIB session). |

### Guarded Execution Tools (Model A)
| Tool | Description |
| :--- | :--- |
| `place_order` | Place a Market or Pending order with mandatory SL, auto lot sizing (or capped manual lot), duplicate-position block, and `dry_run` support. |
| `modify_position` | Update SL/TP of an open position by ticket, or move SL directly to Breakeven (`move_sl_to_breakeven=True`). |
| `close_position` | Close an open position fully or partially (`volume=...`) by ticket. |
| `cancel_pending_order` | Cancel an active pending order by ticket. |

## Requirements

- Windows with **MetaTrader 5** desktop terminal installed and logged in
- Enable **Algo Trading** (green button in MT5 toolbar) to use execution tools
- Python `>= 3.12`
- [`uv`](https://docs.astral.sh/uv/) package manager

## Setup

1. Install dependencies:
   ```powershell
   uv sync
   ```

2. Add the server to your MCP client configuration (e.g., `~/.gemini/config/mcp_config.json`):
   ```json
   {
     "mcpServers": {
       "mt5-readonly": {
         "command": "uv",
         "args": ["--directory", "C:/path/to/mt5-mcp", "run", "python", "server.py"],
         "env": {
           "MT5_ENABLE_TRADING": "true",
           "MT5_ALLOW_REAL_TRADING": "false",
           "MT5_MAX_OPEN_POSITIONS": "3",
           "MT5_MAX_RISK_PERCENT": "5.0",
           "MT5_MAX_MARGIN_PCT": "60.0",
           "MT5_MAX_DAILY_LOSS_PCT": "4.0"
         }
       }
     }
   }
   ```

3. **MT5 Market Watch Tip:** Avoid clicking *Show All* in MT5 Market Watch (loading thousands of stocks/ETFs can hit MT5's symbol limit and cause `symbol_select` failures). Keep **6–15 core symbols** active (e.g., `EURUSD`, `AUDUSD`, `USDCAD`, `USDJPY`, `GBPUSD`, `XAUUSD`).

4. **Ready-to-Use Prompts:** See [`PROMPTS.md`](PROMPTS.md) for copy-paste prompt templates covering daily analysis, news opportunities, dry-run/live execution, position health monitoring, and performance review.

## Disclaimer

This project is provided for educational and technical assistance purposes only. It does not constitute financial advice, and trading leveraged markets involves substantial risk of loss. Always test thoroughly on a **DEMO** account first.
