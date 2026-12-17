import numpy as np
import pandas as pd


def compute_rsi(closes: pd.DataFrame, window: int = 14) -> pd.DataFrame:
    """Computes Wilder-style exponential RSI (0..100) per symbol column."""
    delta = closes.diff()
    gains = delta.clip(lower=0.0)
    losses = -delta.clip(upper=0.0)
    avg_gain = gains.ewm(alpha=1.0 / window, min_periods=window, adjust=False).mean()
    avg_loss = losses.ewm(alpha=1.0 / window, min_periods=window, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    # Pure uptrend (avg_loss == 0, avg_gain > 0) -> RSI = 100; flat -> 50
    rsi = rsi.where(avg_loss != 0.0, np.where(avg_gain > 0.0, 100.0, 50.0))
    return rsi


def compute_signal(
    bars: pd.DataFrame,
    fast_window: int = 20,
    slow_window: int = 60,
    threshold: float = 0.0025,
    use_ema: bool = False,
    rsi_max: float | None = None,
    min_rel_volume: float | None = None,
    require_positive_slope: bool = False,
) -> pd.DataFrame:
    """
    Computes time-series momentum signals based on MA/EMA crossover with optional
    confirmation filters to reduce intraday whipsaw.

    Returns a MultiIndex (symbol, timestamp) DataFrame with:
      - ``signal``: 1.0 for confirmed long entry, 0.0 otherwise
      - ``trend``: +1.0 bullish, 0.0 neutral band, -1.0 bearish reversal (used for hysteresis)
    """
    bars = bars.sort_index()
    closes = bars["close"].unstack(level=0)

    if use_ema:
        fast_ma = closes.ewm(span=fast_window, min_periods=fast_window, adjust=False).mean()
        slow_ma = closes.ewm(span=slow_window, min_periods=slow_window, adjust=False).mean()
    else:
        fast_ma = closes.rolling(window=fast_window).mean()
        slow_ma = closes.rolling(window=slow_window).mean()

    diff_pct = (fast_ma - slow_ma) / slow_ma

    raw_trend = np.where(
        diff_pct > threshold,
        1.0,
        np.where(diff_pct < -threshold, -1.0, 0.0),
    )
    trend_df = pd.DataFrame(raw_trend, index=closes.index, columns=closes.columns)

    # Start with long-only signals from bullish trend
    long_mask = trend_df > 0

    # Optional filter 1: Slow MA must itself be sloping upward (avoid dead-cat bounces)
    if require_positive_slope:
        slope_ok = slow_ma > slow_ma.shift(3)
        long_mask = long_mask & slope_ok.fillna(False)

    # Optional filter 2: Avoid chasing overbought RSI extremes
    if rsi_max is not None:
        rsi_df = compute_rsi(closes, window=14)
        long_mask = long_mask & (rsi_df <= rsi_max).fillna(True)

    # Optional filter 3: Require healthy smoothed volume (3-bar avg vs 20-bar avg)
    # Smoothing over 3 bars avoids single-bar IEX volume noise during mid-day sessions.
    if min_rel_volume is not None and "volume" in bars.columns:
        volumes = bars["volume"].unstack(level=0)
        valid_vol = volumes.where(volumes > 0)
        recent_vol = valid_vol.rolling(window=3, min_periods=1).mean()
        avg_vol = valid_vol.rolling(window=20, min_periods=5).mean()
        rel_vol = (recent_vol / avg_vol.replace(0.0, np.nan)).ffill()
        long_mask = long_mask & (rel_vol >= min_rel_volume).fillna(True)

    sig_df = long_mask.astype(float)

    signals = sig_df.stack().to_frame("signal")
    trends = trend_df.stack().to_frame("trend")
    out = signals.join(trends)
    out = out.swaplevel(0, 1).sort_index()
    return out
