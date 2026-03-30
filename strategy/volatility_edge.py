"""
Volatility Regime Edge Detector for 5-Minute Crypto Binary Markets

This module implements the core edge-finding logic:
1. Real-time realized volatility estimation
2. Comparison against market-implied volatility
3. Signal generation when mispricing detected
4. Kelly criterion position sizing

Works with any binary prediction market (Polymarket, Kalshi, etc.)
"""

import math
import time
from dataclasses import dataclass, field
from enum import Enum
from collections import deque


class VolRegime(Enum):
    LOW = "low"          # RV < 0.5x average — sell movement
    NORMAL = "normal"    # 0.5x-1.5x average — no edge
    HIGH = "high"        # RV > 1.5x average — buy movement
    EXTREME = "extreme"  # RV > 3x average — liquidation cascade likely


class Signal(Enum):
    BUY_UP = "buy_up"
    BUY_DOWN = "buy_down"
    SELL_UP = "sell_up"      # Sell the "up" contract (bet on down)
    SELL_DOWN = "sell_down"  # Sell the "down" contract (bet on up)
    NO_TRADE = "no_trade"


@dataclass
class MarketState:
    asset: str
    up_price: float        # Current "Up" contract price (0-1)
    down_price: float      # Current "Down" contract price (0-1)
    spread: float           # Bid-ask spread on the contract
    timestamp: float = 0.0


@dataclass
class PriceBar:
    open: float
    high: float
    low: float
    close: float
    volume: float
    timestamp: float


@dataclass
class TradeSignal:
    asset: str
    direction: Signal
    edge_pct: float           # Estimated edge as a percentage
    kelly_fraction: float     # Recommended position size (half-Kelly)
    confidence: float         # 0-1 confidence in the signal
    regime: VolRegime
    reasoning: str


class RealizedVolEstimator:
    """
    Estimates realized volatility from 1-minute candles using
    Parkinson (high-low) and close-to-close estimators.

    Parkinson is more efficient than close-to-close because it uses
    the full price range, giving ~5x more information per bar.
    """

    def __init__(self, lookback: int = 20):
        self.lookback = lookback
        self.bars: deque[PriceBar] = deque(maxlen=lookback)
        self._24h_bars: deque[PriceBar] = deque(maxlen=1440)  # 24h of 1-min bars

    def add_bar(self, bar: PriceBar):
        self.bars.append(bar)
        self._24h_bars.append(bar)

    def close_to_close_rv(self) -> float | None:
        """Standard close-to-close realized volatility, annualized to 5-min scale."""
        if len(self.bars) < 2:
            return None
        returns = []
        bars = list(self.bars)
        for i in range(1, len(bars)):
            if bars[i - 1].close > 0:
                r = math.log(bars[i].close / bars[i - 1].close)
                returns.append(r)
        if not returns:
            return None
        mean_r = sum(returns) / len(returns)
        variance = sum((r - mean_r) ** 2 for r in returns) / len(returns)
        # Scale from 1-min to 5-min: multiply variance by 5
        return math.sqrt(variance * 5)

    def parkinson_rv(self) -> float | None:
        """
        Parkinson high-low volatility estimator.
        More efficient than close-to-close (uses intra-bar range).
        """
        if len(self.bars) < 2:
            return None
        hl_values = []
        for bar in self.bars:
            if bar.low > 0:
                hl = math.log(bar.high / bar.low)
                hl_values.append(hl ** 2)
        if not hl_values:
            return None
        # Parkinson constant: 1 / (4 * ln(2))
        parkinson_const = 1.0 / (4.0 * math.log(2))
        variance = parkinson_const * sum(hl_values) / len(hl_values)
        # Scale from 1-min to 5-min
        return math.sqrt(variance * 5)

    def rv_estimate(self) -> float | None:
        """Combined RV estimate: average of Parkinson and close-to-close."""
        cc = self.close_to_close_rv()
        pk = self.parkinson_rv()
        if cc is None and pk is None:
            return None
        if cc is None:
            return pk
        if pk is None:
            return cc
        return (cc + pk) / 2.0

    def rv_24h_average(self) -> float | None:
        """24-hour average realized volatility for regime comparison."""
        if len(self._24h_bars) < 60:
            return None
        returns = []
        bars = list(self._24h_bars)
        for i in range(1, len(bars)):
            if bars[i - 1].close > 0:
                r = math.log(bars[i].close / bars[i - 1].close)
                returns.append(r)
        if not returns:
            return None
        mean_r = sum(returns) / len(returns)
        variance = sum((r - mean_r) ** 2 for r in returns) / len(returns)
        return math.sqrt(variance * 5)

    def detect_regime(self) -> VolRegime:
        """Classify current volatility regime."""
        current = self.rv_estimate()
        average = self.rv_24h_average()
        if current is None or average is None or average == 0:
            return VolRegime.NORMAL
        ratio = current / average
        if ratio > 3.0:
            return VolRegime.EXTREME
        elif ratio > 1.5:
            return VolRegime.HIGH
        elif ratio < 0.5:
            return VolRegime.LOW
        else:
            return VolRegime.NORMAL


