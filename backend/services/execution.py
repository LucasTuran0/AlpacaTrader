from math import floor
from typing import Any, Dict, List


def calculate_orders(
    current_positions: List[Dict[str, Any]], 
    target_values: Dict[str, float], 
    current_prices: Dict[str, float],
    only_allow_symbols: list[str] = None,
    max_positions: int = 6,
    rebalance_band_pct: float = 0.0,
    min_notional: float = 0.0,
    preserve_symbols: set[str] | None = None,
) -> List[Dict[str, Any]]:
    """
    Generates orders to move from current positions to target values.
    Enforces a maximum number of concurrent managed positions, optional
    rebalance drift deadband, minimum order notional, and hysteresis hold set
    to prevent whipsaw churn.
    """
    new_buy_orders = []
    topup_buy_orders = []
    sell_orders = []
    full_exit_symbols = set()

    current_qtys = {p['symbol']: float(p['qty']) for p in current_positions}
    allowed_set = set(only_allow_symbols) if only_allow_symbols is not None else None
    preserve = preserve_symbols or set()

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
            }
            if side == "buy":
                if curr_qty > 0:
                    topup_buy_orders.append(order)
                else:
                    new_buy_orders.append(order)
            else:
                sell_orders.append(order)

    # Enforce position limit across managed positions only, accounting for full exits
    managed_held = sum(
        1
        for sym, q in current_qtys.items()
        if q > 0
        and (allowed_set is None or sym in allowed_set)
        and sym not in full_exit_symbols
    )
    available_slots = max(0, max_positions - managed_held)

    if len(new_buy_orders) > available_slots:
        new_buy_orders.sort(key=lambda o: o["_target_val"], reverse=True)
        new_buy_orders = new_buy_orders[:available_slots]

    buy_orders = topup_buy_orders + new_buy_orders

    # Strip internal sort key before returning
    for o in buy_orders:
        o.pop("_target_val", None)
    for o in sell_orders:
        o.pop("_target_val", None)

    return sell_orders + buy_orders
