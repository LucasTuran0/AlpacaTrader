import numpy as np
import pandas as pd

from backend.strategy.risk import compute_volatility
from backend.strategy.ts_mom import compute_signal


def _make_bars(prices_by_symbol: dict, freq="1min") -> pd.DataFrame:
    """Helper: builds a MultiIndex (symbol, timestamp) DataFrame from a dict of price lists."""
    rows = []
    for symbol, prices in prices_by_symbol.items():
        for i, p in enumerate(prices):
            rows.append({
                "symbol": symbol,
                "timestamp": pd.Timestamp("2025-01-01") + pd.Timedelta(minutes=i),
                "open": p, "high": p * 1.001, "low": p * 0.999, "close": p, "volume": 100,
            })
    df = pd.DataFrame(rows).set_index(["symbol", "timestamp"]).sort_index()
    return df


class TestComputeSignal:
    def test_strong_uptrend_produces_long_signal(self):
        prices = list(range(100, 200))
        bars = _make_bars({"AAPL": prices})
        signals = compute_signal(bars, fast_window=5, slow_window=20, threshold=0.0)
        last_sig = signals.xs("AAPL", level=0)["signal"].iloc[-1]
        assert last_sig == 1.0

    def test_flat_market_produces_zero_signal(self):
        prices = [100.0] * 100
        bars = _make_bars({"AAPL": prices})
        signals = compute_signal(bars, fast_window=5, slow_window=20, threshold=0.001)
        last_sig = signals.xs("AAPL", level=0)["signal"].iloc[-1]
        assert last_sig == 0.0

    def test_multiple_symbols_independent(self):
        bars = _make_bars({
            "AAPL": list(range(100, 200)),
            "TSLA": [100.0] * 100,
        })
        signals = compute_signal(bars, fast_window=5, slow_window=20, threshold=0.0)
        assert signals.xs("AAPL", level=0)["signal"].iloc[-1] == 1.0
        assert signals.xs("TSLA", level=0)["signal"].iloc[-1] == 0.0

    def test_rsi_overbought_filter_blocks_parabolic_run(self):
        # Monotonically rising prices push RSI -> 100, which should be filtered out when rsi_max=72
        prices = list(range(100, 200))
        bars = _make_bars({"AAPL": prices})
        signals = compute_signal(bars, fast_window=5, slow_window=20, threshold=0.0, use_ema=True, rsi_max=72.0)
        assert signals.xs("AAPL", level=0)["signal"].iloc[-1] == 0.0
        assert signals.xs("AAPL", level=0)["trend"].iloc[-1] == 1.0

    def test_positive_slope_filter_rejects_dead_cat_bounce(self):
        # Sharp downtrend followed by tiny bounce: slow EMA still falling
        prices = [200.0 - i * 1.5 for i in range(60)] + [112.0, 114.0, 116.0, 118.0, 120.0]
        bars = _make_bars({"AAPL": prices})
        signals = compute_signal(
            bars, fast_window=3, slow_window=20, threshold=0.0, use_ema=True, require_positive_slope=True
        )
        assert signals.xs("AAPL", level=0)["signal"].iloc[-1] == 0.0

    def test_relative_volume_filter_blocks_low_volume_breakout(self):
        prices = [100.0] * 30 + [100.0 + i * 0.5 for i in range(1, 31)]
        bars = _make_bars({"AAPL": prices})
        # Collapse the last 3 bars' volume well below the 20-bar average
        vol_col = bars.columns.get_loc("volume")
        bars.iloc[-3:, vol_col] = 10
        signals = compute_signal(
            bars, fast_window=5, slow_window=20, threshold=0.001, use_ema=True, min_rel_volume=0.75
        )
        assert signals.xs("AAPL", level=0)["signal"].iloc[-1] == 0.0

    def test_spy_regime_gate_blocks_equities_but_allows_defensive_hedges(self):
        # SPY steadily falling (bearish regime), while NVDA and SH are both rising
        bars = _make_bars({
            "SPY": [500.0 - i * 0.5 for i in range(60)],
            "NVDA": [100.0 + i * 0.5 for i in range(60)],
            "SH": [15.0 + i * 0.08 for i in range(60)],
        })
        signals = compute_signal(
            bars,
            fast_window=5,
            slow_window=20,
            threshold=0.001,
            use_ema=True,
            market_regime_symbol="SPY",
            defensive_symbols={"GLD", "TLT", "SH"},
        )
        assert signals.xs("NVDA", level=0)["signal"].iloc[-1] == 0.0
        assert signals.xs("SH", level=0)["signal"].iloc[-1] == 1.0


class TestComputeVolatility:
    def test_constant_prices_zero_vol(self):
        prices = [100.0] * 50
        bars = _make_bars({"SPY": prices})
        vol = compute_volatility(bars, window=10, timeframe="1d")
        last_vol = vol.xs("SPY", level=0)["volatility"].iloc[-1]
        assert last_vol == 0.0 or np.isnan(last_vol)

    def test_volatile_prices_nonzero(self):
        np.random.seed(42)
        prices = 100 + np.cumsum(np.random.randn(100) * 2)
        bars = _make_bars({"SPY": prices.tolist()})
        vol = compute_volatility(bars, window=10, timeframe="1d")
        last_vol = vol.xs("SPY", level=0)["volatility"].dropna().iloc[-1]
        assert last_vol > 0