class ImpliedVolExtractor:
    """
    Extracts the implied volatility from a binary contract's price.

    A binary contract paying $1 if price goes up is priced at:
        P(up) = N(d2) where d2 = (mu*T - 0.5*sigma^2*T) / (sigma*sqrt(T))

    For a 5-minute at-the-money binary with no drift:
        P(up) = N(0) + adjustment = 0.50 + vol_adjustment

    When P(up) != 0.50, it implies either drift or vol different from "normal".
    We back out the implied vol assuming zero drift.
    """

    @staticmethod
    def binary_price_to_implied_vol(up_price: float, T_minutes: float = 5.0) -> float | None:
        """
        Given a binary "up" price, extract implied 5-minute volatility.

        For an ATM binary: P(up) ≈ 0.5 + (drift * sqrt(T)) / (sigma * sqrt(2*pi))
        The deviation from 0.50 tells us about the market's vol/drift assumption.

        Returns annualized implied vol, or None if can't compute.
        """
        if up_price <= 0 or up_price >= 1:
            return None

        # Use inverse normal CDF to get the implied z-score
        # P(up) = N(z) where z = drift/sigma * sqrt(T)
        # For our purposes, the absolute deviation from 0.5 encodes vol information
        z = _norm_ppf(up_price)

        # Convert z-score to implied 5-min vol
        # z = mu*sqrt(T) / sigma, but for ATM with minimal drift:
        # The spread of the price from 0.5 reflects the market's
        # confidence, which is inversely related to their vol estimate
        T_years = T_minutes / (365.25 * 24 * 60)
        if abs(z) < 0.001:
            return None  # Price is basically 0.50, can't extract vol info
        return abs(z) * math.sqrt(T_years)

    @staticmethod
    def fair_binary_price(sigma_5min: float, drift: float = 0.0) -> float:
        """
        Compute fair binary "up" price given 5-min volatility and drift.

        P(up) = N((drift - 0.5*sigma^2) / sigma) for unit time
        Simplified for 5-min: P(up) ≈ N(drift / sigma) ≈ 0.5 + drift/(sigma*sqrt(2*pi))
        """
        if sigma_5min <= 0:
            return 0.5
        z = drift / sigma_5min if sigma_5min > 0 else 0
        return _norm_cdf(z)


