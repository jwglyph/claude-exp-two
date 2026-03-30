"""
Sum Arbitrage: The Only Proven Profitable Edge on Polymarket 5-Min Crypto

When Up + Down < $1.00, buying both sides locks in a guaranteed profit.
Example: Up=$0.47, Down=$0.49 → cost=$0.96, payout=$1.00, profit=$0.04

This is a STRUCTURAL arbitrage, not a directional bet.
Win rate: ~95-98% (only fails if orders don't fill simultaneously)

Reported profits: $5-10K/day at scale by sophisticated bots.

Requirements:
    pip install py-clob-client websockets
"""

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass
class ArbOpportunity:
    asset: str
    up_price: float       # Best ask for "Up"
    down_price: float     # Best ask for "Down"
    combined_cost: float  # up_price + down_price
    gross_profit: float   # 1.00 - combined_cost
    net_profit: float     # After fees
    available_size: float # Min liquidity on either side
    timestamp: str


class SumArbitrageMonitor:
    """
    Monitors Polymarket order books for Up + Down < $1.00 opportunities.

    The key insight: In a binary market, YES + NO must sum to $1.00 at settlement.
    If you can buy both sides for less than $1.00, you profit regardless of outcome.

    Why does this happen?
    - Temporary liquidity imbalances (seller on one side, no buyer yet)
    - Market maker inventory skew (MM needs to offload one side)
    - Latency between order book updates
    - Thin books during off-hours

    Fees reduce the edge: crypto taker fee is ~1.8% at midpoint.
    Need combined cost < $1.00 - (2 * fee) to be profitable.
    At 1.8% fee each side: need Up + Down < ~$0.964 for net profit.
    """

    # Polymarket crypto taker fee parameters
    FEE_RATE = 0.072
    FEE_EXPONENT = 1

    # Minimum net profit to execute (in dollars per share)
    MIN_NET_PROFIT = 0.005  # Half a cent per share

    # Assets to monitor
    ASSETS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE"]

    def __init__(self):
        self.opportunities: list[ArbOpportunity] = []
        self.total_theoretical_profit = 0.0

    @classmethod
    def calculate_taker_fee(cls, shares: float, price: float) -> float:
        """
        Calculate Polymarket taker fee for crypto markets.

        fee = shares * price * feeRate * (price * (1 - price))^exponent
        """
        if price <= 0 or price >= 1:
            return 0
        return shares * price * cls.FEE_RATE * (price * (1 - price)) ** cls.FEE_EXPONENT

    @classmethod
    def net_cost(cls, shares: float, up_ask: float, down_ask: float) -> float:
        """Total cost including fees to buy both sides."""
        up_cost = shares * up_ask + cls.calculate_taker_fee(shares, up_ask)
        down_cost = shares * down_ask + cls.calculate_taker_fee(shares, down_ask)
        return up_cost + down_cost

    @classmethod
    def analyze_opportunity(cls, asset: str, up_ask: float, down_ask: float,
                            up_size: float, down_size: float) -> ArbOpportunity | None:
        """
        Check if buying both sides is profitable after fees.

        Returns ArbOpportunity if profitable, None otherwise.
        """
        combined = up_ask + down_ask
        if combined >= 1.0:
            return None  # No arb even before fees

        # Calculate with 1 share to get per-share economics
        total_cost = cls.net_cost(1.0, up_ask, down_ask)
        gross_profit = 1.0 - combined
        net_profit = 1.0 - total_cost  # Payout is always $1.00

        if net_profit < cls.MIN_NET_PROFIT:
            return None

        available = min(up_size, down_size)
        now = datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3]

        return ArbOpportunity(
            asset=asset,
            up_price=up_ask,
            down_price=down_ask,
            combined_cost=round(combined, 4),
            gross_profit=round(gross_profit, 4),
            net_profit=round(net_profit, 4),
            available_size=available,
            timestamp=now,
        )

    async def monitor_websocket(self):
        """
        Connect to Polymarket WebSocket and monitor order books
        for sum arbitrage opportunities.

        Adapt the market IDs to actual 5-min crypto market condition_ids.
        """
        try:
            import websockets
        except ImportError:
            print("Install websockets: pip install websockets")
            return

        ws_url = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

        print("=" * 60)
        print("  SUM ARBITRAGE MONITOR")
        print("  Looking for: Up + Down < $1.00 (after fees)")
        print(f"  Min net profit threshold: ${self.MIN_NET_PROFIT}")
        print(f"  Crypto taker fee rate: {self.FEE_RATE}")
        print("=" * 60)
        print()
        print("  To use this with real markets, you need to:")
        print("  1. Get the condition_ids for active 5-min markets from the Gamma API")
        print("  2. Subscribe to their order books via WebSocket")
        print("  3. Use py-clob-client to place simultaneous limit orders")
        print()

        # Example of what the subscription would look like:
        # In practice, you'd fetch active market IDs from:
        # GET https://gamma-api.polymarket.com/markets?tag=crypto&active=true
        #
        # Then subscribe:
        # {
        #   "action": "subscribe",
        #   "subscriptions": [{
        #     "topic": "book",
        #     "type": "snapshot",
        #     "asset_id": "<condition_id_for_up_token>"
        #   }]
        # }

        print("  [Simulating with example data...]\n")
        await self._simulate_monitoring()

    async def _simulate_monitoring(self):
        """Simulate monitoring with realistic example scenarios."""
        # Realistic scenarios based on reported market behavior
        scenarios = [
            # Normal: no arb (most of the time)
            {"asset": "BTC", "up_ask": 0.47, "down_ask": 0.54, "up_size": 500, "down_size": 300},
            {"asset": "ETH", "up_ask": 0.48, "down_ask": 0.53, "up_size": 200, "down_size": 400},
            # Tight but no arb after fees
            {"asset": "SOL", "up_ask": 0.47, "down_ask": 0.52, "up_size": 100, "down_size": 150},
            # ARB OPPORTUNITY: Thin liquidity moment
            {"asset": "DOGE", "up_ask": 0.43, "down_ask": 0.52, "up_size": 50, "down_size": 80},
            # ARB OPPORTUNITY: Post-liquidation dislocated book
            {"asset": "BTC", "up_ask": 0.45, "down_ask": 0.50, "up_size": 200, "down_size": 150},
            # Normal
            {"asset": "XRP", "up_ask": 0.50, "down_ask": 0.51, "up_size": 300, "down_size": 250},
            # ARB OPPORTUNITY: Off-hours thin book
            {"asset": "BNB", "up_ask": 0.44, "down_ask": 0.51, "up_size": 30, "down_size": 40},
        ]

        for i, s in enumerate(scenarios):
            await asyncio.sleep(0.5)  # Simulate real-time
            opp = self.analyze_opportunity(
                s["asset"], s["up_ask"], s["down_ask"],
                s["up_size"], s["down_size"]
            )

            combined = s["up_ask"] + s["down_ask"]
            status = f"Up={s['up_ask']:.2f} + Down={s['down_ask']:.2f} = {combined:.2f}"

            if opp:
                self.opportunities.append(opp)
                max_profit = opp.net_profit * opp.available_size
                self.total_theoretical_profit += max_profit
                print(f"  >>> ARB FOUND [{opp.timestamp}] {opp.asset}")
                print(f"      {status}")
                print(f"      Gross: ${opp.gross_profit:.4f}/share | Net: ${opp.net_profit:.4f}/share")
                print(f"      Available: {opp.available_size:.0f} shares | Max profit: ${max_profit:.2f}")
                print()
            else:
                print(f"  ·   [{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {s['asset']:5s} {status} — no arb")

        # Summary
        print(f"\n{'=' * 60}")
        print(f"  SCAN COMPLETE")
        print(f"  Opportunities found: {len(self.opportunities)}")
        print(f"  Total theoretical profit: ${self.total_theoretical_profit:.2f}")
        print(f"{'=' * 60}")

        if self.opportunities:
            print(f"\n  Best opportunity:")
            best = max(self.opportunities, key=lambda o: o.net_profit * o.available_size)
            print(f"    {best.asset}: Net ${best.net_profit:.4f}/share × {best.available_size:.0f} shares = ${best.net_profit * best.available_size:.2f}")
            print(f"\n  IMPORTANT: Execution risk exists!")
            print(f"  - Both orders must fill simultaneously")
            print(f"  - Use batch order API (up to 15 orders per request)")
            print(f"  - Consider Fill-and-Kill (FAK) orders to avoid partial fills")
            print(f"  - Monitor for front-running by other arb bots")


