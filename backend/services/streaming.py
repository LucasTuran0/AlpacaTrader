import asyncio
import logging
import os

from alpaca.data import StockHistoricalDataClient
from alpaca.data.enums import DataFeed
from alpaca.data.requests import StockLatestTradeRequest
from alpaca.trading.stream import TradingStream
from dotenv import load_dotenv

from backend.config import TRADED_SYMBOLS

logger = logging.getLogger("StreamingService")

class AlpacaStreamingService:
    def __init__(self, data_callback, trade_callback, market_open_check=None):
        load_dotenv()
        self._api_key = os.getenv("ALPACA_API_KEY")
        self._secret_key = os.getenv("ALPACA_API_SECRET")
        self._paper = os.getenv("ALPACA_PAPER", "true").lower() == "true"

        # Free paper accounts may only query IEX; SIP requires a paid subscription.
        feed_name = os.getenv("ALPACA_DATA_FEED", "iex").lower()
        try:
            self._data_feed = DataFeed(feed_name)
        except ValueError:
            logger.warning(f"Unknown ALPACA_DATA_FEED='{feed_name}', falling back to IEX")
            self._data_feed = DataFeed.IEX

        self.data_callback = data_callback
        self.trade_callback = trade_callback
        self.market_open_check = market_open_check
        self.symbols = TRADED_SYMBOLS
        self._stopping = False

        self.last_prices = {s: 0.0 for s in self.symbols}
        self.threshold = 0.005       # 0.5% cumulative move since last scan triggers early cycle
        self.poll_sec = 30           # Check latest trade prices every 30s
        self.heartbeat_sec = 300     # Routine full scan every 5 minutes when market is quiet
        self.closed_sleep_sec = 60
        self.min_cooldown_sec = 120  # At least 2 minutes between cycles
        self.global_last_trigger = 0.0

        self._data_client = StockHistoricalDataClient(self._api_key, self._secret_key)
        self.trade_stream = None
        self._poll_task: asyncio.Task | None = None

    # ── REST-based market data polling ────────────────────────────────────────

    async def _run_data_polling(self):
        """Poll latest trades via REST every poll_sec; trigger strategy on move >= threshold or heartbeat."""
        logger.info("Starting REST market-data polling loop...")
        backoff = 5
        while not self._stopping:
            if self.market_open_check is not None and not self.market_open_check():
                await asyncio.sleep(self.closed_sleep_sec)
                continue

            try:
                req = StockLatestTradeRequest(
                    symbol_or_symbols=self.symbols,
                    feed=self._data_feed,
                )
                latest = await asyncio.to_thread(
                    self._data_client.get_stock_latest_trade, req
                )

                now = asyncio.get_running_loop().time()
                biggest_move = (None, 0.0, 0.0)  # (symbol, price, move_pct)
                seeded_any = False
                current_prices: dict[str, float] = {}

                for symbol in self.symbols:
                    if symbol not in latest:
                        continue
                    price = float(latest[symbol].price)
                    current_prices[symbol] = price
                    prev = self.last_prices.get(symbol, 0.0)

                    if prev == 0.0:
                        self.last_prices[symbol] = price
                        seeded_any = True
                        continue

                    move_pct = abs(price - prev) / prev
                    if move_pct > biggest_move[2]:
                        biggest_move = (symbol, price, move_pct)

                should_trigger = False
                trigger_reason = ""
                if biggest_move[0] is not None and biggest_move[2] >= self.threshold:
                    should_trigger = True
                    trigger_reason = (
                        f"BREAKOUT DETECTED: {biggest_move[0]} @ {biggest_move[1]} "
                        f"(Δ {biggest_move[2]:.4%} since last scan)"
                    )
                elif not seeded_any and (now - self.global_last_trigger) >= self.heartbeat_sec:
                    should_trigger = True
                    trigger_reason = "HEARTBEAT: 5-minute periodic market scan"

                if should_trigger and (now - self.global_last_trigger) >= self.min_cooldown_sec:
                    logger.info(trigger_reason)
                    # Reset anchor prices to the current scan baseline
                    for sym, p in current_prices.items():
                        self.last_prices[sym] = p
                    self.global_last_trigger = now
                    await self.data_callback()

                backoff = 5
                await asyncio.sleep(self.poll_sec)

            except asyncio.CancelledError:
                return
            except Exception as e:
                if self._stopping:
                    return
                logger.error(f"Market-data poll error: {e}. Retrying in {backoff}s...")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    # ── WebSocket trading stream (order fills) ─────────────────────────────────

    def _new_trade_stream(self):
        stream = TradingStream(self._api_key, self._secret_key, paper=self._paper)
        stream.subscribe_trade_updates(self._on_trade_update)
        return stream

    async def _close_trade_stream(self):
        if self.trade_stream is not None:
            try:
                await self.trade_stream.stop()
            except Exception:
                pass
            self.trade_stream = None

    async def _on_trade_update(self, data):
        logger.info(f"TRADE UPDATE: {data.event} for {data.order.symbol}")
        await self.trade_callback(data)

    async def _run_trade_stream_with_reconnect(self):
        backoff = 1
        while not self._stopping:
            try:
                await self._close_trade_stream()
                self.trade_stream = self._new_trade_stream()
                await self.trade_stream._run_forever()
            except asyncio.CancelledError:
                return
            except Exception as e:
                if self._stopping:
                    return
                logger.error(f"Trade stream disconnected: {e}. Reconnecting in {backoff}s...")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            else:
                backoff = 1

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    async def start(self):
        logger.info("Starting market-data polling + trade stream...")
        self._poll_task = asyncio.create_task(self._run_data_polling())
        await self._run_trade_stream_with_reconnect()

    async def stop(self):
        logger.info("Stopping streaming service...")
        self._stopping = True
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
            self._poll_task = None
        await self._close_trade_stream()
