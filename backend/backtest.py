import logging
from datetime import datetime, timedelta

import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

from backend.config import TRADED_SYMBOLS
from backend.db import SessionLocal
from backend.learning import EpsilonGreedyBandit
from backend.market_data import MarketDataProvider
from backend.models import BanditState, DailyEquity, Decision
from backend.strategy.risk import compute_volatility, size_position
from backend.strategy.ts_mom import compute_signal

# Load env from repo root .env
load_dotenv()

logger = logging.getLogger("PaperPilot")

def run_backtest(days_to_sim=200, start_date=None, end_date=None, reset_bandit=True, is_training=True, inject_arms=None, timeframe="1d", **kwargs):
    logger.info(f"--- Starting Backtest Session ({timeframe}) ---")
    
    db = SessionLocal()
    provider = MarketDataProvider()
    try:
        # Clear old training/backtest state for a clean run if requested
        if reset_bandit:
            db.query(BanditState).delete()
            db.query(DailyEquity).filter(DailyEquity.source == "backtest").delete()
            db.query(Decision).filter(Decision.run_id.like("sim_%")).delete()
            db.commit()

        bandit = EpsilonGreedyBandit(db)
        if inject_arms:
            bandit.set_arms(inject_arms)
        
        # 1. Setup Virtual Account
        equity = 100000.0
        symbols = TRADED_SYMBOLS
        
        # 2. Get Data
        if end_date is None:
            end_date = datetime.now()
        if start_date is None:
            start_date = end_date - timedelta(days=days_to_sim + 365)
        
        if timeframe == "1m":
            from alpaca.data.timeframe import TimeFrame
            logger.info(f"Fetching 1-Minute data from Alpaca for {symbols}...")
            # For 1m, Alpaca is better. We'll use provider.
            # Limit days_to_sim for 1m to avoid timeouts/overload
            if days_to_sim > 30:
                logger.warning("1m backtest limited to 30 days for stability.")
                days_to_sim = 30
            
            bars = provider.get_bars(symbols, lookback_days=days_to_sim, timeframe=TimeFrame.Minute)
            
            # For VIX (Regime), we still need yfinance (Daily)
            vix_raw = yf.download("^VIX", start=start_date, end=end_date, interval="1d", progress=False)
            vix_bars = vix_raw.rename(columns={'Close': 'close'})
        else:
            logger.info("Fetching Daily data from Yahoo Finance...")
            download_list = list(set(symbols + ["^VIX"]))
            raw_bars = yf.download(download_list, start=start_date, end=end_date, interval="1d", progress=False)
            
            if len(download_list) > 1:
                bars = raw_bars.stack(level=1).rename_axis(['timestamp', 'symbol']).swaplevel(0, 1).sort_index()
            else:
                bars = raw_bars.copy()
                bars['symbol'] = download_list[0]
                bars = bars.set_index('symbol', append=True).swaplevel(0, 1).sort_index()
                bars.index.names = ['symbol', 'timestamp']

            bars = bars.rename(columns={
                'Open': 'open', 'High': 'high', 'Low': 'low', 'Close': 'close', 'Volume': 'volume'
            })
            vix_bars = bars.xs("^VIX", level="symbol") if "^VIX" in bars.index.get_level_values("symbol").unique() else None
            bars = bars[bars.index.get_level_values("symbol") != "^VIX"]

        time_level = 'timestamp'
        # Crucial: Determine the tradable timeline AFTER removing VIX
        dates = bars.index.get_level_values(time_level).unique().sort_values()
        
        if timeframe == "1m":
            # For intraday, the provider already fetched Exactly the days_to_sim.
            # So we start from the beginning of the fetched data.
            sim_start_index = 0
        else:
            # For Daily, we might have fetched extra for vol lookbacks.
            sim_start_index = len(dates) - days_to_sim
        
        if sim_start_index < 0:
            logger.warning("Not enough data. Starting from earliest possible point.")
            sim_start_index = 0
            
        logger.info(f"Simulating from {dates[sim_start_index]} to {dates[-1]}")
        
        # 3. Simulation Loop
        for i in range(sim_start_index, len(dates) - 1):
            current_date = dates[i]
            next_date = dates[i+1]
            
            # Use data up to current_date
            current_data = bars.loc[bars.index.get_level_values(time_level) <= current_date]
            
            # STRESS TEST: Inject a 'Flash Crash' on a random bar (e.g. periodically)
            # This forces the bot to handle a sudden -3% drop.
            is_crash = False
            if kwargs.get('stress_test') and (i - sim_start_index) > 10 and (i % 200 == 0):
                is_crash = True
                logger.warning(f" FLASH CRASH SIMULATED at {current_date} ")
            
            # A. Bandit Choose
            if is_training:
                params_used = bandit.choose_arm()
            else:
                # Validation mode: Always exploit the best arm found during training
                params_used = bandit.get_best_arm()
            
            # B. Strategy & Signals
            signals = compute_signal(
                current_data, 
                fast_window=params_used['fast'], 
                slow_window=params_used['slow'],
                threshold=params_used.get('threshold', 0.0005)
            )
            
            # C. Risk Scaling
            current_vol = compute_volatility(current_data, timeframe=timeframe)
            
            # Extract VIX for regime detection.
            # Normalize to tz-naive date so tz-aware Alpaca 1m timestamps match yfinance daily VIX.
            vix_today = 20.0
            if vix_bars is not None and not vix_bars.empty:
                ts = pd.Timestamp(current_date)
                v_lookup = (ts.tz_localize(None) if ts.tzinfo is not None else ts).normalize()
                if v_lookup in vix_bars.index:
                    val = vix_bars.loc[v_lookup]["close"]
                    vix_today = float(val.iloc[0]) if hasattr(val, "iloc") else float(val)

            targets = size_position(
                signals, 
                current_vol, 
                account_value=equity, 
                vol_target=params_used['vol_target'],
                vix_value=vix_today
            )
            
            # D. Simulated PnL (T to T+1)
            daily_pnl = 0.0
            
            # Extract SL/TP from params or use defaults
            sl_pct = params_used.get('sl_pct', 0.02)
            tp_pct = params_used.get('tp_pct', 0.05)
            stop_triggered = False
            tp_triggered = False
            
            prices_t = bars.xs(current_date, level=time_level)
            prices_t1 = bars.xs(next_date, level=time_level)
            
            for symbol, target_usd in targets.items():
                if symbol in prices_t.index and symbol in prices_t1.index:
                    s_t = prices_t.loc[symbol]
                    s_t1 = prices_t1.loc[symbol]
                    
                    price_initial = s_t['close']
                    price_final = s_t1['close']
                    price_high = s_t1['high']
                    price_low = s_t1['low']
                    
                    if is_crash:
                        # Force a deep wick down to trigger SL
                        price_low = price_initial * 0.97
                        price_final = price_initial * 0.975 # Partial recovery
                    
                    # Size weighted impact
                    # We check if Low hit SL or High hit TP during the next bar
                    # (Note: This is a daily approximation. For 1-min bars, it's very accurate)
                    
                    # 1. Check Stop Loss
                    if (price_low - price_initial) / price_initial < -sl_pct:
                        daily_pnl += (target_usd / price_initial) * (price_initial * (1 - sl_pct) - price_initial)
                        stop_triggered = True
                    # 2. Check Take Profit
                    elif (price_high - price_initial) / price_initial > tp_pct:
                        daily_pnl += (target_usd / price_initial) * (price_initial * (1 + tp_pct) - price_initial)
                        tp_triggered = True
                    else:
                        daily_pnl += (target_usd / price_initial) * (price_final - price_initial)
            
            # E. Update Training State (use fractional return to match live bandit scale)
            prev_equity = equity
            equity += daily_pnl
            daily_return = (daily_pnl / prev_equity) if prev_equity > 0 else 0.0
            if is_training:
                bandit.update_arm(params_used, daily_return)
            
            # F. Persist to DB
            run_id = f"sim_{current_date.strftime('%Y%m%d')}"
            sig_dict = signals.groupby(level=0).last()['signal'].to_dict()
            
            # Generate Analysis Text
            reasons = []
            for symbol, target in targets.items():
                sig = sig_dict.get(symbol, 0)
                if sig > 0:
                    reasons.append(f"LONG {symbol} (Momentum Positive)")
                elif sig < 0:
                    reasons.append(f"SHORT {symbol} (Momentum Negative)")
                else:
                    reasons.append(f"FLAT {symbol} (No Trend)")
            
            analysis_text = f"Strategy: TS_MOM | Params: {params_used['fast']}/{params_used['slow']} | VolTarget: {params_used['vol_target']} | Rational: " + "; ".join(reasons)
            if stop_triggered:
                analysis_text += " |  STOP LOSS TRIGGERED"
            if tp_triggered:
                analysis_text += " |  TAKE PROFIT TRIGGERED"

            decision = Decision(
                run_id=run_id,
                timestamp=pd.to_datetime(current_date).to_pydatetime(),
                params_used=params_used,
                signals=sig_dict,
                targets=targets,
                reasoning=analysis_text,
                reward=daily_return
            )
            db.add(decision)
            
            eq_record = DailyEquity(
                date=pd.to_datetime(current_date).to_pydatetime(),
                equity=equity,
                drawdown_pct=0.0,
                source="backtest"
            )
            db.add(eq_record)
            
            if (i - sim_start_index) % 10 == 0:
                year_indicator = current_date.year
                logger.info(f" [{year_indicator}] Progress: {current_date.date()} | Equity: ${equity:,.0f} | Last PnL: ${daily_pnl:,.2f}")
                # Commit every 10 steps so the Dashboard shows live progress!
                db.commit()
                
        db.commit()
        logger.info(" Deep Training Complete. 5 years of history processed.")
        
    except Exception as e:
        logger.error(f" Backtest Failed: {e}")
        import traceback
        logger.error(traceback.format_exc())
    finally:
        db.close()