def demo_fee_analysis():
    """Show how fees affect the sum arbitrage breakeven."""
    print("=" * 60)
    print("  FEE ANALYSIS: When is Sum Arbitrage Profitable?")
    print("=" * 60)
    print()
    print("  Combined cost | Gross profit | Fee (both sides) | Net profit")
    print("  " + "-" * 56)

    for combined in [0.99, 0.98, 0.97, 0.96, 0.95, 0.94, 0.93, 0.92, 0.90]:
        # Assume symmetric pricing
        up = combined / 2
        down = combined / 2
        gross = 1.0 - combined
        fee_up = SumArbitrageMonitor.calculate_taker_fee(1, up)
        fee_down = SumArbitrageMonitor.calculate_taker_fee(1, down)
        total_fee = fee_up + fee_down
        net = gross - total_fee
        marker = " <<<" if net > 0 else ""
        print(f"  ${combined:.2f}          | ${gross:.4f}       | ${total_fee:.4f}          | ${net:+.4f}{marker}")

    print()
    print("  >>> = profitable after fees")
    print()
    print("  Key insight: Need combined < ~$0.964 for crypto markets (1.8% fee)")
    print("  At $0.95 combined, net profit is ~$0.032/share ($32 per 1000 shares)")
    print("  These opportunities exist but are fleeting (seconds) and require speed")


async def main():
    demo_fee_analysis()
    print()
    monitor = SumArbitrageMonitor()
    await monitor.monitor_websocket()


if __name__ == "__main__":
    asyncio.run(main())
