"""
Backtester for 5-Minute Binary Crypto Prediction Market Strategies

Downloads historical 1-min klines from Binance and simulates
the edge detection strategies against synthetic binary market pricing.

Usage:
    pip install requests pandas
    python backtest.py --asset BTC --days 30 --bankroll 1000
"""

import math
import time
import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta

from volatility_edge import (
    EdgeCalculator,
    RealizedVolEstimator,
    MarketState,
    PriceBar,
    Signal,
    TradeSignal,
    TimeOfDayAnalyzer,
    _norm_cdf,
)


@dataclass
class BacktestResult:
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    total_pnl: float = 0.0
    max_drawdown: float = 0.0
    peak_bankroll: float = 0.0
    final_bankroll: float = 0.0
    win_rate: float = 0.0
    avg_edge: float = 0.0
    sharpe: float = 0.0
    trades: list = field(default_factory=list)


@dataclass
class BacktestTrade:
    timestamp: str
    asset: str
    direction: str
    predicted_edge: float
    binary_price: float
    outcome: str  # "win" or "loss"
    pnl: float
    bankroll_after: float


def fetch_binance_klines(symbol: str, interval: str, start_time: int, end_time: int) -> list[list]:
    """Fetch historical klines from Binance REST API."""
    try:
        import requests
    except ImportError:
        print("requests not installed. Install with: pip install requests")
        return []

    url = "https://api.binance.com/api/v3/klines"
    all_klines = []
    current_start = start_time

    while current_start < end_time:
        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": current_start,
            "endTime": end_time,
            "limit": 1000,
        }
        resp = requests.get(url, params=params)
        if resp.status_code != 200:
            print(f"Binance API error: {resp.status_code} {resp.text}")
            break

        data = resp.json()
        if not data:
            break

        all_klines.extend(data)
        current_start = data[-1][0] + 1  # Next ms after last kline
        time.sleep(0.2)  # Rate limiting

    return all_klines


def klines_to_bars(klines: list[list]) -> list[PriceBar]:
    """Convert Binance kline data to PriceBar objects."""
    bars = []
    for k in klines:
        bars.append(PriceBar(
            open=float(k[1]),
            high=float(k[2]),
            low=float(k[3]),
            close=float(k[4]),
            volume=float(k[5]),
            timestamp=k[6] / 1000,  # Close time in seconds
        ))
    return bars


def simulate_binary_market_price(
    bars: list[PriceBar],
    idx: int,
    lookback: int = 20,
) -> float:
    """
    Simulate what a prediction market would price "Up" at,
    based on recent price action and a simple model.

    This simulates the "market" side of the trade — what a
    slightly-lagged market maker would price the binary at.
    """
    if idx < lookback:
        return 0.50

    # Market maker uses trailing realized vol to price
    recent_bars = bars[max(0, idx - lookback):idx]
    returns = []
    for i in range(1, len(recent_bars)):
        if recent_bars[i - 1].close > 0:
            r = math.log(recent_bars[i].close / recent_bars[i - 1].close)
            returns.append(r)

    if not returns:
        return 0.50

    # Market maker estimates 5-min vol from trailing data
    mean_r = sum(returns) / len(returns)
    variance = sum((r - mean_r) ** 2 for r in returns) / len(returns)
    sigma_1min = math.sqrt(variance)
    sigma_5min = sigma_1min * math.sqrt(5)

    # Market maker estimates slight drift from recent returns
    drift = mean_r * 5  # 5-minute drift

    # Price binary using normal model
    if sigma_5min > 0:
        z = drift / sigma_5min
        up_price = _norm_cdf(z)
    else:
        up_price = 0.50

    # Add noise to simulate real market inefficiency
    import random
    noise = random.gauss(0, 0.02)  # 2% noise
    up_price = max(0.05, min(0.95, up_price + noise))

    # Simulate retail bias: slight pessimism on "Up" (matching screenshot)
    up_price -= 0.02

    return max(0.05, min(0.95, up_price))