def run_5m_strategy_backtest(
    bars: pd.DataFrame | None = None,
    symbols: list[str] | None = None,
    lookback_days: int = 30,
    initial_equity: float = 100_000.0,
    fast_window: int = 12,
    slow_window: int = 36,
    vol_target: float = 0.20,
    threshold: float = 0.0025,
    max_positions: int = 6,
    max_per_sector: int | None = 2,
    max_position_weight: float = 0.25,
    use_spy_regime: bool = True,
    use_smart_eod: bool = True,
    use_partial_tp: bool = True,
    use_trailing_stops: bool = True,
    daily_profit_target: float = 0.01,
    daily_loss_limit: float = 0.025,
    open_minute_et: tuple[int, int] = (9, 40),
    slippage_bps: float = 5.0,
) -> dict:
    """
    Fast, realistic 5-minute bar backtester mirroring the live trading engine:
    EMA + RSI + slope + 3-bar volume filters, optional SPY regime gate,
    strength ranking + sector caps, ATR-adaptive brackets, 50% partial profit
    taking at +1%, GTC trailing stops, smart EOD (cut losers / keep winners),
    daily profit lock & loss breaker, and per-fill slippage.
    """
    import numpy as np
    import pytz
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    from backend.config import DEFENSIVE_SYMBOLS, SYMBOL_SECTORS
    from backend.services.execution import select_top_candidates
    from backend.strategy.risk import compute_bracket_levels

    active_symbols = list(symbols) if symbols is not None else list(TRADED_SYMBOLS)
    if bars is None:
        provider = MarketDataProvider()
        bars = provider.get_bars(
            active_symbols,
            lookback_days=lookback_days,
            timeframe=TimeFrame(5, TimeFrameUnit.Minute),
        )

    bars = bars.sort_index()
    # Restrict to requested symbols (keeping SPY if needed for regime check)
    fetch_syms = set(active_symbols) | ({"SPY"} if use_spy_regime else set())
    bars = bars[bars.index.get_level_values(0).isin(fetch_syms)]

    # Vectorized precomputation of signals, volatility, and ATR across all 5m bars
    signals_df = compute_signal(
        bars,
        fast_window=fast_window,
        slow_window=slow_window,
        threshold=threshold,
        use_ema=True,
        rsi_max=72.0,
        min_rel_volume=0.75,
        require_positive_slope=True,
        market_regime_symbol="SPY" if use_spy_regime else None,
        defensive_symbols=DEFENSIVE_SYMBOLS,
    )
    vol_df = compute_volatility(bars, window=20, timeframe="5m")

    high_u = bars["high"].unstack(level=0)
    low_u = bars["low"].unstack(level=0)
    close_u = bars["close"].unstack(level=0)
    prev_close = close_u.shift(1)
    tr = (high_u - low_u).combine((high_u - prev_close).abs(), np.fmax).combine(
        (low_u - prev_close).abs(), np.fmax
    )
    atr_u = tr.ewm(alpha=1.0 / 14.0, min_periods=5, adjust=False).mean()

    sig_u = signals_df["signal"].unstack(level=0).fillna(0.0)
    trend_u = signals_df["trend"].unstack(level=0).fillna(0.0)
    strength_u = signals_df["strength"].unstack(level=0).fillna(0.0)
    vol_u = vol_df["volatility"].unstack(level=0)

    ny_tz = pytz.timezone("America/New_York")
    slip = slippage_bps / 10_000.0
    tradable_set = set(active_symbols)

    cash = initial_equity
    positions: dict[str, dict] = {}
    trade_pnls: list[float] = []
    by_symbol_pnl: dict[str, float] = {}
    equity_curve: list[float] = []
    daily_returns: list[float] = []

    current_day = None
    day_start_equity = initial_equity
    day_locked = False
    eod_done_for_day = False

    def _mark_equity(ts_row_close: pd.Series) -> float:
        pos_val = 0.0
        for sym, pos in positions.items():
            px = ts_row_close.get(sym)
            val = float(px) if (px is not None and pd.notna(px) and px > 0) else pos["last_price"]
            pos_val += pos["qty"] * val
        return cash + pos_val

    def _close_position(sym: str, exec_price: float, qty_to_sell: int | None = None):
        nonlocal cash
        pos = positions.get(sym)
        if not pos:
            return
        sell_qty = pos["qty"] if qty_to_sell is None else min(qty_to_sell, pos["qty"])
        if sell_qty <= 0:
            return
        fill = exec_price * (1.0 - slip)
        pnl = (fill - pos["entry_price"]) * sell_qty
        cash += fill * sell_qty
        trade_pnls.append(pnl)
        by_symbol_pnl[sym] = by_symbol_pnl.get(sym, 0.0) + pnl
        pos["qty"] -= sell_qty
        if pos["qty"] <= 0:
            del positions[sym]

    timestamps = close_u.index
    for ts in timestamps:
        ts_ny = ts.tz_convert(ny_tz) if ts.tzinfo is not None else ny_tz.localize(ts)
        hm = (ts_ny.hour, ts_ny.minute)
        if ts_ny.weekday() >= 5 or hm < (9, 30) or hm >= (16, 0):
            continue

        row_close = close_u.loc[ts]
        row_high = high_u.loc[ts]
        row_low = low_u.loc[ts]

        # Track last valid prices
        for sym, pos in positions.items():
            px = row_close.get(sym)
            if pd.notna(px) and px > 0:
                pos["last_price"] = float(px)

        # Roll day boundary
        if current_day != ts_ny.date():
            if current_day is not None and day_start_equity > 0:
                prev_eq = _mark_equity(row_close)
                daily_returns.append((prev_eq - day_start_equity) / day_start_equity)
            current_day = ts_ny.date()
            day_start_equity = _mark_equity(row_close)
            day_locked = False
            eod_done_for_day = False

        # 1. Process stop-loss, trailing-stop, and take-profit hits on this bar
        for sym in list(positions.keys()):
            pos = positions[sym]
            lo = row_low.get(sym)
            hi = row_high.get(sym)
            cl = row_close.get(sym)
            if pd.isna(lo) or pd.isna(hi) or pd.isna(cl):
                continue
            lo_f, hi_f, cl_f = float(lo), float(hi), float(cl)

            # Check stop hit first (conservative ordering)
            if pos["stop"] is not None and lo_f <= pos["stop"]:
                _close_position(sym, pos["stop"])
                continue
            # Check take-profit hit (only if not switched to pure trailing mode)
            if pos["tp"] is not None and hi_f >= pos["tp"]:
                _close_position(sym, pos["tp"])
                continue

            # Update trailing stop high-water mark
            if pos["trail_pct"] is not None:
                if hi_f > pos["hwm"]:
                    pos["hwm"] = hi_f
                pos["stop"] = max(pos["stop"] or 0.0, pos["hwm"] * (1.0 - pos["trail_pct"] / 100.0))

            # Partial profit taking (+1.0%) & trailing ratchet (+0.8%)
            plpc = (cl_f - pos["entry_price"]) / pos["entry_price"]
            if use_partial_tp and not pos["partial_taken"] and plpc >= 0.01 and pos["qty"] >= 2:
                sell_qty = pos["qty"] // 2
                _close_position(sym, cl_f, qty_to_sell=sell_qty)
                if sym in positions:
                    positions[sym]["partial_taken"] = True
                    positions[sym]["tp"] = None
                    positions[sym]["trail_pct"] = 0.6
                    positions[sym]["hwm"] = max(positions[sym]["hwm"], hi_f)
                    positions[sym]["stop"] = positions[sym]["hwm"] * (1.0 - 0.006)
            elif use_trailing_stops and pos["trail_pct"] is None and plpc >= 0.008:
                pos["tp"] = None
                pos["trail_pct"] = 0.6
                pos["hwm"] = max(pos["hwm"], hi_f)
                pos["stop"] = pos["hwm"] * (1.0 - 0.006)

        equity = _mark_equity(row_close)
        equity_curve.append(equity)

        # 2. Smart EOD vs Blind EOD at 15:50+ ET
        if hm >= (15, 50) and not eod_done_for_day:
            eod_done_for_day = True
            for sym in list(positions.keys()):
                pos = positions[sym]
                px = float(row_close.get(sym, pos["last_price"]))
                if pd.isna(px) or px <= 0:
                    px = pos["last_price"]
                plpc = (px - pos["entry_price"]) / pos["entry_price"]
                if use_smart_eod and plpc > 0:
                    # Keep winner overnight protected by 0.6% trailing stop
                    pos["tp"] = None
                    pos["trail_pct"] = min(pos["trail_pct"] or 0.6, 0.6)
                    pos["hwm"] = max(pos["hwm"], px)
                    pos["stop"] = max(pos["stop"] or 0.0, pos["hwm"] * (1.0 - pos["trail_pct"] / 100.0))
                else:
                    _close_position(sym, px)
            continue

        # 3. Daily profit lock (+1%) and loss circuit breaker (-2.5%)
        day_chg = (equity - day_start_equity) / day_start_equity if day_start_equity > 0 else 0.0
        if not day_locked and day_chg <= -daily_loss_limit:
            day_locked = True
        elif not day_locked and daily_profit_target > 0 and day_chg >= daily_profit_target:
            day_locked = True
            for sym, pos in positions.items():
                px = float(row_close.get(sym, pos["last_price"]))
                if pd.notna(px) and px > pos["entry_price"]:
                    pos["tp"] = None
                    pos["trail_pct"] = 0.3
                    pos["hwm"] = max(pos["hwm"], px)
                    pos["stop"] = max(pos["stop"] or 0.0, pos["hwm"] * (1.0 - 0.003))

        if day_locked or hm < open_minute_et or hm >= (15, 40):
            continue

        # 4. Confirmed bearish reversals exit non-trailing positions
        row_sig = sig_u.loc[ts]
        row_trend = trend_u.loc[ts]
        row_strength = strength_u.loc[ts]
        row_vol = vol_u.loc[ts] if ts in vol_u.index else pd.Series(dtype=float)
        row_atr = atr_u.loc[ts]

        for sym in list(positions.keys()):
            pos = positions[sym]
            if pos["trail_pct"] is not None:
                continue  # Trailing winner managed by trailing stop
            if float(row_trend.get(sym, 0.0)) < 0.0:
                px = float(row_close.get(sym, pos["last_price"]))
                if pd.notna(px) and px > 0:
                    _close_position(sym, px)

        # 5. Select top-ranked new entries (respecting max_positions & max_per_sector)
        scores: dict[str, float] = {}
        for sym in tradable_set:
            if sym not in row_sig.index or sym not in row_vol.index:
                continue
            s_val = float(row_sig.get(sym, 0.0))
            st_val = float(row_strength.get(sym, 0.0))
            v_val = float(row_vol.get(sym, 0.0))
            if s_val > 0 and st_val > 0 and v_val > 0 and not np.isnan(v_val):
                scores[sym] = st_val / v_val

        if not scores:
            continue

        selected = select_top_candidates(
            set(positions.keys()),
            scores,
            symbol_sectors=SYMBOL_SECTORS if max_per_sector is not None else None,
            max_positions=max_positions,
            max_per_sector=max_per_sector,
        )
        new_syms = [s for s in selected if s not in positions]
        if not new_syms:
            continue

        # Volatility-targeted weights across selected symbols
        raw_w = {}
        for sym in selected:
            v_val = float(row_vol.get(sym, 0.0)) if sym in row_vol.index else 0.0
            if v_val > 0 and not np.isnan(v_val):
                raw_w[sym] = min(vol_target / v_val, max_position_weight)
        gross = sum(raw_w.values())
        norm = min(1.0, 0.95 / gross) if gross > 0 else 1.0

        for sym in new_syms:
            px = row_close.get(sym)
            if pd.isna(px) or px <= 0 or sym not in raw_w:
                continue
            px_f = float(px)
            target_usd = min(equity * raw_w[sym] * norm, cash * 0.98)
            if target_usd < 250.0:
                continue
            fill = px_f * (1.0 + slip)
            qty = int(target_usd // fill)
            if qty <= 0 or qty * fill > cash:
                continue
            atr_val = row_atr.get(sym)
            sl, tp = compute_bracket_levels(
                fill,
                atr=float(atr_val) if pd.notna(atr_val) else None,
            )
            cash -= qty * fill
            positions[sym] = {
                "qty": qty,
                "entry_price": fill,
                "last_price": fill,
                "stop": sl,
                "tp": tp,
                "trail_pct": None,
                "hwm": fill,
                "partial_taken": False,
            }

    # Final mark-to-market equity
    final_equity = equity_curve[-1] if equity_curve else initial_equity
    eq_arr = np.array(equity_curve) if equity_curve else np.array([initial_equity])
    peaks = np.maximum.accumulate(eq_arr)
    max_dd = float(np.max((peaks - eq_arr) / np.where(peaks > 0, peaks, 1.0)) * 100.0)

    wins = [p for p in trade_pnls if p > 0]
    losses = [p for p in trade_pnls if p <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)

    sharpe = 0.0
    if len(daily_returns) >= 2:
        dr = np.array(daily_returns)
        std = float(np.std(dr, ddof=1))
        if std > 0:
            sharpe = float((np.mean(dr) / std) * np.sqrt(252))

    defensive_pnl = {k: round(v, 2) for k, v in by_symbol_pnl.items() if k in DEFENSIVE_SYMBOLS}
    return {
        "initial_equity": initial_equity,
        "final_equity": round(final_equity, 2),
        "total_return_pct": round((final_equity - initial_equity) / initial_equity * 100.0, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "sharpe_ratio": round(sharpe, 2),
        "total_exits": len(trade_pnls),
        "win_rate_pct": round((len(wins) / len(trade_pnls) * 100.0) if trade_pnls else 0.0, 1),
        "profit_factor": round(profit_factor, 2) if profit_factor != float("inf") else 999.0,
        "defensive_pnl": defensive_pnl,
        "top_winners": sorted(by_symbol_pnl.items(), key=lambda kv: kv[1], reverse=True)[:5],
        "top_losers": sorted(by_symbol_pnl.items(), key=lambda kv: kv[1])[:5],
    }


if __name__ == "__main__":
    # Setup console logging for standalone run
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    # 5 years = ~1260 trading days
    run_backtest(days_to_sim=1260)
