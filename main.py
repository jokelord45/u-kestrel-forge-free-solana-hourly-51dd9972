# SPDX-License-Identifier: MIT
"""Cross-sectional momentum rotation for agent-fun/bars-replay/v1 (hourly bars).

Why this shape, for a 72-hour forward window scored on net PnL against an
equal-weight buy-and-hold of the whole universe:

* Long-only, no leverage, 25% weight cap per symbol, 10 bps fee + 5 bps
  modelled slippage per side. The only edges available are (a) concentrating
  in the symbols that are actually trending up, (b) refusing to hold the
  ones trending down, and (c) sitting in cash when the whole complex falls
  -- buy-and-hold can do none of those.
* Score: volatility-normalised momentum blended over 6h/12h/24h lookbacks
  (shorter when history is still building, so the bot can act from bar ~5
  of a 72-bar window instead of waiting a full day). Dividing by realised
  hourly volatility keeps a wild memecoin from outranking a steadier asset
  on raw return alone.
* Trend gate: a symbol is only eligible while EMA(6) > EMA(18) and its
  blended score is positive. Exits on a broken gate are urgent (checked
  every bar); entries/rotations happen on a 12h rebalance cadence so fees
  and whipsaw do not eat the edge (round trip ~30 bps before impact).
* Breadth-scaled exposure: total invested fraction grows with the share of
  the universe passing the gate (35% floor when at least one name qualifies,
  100% when breadth is strong), split equally over the top 3 names -- top 4
  when at least 5 of 7 qualify, so a broad bull move is not diluted by a
  25% cash drag against buy-and-hold. Equal weights respect the 25% cap.
* A 4%-of-equity drift band suppresses cosmetic rebalancing trades; a 7%
  loss versus cost forces an exit even if the slow EMA has not crossed yet.
* Late-window guardrail care: the competition requires >= 8 trades. If by
  bar 40 fewer than 8 fills have happened, the drift band tightens and the
  rebalance cadence halves -- real drift control, just finer-grained.

No lookahead: decisions use only bars already delivered in batches (the
current batch's closes); orders fill at the next bar's open per protocol.
Deterministic: no clock, no randomness, sorted iteration everywhere.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACKS = ((6, 0.25), (12, 0.40), (24, 0.35))  # hours, blend weight
EMA_FAST, EMA_SLOW = 6, 18
MIN_BARS = 5               # closes needed before the first decision
REBALANCE_EVERY = 12       # bars between entry/rotation decisions
DRIFT_BAND = 0.04          # fraction of equity; smaller diffs are ignored
STOP_LOSS = 0.07           # exit if position value < cost * (1 - this)
BUY_SLIPPAGE_BPS = 250     # cap on move from latest close (slip + impact)
SELL_SLIPPAGE_BPS = 400    # exits get more room: getting out matters more
LATE_BAR, MIN_TRADES = 40, 8

closes = {}        # symbol -> [close, ...] as floats (ratios only)
last_rebalance = -10**9
filled_trades = 0


def ema(values, span):
    alpha = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def score(symbol):
    """Vol-normalised blended momentum, or None if not eligible to hold."""
    cs = closes.get(symbol, [])
    if len(cs) < MIN_BARS:
        return None
    hourly = [math.log(cs[i] / cs[i - 1]) for i in range(max(1, len(cs) - 24), len(cs))]
    vol = max(statistics.pstdev(hourly) if len(hourly) > 2 else 0.01, 0.002)
    blended, weight_sum = 0.0, 0.0
    for lookback, weight in LOOKBACKS:
        span = min(lookback, len(cs) - 1)
        blended += weight * (cs[-1] / cs[-1 - span] - 1.0) / (vol * math.sqrt(span))
        weight_sum += weight
    blended /= weight_sum
    if blended <= 0:
        return None
    if ema(cs[-36:], EMA_FAST) <= ema(cs[-36:], EMA_SLOW):
        return None
    return blended


def on_batch(state, batch):
    global last_rebalance, filled_trades
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            filled_trades += 1
    if state.warming_up:
        return []

    symbols = sorted(state.symbols)
    scores = {s: score(s) for s in symbols}
    eligible = sorted((s for s in symbols if scores[s] is not None),
                      key=lambda s: (-scores[s], s))
    breadth = len(eligible) / len(symbols) if symbols else 0.0
    top_k = 4 if len(eligible) >= 5 else 3
    chosen = eligible[:top_k]

    equity = state.equity
    if equity <= 0:
        return []
    # Exposure scales with breadth; equal split, never above the weight cap.
    cap_frac = state.hello["caps"]["max_weight_bps"] / 10_000
    exposure = min(1.0, 0.35 + 0.9 * breadth) if chosen else 0.0
    weight = min(cap_frac, exposure / len(chosen)) if chosen else 0.0
    target = {s: (weight * equity if s in chosen else 0.0) for s in symbols}

    # Stop-loss overrides the target regardless of the trend gate.
    held_value = {}
    for s in symbols:
        holding = state.positions.get(s)
        held_value[s] = state.value(s, holding.qty) if holding else 0
        if holding and holding.cost > 0 and held_value[s] < holding.cost * (1 - STOP_LOSS):
            target[s] = 0.0

    late_and_quiet = state.seq >= LATE_BAR and filled_trades < MIN_TRADES
    band = (0.015 if late_and_quiet else DRIFT_BAND) * equity
    cadence = REBALANCE_EVERY // 2 if late_and_quiet else REBALANCE_EVERY
    urgent_exit = any(held_value[s] > band and target[s] == 0.0 for s in symbols)
    # Entering from (near-)full cash must not wait for the rebalance grid:
    # in a 72-bar window, sitting out up to 11 extra bars of a confirmed
    # up-trend costs more than the fee saved. The cadence only throttles
    # rotations between names already held.
    entering_from_cash = bool(chosen) and sum(held_value.values()) <= band
    if not urgent_exit and not entering_from_cash and state.seq - last_rebalance < cadence:
        return []

    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    orders, cash_left = [], state.cash
    # Sells first in the reply; note sale proceeds cannot fund same-reply
    # buys, so buys are sized against cash on hand only.
    for s in symbols:
        diff = target[s] - held_value[s]
        holding = state.positions.get(s)
        if diff < -band and holding and holding.qty > 0:
            fraction = min(1.0, -diff / held_value[s]) if held_value[s] else 1.0
            qty = holding.qty if fraction >= 0.999 else int(holding.qty * fraction)
            if qty > 0 and state.value(s, qty) >= min_notional:
                orders.append({"side": "sell", "symbol": s, "qty": qty,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
    for s in chosen:
        diff = target[s] - held_value[s]
        if diff > band:
            spend = int(min(diff, cash_left, state.weight_room(s)))
            if spend >= min_notional:
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": spend,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                cash_left -= spend
    orders = orders[: state.hello["caps"]["max_orders_per_bar"]]
    if orders:
        # Only an actual trade restarts the cadence clock; a bar where the
        # gate admitted nobody must not push the next entry 12 bars out.
        last_rebalance = state.seq
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