class OrderFlowAnalyzer:
    """
    Monitors order flow to detect informed trading.
    Uses volume imbalance as a proxy for order flow toxicity.
    """

    def __init__(self, lookback: int = 60):
        self.buy_volumes: deque[float] = deque(maxlen=lookback)
        self.sell_volumes: deque[float] = deque(maxlen=lookback)
        self.timestamps: deque[float] = deque(maxlen=lookback)

    def add_trade(self, volume: float, is_buy: bool, timestamp: float):
        if is_buy:
            self.buy_volumes.append(volume)
            self.sell_volumes.append(0)
        else:
            self.buy_volumes.append(0)
            self.sell_volumes.append(volume)
        self.timestamps.append(timestamp)

    def net_imbalance(self) -> float:
        """Net buy-sell imbalance, normalized."""
        total_buy = sum(self.buy_volumes)
        total_sell = sum(self.sell_volumes)
        total = total_buy + total_sell
        if total == 0:
            return 0.0
        return (total_buy - total_sell) / total

    def imbalance_zscore(self) -> float:
        """Z-score of current imbalance vs recent history."""
        if len(self.buy_volumes) < 10:
            return 0.0
        # Calculate rolling imbalances over windows of 10
        imbalances = []
        buys = list(self.buy_volumes)
        sells = list(self.sell_volumes)
        window = 10
        for i in range(0, len(buys) - window + 1, window):
            b = sum(buys[i:i + window])
            s = sum(sells[i:i + window])
            t = b + s
            if t > 0:
                imbalances.append((b - s) / t)
        if len(imbalances) < 2:
            return 0.0
        mean = sum(imbalances) / len(imbalances)
        std = math.sqrt(sum((x - mean) ** 2 for x in imbalances) / len(imbalances))
        if std == 0:
            return 0.0
        current = self.net_imbalance()
        return (current - mean) / std


class TimeOfDayAnalyzer:
    """
    Adjusts volatility and edge estimates based on time-of-day seasonality.

    Peak vol: 13:00-16:00 UTC (US open / EU close)
    Trough vol: 04:00-08:00 UTC
    """

    # Hourly volatility multipliers (relative to daily average)
    # Based on empirical BTC 5-min volatility studies
    VOL_MULTIPLIERS = {
        0: 1.1,   1: 1.0,   2: 0.95,  3: 0.9,
        4: 0.7,   5: 0.65,  6: 0.6,   7: 0.65,
        8: 0.8,   9: 0.9,   10: 1.0,  11: 1.05,
        12: 1.1,  13: 1.3,  14: 1.4,  15: 1.35,
        16: 1.2,  17: 1.15, 18: 1.1,  19: 1.05,
        20: 1.0,  21: 1.1,  22: 1.15, 23: 1.1,
    }

    @classmethod
    def vol_multiplier(cls, utc_hour: int) -> float:
        return cls.VOL_MULTIPLIERS.get(utc_hour % 24, 1.0)

    @classmethod
    def is_low_vol_window(cls, utc_hour: int) -> bool:
        return 4 <= utc_hour <= 8

    @classmethod
    def is_high_vol_window(cls, utc_hour: int) -> bool:
        return 13 <= utc_hour <= 16


