import asyncio
import hmac
import json as _json
import logging
import logging.handlers
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import List, Literal

import pandas as pd
import pytz
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetOrdersRequest,
    MarketOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
    TrailingStopOrderRequest,
)
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from backend.agency.executor import AgenticExecutor
from backend.backtest import run_backtest
from backend.config import (
    DEFENSIVE_SYMBOLS,
    MAX_POSITIONS_PER_SECTOR,
    SYMBOL_SECTORS,
    TRADED_SYMBOLS,
)
from backend.db import Base, SessionLocal, engine
from backend.learning import EpsilonGreedyBandit
from backend.market_data import MarketDataProvider
from backend.models import BanditState, DailyEquity, Decision, Order
from backend.services.execution import calculate_orders, select_top_candidates
from backend.services.logging import LoggingService
from backend.services.metrics import MetricsService
from backend.services.streaming import AlpacaStreamingService
from backend.strategy.risk import (
    compute_atr,
    compute_bracket_levels,
    compute_volatility,
    size_position,
)
from backend.strategy.ts_mom import compute_signal, compute_strength_scores

load_dotenv()

# --- Logging & WebSockets ---
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        dead: List[WebSocket] = []
        for connection in list(self.active_connections):
            try:
                await connection.send_text(message)
            except Exception:
                dead.append(connection)
        for connection in dead:
            self.disconnect(connection)

manager = ConnectionManager()

class WebSocketHandler(logging.Handler):
    def emit(self, record):
        log_entry = self.format(record)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(manager.broadcast(log_entry))
        except RuntimeError:
            pass

logging.basicConfig(level=logging.INFO)
log_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

ws_handler = WebSocketHandler()
ws_handler.setFormatter(log_formatter)
logging.getLogger().addHandler(ws_handler)

os.makedirs("logs", exist_ok=True)
file_handler = logging.handlers.RotatingFileHandler(
    "logs/paperpilot.log", maxBytes=5 * 1024 * 1024, backupCount=3
)
file_handler.setFormatter(log_formatter)
logging.getLogger().addHandler(file_handler)

logger = logging.getLogger("PaperPilot")

# --- Globals ---
API_KEY = os.getenv("ALPACA_API_KEY")
API_SECRET = os.getenv("ALPACA_API_SECRET")
PAPER = os.getenv("ALPACA_PAPER", "true").lower() == "true"

if not API_KEY or not API_SECRET:
    raise RuntimeError("Missing ALPACA_API_KEY / ALPACA_API_SECRET in .env")

trading_client = TradingClient(API_KEY, API_SECRET, paper=PAPER)
market_provider = MarketDataProvider()

# --- Runtime Overrides & Concurrency ---
risk_override: str | None = None  # None = use auto-detection, or "SAFE"/"SHIELD_ACTIVE"/"CRISIS"
bandit_epsilon_override: float | None = None  # None = default 0.0 (exploit best arm)
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "0.025"))  # -2.5% daily loss circuit breaker
DAILY_PROFIT_TARGET_PCT = float(os.getenv("DAILY_PROFIT_TARGET_PCT", "0.02"))  # +2.0% daily portfolio profit lock
PARTIAL_TP_PCT = float(os.getenv("PARTIAL_TP_PCT", "0.01"))  # +1.0% gain triggers 50% partial profit scale-out
TRAILING_ACTIVATE_PCT = float(os.getenv("TRAILING_ACTIVATE_PCT", "0.008"))  # +0.8% gain activates trailing stop
TRAILING_STOP_PCT = float(os.getenv("TRAILING_STOP_PCT", "0.6"))  # 0.6% trailing stop for winning positions
PROFIT_LOCK_TRAIL_PCT = float(os.getenv("PROFIT_LOCK_TRAIL_PCT", "0.3"))  # 0.3% tight trail when daily +1% hit
_cycle_lock = asyncio.Lock()


# --- Auth Helpers ---
def _get_api_auth_token() -> str | None:
    token = os.getenv("API_AUTH_TOKEN", "").strip()
    return token or None


def _is_valid_token(candidate: str | None) -> bool:
    expected = _get_api_auth_token()
    if expected is None:
        return True
    if not candidate:
        return False
    return hmac.compare_digest(candidate, expected)


def _extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def require_auth(authorization: str | None = Header(default=None)) -> None:
    if not _is_valid_token(_extract_bearer_token(authorization)):
        raise HTTPException(status_code=401, detail="Unauthorized")


def is_within_trading_hours(now_ny: datetime | None = None) -> tuple[bool, str | None]:
    """Return (allowed, reason) for regular US equities entry hours (Mon-Fri 09:40-15:40 ET).
    Skips the first 10 minutes after the 09:30 open so opening-auction spreads settle.
    """
    if now_ny is None:
        tz_ny = pytz.timezone("America/New_York")
        now_ny = datetime.now(tz_ny)
    if now_ny.weekday() >= 5:
        return False, "Market closed (weekend)"
    hm = (now_ny.hour, now_ny.minute)
    if hm < (9, 30):
        return False, "Pre-market (opens 09:30 ET)"
    if hm < (9, 40):
        return False, "Opening settle window (entries start 09:40 ET)"
    if hm >= (15, 40):
        return False, "Time cutoff / after-hours (15:40 ET)"
    return True, None

