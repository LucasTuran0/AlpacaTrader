from backend.services.execution import calculate_orders, select_top_candidates


class TestCalculateOrders:
    def test_buy_when_no_position(self):
        positions = []
        targets = {"AAPL": 10000.0}
        prices = {"AAPL": 200.0}
        orders = calculate_orders(positions, targets, prices)
        assert len(orders) == 1
        assert orders[0]["side"] == "buy"
        assert orders[0]["qty"] == 50  # 10000 / 200

    def test_sell_when_over_target(self):
        positions = [{"symbol": "AAPL", "qty": 100.0}]
        targets = {"AAPL": 0.0}
        prices = {"AAPL": 200.0}
        orders = calculate_orders(positions, targets, prices)
        assert len(orders) == 1
        assert orders[0]["side"] == "sell"
        assert orders[0]["qty"] == 100

    def test_no_order_when_at_target(self):
        positions = [{"symbol": "AAPL", "qty": 50.0}]
        targets = {"AAPL": 10000.0}
        prices = {"AAPL": 200.0}
        orders = calculate_orders(positions, targets, prices)
        assert len(orders) == 0

    def test_whitelist_filtering(self):
        positions = []
        targets = {"AAPL": 10000.0, "GOOG": 5000.0}
        prices = {"AAPL": 200.0, "GOOG": 100.0}
        orders = calculate_orders(positions, targets, prices, only_allow_symbols=["AAPL"])
        symbols = [o["symbol"] for o in orders]
        assert "GOOG" not in symbols
        assert "AAPL" in symbols

    def test_position_limit_enforced(self):
        positions = [
            {"symbol": "AAPL", "qty": 10.0},
            {"symbol": "MSFT", "qty": 10.0},
        ]
        targets = {
            "GOOG": 5000.0,
            "TSLA": 3000.0,
            "AMZN": 8000.0,
        }
        prices = {"GOOG": 100.0, "TSLA": 100.0, "AMZN": 100.0}
        orders = calculate_orders(positions, targets, prices, max_positions=3)
        buy_orders = [o for o in orders if o["side"] == "buy"]
        # 2 existing + max 1 new = 3 total positions
        assert len(buy_orders) <= 1

    def test_sells_always_allowed_despite_limit(self):
        """Sell orders should not be limited by max_positions."""
        positions = [
            {"symbol": "AAPL", "qty": 50.0},
            {"symbol": "MSFT", "qty": 50.0},
            {"symbol": "GOOG", "qty": 50.0},
        ]
        targets = {"AAPL": 0.0, "MSFT": 0.0, "GOOG": 0.0}
        prices = {"AAPL": 200.0, "MSFT": 300.0, "GOOG": 100.0}
        orders = calculate_orders(positions, targets, prices, max_positions=1)
        sell_orders = [o for o in orders if o["side"] == "sell"]
        assert len(sell_orders) == 3

    def test_no_price_skips_symbol(self):
        positions = []
        targets = {"AAPL": 10000.0}
        prices = {}
        orders = calculate_orders(positions, targets, prices)
        assert len(orders) == 0

    def test_unmanaged_positions_do_not_consume_slots(self):
        positions = [
            {"symbol": "MANUAL1", "qty": 10.0},
            {"symbol": "MANUAL2", "qty": 10.0},
        ]
        targets = {"AAPL": 5000.0, "MSFT": 5000.0}
        prices = {"AAPL": 100.0, "MSFT": 100.0}
        orders = calculate_orders(
            positions, targets, prices, only_allow_symbols=["AAPL", "MSFT"], max_positions=2
        )
        buy_symbols = {o["symbol"] for o in orders if o["side"] == "buy"}
        assert buy_symbols == {"AAPL", "MSFT"}

    def test_full_exit_frees_slot_for_new_entry(self):
        positions = [
            {"symbol": "AAPL", "qty": 10.0},
            {"symbol": "MSFT", "qty": 10.0},
        ]
        targets = {"AAPL": 0.0, "MSFT": 1000.0, "NVDA": 5000.0}
        prices = {"AAPL": 100.0, "MSFT": 100.0, "NVDA": 100.0}
        orders = calculate_orders(positions, targets, prices, max_positions=2)
        sides = {(o["symbol"], o["side"]) for o in orders}
        assert ("AAPL", "sell") in sides
        assert ("NVDA", "buy") in sides

    def test_topup_buy_allowed_when_at_max_positions(self):
        positions = [
            {"symbol": "AAPL", "qty": 10.0},
            {"symbol": "MSFT", "qty": 10.0},
        ]
        targets = {"AAPL": 2000.0, "MSFT": 1000.0, "NVDA": 5000.0}
        prices = {"AAPL": 100.0, "MSFT": 100.0, "NVDA": 100.0}
        orders = calculate_orders(positions, targets, prices, max_positions=2)
        buy_symbols = [o["symbol"] for o in orders if o["side"] == "buy"]
        assert buy_symbols == ["AAPL"]

    def test_hysteresis_preserves_held_position_on_neutral_signal(self):
        positions = [{"symbol": "AAPL", "qty": 20.0}]
        targets = {"AAPL": 0.0}
        prices = {"AAPL": 100.0}
        # In neutral band -> preserve_symbols keeps existing bracketed position untouched
        orders = calculate_orders(positions, targets, prices, preserve_symbols={"AAPL"})
        assert orders == []
        # Confirmed bearish reversal -> not in preserve_symbols -> exits cleanly
        orders = calculate_orders(positions, targets, prices, preserve_symbols=set())
        assert len(orders) == 1 and orders[0]["side"] == "sell" and orders[0]["qty"] == 20

    def test_rebalance_deadband_and_min_notional_prevent_churn(self):
        positions = [{"symbol": "AAPL", "qty": 50.0}]  # $5,000 held
        prices = {"AAPL": 100.0}
        # 5% drift ($5,250 target) is within 15% deadband -> no order
        orders = calculate_orders(positions, {"AAPL": 5250.0}, prices, rebalance_band_pct=0.15)
        assert orders == []
        # 30% drift ($6,500 target) exceeds 15% deadband -> generates buy
        orders = calculate_orders(positions, {"AAPL": 6500.0}, prices, rebalance_band_pct=0.15)
        assert len(orders) == 1 and orders[0]["qty"] == 15
        # Small new entry below $250 min_notional is skipped
        orders = calculate_orders([], {"AAPL": 150.0}, prices, min_notional=250.0)
        assert orders == []

    def test_strength_ranking_and_sector_cap(self):
        sectors = {"AAPL": "tech", "MSFT": "tech", "META": "tech", "XLF": "financials"}
        scores = {"AAPL": 0.9, "MSFT": 0.8, "META": 0.7, "XLF": 0.5}
        selected = select_top_candidates(
            held_symbols=set(),
            scores=scores,
            symbol_sectors=sectors,
            max_positions=3,
            max_per_sector=2,
        )
        # META blocked by max_per_sector=2 in tech; XLF gets the 3rd slot
        assert selected == {"AAPL", "MSFT", "XLF"}

    def test_no_topup_prevents_rebuying_scaled_out_winner(self):
        # MSFT scaled down from 56 -> 28 shares ($12.6k), still bullish with $25k target
        positions = [{"symbol": "MSFT", "qty": 28.0}]
        targets = {"MSFT": 25000.0}
        prices = {"MSFT": 450.0}
        orders = calculate_orders(
            positions,
            targets,
            prices,
            rebalance_band_pct=0.15,
            no_topup_symbols={"MSFT"},
        )
        assert orders == []

    def test_available_cash_cap_prevents_margin_borrowing(self):
        # Zero cash left -> must not place new buys even when slots are open
        orders = calculate_orders(
            current_positions=[],
            target_values={"NVDA": 16000.0, "AAPL": 16000.0},
            current_prices={"NVDA": 100.0, "AAPL": 200.0},
            available_cash=10000.0,
            min_notional=250.0,
        )
        total_cost = sum(o["qty"] * (100.0 if o["symbol"] == "NVDA" else 200.0) for o in orders)
        assert total_cost <= 10000.0
        assert total_cost > 0

        # Negative / zero cash -> zero buy orders
        no_cash_orders = calculate_orders(
            current_positions=[],
            target_values={"NVDA": 16000.0},
            current_prices={"NVDA": 100.0},
            available_cash=0.0,
        )
        assert no_cash_orders == []
