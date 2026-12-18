# AlpacaTrader

**Live Demo (Read-Only Paper Trading Dashboard):** https://frontend-production-82d8.up.railway.app

An automated equities trading system built on the Alpaca API. Combines time-series momentum signals, volatility-aware position sizing, an epsilon-greedy multi-armed bandit for parameter optimization, and an AI agent layer powered by LangGraph and Google Gemini.

## Disclaimer

This project is a personal experiment for research and educational purposes. It is configured for paper trading by default. Nothing in this repository constitutes investment advice or a recommendation. Automated trading involves real financial risk; if you switch `ALPACA_PAPER` to `false` you are operating on live markets at your own risk. The authors accept no liability for losses.

## Architecture

```
Frontend (React + Vite)         Backend (FastAPI)              External
┌──────────────────────┐   ┌────────────────────────────┐   ┌──────────────┐
│ Dashboard            │   │ REST API + WebSocket Logs   │   │ Alpaca API   │
│ Equity Chart         │──>│ Bot Cycle Engine            │──>│ (Trading +   │
│ Bandit Stats Table   │   │ Sentinel Shield (VIX+News)  │   │  Streaming)  │
│ Live Log Stream      │   │ Bandit Learning Module      │   ├──────────────┤
│ Bot Controls         │   │ APScheduler (EOD Liquidate) │   │ Yahoo Finance│
└──────────────────────┘   │ Alembic (DB Migrations)     │   │ (VIX data)   │
                           └─────────┬──────────────────┘   ├──────────────┤
                                     │                       │ Google Gemini│
                                     v                       │ (Sentiment)  │
                           ┌─────────────────┐               └──────────────┘
                           │ SQLite (WAL mode)│
                           └─────────────────┘
```

## Key Features

- **Live Market Data & Order Streaming**: The backend checks Alpaca's REST latest-trade endpoint (default `iex` feed, avoiding WebSocket connection-limit errors) every **30 seconds** for `≥ 0.5%` breakouts (with a 2-minute cooldown) and runs a routine scan every **5 minutes** during regular entry hours (**Mon–Fri 09:40–15:40 ET**, skipping the first 10 minutes of opening-auction noise). It maintains a `TradingStream` WebSocket for real-time order fill updates with exponential backoff reconnect. The dashboard uses a separate **FastAPI** WebSocket at `/ws/logs` to tail logs.
- **Confirmed EMA Momentum Strategy (5-Minute Bars)**: Evaluates 5-minute EMA crossovers across a sector-tagged 16-symbol universe (`SPY`, `QQQ`, `IWM`, mega-cap leaders, sector ETFs, and defensive/inverse hedges `GLD`, `TLT`, `SH`) with a multi-filter entry gate:
  - **Broad-market regime gate (`SPY`)**: Opens equity longs only when `SPY` is above its slow EMA; on broad downtrends, automatically rotates into defensive/inverse hedges (`GLD`, `TLT`, `SH`) ranked by trend strength.
  - **Strength ranking & sector caps**: Ranks passing candidates by risk-adjusted momentum (`ema_spread / realized_vol`) and enforces max 6 positions / **max 2 per sector**.
  - **Trend-slope, RSI, & volume filters**: Requires slow EMA sloping upward, RSI `≤ 72`, and 3-bar smoothed volume `≥ 0.75×` 20-bar average.
