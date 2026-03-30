"""
Live Market Monitor for Polymarket 5-Minute Crypto Binaries

This connects to real price feeds and generates actionable signals.
Requires: websockets, aiohttp

Usage:
    python live_monitor.py --asset BTC --bankroll 1000
"""

import asyncio
import json
import time
import math
import argparse
from dataclasses import dataclass
from datetime import datetime, timezone

from volatility_edge import (
    EdgeCalculator,
    MarketState,
    PriceBar,
    CorrelationAdjuster,
    Signal,
    TradeSignal,
)


@dataclass
class TradeLog:
    timestamp: str
    asset: str
    direction: str
    entry_price: float
    edge_pct: float
    kelly_fraction: float
    size_usd: float
    regime: str
    reasoning: str


class LiveMonitor:
    """
    Monitors crypto prices and Polymarket contracts in real-time.
    Generates signals when edge is detected.
    """

    # Binance WebSocket endpoints for 1-minute klines
    BINANCE_WS = "wss://stream.binance.com:9443/ws"
    BINANCE_KLINE_STREAMS = {
        "BTC": "btcusdt@kline_1m",
        "ETH": "ethusdt@kline_1m",
        "SOL": "solusdt@kline_1m",
        "XRP": "xrpusdt@kline_1m",
        "DOGE": "dogeusdt@kline_1m",
        "BNB": "bnbusdt@kline_1m",
    }

    # Binance trade streams for order flow
    BINANCE_TRADE_STREAMS = {
        "BTC": "btcusdt@aggTrade",
        "ETH": "ethusdt@aggTrade",
        "SOL": "solusdt@aggTrade",
    }

    def __init__(self, assets: list[str], bankroll: float = 1000.0):
        self.assets = assets
        self.bankroll = bankroll
        self.calculator = EdgeCalculator()
        self.trade_log: list[TradeLog] = []
        self.running = False

    async def connect_binance_klines(self, asset: str):
        """Connect to Binance kline WebSocket for 1-min candles."""
        try:
            import websockets
        except ImportError:
            print(f"[{asset}] websockets not installed. Install with: pip install websockets")
            return

        stream = self.BINANCE_KLINE_STREAMS.get(asset)
        if not stream:
            print(f"[{asset}] No Binance stream configured")
            return

        url = f"{self.BINANCE_WS}/{stream}"
        vol_est = self.calculator.get_vol_estimator(asset)

        while self.running:
            try:
                async with websockets.connect(url) as ws:
                    print(f"[{asset}] Connected to Binance kline stream")
                    async for msg in ws:
                        if not self.running:
                            break
                        data = json.loads(msg)
                        k = data.get("k", {})
                        if k.get("x"):  # Kline closed
                            bar = PriceBar(
                                open=float(k["o"]),
                                high=float(k["h"]),
                                low=float(k["l"]),
                                close=float(k["c"]),
                                volume=float(k["v"]),
                                timestamp=k["T"] / 1000,
                            )
                            vol_est.add_bar(bar)
            except Exception as e:
                print(f"[{asset}] Binance kline error: {e}, reconnecting in 5s...")
                await asyncio.sleep(5)

    async def connect_binance_trades(self, asset: str):
        """Connect to Binance aggTrade stream for order flow analysis."""
        try:
            import websockets
        except ImportError:
            return

        stream = self.BINANCE_TRADE_STREAMS.get(asset)
        if not stream:
            return

        url = f"{self.BINANCE_WS}/{stream}"
        flow = self.calculator.get_flow_analyzer(asset)

        while self.running:
            try:
                async with websockets.connect(url) as ws:
                    print(f"[{asset}] Connected to Binance trade stream")
                    async for msg in ws:
                        if not self.running:
                            break
                        data = json.loads(msg)
                        volume = float(data["q"]) * float(data["p"])
                        is_buy = not data["m"]  # m=True means maker was buyer (taker sold)
                        flow.add_trade(volume, is_buy, data["T"] / 1000)
            except Exception as e:
                print(f"[{asset}] Binance trade error: {e}, reconnecting in 5s...")
                await asyncio.sleep(5)

    async def poll_polymarket(self):
        """
        Poll Polymarket API for current 5-min binary contract prices.

        NOTE: You'll need to adapt this to the actual Polymarket API endpoints
        for 5-min crypto binary markets. The endpoints below are illustrative.
        """
        try:
            import aiohttp
        except ImportError:
            print("[Polymarket] aiohttp not installed. Install with: pip install aiohttp")
            return

        # Polymarket CLOB API base
        base_url = "https://clob.polymarket.com"

        while self.running:
            try:
                async with aiohttp.ClientSession() as session:
                    # Fetch current 5-min crypto markets
                    # You'd need to find the specific market IDs/slugs
                    # This is a template — adapt to actual API
                    async with session.get(f"{base_url}/markets", params={
                        "tag": "crypto",
                        "active": "true",
                    }) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            self._process_polymarket_data(data)
            except Exception as e:
                print(f"[Polymarket] Poll error: {e}")

            await asyncio.sleep(10)  # Poll every 10 seconds

    def _process_polymarket_data(self, data: list[dict]):
        """Process Polymarket API response into MarketState objects."""
        for market in data:
            # Adapt field names to actual Polymarket API response
            question = market.get("question", "")
            if "Up or Down - 5 min" not in question:
                continue

            # Extract asset name from question
            asset = None
            for a in self.assets:
                if a.lower() in question.lower() or a in question:
                    asset = a
                    break
            if not asset:
                continue

            # Extract prices from outcomes
            outcomes = market.get("outcomes", [])
            up_price = None
            down_price = None
            for outcome in outcomes:
                if outcome.get("name", "").lower() == "up":
                    up_price = float(outcome.get("price", 0.5))
                elif outcome.get("name", "").lower() == "down":
                    down_price = float(outcome.get("price", 0.5))

            if up_price and down_price:
                spread = abs(1.0 - up_price - down_price) + 0.02  # Estimate effective spread
                state = MarketState(asset, up_price, down_price, spread)
                self._evaluate_and_signal(state)

    def _evaluate_and_signal(self, market: MarketState):
        """Evaluate a market and print signal if actionable."""
        utc_hour = datetime.now(timezone.utc).hour
        signal = self.calculator.evaluate(market, utc_hour)

        if signal.direction != Signal.NO_TRADE:
            size_usd = self.bankroll * signal.kelly_fraction
            now = datetime.now(timezone.utc).strftime("%H:%M:%S")

            print(f"\n{'!' * 50}")
            print(f"  SIGNAL @ {now}")
            print(f"  Asset: {signal.asset}")
            print(f"  Direction: {signal.direction.value}")
            print(f"  Edge: {signal.edge_pct:+.1f}%")
            print(f"  Kelly: {signal.kelly_fraction:.2%}")
            print(f"  Size: ${size_usd:.2f}")
            print(f"  Regime: {signal.regime.value}")
            print(f"  Reason: {signal.reasoning}")
            print(f"{'!' * 50}\n")

            self.trade_log.append(TradeLog(
                timestamp=now,
                asset=signal.asset,
                direction=signal.direction.value,
                entry_price=market.up_price if "up" in signal.direction.value else market.down_price,
                edge_pct=signal.edge_pct,
                kelly_fraction=signal.kelly_fraction,
                size_usd=size_usd,
                regime=signal.regime.value,
                reasoning=signal.reasoning,
            ))

    async def run(self):
        """Start all monitoring tasks."""
        self.running = True
        print(f"Starting live monitor for {', '.join(self.assets)}")
        print(f"Bankroll: ${self.bankroll:.2f}")
        print(f"Min edge threshold: {self.calculator.MIN_EDGE_THRESHOLD}%")
        print()

        tasks = []

        # Connect to Binance kline streams
        for asset in self.assets:
            if asset in self.BINANCE_KLINE_STREAMS:
                tasks.append(self.connect_binance_klines(asset))

        # Connect to Binance trade streams (for order flow)
        for asset in self.assets:
            if asset in self.BINANCE_TRADE_STREAMS:
                tasks.append(self.connect_binance_trades(asset))

        # Poll Polymarket
        tasks.append(self.poll_polymarket())

        try:
            await asyncio.gather(*tasks)
        except KeyboardInterrupt:
            self.running = False
            print("\nStopping monitor...")
            self._print_summary()

    def _print_summary(self):
        """Print trade log summary."""
        if not self.trade_log:
            print("No trades signaled this session.")
            return

        print(f"\n{'=' * 50}")
        print(f"SESSION SUMMARY: {len(self.trade_log)} signals")
        print(f"{'=' * 50}")
        for t in self.trade_log:
            print(f"  {t.timestamp} | {t.asset:5s} | {t.direction:10s} | "
                  f"Edge: {t.edge_pct:+.1f}% | Size: ${t.size_usd:.2f}")


def main():
    parser = argparse.ArgumentParser(description="Live Polymarket 5-min crypto edge monitor")
    parser.add_argument("--assets", nargs="+", default=["BTC", "ETH", "SOL", "DOGE"],
                        help="Assets to monitor")
    parser.add_argument("--bankroll", type=float, default=1000.0,
                        help="Trading bankroll in USD")
    args = parser.parse_args()

    monitor = LiveMonitor(args.assets, args.bankroll)
    asyncio.run(monitor.run())


if __name__ == "__main__":
    main()
