from math import floor
from typing import Any, Dict, List


def select_top_candidates(
    held_symbols: set[str],
    scores: dict[str, float],
    symbol_sectors: dict[str, str] | None = None,
    max_positions: int = 6,
    max_per_sector: int | None = None,
) -> set[str]:
    """
    Selects the active target universe (currently held symbols + highest-ranked new candidates
    respecting max_positions and max_per_sector) BEFORE volatility sizing so capital isn't
    diluted across dozens of weaker signals in a wide universe.
    """
    selected = set(held_symbols)
    sector_counts: dict[str, int] = {}
    if symbol_sectors and max_per_sector is not None:
        for sym in held_symbols:
            sec = symbol_sectors.get(sym, "other")
            sector_counts[sec] = sector_counts.get(sec, 0) + 1

    ranked = sorted(
        ((sym, sc) for sym, sc in scores.items() if sc > 0 and sym not in selected),
        key=lambda kv: kv[1],
        reverse=True,
    )
    for sym, _ in ranked:
        if len(selected) >= max_positions:
            break
        if symbol_sectors and max_per_sector is not None:
            sec = symbol_sectors.get(sym, "other")
            if sector_counts.get(sec, 0) >= max_per_sector:
                continue
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
        selected.add(sym)
    return selected


def calculate_orders(
    current_positions: List[Dict[str, Any]], 
    target_values: Dict[str, float], 
    current_prices: Dict[str, float],
    only_allow_symbols: list[str] = None,
    max_positions: int = 6,
    rebalance_band_pct: float = 0.0,
    min_notional: float = 0.0,
    preserve_symbols: set[str] | None = None,
    symbol_scores: dict[str, float] | None = None,
    symbol_sectors: dict[str, str] | None = None,
    max_per_sector: int | None = None,
    no_topup_symbols: set[str] | None = None,
    available_cash: float | None = None,
) -> List[Dict[str, Any]]:
    """
    Generates orders to move from current positions to target values.
    Enforces a maximum number of concurrent managed positions, optional
    cross-sectional strength ranking, per-sector diversification caps,
    rebalance drift deadband, minimum order notional, hysteresis hold set,
    no-topup protection for trailing/scaled-out winners, and a hard cash cap
    to prevent unintended margin usage.
    """
    new_buy_orders = []
    topup_buy_orders = []
    sell_orders = []
    full_exit_symbols = set()

    current_qtys = {p['symbol']: float(p['qty']) for p in current_positions}
    allowed_set = set(only_allow_symbols) if only_allow_symbols is not None else None
    preserve = preserve_symbols or set()
    no_topup = no_topup_symbols or set()
    scores = symbol_scores or {}

    all_symbols = set(current_qtys.keys()) | set(target_values.keys())
    if allowed_set is not None:
        all_symbols = [s for s in all_symbols if s in allowed_set]

    for symbol in all_symbols:
        target_val = target_values.get(symbol, 0.0)
        curr_qty = current_qtys.get(symbol, 0.0)
        price = current_prices.get(symbol)

        if not price or price <= 0:
            continue

        # Hysteresis: if already holding this symbol and its trend is neutral (not bearish),
        # keep the existing position and let its bracket TP/SL manage the exit.
        if curr_qty > 0 and symbol in preserve and target_val == 0.0:
            continue

        # Rebalance deadband: when already holding and still bullish, ignore minor
        # sizing jitters so we don't cancel bracket orders for small share tweaks.
        if curr_qty > 0 and target_val > 0.0 and rebalance_band_pct > 0.0:
            curr_val = curr_qty * price
            drift_pct = abs(target_val - curr_val) / max(curr_val, 1e-9)
            if drift_pct < rebalance_band_pct:
                continue

        target_qty = floor(target_val / price)
        diff_qty = target_qty - curr_qty

        if diff_qty == 0:
            continue

        side = "buy" if diff_qty > 0 else "sell"

        # Never top up or re-buy shares on a winner that already took partial profit
        # or is actively protected by a trailing stop.
        if side == "buy" and curr_qty > 0 and symbol in no_topup:
            continue

        is_full_exit = side == "sell" and target_qty == 0 and curr_qty > 0
        if is_full_exit:
            full_exit_symbols.add(symbol)
            abs_qty = curr_qty if curr_qty != int(curr_qty) else int(curr_qty)
        else:
            abs_qty = int(abs(diff_qty))

        # Skip tiny nuisance orders (always allow full exits)
        if not is_full_exit and min_notional > 0.0 and (abs_qty * price) < min_notional:
            continue

        if abs_qty > 0:
            order = {
                "symbol": symbol,
                "qty": abs_qty,
                "side": side,
                "type": "market",
                "time_in_force": "day",
                "_target_val": abs(target_val),
                "_score": scores.get(symbol, abs(target_val)),
            }
            if side == "buy":
                if curr_qty > 0:
                    topup_buy_orders.append(order)
                else:
                    new_buy_orders.append(order)
            else:
                sell_orders.append(order)

    # Enforce position limit & sector cap across managed positions, accounting for full exits
    held_managed_symbols = [
        sym
        for sym, q in current_qtys.items()
        if q > 0
        and (allowed_set is None or sym in allowed_set)
        and sym not in full_exit_symbols
    ]
    available_slots = max(0, max_positions - len(held_managed_symbols))

    # Rank candidate new buys by risk-adjusted strength score (or target value if no scores)
    new_buy_orders.sort(key=lambda o: (o["_score"], o["_target_val"]), reverse=True)

    sector_counts: dict[str, int] = {}
    if symbol_sectors and max_per_sector is not None:
        for sym in held_managed_symbols:
            sec = symbol_sectors.get(sym, "other")
            sector_counts[sec] = sector_counts.get(sec, 0) + 1

    selected_new_buys = []
    for o in new_buy_orders:
        if len(selected_new_buys) >= available_slots:
            break
        if symbol_sectors and max_per_sector is not None:
            sec = symbol_sectors.get(o["symbol"], "other")
            if sector_counts.get(sec, 0) >= max_per_sector:
                continue
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
        selected_new_buys.append(o)

    buy_orders = topup_buy_orders + selected_new_buys

    # Enforce hard cash-only cap (prevent drifting onto negative-cash margin)
    if available_cash is not None:
        sell_proceeds = sum(
            o["qty"] * current_prices.get(o["symbol"], 0.0) for o in sell_orders
        )
        remaining_cash = max(0.0, available_cash + sell_proceeds)
        funded_buys = []
        for o in buy_orders:
            px = current_prices.get(o["symbol"], 0.0)
            if px <= 0 or remaining_cash <= 0:
                continue
            max_affordable = floor(remaining_cash / px)
            qty = min(int(o["qty"]), max_affordable)
            if qty <= 0:
                continue
            if min_notional > 0.0 and (qty * px) < min_notional:
                continue
            o["qty"] = qty
            remaining_cash -= qty * px
            funded_buys.append(o)
        buy_orders = funded_buys

    # Strip internal sort keys before returning
    for o in buy_orders:
        o.pop("_target_val", None)
        o.pop("_score", None)
    for o in sell_orders:
        o.pop("_target_val", None)
        o.pop("_score", None)

    return sell_orders + buy_orders