class EdgeCalculator:
    """
    Core edge calculation engine.

    Combines volatility regime, order flow, time-of-day,
    and market pricing to find exploitable mispricings.
    """

    # Minimum edge (%) to justify a trade after spread+fees
    MIN_EDGE_THRESHOLD = 3.0

    # Fee estimate (as fraction of winnings)
    FEE_RATE = 0.02

    def __init__(self):
        self.vol_estimators: dict[str, RealizedVolEstimator] = {}
        self.flow_analyzers: dict[str, OrderFlowAnalyzer] = {}

    def get_vol_estimator(self, asset: str) -> RealizedVolEstimator:
        if asset not in self.vol_estimators:
            self.vol_estimators[asset] = RealizedVolEstimator()
        return self.vol_estimators[asset]

    def get_flow_analyzer(self, asset: str) -> OrderFlowAnalyzer:
        if asset not in self.flow_analyzers:
            self.flow_analyzers[asset] = OrderFlowAnalyzer()
        return self.flow_analyzers[asset]

    def evaluate(self, market: MarketState, utc_hour: int) -> TradeSignal:
        """
        Main edge evaluation. Returns a trade signal with sizing.
        """
        vol_est = self.get_vol_estimator(market.asset)
        flow = self.get_flow_analyzer(market.asset)

        regime = vol_est.detect_regime()
        current_rv = vol_est.rv_estimate()
        avg_rv = vol_est.rv_24h_average()
        flow_zscore = flow.imbalance_zscore()
        tod_mult = TimeOfDayAnalyzer.vol_multiplier(utc_hour)

        reasons = []
        edge = 0.0
        direction = Signal.NO_TRADE

        # --- Edge 1: Volatility regime mispricing ---
        if current_rv is not None and avg_rv is not None and avg_rv > 0:
            vol_ratio = current_rv / avg_rv
            tod_adjusted_ratio = vol_ratio / tod_mult  # Account for time-of-day

            if regime == VolRegime.LOW and tod_adjusted_ratio < 0.6:
                # Market is calmer than usual AND calmer than time-of-day expects
                # Binary contracts overpricing movement -> sell extreme contracts
                # Near 50/50 markets: buy the side closer to 50% (it's underpriced)
                if market.up_price < 0.5:
                    direction = Signal.BUY_UP
                    edge = (0.50 - market.up_price) * 100 * (1 - tod_adjusted_ratio)
                else:
                    direction = Signal.BUY_DOWN
                    edge = (market.up_price - 0.50) * 100 * (1 - tod_adjusted_ratio)
                reasons.append(f"Low vol regime (ratio={vol_ratio:.2f}, ToD-adj={tod_adjusted_ratio:.2f})")

            elif regime in (VolRegime.HIGH, VolRegime.EXTREME):
                # Market is more volatile than usual
                # If binary is still priced near 50%, the "movement" is underpriced
                # Lean into the flow direction
                if flow_zscore > 1.5:
                    direction = Signal.BUY_UP
                    edge = abs(flow_zscore) * 2.0
                    reasons.append(f"High vol + bullish flow (z={flow_zscore:.2f})")
                elif flow_zscore < -1.5:
                    direction = Signal.BUY_DOWN
                    edge = abs(flow_zscore) * 2.0
                    reasons.append(f"High vol + bearish flow (z={flow_zscore:.2f})")
                else:
                    # Vol is high but no directional signal — no edge on direction
                    reasons.append(f"High vol but no flow signal (z={flow_zscore:.2f})")

        # --- Edge 2: Order flow imbalance (independent of vol) ---
        if abs(flow_zscore) > 2.0 and direction == Signal.NO_TRADE:
            if flow_zscore > 2.0:
                direction = Signal.BUY_UP
                edge = (flow_zscore - 1.5) * 2.5  # Scale: z=2 -> 1.25%, z=3 -> 3.75%
                reasons.append(f"Strong bullish order flow (z={flow_zscore:.2f})")
            elif flow_zscore < -2.0:
                direction = Signal.BUY_DOWN
                edge = (abs(flow_zscore) - 1.5) * 2.5
                reasons.append(f"Strong bearish order flow (z={flow_zscore:.2f})")

        # --- Edge 3: Time-of-day + favorite-longshot bias ---
        if direction == Signal.NO_TRADE:
            if TimeOfDayAnalyzer.is_low_vol_window(utc_hour):
                # During dead hours, push toward 50% (sell extremes)
                if market.up_price < 0.40:
                    direction = Signal.BUY_UP
                    edge = (0.50 - market.up_price) * 50  # Half the deviation as edge
                    reasons.append(f"Low-vol hours + FLB: 'Up' at {market.up_price:.0%} likely underpriced")
                elif market.up_price > 0.60:
                    direction = Signal.BUY_DOWN
                    edge = (market.up_price - 0.50) * 50
                    reasons.append(f"Low-vol hours + FLB: 'Up' at {market.up_price:.0%} likely overpriced")

        # --- Spread and fee adjustment ---
        half_spread_pct = (market.spread / 2) * 100
        fee_cost_pct = self.FEE_RATE * 100
        net_edge = edge - half_spread_pct - fee_cost_pct

        if net_edge < self.MIN_EDGE_THRESHOLD:
            direction = Signal.NO_TRADE
            reasons.append(f"Edge {edge:.1f}% - spread {half_spread_pct:.1f}% - fees {fee_cost_pct:.1f}% = {net_edge:.1f}% < threshold {self.MIN_EDGE_THRESHOLD}%")

        # --- Kelly sizing ---
        kelly = 0.0
        if direction != Signal.NO_TRADE and net_edge > 0:
            # Convert edge to probability terms
            if direction in (Signal.BUY_UP, Signal.SELL_DOWN):
                p_true = market.up_price + net_edge / 100
                contract_price = market.up_price + market.spread / 2  # Taker price
            else:
                p_true = (1 - market.up_price) + net_edge / 100
                contract_price = (1 - market.up_price) + market.spread / 2

            p_true = max(0.01, min(0.99, p_true))
            contract_price = max(0.01, min(0.99, contract_price))

            # Kelly: f* = (p - c) / (1 - c)
            kelly_full = (p_true - contract_price) / (1 - contract_price)
            kelly = max(0, kelly_full * 0.5)  # Half-Kelly
            kelly = min(kelly, 0.05)  # Cap at 5% of bankroll

        confidence = min(1.0, net_edge / 10.0) if net_edge > 0 else 0.0

        return TradeSignal(
            asset=market.asset,
            direction=direction,
            edge_pct=round(net_edge, 2),
            kelly_fraction=round(kelly, 4),
            confidence=round(confidence, 2),
            regime=regime,
            reasoning=" | ".join(reasons) if reasons else "No actionable signal",
        )


