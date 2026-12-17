from datetime import datetime
from types import SimpleNamespace

import pytest
import pytz
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import backend.app as app_module
from backend.agency.graph import executor_node
from backend.db import Base
from backend.models import BanditState, Decision, Order
from backend.services.logging import LoggingService
from backend.services.metrics import MetricsService


def _make_memory_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)


class TestApiAuth:
    def test_read_only_endpoints_public_when_token_set(self, monkeypatch):
        monkeypatch.setenv("API_AUTH_TOKEN", "super-secret-token")
        Session = _make_memory_session_factory()
        monkeypatch.setattr(app_module, "SessionLocal", Session)
        client = TestClient(app_module.app)

        assert client.get("/health").json() == {"ok": True}
        assert client.get("/auth/status").json() == {"auth_required": True}
        assert client.get("/bot/metrics").status_code == 200
        assert client.get("/bot/bandit_stats").status_code == 200
        assert client.get("/bot/trade_history").status_code == 200

    def test_mutating_endpoints_require_valid_bearer_token(self, monkeypatch):
        monkeypatch.setenv("API_AUTH_TOKEN", "super-secret-token")
        client = TestClient(app_module.app)

        assert client.get("/auth/verify").status_code == 401
        assert client.post("/bot/force_liquidate").status_code == 401
        assert client.post("/bot/run_once", json={"dry_run": True}).status_code == 401
        assert client.post("/bot/risk_override", json={"mode": "CRISIS"}).status_code == 401
        assert client.post("/orders/market", json={"symbol": "NVDA", "qty": 1, "side": "buy"}).status_code == 401
        assert (
            client.get(
                "/auth/verify",
                headers={"Authorization": "Bearer wrong-token"},
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/auth/verify",
                headers={"Authorization": "Bearer super-secret-token"},
            ).status_code
            == 200
        )

    def test_auth_skipped_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("API_AUTH_TOKEN", raising=False)
        client = TestClient(app_module.app)

        assert client.get("/auth/status").json() == {"auth_required": False}
        assert client.get("/auth/verify").status_code == 200

    def test_websocket_public_for_read_only_demo(self, monkeypatch):
        monkeypatch.setenv("API_AUTH_TOKEN", "ws-secret")
        client = TestClient(app_module.app)

        with client.websocket_connect("/ws/logs") as ws:
            msg = ws.receive_text()
            assert "WebSocket Stream Established" in msg


class TestMarketHoursAndValidation:
    def test_is_within_trading_hours_windows(self):
        ny = pytz.timezone("America/New_York")
        # Saturday
        ok, reason = app_module.is_within_trading_hours(ny.localize(datetime(2026, 5, 16, 11, 0)))
        assert not ok and "weekend" in reason.lower()
        # Pre-market (09:00 ET)
        ok, reason = app_module.is_within_trading_hours(ny.localize(datetime(2026, 5, 18, 9, 0)))
        assert not ok and "pre-market" in reason.lower()
        # Opening settle window (09:35 ET — blocked until 09:40 ET)
        ok, reason = app_module.is_within_trading_hours(ny.localize(datetime(2026, 5, 18, 9, 35)))
        assert not ok and "09:40" in reason
        # Open market (10:15 ET)
        ok, reason = app_module.is_within_trading_hours(ny.localize(datetime(2026, 5, 18, 10, 15)))
        assert ok and reason is None
        # 15:40 ET cutoff
        ok, reason = app_module.is_within_trading_hours(ny.localize(datetime(2026, 5, 18, 15, 40)))
        assert not ok and "15:40" in reason
        # After hours (18:00 ET)
        ok, reason = app_module.is_within_trading_hours(ny.localize(datetime(2026, 5, 18, 18, 0)))
        assert not ok

    def test_market_order_input_validation(self, monkeypatch):
        monkeypatch.delenv("API_AUTH_TOKEN", raising=False)
        client = TestClient(app_module.app)

        # Typo in side must be rejected instead of defaulting to SELL
        resp = client.post("/orders/market", json={"symbol": "NVDA", "qty": 5, "side": "byu"})
        assert resp.status_code == 422

        # Non-positive qty must be rejected
        resp = client.post("/orders/market", json={"symbol": "NVDA", "qty": 0, "side": "buy"})
        assert resp.status_code == 422