- **Anti-Churn Execution Guards**: Uses **hysteresis** (holds existing bracketed positions through neutral consolidation and only actively exits on confirmed bearish reversals), a **15% rebalance drift deadband** (ignores minor volatility sizing jitters), and a **\$250 minimum order notional** so bracket orders aren't repeatedly canceled for tiny share tweaks.
- **ATR-Adaptive GTC Brackets, Partial Profit-Taking & Trailing Winners**: Every entry submits a GTC bracket order with take-profit (`3.5× ATR`, clamped to 3–10%) and stop-loss (`2.0× ATR`, clamped to 1.5–4.5%). At **`+0.8%`** unrealized profit, the stop upgrades to a **`0.6%` GTC trailing stop**; at **`+1.0%`**, the bot banks **50% partial profit** and trails the remaining **50%** with a `0.6%` GTC trailing stop.
- **Portfolio Risk & Profit Guardrails**:
  - **Daily profit lock (`+2.0%`)**: When intraday account equity reaches `DAILY_PROFIT_TARGET_PCT` (default `+2.0%`), winning positions tighten to a `0.3%` trailing stop and new entries pause until the next session.
  - **Daily loss circuit breaker (`-2.5%`)**: Automatically halts new entries if intraday drawdown exceeds `MAX_DAILY_LOSS_PCT` (default `-2.5%`).
  - **Position caps**: Max `16%` weight per symbol (`6 × 16% = 96%`), strict cash-only buy cap (5% cash buffer, no margin borrowing), max 6 concurrent positions, and max 2 positions per sector.
  - **Smart EOD protocol (3:53 PM ET)**: Cuts flat or losing positions before the close to limit overnight gap risk, while keeping winning positions overnight protected by GTC trailing stops.
- **Adaptive Parameters**: A multi-armed bandit stores per-arm stats and updates them from **realized** trade returns (fractional PnL) when exits fill. By default, live trading uses `epsilon = 0.0` (exploiting the best historical arm via `get_best_arm`). If you set `/bot/bandit_epsilon` above `0.0`, live trading switches to epsilon-greedy exploration (`choose_arm`).
- **Public Read-Only Demo + Admin Auth**: Set `API_AUTH_TOKEN` in production to keep the dashboard publicly viewable (equity, downsampled equity curve, trade history, risk status, live logs) while locking all mutating `POST` actions behind a bearer token and an inline **Admin Unlock** button in the Controls card. When unset locally, all controls are unlocked by default.
- **VIX Regimes (Sentinel) & AI Sentiment**: Live VIX is fetched via Yahoo Finance (cached 5 min). `SentinelShield` maps VIX to **SAFE** (VIX < 20), **SHIELD_ACTIVE** (20 ≤ VIX < 30), or **CRISIS** (VIX ≥ 30, blocks new entries). Independently, `size_position` scales target volatility down when **VIX > 25** (0.5×) or **> 35** (0.1×). Cached Gemini headline sentiment analysis blocks entries on extreme bearish news unless overridden to `SAFE`.
- **Backtesting Suite**: Walk-forward validation, blind out-of-sample testing, Monte Carlo robustness analysis, and flash crash stress testing.

## Setup

### Prerequisites

- Python 3.11
- Node.js 20+
- Alpaca account (paper or live)
- Google API key (for Gemini AI features)

### 1. Environment Variables

Copy the example and fill in your keys:

```bash
cp .env.example .env
```

Required variables:
- `ALPACA_API_KEY` - Your Alpaca API key
- `ALPACA_API_SECRET` - Your Alpaca secret key
- `ALPACA_PAPER` - `true` for paper trading, `false` for live
- `GOOGLE_API_KEY` - Google Gemini API key

### 2. Backend Setup

```bash
python -m venv .venv
# Linux/Mac:
source .venv/bin/activate
# Windows:
.venv\Scripts\Activate.ps1

pip install -r backend/requirements.txt
```

### 3. Frontend Setup

```bash
cd frontend
npm install
```

### 4. Database Migrations

Tables are auto-created on first startup. For subsequent schema changes:

```bash
cd backend
python -m alembic upgrade head
```

## Running

### Development (two terminals)

**Terminal 1 -- Backend:**
```bash
uvicorn backend.app:app --host 0.0.0.0 --port 8000
```

**Terminal 2 -- Frontend:**
```bash
cd frontend
npm run dev
```

Then open http://localhost:3000.

### Docker

```bash
docker compose up --build
```