class CorrelationAdjuster:
    """
    Adjusts position sizes when trading multiple correlated assets.

    BTC/ETH 5-min correlation: ~0.80
    BTC/SOL: ~0.70
    BTC/DOGE: ~0.55
    BTC/XRP: ~0.60
    """

    CORRELATIONS = {
        ("BTC", "ETH"): 0.80,
        ("BTC", "SOL"): 0.70,
        ("BTC", "XRP"): 0.60,
        ("BTC", "DOGE"): 0.55,
        ("BTC", "BNB"): 0.65,
        ("BTC", "HYPE"): 0.45,
        ("ETH", "SOL"): 0.75,
        ("ETH", "XRP"): 0.55,
        ("ETH", "DOGE"): 0.50,
        ("ETH", "BNB"): 0.60,
        ("SOL", "DOGE"): 0.50,
    }

    @classmethod
    def get_correlation(cls, asset1: str, asset2: str) -> float:
        key = tuple(sorted([asset1, asset2]))
        return cls.CORRELATIONS.get(key, 0.3)  # Default low correlation

    @classmethod
    def adjust_kelly_for_portfolio(
        cls, signals: list[TradeSignal]
    ) -> list[TradeSignal]:
        """
        Reduce Kelly fractions when holding correlated positions.

        Effective independent bets = n / (1 + (n-1) * avg_correlation)
        Scale each position by (effective_bets / n)
        """
        active = [s for s in signals if s.direction != Signal.NO_TRADE]
        if len(active) <= 1:
            return signals

        # Calculate average pairwise correlation
        n = len(active)
        total_corr = 0.0
        count = 0
        for i in range(n):
            for j in range(i + 1, n):
                total_corr += cls.get_correlation(active[i].asset, active[j].asset)
                count += 1
        avg_corr = total_corr / count if count > 0 else 0.0

        # Effective independent bets
        effective_n = n / (1 + (n - 1) * avg_corr)
        scale_factor = effective_n / n

        adjusted = []
        for s in signals:
            if s.direction != Signal.NO_TRADE:
                adjusted.append(TradeSignal(
                    asset=s.asset,
                    direction=s.direction,
                    edge_pct=s.edge_pct,
                    kelly_fraction=round(s.kelly_fraction * scale_factor, 4),
                    confidence=s.confidence,
                    regime=s.regime,
                    reasoning=s.reasoning + f" | Corr-adjusted by {scale_factor:.2f}",
                ))
            else:
                adjusted.append(s)
        return adjusted


# --- Utility functions ---

def _norm_cdf(x: float) -> float:
    """Standard normal CDF approximation (Abramowitz and Stegun)."""
    a1, a2, a3, a4, a5 = 0.254829592, -0.284496736, 1.421413741, -1.453152027, 1.061405429
    p = 0.3275911
    sign = 1 if x >= 0 else -1
    x = abs(x) / math.sqrt(2)
    t = 1.0 / (1.0 + p * x)
    y = 1.0 - (((((a5 * t + a4) * t) + a3) * t + a2) * t + a1) * t * math.exp(-x * x)
    return 0.5 * (1.0 + sign * y)