class TestCycleLockAndDefaultEpsilon:
    @pytest.mark.asyncio
    async def test_concurrent_cycle_returns_busy(self):
        async with app_module._cycle_lock:
            result = await app_module.execute_bot_cycle(dry_run=True)
            assert result["status"] == "busy"

    @pytest.mark.asyncio
    async def test_live_cycle_blocked_outside_market_hours(self, monkeypatch):
        monkeypatch.setattr(
            app_module,
            "is_within_trading_hours",
            lambda now_ny=None: (False, "Market closed (weekend)"),
        )
        result = await app_module.execute_bot_cycle(dry_run=False)
        assert result["status"] == "market_closed"
        assert "weekend" in result["reason"].lower()

    @pytest.mark.asyncio
    async def test_default_live_epsilon_is_zero(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(app_module, "is_within_trading_hours", lambda now_ny=None: (True, None))
        monkeypatch.setattr(app_module, "bandit_epsilon_override", None)
        monkeypatch.setattr(app_module, "risk_override", None)

        Session = _make_memory_session_factory()
        monkeypatch.setattr(app_module, "SessionLocal", Session)

        import pandas as pd

        class _Provider:
            def get_bars(self, symbols, lookback_days=2, timeframe=None):
                return pd.DataFrame(
                    [
                        {
                            "symbol": "NVDA",
                            "timestamp": pd.Timestamp("2026-05-18T14:00:00Z"),
                            "open": 100.0,
                            "high": 101.0,
                            "low": 99.0,
                            "close": 100.0,
                            "volume": 1000,
                        }
                    ]
                ).set_index(["symbol", "timestamp"])

            def get_latest_trades(self, symbols):
                return {"NVDA": SimpleNamespace(price=100.0)}

            def get_vix(self):
                return 16.0

        class _Trading:
            def get_account(self):
                return SimpleNamespace(cash=50000.0, equity=50000.0, non_marginable_buying_power=50000.0)

            def get_all_positions(self):
                return []

        class _Agent:
            async def run(self, market_context):
                captured["epsilon"] = market_context["epsilon"]
                return {
                    "risk_shield_status": "SAFE",
                    "trade_proposal": {"action": "HOLD"},
                    "decision_reasoning": "hold",
                }

        monkeypatch.setattr(app_module, "market_provider", _Provider())
        monkeypatch.setattr(app_module, "trading_client", _Trading())
        monkeypatch.setattr(app_module, "AgenticExecutor", _Agent)

        await app_module.execute_bot_cycle(dry_run=False)
        assert captured["epsilon"] == 0.0


class TestOrderTrackingAndOCO:
    @pytest.mark.asyncio
    async def test_oco_cancel_does_not_overwrite_filled_parent(self, monkeypatch):
        Session = _make_memory_session_factory()
        monkeypatch.setattr(app_module, "SessionLocal", Session)

        db = Session()
        params = {"fast": 15, "slow": 40, "vol_target": 0.5}
        svc = LoggingService(db)
        svc.log_decision(
            "run-1",
            params,
            {"NVDA": 1.0},
            {"NVDA": 1000.0},
            [{"symbol": "NVDA", "qty": 10, "side": "buy"}],
        )
        svc.update_order_status("run-1", "NVDA", "submitted", alpaca_id="parent-123")
        # Confirm no duplicate Order rows exist
        assert db.query(Order).count() == 1
        db.close()

        # 1. Parent entry fills at $100
        await app_module.handle_trade_update(
            SimpleNamespace(
                event="fill",
                order=SimpleNamespace(
                    id="parent-123",
                    parent_id=None,
                    symbol="NVDA",
                    side="buy",
                    qty="10",
                    filled_qty="10",
                    filled_avg_price="100.0",
                ),
            )
        )

        # 2. Take-profit child fills at $105 (+5%)
        await app_module.handle_trade_update(
            SimpleNamespace(
                event="fill",
                order=SimpleNamespace(
                    id="tp-child-456",
                    parent_id="parent-123",
                    symbol="NVDA",
                    side="sell",
                    qty="10",
                    filled_qty="10",
                    filled_avg_price="105.0",
                ),
            )
        )

        # 3. Opposing stop-loss child is canceled by Alpaca OCO
        await app_module.handle_trade_update(
            SimpleNamespace(
                event="canceled",
                order=SimpleNamespace(
                    id="sl-child-789",
                    parent_id="parent-123",
                    symbol="NVDA",
                    side="sell",
                    qty="10",
                    filled_qty="0",
                    filled_avg_price=None,
                ),
            )
        )

        db = Session()
        try:
            parent = db.query(Order).filter(Order.alpaca_id == "parent-123").first()
            exit_leg = db.query(Order).filter(Order.alpaca_id == "tp-child-456").first()
            decision = db.query(Decision).filter(Decision.run_id == "run-1").first()
            bandit_row = db.query(BanditState).first()

            assert parent.status == "fill"
            assert parent.entry_price == 100.0
            assert exit_leg is not None
            assert exit_leg.status == "fill"
            assert exit_leg.side == "sell"
            assert exit_leg.entry_price == 105.0
            assert pytest.approx(decision.reward, rel=1e-4) == 0.05
            assert bandit_row is not None
            assert pytest.approx(bandit_row.avg_reward, rel=1e-4) == 0.05
        finally:
            db.close()


class TestGraphAndMetricsFixes:
    def test_executor_respects_safe_override(self):
        state = {
            "messages": [],
            "market_context": {"equity": 100000.0, "vix_close": 18.0, "latest_prices": {}, "sentiment": -0.8, "risk_override": "SAFE"},
            "trade_proposal": {"action": "TRADE", "params": {"fast": 15, "slow": 40, "vol_target": 0.5}},
            "risk_shield_status": "SAFE",
            "decision_reasoning": "",
        }
        res = executor_node(state)
        assert "trade_proposal" not in res  # Did not downgrade TRADE to HOLD

    def test_executor_blocks_bearish_sentiment_without_override(self):
        state = {
            "messages": [],
            "market_context": {"equity": 100000.0, "vix_close": 18.0, "latest_prices": {}, "sentiment": -0.8, "risk_override": None},
            "trade_proposal": {"action": "TRADE", "params": {"fast": 15, "slow": 40, "vol_target": 0.5}},
            "risk_shield_status": "SAFE",
            "decision_reasoning": "",
        }
        res = executor_node(state)
        assert res["trade_proposal"]["action"] == "HOLD"

    def test_metrics_excludes_backtest_decisions_from_total_runs(self, db_session):
        db_session.add(Decision(run_id="sim_20250101", params_used={}, signals={}, targets={}, reasoning="sim"))
        db_session.add(Decision(run_id="live-uuid-1", params_used={}, signals={}, targets={}, reasoning="live"))
        db_session.commit()

        metrics = MetricsService(db_session).get_metrics()
        assert metrics["total_runs"] == 1

    @pytest.mark.asyncio
    async def test_daily_loss_circuit_breaker_blocks_live_cycle(self, monkeypatch):
        import pandas as pd

        Session = _make_memory_session_factory()
        monkeypatch.setattr(app_module, "SessionLocal", Session)
        monkeypatch.setattr(app_module, "is_within_trading_hours", lambda now_ny=None: (True, None))

        class _Provider:
            def get_bars(self, symbols, lookback_days=5, timeframe=None):
                return pd.DataFrame(
                    [
                        {
                            "symbol": "NVDA",
                            "timestamp": pd.Timestamp("2026-05-18T14:00:00Z"),
                            "open": 100.0,
                            "high": 101.0,
                            "low": 99.0,
                            "close": 100.0,
                            "volume": 1000,
                        }
                    ]
                ).set_index(["symbol", "timestamp"])

            def get_latest_trades(self, symbols):
                return {"NVDA": SimpleNamespace(price=100.0)}

        class _Trading:
            def get_account(self):
                # Down -4% intraday (exceeds default -2.5% circuit breaker)
                return SimpleNamespace(
                    cash=96000.0,
                    equity=96000.0,
                    last_equity=100000.0,
                    non_marginable_buying_power=96000.0,
                )

            def get_all_positions(self):
                return []

        monkeypatch.setattr(app_module, "market_provider", _Provider())
        monkeypatch.setattr(app_module, "trading_client", _Trading())

        res = await app_module.execute_bot_cycle(dry_run=False)
        assert res["status"] == "daily_loss_limit"

    def test_reset_history_endpoint_requires_auth_and_rebaselines(self, monkeypatch):
        monkeypatch.setenv("API_AUTH_TOKEN", "reset-secret")
        Session = _make_memory_session_factory()
        monkeypatch.setattr(app_module, "SessionLocal", Session)
        monkeypatch.setattr(
            app_module,
            "trading_client",
            SimpleNamespace(get_account=lambda: SimpleNamespace(equity="100000.0")),
        )

        db = Session()
        db.add(Decision(run_id="old-1", params_used={}, signals={}, targets={}, reasoning="old"))
        db.commit()
        db.close()

        client = TestClient(app_module.app)
        assert client.post("/bot/reset_history").status_code == 401

        resp = client.post(
            "/bot/reset_history",
            headers={"Authorization": "Bearer reset-secret"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "reset", "baseline_equity": 100000.0}

        metrics = client.get("/bot/metrics").json()
        assert metrics["total_runs"] == 0
        assert metrics["current_equity"] == 100000.0
        assert metrics["max_drawdown_pct"] == 0.0
        assert len(metrics["history"]) == 1


class TestHybridProfitTakingAndSmartEOD:
    def test_manage_winning_positions_ratchets_to_trailing_stop_without_churn(self, monkeypatch):
        Session = _make_memory_session_factory()
        submitted = []
        canceled = []

        class _Trading:
            def __init__(self):
                self.open_orders = {
                    "NVDA": [SimpleNamespace(id="old-sl-1", type="stop", trail_percent=None)],
                    "AAPL": [SimpleNamespace(id="existing-trail", type="trailing_stop", trail_percent="0.6")],
                }

            def get_orders(self, req):
                return self.open_orders.get(req.symbols[0], [])

            def cancel_order_by_id(self, oid):
                canceled.append(oid)

            def submit_order(self, req):
                submitted.append(req)
                return SimpleNamespace(id=f"trail-{req.symbol}")

        monkeypatch.setattr(app_module, "trading_client", _Trading())

        positions = [
            # Up +0.85% (between 0.8% trail activate and 1.0% partial TP) -> pure 0.6% GTC trail
            SimpleNamespace(symbol="NVDA", qty="50", unrealized_plpc="0.0085"),
            # Up +0.90% but already has 0.6% trailing stop -> should NOT churn
            SimpleNamespace(symbol="AAPL", qty="20", unrealized_plpc="0.009"),
            # Up only +0.3% (below 0.8% threshold) -> untouched
            SimpleNamespace(symbol="GLD", qty="30", unrealized_plpc="0.003"),
        ]

        db = Session()
        try:
            upgraded = app_module.manage_winning_positions(positions, db)
            assert upgraded == ["NVDA"]
            assert canceled == ["old-sl-1"]
            assert len(submitted) == 1
            assert submitted[0].symbol == "NVDA"
            assert submitted[0].trail_percent == app_module.TRAILING_STOP_PCT
            assert submitted[0].time_in_force.value == "gtc"
        finally:
            db.close()

    @pytest.mark.asyncio
    async def test_daily_profit_target_locks_winners_and_pauses_entries(self, monkeypatch):
        import pandas as pd

        Session = _make_memory_session_factory()
        monkeypatch.setattr(app_module, "SessionLocal", Session)
        monkeypatch.setattr(app_module, "is_within_trading_hours", lambda now_ny=None: (True, None))

        submitted = []

        class _Provider:
            def get_bars(self, symbols, lookback_days=5, timeframe=None):
                return pd.DataFrame(
                    [
                        {
                            "symbol": "NVDA",
                            "timestamp": pd.Timestamp("2026-05-18T14:00:00Z"),
                            "open": 100.0,
                            "high": 102.0,
                            "low": 99.5,
                            "close": 101.5,
                            "volume": 1000,
                        }
                    ]
                ).set_index(["symbol", "timestamp"])

            def get_latest_trades(self, symbols):
                return {"NVDA": SimpleNamespace(price=101.5)}

        class _Trading:
            def get_account(self):
                # Up +2.2% intraday (>= +2.0% daily profit lock)
                return SimpleNamespace(
                    cash=50000.0,
                    equity=102200.0,
                    last_equity=100000.0,
                    non_marginable_buying_power=50000.0,
                )

            def get_all_positions(self):
                return [
                    SimpleNamespace(symbol="NVDA", qty="100", market_value="10150", unrealized_plpc="0.015")
                ]

            def get_orders(self, _req):
                return []

            def cancel_order_by_id(self, _oid):
                return None

            def submit_order(self, req):
                submitted.append(req)
                return SimpleNamespace(id="tight-trail-1")

        monkeypatch.setattr(app_module, "market_provider", _Provider())
        monkeypatch.setattr(app_module, "trading_client", _Trading())

        res = await app_module.execute_bot_cycle(dry_run=False)
        assert res["status"] == "daily_profit_locked"
        assert res["trailed_symbols"] == ["NVDA"]
        assert len(submitted) == 1
        assert submitted[0].trail_percent == app_module.PROFIT_LOCK_TRAIL_PCT

    def test_eod_cuts_losers_and_keeps_winners_with_trailing_stops(self, monkeypatch):
        Session = _make_memory_session_factory()
        monkeypatch.setattr(app_module, "SessionLocal", Session)

        submitted = []

        class _Trading:
            def get_all_positions(self):
                return [
                    SimpleNamespace(symbol="NVDA", qty="50", unrealized_plpc="0.014"),   # winner -> keep
                    SimpleNamespace(symbol="AMD", qty="20", unrealized_plpc="-0.005"),  # loser -> close
                ]

            def get_orders(self, _req):
                return []

            def cancel_order_by_id(self, _oid):
                return None

            def submit_order(self, req):
                submitted.append(req)
                return SimpleNamespace(id=f"ord-{req.symbol}")

        monkeypatch.setattr(app_module, "trading_client", _Trading())
        app_module.eod_close_losers_keep_winners()

        by_sym = {req.symbol: req for req in submitted}
        assert set(by_sym.keys()) == {"NVDA", "AMD"}
        # NVDA kept overnight with GTC trailing stop
        assert getattr(by_sym["NVDA"], "trail_percent", None) == app_module.TRAILING_STOP_PCT
        assert by_sym["NVDA"].time_in_force.value == "gtc"
        # AMD closed with DAY market sell
        assert getattr(by_sym["AMD"], "trail_percent", None) is None
        assert by_sym["AMD"].side.value == "sell"
        assert by_sym["AMD"].time_in_force.value == "day"

    @pytest.mark.asyncio
    async def test_trailing_stop_exit_fill_updates_bandit(self, monkeypatch):
        Session = _make_memory_session_factory()
        monkeypatch.setattr(app_module, "SessionLocal", Session)

        db = Session()
        params = {"fast": 12, "slow": 36, "vol_target": 0.2, "threshold": 0.0025}
        db.add(Decision(run_id="entry-run-1", params_used=params, signals={}, targets={}, reasoning="buy"))
        db.add(
            Order(
                run_id="entry-run-1",
                symbol="NVDA",
                qty=50.0,
                side="buy",
                status="fill",
                alpaca_id="buy-1",
                entry_price=100.0,
            )
        )
        db.add(
            Order(
                run_id="trail_abc",
                symbol="NVDA",
                qty=50.0,
                side="sell",
                status="submitted",
                alpaca_id="trail-sell-1",
            )
        )
        db.commit()
        db.close()

        await app_module.handle_trade_update(
            SimpleNamespace(
                event="fill",
                order=SimpleNamespace(
                    id="trail-sell-1",
                    parent_id=None,
                    symbol="NVDA",
                    side="sell",
                    qty="50",
                    filled_qty="50",
                    filled_avg_price="102.0",
                ),
            )
        )

        db = Session()
        try:
            decision = db.query(Decision).filter(Decision.run_id == "entry-run-1").first()
            bandit_row = db.query(BanditState).first()
            assert pytest.approx(decision.reward, rel=1e-4) == 0.02
            assert bandit_row is not None
            assert pytest.approx(bandit_row.avg_reward, rel=1e-4) == 0.02
        finally:
            db.close()

    def test_partial_profit_scales_out_half_once_and_trails_rest(self, monkeypatch):
        Session = _make_memory_session_factory()
        submitted = []

        class _Trading:
            def get_orders(self, _req):
                return []

            def cancel_order_by_id(self, _oid):
                return None

            def submit_order(self, req):
                submitted.append(req)
                return SimpleNamespace(id=f"ord-{len(submitted)}")

        monkeypatch.setattr(app_module, "trading_client", _Trading())

        pos = [SimpleNamespace(symbol="NVDA", qty="50", unrealized_plpc="0.012")]
        db = Session()
        try:
            # First call: sells 25 at market and trails remaining 25 at 0.6% GTC
            upgraded = app_module.manage_winning_positions(pos, db)
            assert upgraded == ["NVDA"]
            assert len(submitted) == 2
            assert submitted[0].qty == 25 and submitted[0].side.value == "sell"
            assert submitted[1].qty == 25 and submitted[1].trail_percent == app_module.TRAILING_STOP_PCT

            # Second call with remaining 25 shares: must NOT scale out a second time
            submitted.clear()
            assert app_module._has_taken_partial_profit(db, "NVDA") is True
        finally:
            db.close()