def _patch_missing_columns():
    """Idempotently add columns that exist in the SQLAlchemy models but are
    missing from the live database. Production was originally bootstrapped via
    ``Base.metadata.create_all`` (not Alembic), so newly added columns on
    existing tables never reach the persistent SQLite without a one-off patch.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())

    with engine.begin() as conn:
        for table_name, table in Base.metadata.tables.items():
            if table_name not in existing_tables:
                continue
            db_cols = {c["name"] for c in inspector.get_columns(table_name)}
            for column in table.columns:
                if column.name in db_cols:
                    continue
                col_type = column.type.compile(dialect=engine.dialect)
                default_clause = ""
                if column.server_default is not None:
                    default_clause = f" DEFAULT {column.server_default.arg}"
                elif column.default is not None and getattr(column.default, "is_scalar", False):
                    default_clause = f" DEFAULT '{column.default.arg}'"
                nullable_clause = "" if column.nullable else " NOT NULL"
                ddl = (
                    f"ALTER TABLE {table_name} ADD COLUMN "
                    f"{column.name} {col_type}{default_clause}{nullable_clause}"
                )
                logger.warning(f"Schema patch: {ddl}")
                conn.execute(text(ddl))


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(" Starting PaperPilot Backend...")
    Base.metadata.create_all(bind=engine)
    _patch_missing_columns()

    if _get_api_auth_token() is None:
        logger.warning("API_AUTH_TOKEN is unset — API endpoints are unprotected (OK for local dev only).")

    # Initialize Streaming Service
    # We pass price trigger, trade update handler, and market-hours guard
    stream_svc = AlpacaStreamingService(
        execute_bot_cycle,
        handle_trade_update,
        market_open_check=lambda: is_within_trading_hours()[0],
    )

    # Start stream in the background
    stream_task = asyncio.create_task(stream_svc.start())
    logger.info(" Real-Time 'Alpha-Stream' + 'Learning-Loop' Connected.")

    # Start Scheduler for Smart EOD Protocol (cut losers, keep winners with GTC trailing stops)
    scheduler.add_job(eod_close_losers_keep_winners, 'cron', day_of_week='mon-fri', hour=15, minute=53)
    scheduler.start()
    logger.info(" Smart EOD Protocol Armed (15:53 ET — cut losers, keep protected winners)")

    yield

    scheduler.shutdown()
    await stream_svc.stop()
    if not stream_task.done():
        stream_task.cancel()
        await asyncio.gather(stream_task, return_exceptions=True)

    from backend.agency.graph import close_mcp_tools
    await close_mcp_tools()
    logger.info(" Shutting down...")

async def handle_trade_update(data):
    """
    Called by AlpacaStreamingService when an order event occurs.
    Updates order status and bandit stats based on realized PnL of closed trades.
    Retries on SQLite lock errors.
    """
    for attempt in range(3):
        db = SessionLocal()
        try:
            event = str(data.event)
            order = data.order
            symbol = order.symbol
            alpaca_id = str(order.id)
            parent_id = getattr(order, 'parent_id', None)

            db_order = db.query(Order).filter(Order.alpaca_id == alpaca_id).first()

            if db_order:
                # Direct match on an order we track (entry or standalone exit).
                # Never downgrade a filled order back to an earlier/non-terminal state.
                if db_order.status != "fill" or event == "fill":
                    db_order.status = event
                if event == "fill":
                    raw_price = getattr(order, "filled_avg_price", None)
                    if raw_price is not None:
                        fill_price = float(raw_price)
                        db_order.entry_price = fill_price
                        logger.info(f" ORDER Filled: {symbol} ({db_order.side}) at {fill_price}")

                        # If a standalone exit (trailing stop or EOD loser cut) filled,
                        # compute realized PnL against the latest filled buy and update the bandit.
                        if db_order.side == "sell":
                            last_buy = (
                                db.query(Order)
                                .filter(
                                    Order.symbol == symbol,
                                    Order.side == "buy",
                                    Order.status == "fill",
                                    Order.entry_price.isnot(None),
                                )
                                .order_by(Order.timestamp.desc())
                                .first()
                            )
                            if last_buy and last_buy.entry_price and last_buy.entry_price > 0:
                                pnl_pct = (fill_price - last_buy.entry_price) / last_buy.entry_price
                                decision = db.query(Decision).filter(Decision.run_id == last_buy.run_id).first()
                                if decision and decision.params_used:
                                    bandit = EpsilonGreedyBandit(db)
                                    bandit.update_arm(decision.params_used, pnl_pct)
                                    decision.reward = (decision.reward or 0.0) + pnl_pct
                                    logger.info(
                                        f" EXIT FILLED ({db_order.run_id}): {symbol} PnL: {pnl_pct:+.2%}. Bandit updated."
                                    )
                db.commit()
                return

            if parent_id:
                parent_order = db.query(Order).filter(Order.alpaca_id == str(parent_id)).first()
                if not parent_order:
                    return

                # Child bracket leg (TP/SL): NEVER overwrite parent_order.status,
                # otherwise OCO sibling 'canceled' events erase filled parent entries!
                if event == "fill":
                    raw_price = getattr(order, "filled_avg_price", None)
                    if raw_price is None:
                        logger.warning(f"Child fill for {symbol} ({alpaca_id}) missing filled_avg_price")
                        return

                    fill_price = float(raw_price)
                    raw_side = getattr(order, "side", "sell")
                    side_str = getattr(raw_side, "value", str(raw_side)).lower().split(".")[-1]
                    raw_qty = getattr(order, "filled_qty", None) or getattr(order, "qty", None) or parent_order.qty

                    exit_order = Order(
                        run_id=parent_order.run_id,
                        symbol=symbol,
                        qty=float(raw_qty),
                        side=side_str,
                        status="fill",
                        alpaca_id=alpaca_id,
                        parent_order_id=str(parent_id),
                        entry_price=fill_price,
                    )
                    db.add(exit_order)

                    entry_price = parent_order.entry_price
                    if entry_price and entry_price > 0:
                        side_mult = 1 if parent_order.side == "buy" else -1
                        pnl_pct = (fill_price - entry_price) / entry_price * side_mult

                        decision = db.query(Decision).filter(Decision.run_id == parent_order.run_id).first()
                        if decision:
                            bandit = EpsilonGreedyBandit(db)
                            bandit.update_arm(decision.params_used, pnl_pct)
                            decision.reward = (decision.reward or 0.0) + pnl_pct
                            logger.info(f" EXIT FILLED: {symbol} PnL: {pnl_pct:.2%}. Bandit Optimized.")
                    db.commit()
            return
        except Exception as e:
            db.rollback()
            if "database is locked" in str(e) and attempt < 2:
                logger.warning(f"DB locked on trade update, retrying ({attempt + 1}/3)...")
                await asyncio.sleep(0.1 * (attempt + 1))
                continue
            logger.error(f"Error in handle_trade_update: {e}")
            return
        finally:
            db.close()

app = FastAPI(title="AlpacaTrader API", version="0.1.0", lifespan=lifespan)

_origins_env = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000")
_allow_origins = _json.loads(_origins_env) if _origins_env.startswith("[") else [o.strip() for o in _origins_env.split(",")]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Scheduler & Liquidation ---
scheduler = BackgroundScheduler(timezone="America/New_York")

def _position_plpc(p) -> float:
    """Safely extract unrealized PnL percentage (decimal, e.g. 0.01 = +1%) from an Alpaca position."""
    raw = getattr(p, "unrealized_plpc", None)
    if raw is not None:
        return float(raw)
    try:
        avg = float(p.avg_entry_price)
        cur = float(p.current_price)
        return (cur - avg) / avg if avg > 0 else 0.0
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _ensure_trailing_stop(symbol: str, qty: float, trail_pct: float, db, run_prefix: str = "trail") -> bool:
    """
    Ensure ``symbol`` has an open GTC trailing stop order with trail_percent <= trail_pct.
    Cancels older static brackets or looser trails before submitting the tighter trail.
    Returns True if a new trailing stop order was submitted.
    """
    open_orders = trading_client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol])
    )
    for o in open_orders:
        o_type = getattr(getattr(o, "type", None), "value", str(getattr(o, "type", ""))).lower()
        existing_trail = getattr(o, "trail_percent", None)
        if "trailing_stop" in o_type and existing_trail is not None and float(existing_trail) <= trail_pct:
            return False

    for o in open_orders:
        trading_client.cancel_order_by_id(o.id)
    if open_orders:
        time.sleep(0.2)

    tx = trading_client.submit_order(
        TrailingStopOrderRequest(
            symbol=symbol,
            qty=qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.GTC,
            trail_percent=trail_pct,
        )
    )
    db.add(
        Order(
            run_id=f"{run_prefix}_{uuid.uuid4().hex[:8]}",
            symbol=symbol,
            qty=qty,
            side="sell",
            status="submitted",
            alpaca_id=str(tx.id),
        )
    )
    db.commit()
    logger.info(f" TRAILING STOP ARMED: {symbol} qty={qty} trail={trail_pct}% (GTC)")
    return True


def _has_taken_partial_profit(db, symbol: str) -> bool:
    """Return True if a partial scale-out order already exists since the latest filled buy."""
    last_buy = (
        db.query(Order)
        .filter(Order.symbol == symbol, Order.side == "buy", Order.status == "fill")
        .order_by(Order.timestamp.desc())
        .first()
    )
    q = db.query(Order).filter(
        Order.symbol == symbol,
        Order.side == "sell",
        Order.run_id.like("partial_%"),
    )
    if last_buy and last_buy.timestamp is not None:
        q = q.filter(Order.timestamp >= last_buy.timestamp)
    return q.first() is not None


def _take_partial_profit_and_trail(symbol: str, qty: float, trail_pct: float, db) -> bool:
    """Sell 50% of a winning position to bank realized gains and put a GTC trailing stop on the rest."""
    sell_qty = int(qty) // 2
    rem_qty = qty - sell_qty
    if sell_qty <= 0 or rem_qty <= 0:
        return False

    open_orders = trading_client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol])
    )
    for o in open_orders:
        trading_client.cancel_order_by_id(o.id)
    if open_orders:
        time.sleep(0.2)

    sell_tx = trading_client.submit_order(
        MarketOrderRequest(
            symbol=symbol,
            qty=sell_qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
        )
    )
    db.add(
        Order(
            run_id=f"partial_{uuid.uuid4().hex[:8]}",
            symbol=symbol,
            qty=float(sell_qty),
            side="sell",
            status="submitted",
            alpaca_id=str(sell_tx.id),
        )
    )

    trail_tx = trading_client.submit_order(
        TrailingStopOrderRequest(
            symbol=symbol,
            qty=rem_qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.GTC,
            trail_percent=trail_pct,
        )
    )
    db.add(
        Order(
            run_id=f"trail_{uuid.uuid4().hex[:8]}",
            symbol=symbol,
            qty=float(rem_qty),
            side="sell",
            status="submitted",
            alpaca_id=str(trail_tx.id),
        )
    )
    db.commit()
    logger.info(
        f" PARTIAL PROFIT TAKEN: {symbol} sold {sell_qty}, trailing remaining {rem_qty} @ {trail_pct}% (GTC)"
    )
    return True


def manage_winning_positions(alpaca_positions, db, tight_trail_pct: float | None = None) -> list[str]:
    """
    Manage open winning positions:
    - Normal mode (tight_trail_pct=None):
      * Up >= PARTIAL_TP_PCT (+1.0%) with qty >= 2 and not yet scaled out: sell 50% to bank
        realized cash and place a TRAILING_STOP_PCT GTC trailing stop on the remaining 50%.
      * Up >= TRAILING_ACTIVATE_PCT (+0.8%): upgrade static stop to a TRAILING_STOP_PCT GTC trail.
    - Daily profit lock mode (tight_trail_pct set): upgrades any green managed long (> 0%)
      to the tighter trailing stop.
    Returns list of symbols upgraded or scaled out.
    """
    upgraded: list[str] = []
    target_trail = tight_trail_pct if tight_trail_pct is not None else TRAILING_STOP_PCT
    min_gain = 0.0 if tight_trail_pct is not None else TRAILING_ACTIVATE_PCT

    for p in alpaca_positions:
        if p.symbol not in TRADED_SYMBOLS:
            continue
        qty = float(p.qty)
        if qty <= 0:
            continue
        plpc = _position_plpc(p)

        # Partial profit scale-out (50% at +1.0%) in normal mode
        if (
            tight_trail_pct is None
            and plpc >= PARTIAL_TP_PCT
            and int(qty) >= 2
            and not _has_taken_partial_profit(db, p.symbol)
        ):
            try:
                if _take_partial_profit_and_trail(p.symbol, qty, target_trail, db):
                    upgraded.append(p.symbol)
                    continue
            except Exception as e:
                db.rollback()
                logger.warning(f"Failed partial profit scale-out on {p.symbol}: {e}")

        if plpc > min_gain if tight_trail_pct is not None else plpc >= min_gain:
            try:
                if _ensure_trailing_stop(p.symbol, qty, target_trail, db):
                    upgraded.append(p.symbol)
            except Exception as e:
                db.rollback()
                logger.warning(f"Failed to set trailing stop on {p.symbol}: {e}")
    return upgraded


def eod_close_losers_keep_winners():
    """
    Called at 3:53 PM ET Mon-Fri.
    - Winning positions (unrealized_plpc > 0): kept overnight, protected by GTC stops/trails.
    - Flat or losing positions (unrealized_plpc <= 0): closed before market close to prevent
      overnight gap risk on weak trades.
    """
    logger.info(" SMART EOD PROTOCOL: Cutting losers, keeping protected winners overnight")
    db = SessionLocal()
    try:
        positions = trading_client.get_all_positions()
        eod_run_id = f"eod_{uuid.uuid4().hex[:8]}"

        for p in positions:
            if p.symbol not in TRADED_SYMBOLS:
                continue
            qty_signed = float(p.qty)
            qty = abs(qty_signed)
            plpc = _position_plpc(p)

            if qty_signed > 0 and plpc > 0:
                logger.info(f" KEEPING WINNER OVERNIGHT: {p.symbol} ({plpc:+.2%}) — ensuring GTC trailing stop")
                try:
                    _ensure_trailing_stop(p.symbol, qty, TRAILING_STOP_PCT, db, run_prefix="eod_trail")
                except Exception as e:
                    db.rollback()
                    logger.error(f"Failed to protect overnight winner {p.symbol}: {e}")
                continue

            # Cut losing or flat positions before the bell
            logger.info(f" EOD CUTTING LOSER/FLAT: {p.symbol} ({plpc:+.2%}), qty={p.qty}")
            try:
                open_orders = trading_client.get_orders(
                    GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[p.symbol])
                )
                for o in open_orders:
                    trading_client.cancel_order_by_id(o.id)
                if open_orders:
                    time.sleep(0.5)

                side = OrderSide.SELL if qty_signed > 0 else OrderSide.BUY
                tx = trading_client.submit_order(
                    MarketOrderRequest(
                        symbol=p.symbol,
                        qty=qty,
                        side=side,
                        time_in_force=TimeInForce.DAY,
                    )
                )
                db.add(
                    Order(
                        run_id=eod_run_id,
                        symbol=p.symbol,
                        qty=qty,
                        side=side.value,
                        status="submitted",
                        alpaca_id=str(tx.id),
                    )
                )
                db.commit()
            except Exception as e:
                db.rollback()
                logger.error(f"Failed to close EOD loser {p.symbol}: {e}")

        logger.info(" Smart EOD Protocol Complete.")
    except Exception as e:
        logger.error(f"Smart EOD Error: {e}")
    finally:
        db.close()


def liquidate_all_positions():
    """
    Emergency full liquidation (manual 'Close All Positions' button).
    Cancels all open orders and closes every managed position regardless of PnL.
    """
    logger.info(" END OF DAY PROTOCOL INITIATED: LIQUIDATING ALL POSITIONS")
    try:
        # 1. Cancel all open orders for ALL managed symbols (Free up "held" shares)
        # Using the robust method (Get Open -> Cancel ID)
        for symbol in TRADED_SYMBOLS:
            try:
                open_orders = trading_client.get_orders(GetOrdersRequest(
                    status=QueryOrderStatus.OPEN, 
                    symbols=[symbol]
                ))
                for o in open_orders:
                    trading_client.cancel_order_by_id(o.id)
                
                # Wait for Alpaca to process cancellations
                if open_orders:
                    time.sleep(1.0) 
            except Exception as e:
                logger.error(f"Failed to cancel open orders for {symbol}: {e}")
        
        # 2. Close all positions (handle both long and short)
        positions = trading_client.get_all_positions()
        eod_run_id = f"eod_{uuid.uuid4().hex[:8]}"
        db = SessionLocal()
        try:
            for p in positions:
                if p.symbol in TRADED_SYMBOLS:
                    qty = abs(float(p.qty))
                    side = OrderSide.SELL if float(p.qty) > 0 else OrderSide.BUY
                    logger.info(f"Closing {p.qty} of {p.symbol} ({side.value}) for EOD...")
                    try:
                        tx = trading_client.submit_order(MarketOrderRequest(
                            symbol=p.symbol,
                            qty=qty,
                            side=side,
                            time_in_force=TimeInForce.DAY
                        ))
                        db.add(Order(
                            run_id=eod_run_id,
                            symbol=p.symbol,
                            qty=qty,
                            side=side.value,
                            status="submitted",
                            alpaca_id=str(tx.id),
                        ))
                        db.commit()
                    except Exception as e:
                        db.rollback()
                        logger.error(f"Failed to liquidate {p.symbol}: {e}")
        finally:
            db.close()
                    
        logger.info(" EOD Liquidation Complete. Sleep well.")
    except Exception as e:
        logger.error(f"EOD Liquidation Error: {e}")

# --- Logic Core ---
async def execute_bot_cycle(dry_run: bool = False):
    if _cycle_lock.locked():
        logger.info("Skipping bot cycle: another cycle is already in progress.")
        return {"run_id": None, "status": "busy", "reason": "Another bot cycle is already running"}

    async with _cycle_lock:
        run_id = str(uuid.uuid4())
        logger.info(f"--- Starting Cycle {run_id} (Dry Run: {dry_run}) ---")
        db = SessionLocal()
        try:
            # Market Hours Check: enforce regular entry window for live cycles
            if not dry_run:
                allowed, block_reason = is_within_trading_hours()
                if not allowed:
                    logger.info(f" Outside trading hours ({block_reason}). Skipping live cycle.")
                    return {"run_id": run_id, "status": "market_closed", "reason": block_reason}

            symbols = TRADED_SYMBOLS
            # Use 5-Minute bars + Live Injection to filter out 1-minute noise whipsaw
            tf = TimeFrame(5, TimeFrameUnit.Minute)
            bars = await asyncio.to_thread(market_provider.get_bars, symbols, 5, tf)

            # --- LIVE DATA INJECTION ---
            # Get the absolute latest trades to append as the "current partial bar"
            latest_trades = await asyncio.to_thread(market_provider.get_latest_trades, symbols)

            new_rows = []
            now_ts = pd.Timestamp.now(tz='UTC')

            for symbol, trade in latest_trades.items():
                # Append a row with current price as close/high/low/open to influence MA instantly
                new_rows.append({
                    "symbol": symbol,
                    "timestamp": now_ts,
                    "open": trade.price,
                    "high": trade.price,
                    "low": trade.price,
                    "close": trade.price,
                    "volume": 0
                })

            if new_rows:
                live_df = pd.DataFrame(new_rows).set_index(["symbol", "timestamp"])
                # Concatenate and resort
                bars = pd.concat([bars, live_df])
                bars = bars.sort_index()

            acct = await asyncio.to_thread(trading_client.get_account)

            # --- BUDGETING & PORTFOLIO CONTROL ---
            # Calculate 'Strategy Budget' = Cash + Value of Holdings in Strategy
            # This prevents the bot from seeing the whole account equity (which includes manual positions)
            alpaca_positions = await asyncio.to_thread(trading_client.get_all_positions)

            # 1. Calculate value of current managed positions
            managed_equity = 0.0
            current_positions = []
            for p in alpaca_positions:
                if p.symbol in symbols:
                    managed_equity += float(p.market_value)

                # Save for execution step later (filtered in calculate_orders)
                current_positions.append({"symbol": p.symbol, "qty": float(p.qty)})

            # 2. Get available cash (use non_marginable_buying_power for 1x leverage safety, or strictly cash)
            try:
                available_cash = float(acct.cash)
            except (AttributeError, TypeError, ValueError):
                available_cash = float(acct.non_marginable_buying_power)

            strategy_budget = available_cash + managed_equity
            logger.info(f" Budgeting: Cash=${available_cash:,.2f} + Managed=${managed_equity:,.2f} = Budget=${strategy_budget:,.2f}")

            if strategy_budget < 1000:
                logger.warning(" Budget very low. Using full equity as fallback to prevent stall.")
                strategy_budget = float(acct.equity)

            # Still track total equity for metrics/agent context
            equity = float(acct.equity)

            # Intraday Portfolio Guardrails: Daily Profit Lock (+1.0%) & Daily Loss Circuit Breaker (-2.5%)
            raw_last_equity = getattr(acct, "last_equity", None)
            if not dry_run and raw_last_equity is not None:
                last_equity = float(raw_last_equity)
                if last_equity > 0:
                    daily_change_pct = (equity - last_equity) / last_equity
                    if daily_change_pct <= -MAX_DAILY_LOSS_PCT:
                        reason = (
                            f"Daily loss limit reached ({daily_change_pct:.2%} <= "
                            f"-{MAX_DAILY_LOSS_PCT:.1%}). Blocking new entries until next session."
                        )
                        logger.warning(reason)
                        LoggingService(db).log_decision(run_id, {}, {}, {}, [], reasoning=reason)
                        MetricsService(db).record_daily_equity(equity)
                        return {"run_id": run_id, "status": "daily_loss_limit", "reason": reason}

                    if daily_change_pct >= DAILY_PROFIT_TARGET_PCT:
                        upgraded = await asyncio.to_thread(
                            manage_winning_positions,
                            alpaca_positions,
                            db,
                            PROFIT_LOCK_TRAIL_PCT,
                        )
                        reason = (
                            f"Daily profit target reached ({daily_change_pct:+.2%} >= "
                            f"+{DAILY_PROFIT_TARGET_PCT:.1%}). Locked winners with "
                            f"{PROFIT_LOCK_TRAIL_PCT}% trailing stops ({upgraded}) and paused new entries."
                        )
                        logger.info(reason)
                        LoggingService(db).log_decision(run_id, {}, {}, {}, [], reasoning=reason)
                        MetricsService(db).record_daily_equity(equity)
                        return {
                            "run_id": run_id,
                            "status": "daily_profit_locked",
                            "reason": reason,
                            "trailed_symbols": upgraded,
                        }

            # Ratchet stops on individual winning positions (>= +0.8%) to GTC trailing stops
            if not dry_run and alpaca_positions:
                await asyncio.to_thread(manage_winning_positions, alpaca_positions, db)

            latest_prices = bars['close'].groupby(level=0).last().to_dict()

            logging_svc = LoggingService(db)
            metrics_svc = MetricsService(db)

            # --- AGENTIC FLOW ---
            agent = AgenticExecutor()

            vix_val = await asyncio.to_thread(market_provider.get_vix)

            market_context = {
                "equity": equity,
                "vix_close": vix_val,
                "latest_prices": latest_prices,
                "dry_run": dry_run,
                "epsilon": bandit_epsilon_override if bandit_epsilon_override is not None else 0.0,
                "risk_override": risk_override,
            }

            agent_result = await agent.run(market_context)
            params_used = agent_result["trade_proposal"].get("params", {"fast": 20, "slow": 60, "vol_target": 0.10})
            analysis_text = agent_result["decision_reasoning"]
            logger.info(f"Selected Params: {params_used}")

            if agent_result["risk_shield_status"] == "CRISIS":
                logging_svc.log_decision(run_id, params_used, {}, {}, [], reasoning=analysis_text)
                return {"run_id": run_id, "status": "halted", "reason": analysis_text}

            if agent_result["trade_proposal"]["action"] == "HOLD":
                logging_svc.log_decision(run_id, params_used, {}, {}, [], reasoning=analysis_text)
                return {"run_id": run_id, "status": "shield_active", "reason": analysis_text}

            signals = compute_signal(
                bars,
                fast_window=params_used['fast'],
                slow_window=params_used['slow'],
                threshold=params_used.get('threshold', 0.0025),
                use_ema=True,
                rsi_max=72.0,
                min_rel_volume=0.75,
                require_positive_slope=True,
                market_regime_symbol="SPY",
                defensive_symbols=DEFENSIVE_SYMBOLS,
            )
            current_vol = compute_volatility(bars, timeframe="5m")
            strength_scores = compute_strength_scores(signals, current_vol)

            # Pre-select top-ranked candidates (respecting 6-position & max-2-per-sector caps)
            # before volatility sizing so capital isn't diluted across 20+ passing symbols.
            held_managed = {
                p["symbol"] for p in current_positions if p["symbol"] in symbols and p["qty"] > 0
            }
            active_candidates = select_top_candidates(
                held_managed,
                strength_scores,
                symbol_sectors=SYMBOL_SECTORS,
                max_positions=6,
                max_per_sector=MAX_POSITIONS_PER_SECTOR,
            )
            sized_signals = signals.copy()
            if active_candidates:
                sym_idx = sized_signals.index.get_level_values(0)
                sized_signals.loc[~sym_idx.isin(active_candidates), "signal"] = 0.0

            targets = size_position(
                sized_signals,
                current_vol,
                account_value=strategy_budget,
                vol_target=params_used['vol_target'],
                max_position_weight=0.16,
                vix_value=vix_val,
            )

            # Hysteresis: keep existing bracketed positions when trend is merely neutral (0.0)
            # and only actively exit on a confirmed bearish reversal (< 0.0).
            latest_signal_rows = signals.groupby(level=0).last()
            signals_dict = latest_signal_rows['signal'].to_dict()
            preserve_symbols = set()
            if 'trend' in latest_signal_rows.columns:
                preserve_symbols = {
                    sym for sym, row in latest_signal_rows.iterrows() if row['trend'] >= 0.0
                }

            # Protect winning/scaled-out positions from being re-bought or having trailing stops canceled
            no_topup_symbols: set[str] = set()
            for p in alpaca_positions:
                if p.symbol in symbols and float(p.qty) > 0:
                    is_trailing_winner = _position_plpc(p) >= TRAILING_ACTIVATE_PCT
                    already_scaled = _has_taken_partial_profit(db, p.symbol)
                    if is_trailing_winner or already_scaled:
                        preserve_symbols.add(p.symbol)
                        no_topup_symbols.add(p.symbol)

            # Keep a 5% cash buffer so sequential entries across hours never drift onto margin
            spendable_cash = max(0.0, available_cash - equity * 0.05)

            orders_to_place = calculate_orders(
                current_positions,
                targets,
                latest_prices,
                only_allow_symbols=symbols,
                rebalance_band_pct=0.15,
                min_notional=250.0,
                preserve_symbols=preserve_symbols,
                symbol_scores=strength_scores,
                symbol_sectors=SYMBOL_SECTORS,
                max_per_sector=MAX_POSITIONS_PER_SECTOR,
                no_topup_symbols=no_topup_symbols,
                available_cash=spendable_cash,
            )

            logging_svc.log_decision(run_id, params_used, signals_dict, targets, orders_to_place, reasoning=analysis_text)
            metrics_svc.record_daily_equity(equity)

            executed_ids = []
            if not dry_run:
                sl_pct = params_used.get('sl_pct', 0.02)
                tp_pct = params_used.get('tp_pct', 0.04)
                atr_map = compute_atr(bars, window=14)

                for order in orders_to_place:
                    symbol = order["symbol"]
                    curr_price = latest_prices.get(symbol, 0.0)

                    # Calculate Volatility-Adaptive ATR Bracket Prices
                    if order["side"] == "buy":
                        if not curr_price or curr_price <= 0:
                            logger.error(f"Skipping buy for {symbol}: invalid latest price ({curr_price})")
                            logging_svc.update_order_status(run_id, symbol, "failed")
                            continue

                        stop_price, limit_price = compute_bracket_levels(
                            curr_price,
                            atr=atr_map.get(symbol),
                            fallback_sl_pct=sl_pct,
                            fallback_tp_pct=tp_pct,
                        )

                        req = MarketOrderRequest(
                            symbol=symbol,
                            qty=order["qty"],
                            side=OrderSide.BUY,
                            time_in_force=TimeInForce.GTC,
                            order_class=OrderClass.BRACKET,
                            take_profit=TakeProfitRequest(limit_price=limit_price),
                            stop_loss=StopLossRequest(stop_price=stop_price)
                        )
                    else:
                        # EXIT: Use Simple Market Order (No Brackets allowed on close)
                        req = MarketOrderRequest(
                            symbol=symbol,
                            qty=order["qty"],
                            side=OrderSide.SELL,
                            time_in_force=TimeInForce.DAY
                        )

                    # CANCEL PENDING ORDERS FIRST
                    # Frees shares held by existing brackets before submitting the new order
                    try:
                        open_orders = await asyncio.to_thread(
                            trading_client.get_orders,
                            GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol]),
                        )
                        for o in open_orders:
                            await asyncio.to_thread(trading_client.cancel_order_by_id, o.id)
                            await asyncio.sleep(0.1)
                    except Exception as e:
                        logger.warning(f"Failed to cancel open orders for {symbol}: {e}")

                    try:
                        tx = await asyncio.to_thread(trading_client.submit_order, req)
                        executed_ids.append(str(tx.id))
                        # Update existing 'planned' order row instead of creating a duplicate
                        updated = logging_svc.update_order_status(
                            run_id, symbol, "submitted", alpaca_id=str(tx.id)
                        )
                        if updated is None:
                            new_order = Order(
                                run_id=run_id,
                                symbol=symbol,
                                qty=order["qty"],
                                side=order["side"],
                                status="submitted",
                                alpaca_id=str(tx.id)
                            )
                            db.add(new_order)
                            db.commit()
                    except Exception as e:
                        logger.error(f"Order Failed {symbol}: {e}")
                        logging_svc.update_order_status(run_id, symbol, "failed")

            return {"run_id": run_id, "status": "success", "params": params_used, "orders_count": len(orders_to_place), "executed_ids": executed_ids}
        finally:
            db.close()

# --- API Endpoints ---
@app.get("/health")
def health():
    return {"ok": True}

@app.get("/auth/status")
def auth_status():
    return {"auth_required": _get_api_auth_token() is not None}

@app.get("/auth/verify", dependencies=[Depends(require_auth)])
def auth_verify():
    return {"ok": True}

@app.websocket("/ws/logs")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    await websocket.send_text(">>> WebSocket Stream Established. Listening for system events...")
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)

class RunBotIn(BaseModel):
    dry_run: bool = True

@app.post("/bot/run_once", dependencies=[Depends(require_auth)])
async def run_bot(params: RunBotIn):
    return await execute_bot_cycle(params.dry_run)

@app.post("/bot/backtest", dependencies=[Depends(require_auth)])
def trigger_backtest(background_tasks: BackgroundTasks):
    logger.info("Triggering Backtest Training Session...")
    background_tasks.add_task(run_backtest, days_to_sim=1260)
    return {"status": "started"}

@app.get("/bot/metrics")
def get_bot_metrics():
    db = SessionLocal()
    try:
        return MetricsService(db).get_metrics()
    finally:
        db.close()

@app.get("/bot/bandit_stats")
def get_bandit_stats():
    db = SessionLocal()
    try:
        bandit = EpsilonGreedyBandit(db)
        state = bandit.get_state()
        # Sort by avg_reward descending to show best strategies first
        return sorted([
            {
                "param_key": s.param_key,
                "trials": s.trials,
                "total_reward": round(s.total_reward, 4),
                "avg_reward": round(s.avg_reward, 4)
            } for s in state
        ], key=lambda x: x['avg_reward'], reverse=True)
    finally:
        db.close()

@app.get("/bot/logs")
def get_logs(limit: int = 10):
    db = SessionLocal()
    try:
        return LoggingService(db).get_recent_runs(limit)
    finally:
        db.close()

class FeedbackIn(BaseModel):
    decision_id: int
    profit: float

@app.post("/bot/feedback", dependencies=[Depends(require_auth)])
def record_feedback(feedback: FeedbackIn):
    db = SessionLocal()
    try:
        decision = db.query(Decision).filter(Decision.id == feedback.decision_id).first()
        if not decision:
            raise HTTPException(status_code=404, detail="Decision not found")
        bandit = EpsilonGreedyBandit(db)
        bandit.update_arm(decision.params_used, feedback.profit)
        decision.reward = feedback.profit
        db.commit()
        return {"status": "learned"}
    finally:
        db.close()

@app.get("/account")
def account():
    acct = trading_client.get_account()
    return {"equity": float(acct.equity), "buying_power": float(acct.buying_power)}

@app.get("/bot/risk_status")
def get_risk_status():
    global risk_override
    vix_val = market_provider.get_vix()
    from backend.agency.sentinel import SentinelShield
    auto_regime = SentinelShield.classify_vix_regime(vix_val)
    active_regime = risk_override if risk_override else auto_regime

    hours_ok, hours_reason = is_within_trading_hours()
    time_blocked = not hours_ok

    return {
        "vix": round(vix_val, 2),
        "auto_regime": auto_regime,
        "active_regime": active_regime,
        "override_active": risk_override is not None,
        "trading_blocked": time_blocked or active_regime == "CRISIS",
        "block_reason": hours_reason if time_blocked else ("CRISIS mode" if active_regime == "CRISIS" else None),
    }

@app.get("/bot/trade_history")
def get_trade_history(limit: int = 20):
    db = SessionLocal()
    try:
        orders = db.query(Order).filter(
            Order.status == "fill"
        ).order_by(Order.timestamp.desc()).limit(limit).all()

        results = []
        for o in orders:
            decision = db.query(Decision).filter(Decision.run_id == o.run_id).first()
            results.append({
                "symbol": o.symbol,
                "side": o.side,
                "qty": o.qty,
                "entry_price": o.entry_price,
                "status": o.status,
                "timestamp": o.timestamp.isoformat() if o.timestamp else None,
                "run_id": o.run_id,
                "params_used": decision.params_used if decision else None,
                "reward": decision.reward if decision else None,
            })
        return results
    finally:
        db.close()

class RiskOverrideIn(BaseModel):
    mode: str | None = None  # "SAFE", "SHIELD_ACTIVE", "CRISIS", or null to clear

@app.post("/bot/risk_override", dependencies=[Depends(require_auth)])
def set_risk_override(body: RiskOverrideIn):
    global risk_override
    valid = {None, "SAFE", "SHIELD_ACTIVE", "CRISIS"}
    if body.mode not in valid:
        raise HTTPException(status_code=400, detail=f"mode must be one of {valid}")
    risk_override = body.mode
    logger.info(f"Risk override set to: {risk_override}")
    return {"risk_override": risk_override}

class EpsilonIn(BaseModel):
    epsilon: float

@app.post("/bot/bandit_epsilon", dependencies=[Depends(require_auth)])
def set_bandit_epsilon(body: EpsilonIn):
    global bandit_epsilon_override
    if not (0.0 <= body.epsilon <= 1.0):
        raise HTTPException(status_code=400, detail="epsilon must be between 0.0 and 1.0")
    bandit_epsilon_override = body.epsilon
    logger.info(f"Bandit epsilon override set to: {bandit_epsilon_override}")
    return {"epsilon": bandit_epsilon_override}

@app.post("/bot/force_liquidate", dependencies=[Depends(require_auth)])
def force_liquidation_endpoint():
    logger.info("MANUAL FORCE LIQUIDATION TRIGGERED")
    liquidate_all_positions()
    return {"status": "liquidation_triggered"}

@app.post("/bot/reset_history", dependencies=[Depends(require_auth)])
def reset_history_endpoint():
    """Admin-only reset of stored metrics, decisions, orders, and bandit state.
    Useful after resetting the Alpaca paper account to start with a clean equity curve.
    """
    db = SessionLocal()
    try:
        db.query(DailyEquity).delete()
        db.query(Order).delete()
        db.query(Decision).delete()
        db.query(BanditState).delete()
        db.commit()

        acct = trading_client.get_account()
        equity = float(acct.equity)
        MetricsService(db).record_daily_equity(equity)
        logger.info(f"Database history reset. Baseline equity recorded: ${equity:,.2f}")
        return {"status": "reset", "baseline_equity": equity}
    finally:
        db.close()

class MarketOrderIn(BaseModel):
    symbol: str = Field(min_length=1, max_length=16)
    qty: int = Field(gt=0)
    side: Literal["buy", "sell"]

    @field_validator("side", mode="before")
    @classmethod
    def _normalize_side(cls, v):
        return v.lower() if isinstance(v, str) else v

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize_symbol(cls, v):
        return v.strip().upper() if isinstance(v, str) else v

@app.post("/orders/market", dependencies=[Depends(require_auth)])
def place_market_order(order_in: MarketOrderIn):
    req = MarketOrderRequest(
        symbol=order_in.symbol,
        qty=order_in.qty,
        side=OrderSide.BUY if order_in.side == "buy" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY
    )
    tx = trading_client.submit_order(req)
    return {"id": str(tx.id), "status": "submitted"}