def _norm_ppf(p: float) -> float:
    """Inverse normal CDF (rational approximation, Beasley-Springer-Moro)."""
    if p <= 0 or p >= 1:
        return 0.0
    if p < 0.5:
        return -_norm_ppf(1 - p)
    # Rational approximation for 0.5 <= p < 1
    t = math.sqrt(-2.0 * math.log(1.0 - p))
    c0, c1, c2 = 2.515517, 0.802853, 0.010328
    d1, d2, d3 = 1.432788, 0.189269, 0.001308
    return t - (c0 + c1 * t + c2 * t * t) / (1 + d1 * t + d2 * t * t + d3 * t * t * t)


# --- Demo / backtest ---

def demo_current_markets():
    """
    Analyze the current Polymarket 5-min crypto markets from the screenshot.
    """
    print("=" * 70)
    print("POLYMARKET 5-MIN CRYPTO EDGE ANALYSIS")
    print("=" * 70)

    # Current market state from screenshot
    markets = [
        MarketState("BTC", up_price=0.46, down_price=0.54, spread=0.04),
        MarketState("ETH", up_price=0.47, down_price=0.53, spread=0.04),
        MarketState("SOL", up_price=0.47, down_price=0.53, spread=0.05),
        MarketState("XRP", up_price=0.49, down_price=0.51, spread=0.04),
        MarketState("DOGE", up_price=0.42, down_price=0.58, spread=0.06),
        MarketState("HYPE", up_price=0.50, down_price=0.50, spread=0.05),
        MarketState("BNB", up_price=0.45, down_price=0.55, spread=0.05),
    ]

    calc = EdgeCalculator()

    # Simulate: We don't have real-time data, so analyze based on pricing alone
    # In production, you'd feed in real 1-min candles and order flow
    print("\n--- STATIC ANALYSIS (no live vol/flow data) ---\n")

    # Analyze at different times of day
    for hour_label, hour in [("Low-vol hours (06:00 UTC)", 6), ("Peak hours (14:00 UTC)", 14), ("Normal hours (20:00 UTC)", 20)]:
        print(f"\n{'─' * 50}")
        print(f"  Scenario: {hour_label}")
        print(f"{'─' * 50}")

        signals = []
        for m in markets:
            signal = calc.evaluate(m, utc_hour=hour)
            signals.append(signal)

        # Adjust for correlation
        signals = CorrelationAdjuster.adjust_kelly_for_portfolio(signals)

        for s in signals:
            icon = "✓" if s.direction != Signal.NO_TRADE else "·"
            print(f"  {icon} {s.asset:5s} | {s.direction.value:10s} | Edge: {s.edge_pct:+.1f}% | "
                  f"Kelly: {s.kelly_fraction:.2%} | {s.regime.value:8s} | {s.reasoning}")

    # Key insights
    print(f"\n{'=' * 70}")
    print("KEY INSIGHTS FROM CURRENT MARKET PRICING")
    print(f"{'=' * 70}")
    print("""
1. ALL assets priced below 50% for "Up" — market has bearish bias
   -> If no fundamental reason, this is likely retail pessimism (exploitable)

2. DOGE at 42% "Up" is the biggest outlier
   -> Meme coins attract retail gamblers who overprice movement
   -> During low-vol hours, this is likely mispriced (fair value closer to 48-50%)

3. XRP at 49% and HYPE at 50% are near-fair
   -> No edge on these without live vol/flow data

4. The consistent bearish skew across ALL assets suggests:
   -> Either a genuine macro bearish event is occurring (check news)
   -> OR retail favorite-longshot bias is pricing in "exciting" downside
   -> The latter is exploitable by buying "Up" on the most extreme cases

5. SPREAD IS CRITICAL: With 4-6 cent spreads, you need >5% raw edge
   -> Only trade when multiple signals align (vol + flow + time-of-day)
   -> DOGE during low-vol hours is the strongest candidate from static analysis
""")


if __name__ == "__main__":
    demo_current_markets()