This starts both the backend (port 8000) and frontend (port 3000).

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Health check |
| GET | `/account` | Account equity and buying power |
| POST | `/bot/run_once` | Trigger a single bot cycle (`{"dry_run": true/false}`) |
| POST | `/bot/backtest` | Start a background backtest |
| GET | `/bot/metrics` | Equity history, drawdown, run count |
| GET | `/bot/risk_status` | VIX, regime (SAFE / SHIELD_ACTIVE / CRISIS), override, trading blocked |
| POST | `/bot/risk_override` | Force SAFE/SHIELD_ACTIVE/CRISIS mode or clear override |
| POST | `/bot/bandit_epsilon` | Set live epsilon for bandit exploration (0.0 to 1.0) |
| GET | `/bot/bandit_stats` | All bandit arms sorted by avg reward |
| GET | `/bot/logs` | Recent decision logs |
| GET | `/bot/trade_history` | Recent filled trade history with run metadata |
| POST | `/bot/feedback` | Manual reward feedback for a decision |
| POST | `/bot/force_liquidate` | Cancel open orders and close all managed positions (admin) |
| POST | `/bot/reset_history` | Clear stored DB history and re-baseline live equity (admin) |
| WS | `/ws/logs` | Live log stream via WebSocket |
| POST | `/orders/market` | Place a manual market order (admin) |

## Scripts

All scripts are in `scripts/` and should be run from the repo root:

| Script | Purpose |
|--------|---------|
| `run_deep_training.py` | Multi-epoch parameter grid search with AI advisor refinement |
| `run_scalp_training.py` | Intraday 1-minute bar optimization |
| `run_walk_forward.py` | Train/test split validation (2 years train, 1 year test) |
| `run_blind_test.py` | Out-of-sample validation with locked parameters |
| `run_triple_blind.py` | 1000-day train + 90-day blind test |
| `run_stress_test.py` | Monte Carlo robustness analysis (1000 shuffled timelines) |
| `run_gauntlet.py` | Flash crash resilience + 4-stage walk-forward evolution |
| `run_agent.py` | Interactive AI agent with MCP tools |
| `run_advisor.py` | AI retrospective analysis of recent trades |
| `analyze_blind_results.py` | Statistical summary of blind test results |
| `check_positions.py` | Print current Alpaca positions |

## Testing

Run unit tests:

```bash
pytest tests/ -m "not integration" -v
```

Run integration tests (requires running server):

```bash
pytest tests/ -m integration -v
```

## Project Structure

```
AlpacaTrader/
├── backend/
│   ├── app.py              # FastAPI server, bot cycle, EOD scheduler
│   ├── config.py           # Traded symbols and default params
│   ├── db.py               # SQLAlchemy engine (SQLite WAL mode)
│   ├── models.py           # Decision, Order, DailyEquity, BanditState
│   ├── learning.py         # Epsilon-greedy multi-armed bandit
│   ├── market_data.py      # Alpaca bars, news, VIX, latest trades
│   ├── backtest.py         # Backtesting engine
│   ├── agency/             # LangGraph agent (sentinel, strategy, executor)
│   ├── services/           # Execution, streaming, metrics, logging, etc.
│   ├── strategy/           # Signal computation and risk/sizing
│   └── alembic/            # Database migrations
├── frontend/
│   ├── src/
│   │   ├── App.tsx         # Dashboard layout
│   │   ├── components/     # Header, EquityChart, BanditStats, LogStream, Controls
│   │   ├── hooks/          # useWebSocket
│   │   └── lib/            # API client
│   └── vite.config.ts      # Vite + Tailwind + proxy config
├── agent/                  # MCP client and LangGraph agent
├── mcp_server/             # FastMCP brain server + vendored Alpaca MCP
├── scripts/                # Training, testing, and debug scripts
├── tests/                  # Unit and integration tests
├── Dockerfile
├── docker-compose.yml
└── .github/workflows/ci.yml
```