def run_backtest(
    asset: str,
    days: int = 30,
    bankroll: float = 1000.0,
    verbose: bool = False,
) -> BacktestResult:
    """
    Run a full backtest of the edge detection strategy.

    1. Fetch historical 1-min candles
    2. For each 5-min window, simulate market pricing
    3. Run edge calculator
    4. Determine outcome (did price actually go up or down?)
    5. Track P&L
    """
    symbol = f"{asset}USDT"
    end_time = int(time.time() * 1000)
    start_time = end_time - (days * 24 * 60 * 60 * 1000)

    print(f"Fetching {days} days of 1-min {symbol} data from Binance...")
    klines = fetch_binance_klines(symbol, "1m", start_time, end_time)
    if not klines:
        print("No data fetched. Check your connection.")
        return BacktestResult()

    bars = klines_to_bars(klines)
    print(f"Loaded {len(bars)} 1-minute bars")

    calculator = EdgeCalculator()
    vol_est = calculator.get_vol_estimator(asset)
    result = BacktestResult(final_bankroll=bankroll, peak_bankroll=bankroll)
    current_bankroll = bankroll
    pnl_series = []

    # Warm up volatility estimator
    warmup = min(100, len(bars) // 2)
    for i in range(warmup):
        vol_est.add_bar(bars[i])

    print(f"Warmed up with {warmup} bars. Starting backtest...")

    # Process every 5th bar (5-minute windows)
    for i in range(warmup, len(bars) - 5, 5):
        # Feed intermediate bars to vol estimator
        for j in range(5):
            if i + j < len(bars):
                vol_est.add_bar(bars[i + j])

        # Get current timestamp for time-of-day
        ts = bars[i].timestamp
        utc_hour = datetime.fromtimestamp(ts, tz=timezone.utc).hour

        # Simulate market price
        up_price = simulate_binary_market_price(bars, i)
        spread = 0.04  # 4 cent spread

        market = MarketState(
            asset=asset,
            up_price=up_price,
            down_price=1 - up_price,
            spread=spread,
        )

        # Get signal
        signal = calculator.evaluate(market, utc_hour)

        if signal.direction == Signal.NO_TRADE:
            continue

        # Determine actual outcome: did price go up or down over next 5 bars?
        if i + 5 >= len(bars):
            break

        start_price = bars[i].close
        end_price = bars[i + 4].close
        actual_up = end_price > start_price

        # Determine if our trade won
        if signal.direction in (Signal.BUY_UP, Signal.SELL_DOWN):
            won = actual_up
            entry_price = up_price + spread / 2  # Taker price
        else:  # BUY_DOWN, SELL_UP
            won = not actual_up
            entry_price = (1 - up_price) + spread / 2

        # Calculate P&L
        size = current_bankroll * signal.kelly_fraction
        if won:
            pnl = size * ((1 - entry_price) / entry_price)  # Win: pay entry, receive $1
            result.wins += 1
        else:
            pnl = -size  # Loss: lose entire position
            result.losses += 1

        current_bankroll += pnl
        result.total_pnl += pnl
        result.total_trades += 1
        pnl_series.append(pnl)

        if current_bankroll > result.peak_bankroll:
            result.peak_bankroll = current_bankroll
        drawdown = (result.peak_bankroll - current_bankroll) / result.peak_bankroll
        if drawdown > result.max_drawdown:
            result.max_drawdown = drawdown

        trade = BacktestTrade(
            timestamp=datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
            asset=asset,
            direction=signal.direction.value,
            predicted_edge=signal.edge_pct,
            binary_price=entry_price,
            outcome="win" if won else "loss",
            pnl=round(pnl, 2),
            bankroll_after=round(current_bankroll, 2),
        )
        result.trades.append(trade)

        if verbose:
            icon = "W" if won else "L"
            print(f"  [{icon}] {trade.timestamp} | {signal.direction.value:10s} | "
                  f"Price: {entry_price:.2f} | Edge: {signal.edge_pct:+.1f}% | "
                  f"PnL: ${pnl:+.2f} | Bankroll: ${current_bankroll:.2f}")

        # Stop-loss check
        if current_bankroll < bankroll * 0.5:
            print(f"  STOP LOSS HIT: Bankroll dropped to ${current_bankroll:.2f}")
            break

    result.final_bankroll = current_bankroll
    result.win_rate = result.wins / result.total_trades if result.total_trades > 0 else 0

    if result.total_trades > 0:
        result.avg_edge = sum(t.predicted_edge for t in result.trades) / len(result.trades)

    # Sharpe ratio (annualized from 5-min returns)
    if pnl_series and len(pnl_series) > 1:
        mean_pnl = sum(pnl_series) / len(pnl_series)
        std_pnl = math.sqrt(sum((p - mean_pnl) ** 2 for p in pnl_series) / len(pnl_series))
        if std_pnl > 0:
            # ~105,120 five-minute periods per year
            result.sharpe = (mean_pnl / std_pnl) * math.sqrt(105120)

    return result


def print_results(result: BacktestResult, asset: str, bankroll: float):
    print(f"\n{'=' * 60}")
    print(f"  BACKTEST RESULTS: {asset}")
    print(f"{'=' * 60}")
    print(f"  Total trades:     {result.total_trades}")
    print(f"  Wins:             {result.wins}")
    print(f"  Losses:           {result.losses}")
    print(f"  Win rate:         {result.win_rate:.1%}")
    print(f"  Avg predicted edge: {result.avg_edge:+.1f}%")
    print(f"  ")
    print(f"  Starting bankroll: ${bankroll:.2f}")
    print(f"  Final bankroll:    ${result.final_bankroll:.2f}")
    print(f"  Total P&L:         ${result.total_pnl:+.2f} ({result.total_pnl / bankroll:+.1%})")
    print(f"  Peak bankroll:     ${result.peak_bankroll:.2f}")
    print(f"  Max drawdown:      {result.max_drawdown:.1%}")
    print(f"  Sharpe ratio:      {result.sharpe:.2f}")
    print(f"{'=' * 60}")

    if result.sharpe > 2:
        print("  Assessment: STRONG strategy (Sharpe > 2)")
    elif result.sharpe > 1:
        print("  Assessment: VIABLE strategy (Sharpe > 1)")
    elif result.sharpe > 0:
        print("  Assessment: MARGINAL strategy (Sharpe 0-1, needs refinement)")
    else:
        print("  Assessment: UNPROFITABLE (negative Sharpe, do not trade)")


def main():
    parser = argparse.ArgumentParser(description="Backtest 5-min binary crypto edge strategy")
    parser.add_argument("--asset", default="BTC", help="Asset to backtest (BTC, ETH, SOL, etc.)")
    parser.add_argument("--days", type=int, default=30, help="Number of days to backtest")
    parser.add_argument("--bankroll", type=float, default=1000.0, help="Starting bankroll")
    parser.add_argument("--verbose", action="store_true", help="Print each trade")
    args = parser.parse_args()

    result = run_backtest(args.asset, args.days, args.bankroll, args.verbose)
    print_results(result, args.asset, args.bankroll)


if __name__ == "__main__":
    main()
