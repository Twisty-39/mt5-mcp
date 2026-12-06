# mt5-mcp (MT5 Read-Only MCP Server)

Read-only [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server built with **FastMCP** and the official **MetaTrader 5 Python SDK**. Designed for intraday forex/commodity analysis in **WIB (UTC+7)** with automatic broker UTC offset detection, session level mapping, news opportunity gating, and broker-accurate position sizing.

> **100% Read-Only:** This server never opens, modifies, or closes orders in MetaTrader 5. All trade execution remains manual inside your MT5 terminal.

## Features

- **Auto Broker UTC Offset & WIB Conversion:** Automatically detects your broker's UTC offset (both during live sessions and weekend close) and formats all candle, tick, session, and news timestamps in WIB (`UTC+7`).
- **Multi-Timeframe Technical Indicators:** Calculates `EMA20`, `EMA50`, `EMA200`, `RSI(14)`, and `ATR(14)` across `M1`, `M5`, `M15`, `M30`, `H1`, `H4`, and `D1`.
- **Session & Daily Key Levels:** Maps `PDH`, `PDL`, `PDC`, Today Open/High/Low, and Asia (`07–15 WIB`), London (`14–23 WIB`), and New York (`19–04 WIB`) session ranges.
- **News Opportunity Gate (Not Blind Avoidance):** Classifies ForexFactory economic calendar events (`NUMERIC`, `SPEECH`, `QUALITATIVE`), derives expected currency/pair bias (`forecast` vs `previous`, including inverse indicators like Unemployment/Claims), separates `PRE_NEWS`, `RELEASE_SHOCK` (`-5` to `+5` min), and `POST_NEWS_WINDOW` (`-60` to `-5` min), measures post-release M5 breakout vs whipsaw, and scores setups (`OPPORTUNITY_HIGH`, `OPPORTUNITY_MODERATE`, `WATCHLIST_PRE_NEWS`, `WAIT_SHOCK`, `AVOID_UNCERTAIN`).
- **Broker-Aware Position Sizing (Default 5% Risk):** Uses `min(balance, equity)` and live broker contract specs (`trade_tick_value`, `trade_tick_size`, `volume_min/step/max`), supports Cent accounts (`USC`, `CENT`, etc.), floors lot sizes so risk never exceeds target, and outputs `1:1.5`, `1:2.0`, and `1:3.0` R:R references.

## Available MCP Tools

| Tool | Description |
| :--- | :--- |
| `search_symbols` | Find exact broker symbol names (e.g., `EURUSD`, `EURUSDc`, `XAUUSD`). |
| `get_live_price` | Fetch real-time Bid, Ask, spread (points & price), and WIB timestamp. |
| `get_candles` | Fetch OHLCV candles in WIB plus `EMA20/50/200`, `RSI14`, `ATR14`, and period High/Low. |
| `get_session_levels` | Get `PDH`/`PDL`/`PDC`, current day OHLC, and Asia/London/NY High/Low in WIB. |
| `calculate_position_size` | Calculate safe lot size, actual risk, and R:R TP targets (default `risk_percent=5.0`). |
| `get_account_status` | Read account balance, equity, free margin, Demo/Real/Cent mode, open positions, and forex market open status. |
| `get_economic_news` | Fetch High/Medium impact calendar events in WIB with event type, forecast bias, phase, shock zone, and post-news currencies. |
| `scan_calm_pairs` | Rank intraday pairs (`mode="opportunity"` or `mode="calm"`) by H1/M15 alignment, news status, and `spread_to_atr_pct`. |
| `analyze_news_opportunity` | Evaluate a single symbol's active news catalyst, pre-news box, post-news reaction/whipsaw, confidence score (0–100), and indicative trade plan. |

## Requirements

- Windows with **MetaTrader 5** desktop terminal installed and logged in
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
         "args": ["--directory", "C:/path/to/mt5-mcp", "run", "python", "server.py"]
       }
     }
   }
   ```

3. **MT5 Market Watch Tip:** Avoid clicking *Show All* in MT5 Market Watch (loading thousands of stocks/ETFs can hit MT5's symbol limit and cause `symbol_select` failures). Keep **6–15 core symbols** active (e.g., `EURUSD`, `AUDUSD`, `USDCAD`, `USDJPY`, `GBPUSD`, `XAUUSD`).

## Disclaimer

This project is strictly for informational and technical analysis purposes. It does not constitute financial advice, and trading leveraged markets involves substantial risk of loss.
