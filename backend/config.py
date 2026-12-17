# backend/config.py
import os

# Diversified liquid momentum universe: broad indices + mega-cap leaders + sectors + hedges
TRADED_SYMBOLS = [
    # Broad indices
    "SPY", "QQQ", "IWM",
    # Mega-cap leaders
    "NVDA", "AAPL", "MSFT", "AMZN", "META", "AMD",
    # Uncorrelated sectors (energy, financials, healthcare, industrials)
    "XLE", "XLF", "XLV", "XLI",
    # Risk-off hedges (trend up when equities pull back)
    "GLD", "TLT",
]

# Strategy default parameters (Pivoting to Aggressive)
DEFAULT_PARAMS = {
    "fast": 10,
    "slow": 30,
    "vol_target": 0.25  # Increased from 0.10 for higher daily range
}

# When True, the LangGraph agent gets access to MCP Brain tools
# (portfolio snapshot, risk status, bandit analysis, etc.) during its
# decision loop, enabling deeper introspection before trading.
AGENTIC_MODE = os.getenv("AGENTIC_MODE", "false").lower() == "true"
