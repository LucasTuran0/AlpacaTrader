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
    market_regime_symbol: str | None = None,
    defensive_symbols: set[str] | None = None,
) -> pd.DataFrame:
    """
    Computes time-series momentum signals based on MA/EMA crossover with optional
    confirmation filters and broad-market regime gating to reduce intraday whipsaw.

    Returns a MultiIndex (symbol, timestamp) DataFrame with:
      - ``signal``: 1.0 for confirmed long entry, 0.0 otherwise
      - ``trend``: +1.0 bullish, 0.0 neutral band, -1.0 bearish reversal (used for hysteresis)
      - ``strength``: positive EMA spread (diff_pct) for confirmed longs, 0.0 otherwise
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

    # Optional filter 4: Broad-market regime gate (e.g., SPY above slow MA).
    # When the broad market is trending down, block equity longs and only allow
    # defensive/inverse hedges (GLD, TLT, SH) to open new positions.
    if market_regime_symbol and market_regime_symbol in closes.columns:
        defensive = defensive_symbols or set()
        market_bullish = (closes[market_regime_symbol] >= slow_ma[market_regime_symbol]).fillna(True)
        for col in long_mask.columns:
            if col not in defensive:
                long_mask[col] = long_mask[col] & market_bullish

    sig_df = long_mask.astype(float)
    strength_df = diff_pct.where(long_mask, 0.0).clip(lower=0.0).fillna(0.0)

    signals = sig_df.stack().to_frame("signal")
    trends = trend_df.stack().to_frame("trend")
    strengths = strength_df.stack().to_frame("strength")
    out = signals.join(trends).join(strengths)
    out = out.swaplevel(0, 1).sort_index()
    return out


def compute_strength_scores(signals: pd.DataFrame, volatility: pd.DataFrame) -> dict[str, float]:
    """
    Computes latest risk-adjusted momentum score (ema_spread / realized_vol) per symbol
    for cross-sectional ranking across a wide universe.
    """
    if "strength" not in signals.columns:
        return {}
    df = signals.join(volatility, how="inner")
    if df.empty:
        return {}
    latest = df.groupby(level=0).last()
    scores: dict[str, float] = {}
    for sym, row in latest.iterrows():
        sig = float(row.get("signal", 0.0))
        strength = float(row.get("strength", 0.0))
        vol = float(row.get("volatility", 0.0))
        if sig > 0 and strength > 0 and vol > 0 and not np.isnan(vol):
            scores[sym] = strength / vol
        else:
            scores[sym] = 0.0
    return scores
