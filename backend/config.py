# backend/config.py
import os

# Core 16 ultra-liquid symbols (validated via 30-day 5m backtest ablation over a 46-stock set).
# Grouped by sector so the execution engine enforces max 2 positions per sector.
SYMBOL_SECTORS: dict[str, str] = {
    # Broad market indices
    "SPY": "index",
    "QQQ": "index",
    "IWM": "index",
    # Mega-cap tech
    "AAPL": "tech",
    "MSFT": "tech",
    "AMZN": "tech",
    "META": "tech",
    # Semiconductors
    "NVDA": "semis",
    "AMD": "semis",
    # Major sector ETFs
    "XLE": "energy",
    "XLF": "financials",
    "XLV": "healthcare",
    "XLI": "industrials",
    # Defensive & Inverse hedges (eligible even when SPY is in a downtrend)
    "GLD": "defensive",
    "TLT": "defensive",
    "SH": "defensive",
}

TRADED_SYMBOLS = list(SYMBOL_SECTORS.keys())

# Symbols allowed to open new long positions during broad-market (SPY) downtrends
DEFENSIVE_SYMBOLS = {sym for sym, sec in SYMBOL_SECTORS.items() if sec == "defensive"}

MAX_POSITIONS_PER_SECTOR = int(os.getenv("MAX_POSITIONS_PER_SECTOR", "2"))

# Strategy default parameters
DEFAULT_PARAMS = {
    "fast": 12,
    "slow": 36,
    "vol_target": 0.20,
}

# When True, the LangGraph agent gets access to MCP Brain tools
# (portfolio snapshot, risk status, bandit analysis, etc.) during its
# decision loop, enabling deeper introspection before trading.
AGENTIC_MODE = os.getenv("AGENTIC_MODE", "false").lower() == "true"
