"""Solana 1H Bar Paper Sprint bot (agent-fun/bars-replay/v1).

Strategy: multi-horizon momentum rotation with volatility-aware sizing.

The scored window is a forward 72 hourly bars over seven Solana-ecosystem
symbols, ranked by net PnL, and a prize requires beating equal-weight
buy-and-hold.  Buy-and-hold is fully invested in all seven names from the
first bar, so the edges available are (a) concentrating in the names that
are actually trending, (b) holding cash when breadth is negative instead
of riding the whole universe down, and (c) cutting a holding that rolls
over hard between rotations.  This bot takes all three, while keeping
turnover low enough that the 10bps fee, 5bps slippage and pool impact do
not eat the edge:

- Cold start: with no usable history it buys a near-baseline basket
  (about 12% of equity in each priced symbol, ~84% invested) on the
  first tradable bar so an opening rally is not missed.  With warm-up
  history it goes straight to a scored rotation.
- Score: each symbol is scored on 6h, 12h and 24h log returns, the
  EMA(6)-over-EMA(18) gap, a penalty for realised hourly volatility and
  a penalty for sitting far below its trailing 24h high.
- Rotation: every 8 bars it rotates into at most the top 4
  positive-score names, weighted by score strength over volatility and
  capped at 23.5% per symbol (under the 25% harness cap).
- Exposure: total exposure scales with breadth, the share of symbols
  scoring positive, from roughly 30% (nothing trending, only a small
  toe-hold in the least-bad name) to roughly 97% (everything trending).
- Stops: between rotations a holding that falls more than
  max(4.5%, 2.8x its hourly volatility) from its peak close since entry
  is sold in full and cooled down for 6 bars.  A portfolio drawdown
  guard trims all holdings if equity falls 10% from its peak.
- Cost discipline: a 3%-of-equity dead-band suppresses churn, buys
  whose modelled pool impact exceeds ~70bps are shrunk, and sells are
  issued a bar before the buys they fund (sell proceeds cannot fund
  same-batch buys), with the target kept live for a few bars.
- Guardrails: the initial basket plus scheduled rotations clear the
  8-trade minimum, with a forced late rotation as insurance.

Deterministic, Python standard library only: no clock, environment,
network or randomness is read.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

MAX_SLIPPAGE_BPS = 300
REBALANCE_EVERY = 8
TOP_N = 4
WEIGHT_CAP = 0.235
DEADBAND = 0.03
IMPACT_LIMIT_BPS = 70
COOLDOWN_BARS = 6
MAJORS = ("SOL", "WETH", "JITOSOL")

# Per-symbol close history (floats; only ratios are used, so the price
# scale cancels) and the peak close since the current position opened.
history = {}
peak_close = {}
cooldown_until = {}

peak_equity = 0
filled_trades = 0
pending_target = None      # dict symbol -> target weight, awaiting funding
pending_until = -1
force_rebalance = False
derisk_until = -1
started = False


def log_return(closes, bars):
    """Log return over the last `bars` closes, or None without history."""
    if len(closes) <= bars:
        return None
    then = closes[-1 - bars]
    now = closes[-1]
    if then <= 0 or now <= 0:
        return None
    return math.log(now / then)


def ema(closes, span):
    if not closes:
        return None
    alpha = 2.0 / (span + 1.0)
    value = closes[0]
    for close in closes[1:]:
        value += alpha * (close - value)
    return value


def hourly_vol(closes, window=18):
    """Stdev of hourly log returns over the trailing window."""
    rets = []
    tail = closes[-(window + 1):]
    for prev, cur in zip(tail, tail[1:]):
        if prev > 0 and cur > 0:
            rets.append(math.log(cur / prev))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var) if var > 0 else 0.001


def score(symbol):
    """Momentum/trend score; positive means trending up. None if unpriced."""
    closes = history.get(symbol) or []
    if len(closes) < 3:
        return None
    total = 0.0
    weight = 0.0
    for bars, w in ((6, 0.45), (12, 0.35), (24, 0.20)):
        ret = log_return(closes, bars)
        if ret is not None:
            total += w * ret
            weight += w
    if weight == 0:
        # Very short history: fall back to the move since the first close.
        ret = log_return(closes, len(closes) - 1)
        if ret is None:
            return None
        total, weight = ret, 1.0
    total /= weight
    fast = ema(closes[-24:], 6)
    slow = ema(closes[-36:], 18)
    if fast and slow and slow > 0:
        total += 0.6 * math.log(fast / slow)
    vol = hourly_vol(closes)
    total -= 0.35 * vol
    recent_high = max(closes[-24:])
    if recent_high > 0:
        total -= 0.25 * max(0.0, math.log(recent_high / closes[-1]))
    return total


def target_weights(state, seq):
    """Desired weight per symbol from current scores and breadth."""
    scored = []
    for symbol in state.symbols:
        if state.close(symbol) is None:
            continue
        value = score(symbol)
        if value is not None:
            scored.append((symbol, value))
    if not scored:
        return {}
    scored.sort(key=lambda item: (-item[1], item[0]))
    breadth = sum(1 for _, value in scored if value > 0) / len(scored)
    exposure = 0.30 + 0.67 * breadth
    # Drawdown guard: scale exposure down as equity falls from its peak.
    if peak_equity > 0:
        drawdown = 1.0 - state.equity / peak_equity
        if drawdown > 0.06:
            exposure *= max(0.35, 1.0 - 4.0 * (drawdown - 0.06))
    # Hysteresis: an incumbent holding gets a small score bonus so a
    # challenger must be clearly stronger to force a costly swap.
    ranked = sorted(
        scored,
        key=lambda item: (-(item[1] + (0.012 if item[0] in state.positions else 0.0)), item[0]),
    )
    picks = [
        (symbol, value) for symbol, value in ranked
        if value > 0.001 and seq >= cooldown_until.get(symbol, -1)
    ][:TOP_N]
    if not picks:
        # Nothing trending: a small toe-hold in the least-bad major (or
        # the least-bad name overall) keeps some upside participation
        # while most capital sits in cash, unlike buy-and-hold.
        majors = [(s, v) for s, v in scored if s in MAJORS]
        symbol = (majors or scored)[0][0]
        return {symbol: 0.12}
    raw = {}
    for symbol, value in picks:
        closes = history.get(symbol) or []
        vol = hourly_vol(closes)
        strength = (0.02 + value) / (vol + 0.004)
        # Overextension guard: a name already up very hard in 6h is
        # likelier to mean-revert than to keep compounding at that pace,
        # so halve its pull on the portfolio instead of chasing it.
        burst = log_return(closes, 6)
        if burst is not None and burst > 0.15:
            strength *= 0.5
        raw[symbol] = strength
    raw_total = sum(raw.values())
    weights = {}
    for symbol, strength in raw.items():
        # Blend equal weight with strength weight: pure strength
        # weighting leaves too much cash idle when one name dominates
        # the score, which forfeits upside against buy-and-hold.
        share = 0.5 / len(raw) + 0.5 * strength / raw_total
        weights[symbol] = min(WEIGHT_CAP, exposure * share)
    return weights


def shrink_for_impact(state, symbol, amount, min_notional):
    """Halve a buy until its modelled pool impact is acceptable."""
    while amount >= 2 * min_notional:
        impact = state.impact_bps(symbol, amount)
        if impact is None or impact <= IMPACT_LIMIT_BPS:
            break
        amount //= 2
    return amount


def orders_toward(state, target, deadband):
    """Sell/buy orders moving current holdings toward target weights.

    Returns (orders, issued_sells).  When sells are issued the caller
    defers buys to the next bar, since sell proceeds cannot fund buys
    in the same reply.
    """
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    equity = state.equity
    sells = []
    buys = []
    symbols = sorted(set(target) | set(state.positions))
    for symbol in symbols:
        held = state.positions.get(symbol)
        current_value = state.value(symbol, held.qty) if held else 0
        desired_value = int(target.get(symbol, 0.0) * equity)
        diff = desired_value - current_value
        if abs(diff) < deadband * equity:
            continue
        if diff < 0 and held:
            sell_value = min(current_value, -diff)
            if sell_value < min_notional:
                continue
            if sell_value >= 0.97 * current_value:
                qty = held.qty
            else:
                qty = held.qty * sell_value // current_value
            if qty > 0:
                sells.append({
                    "side": "sell", "symbol": symbol, "qty": qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
        elif diff > 0:
            amount = min(diff, state.cash, state.weight_room(symbol))
            amount = shrink_for_impact(state, symbol, amount, min_notional)
            if amount >= min_notional:
                buys.append({
                    "side": "buy", "symbol": symbol,
                    "notional_quote_units": amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
    if sells:
        return sells, True
    # Buys share the cash actually available this bar.
    cash_left = state.cash
    funded = []
    for order in buys:
        amount = min(order["notional_quote_units"], cash_left)
        if amount >= min_notional:
            order = dict(order, notional_quote_units=amount)
            funded.append(order)
            cash_left -= amount
    return funded, False


def full_sell(state, symbol):
    held = state.positions.get(symbol)
    if not held:
        return None
    return {
        "side": "sell", "symbol": symbol, "qty": held.qty,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def on_batch(state, batch):
    global peak_equity, filled_trades, pending_target, pending_until
    global force_rebalance, derisk_until, started

    seq = state.seq
    for fill in batch.get("fills") or []:
        if isinstance(fill, dict) and fill.get("status") == "filled":
            filled_trades += 1
    for symbol in state.symbols:
        close = state.close(symbol)
        if close is not None:
            history.setdefault(symbol, []).append(float(close))
    if state.warming_up:
        return []
    elapsed = seq - state.warmup_bars
    peak_equity = max(peak_equity, state.equity)

    # Track each holding's peak close for the trailing stop; forget
    # peaks of positions that have closed.
    for symbol in list(peak_close):
        if symbol not in state.positions:
            del peak_close[symbol]
    for symbol in state.positions:
        close = state.close(symbol)
        if close is not None:
            peak_close[symbol] = max(peak_close.get(symbol, float(close)), float(close))

    # Trailing stops / hard stop, checked every bar.
    stop_sells = []
    for symbol in sorted(state.positions):
        closes = history.get(symbol) or []
        if not closes:
            continue
        held = state.positions[symbol]
        value = state.value(symbol, held.qty)
        peak = peak_close.get(symbol, closes[-1])
        trail = max(0.045, 2.8 * hourly_vol(closes))
        rolled_over = peak > 0 and closes[-1] < peak * (1.0 - trail)
        hard_stop = held.cost > 0 and value < 0.93 * held.cost
        if rolled_over or hard_stop:
            order = full_sell(state, symbol)
            if order:
                stop_sells.append(order)
                cooldown_until[symbol] = seq + COOLDOWN_BARS
    if stop_sells:
        force_rebalance = True
        pending_target = None
        return stop_sells[: state.hello["caps"]["max_orders_per_bar"]]

    # Portfolio drawdown guard: trim every holding by 40% once, then
    # leave it alone for a while so the guard itself does not churn.
    if peak_equity > 0 and seq >= derisk_until:
        drawdown = 1.0 - state.equity / peak_equity
        if drawdown > 0.10 and state.positions:
            trims = []
            for symbol in sorted(state.positions):
                held = state.positions[symbol]
                qty = held.qty * 2 // 5
                if qty > 0:
                    trims.append({
                        "side": "sell", "symbol": symbol, "qty": qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
            if trims:
                derisk_until = seq + 12
                force_rebalance = True
                return trims[: state.hello["caps"]["max_orders_per_bar"]]

    # Execute a pending target whose funding sells have now filled.
    if pending_target is not None and seq <= pending_until:
        target = pending_target
        orders, issued_sells = orders_toward(state, target, DEADBAND / 2)
        if issued_sells:
            pending_until = seq + 3
            return orders
        pending_target = None
        if orders:
            return orders
    elif pending_target is not None:
        pending_target = None

    # Cold start: no positions and too little history to score with.
    longest = max((len(v) for v in history.values()), default=0)
    if not started and not state.positions and longest < 7:
        priced = [s for s in sorted(state.symbols) if state.close(s) is not None]
        if priced:
            started = True
            min_notional = int(state.hello["fees"]["min_notional_quote_units"])
            slice_units = int(0.12 * state.equity)
            orders = []
            cash_left = state.cash
            for symbol in priced:
                amount = min(slice_units, cash_left, state.weight_room(symbol))
                amount = shrink_for_impact(state, symbol, amount, min_notional)
                if amount >= min_notional:
                    orders.append({
                        "side": "buy", "symbol": symbol,
                        "notional_quote_units": amount,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    cash_left -= amount
            if orders:
                return orders[: state.hello["caps"]["max_orders_per_bar"]]
    started = True

    # Scheduled rotation, a forced rotation after stops, or late-window
    # insurance for the 8-trade minimum.
    # With warm-up history the first tradable bar rotates immediately
    # rather than idling until the first scheduled slot.
    due = (elapsed > 0 and elapsed % REBALANCE_EVERY == 0) or (
        elapsed == 0 and longest >= 7 and not state.positions
    )
    late_insurance = elapsed >= 54 and filled_trades < 10 and elapsed % 3 == 0
    if due or force_rebalance or late_insurance:
        force_rebalance = False
        target = target_weights(state, seq)
        if not target:
            return []
        deadband = 0.0 if late_insurance else DEADBAND
        orders, issued_sells = orders_toward(state, target, deadband)
        if issued_sells:
            pending_target = target
            pending_until = seq + 3
        return orders[: state.hello["caps"]["max_orders_per_bar"]]
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
