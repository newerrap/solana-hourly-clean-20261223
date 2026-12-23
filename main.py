"""make.fun bars-replay/v1 paper-trading bot: cross-sectional momentum with a trend filter.

Strategy summary
-----------------
Each bar, for every symbol with enough close history we compute a volatility-normalised,
blended momentum score from 6h/12h/24h log returns (weights 0.5/0.3/0.2), divided by a
floored stdev of recent hourly log returns. A symbol qualifies to buy only if its blended
momentum is positive AND its close is above its 24h EMA (trend filter). We hold the top 3
qualifying symbols at a target weight of ~22% of equity each, respecting caps.max_weight_bps,
state.weight_room and available cash. Rebalancing (changing the held set, or correcting weight
drift beyond 6 percentage points) happens at most every 4 tradable bars, to keep fee drag down.
Every bar, independent of the rebalance cadence, two risk exits are checked: a per-position
stop-loss (current value vs. cost basis down more than 6%), and a momentum-reversal exit
(blended score below -2%) on any held symbol. A trade-count floor forces small rotations late
in the window if fewer than 8 orders have been placed by then, to satisfy the contest's
guardrail, without churning early purely for that reason.

Determinism: no wall clock, environment or unseeded randomness is read anywhere in this file.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

BPS = 10_000

# ---- tunable parameters -----------------------------------------------------------------
TOP_N = 3                        # number of symbols to hold
TARGET_WEIGHT_BPS = 2200         # ~22% of equity per held symbol (under the 25% cap)
REBALANCE_EVERY = 4              # tradable bars between rebalances
DRIFT_BPS = 600                  # 6 percentage points of drift triggers a rebalance
STOP_LOSS_BPS = 600               # 6% loss vs cost basis triggers an exit
MOMENTUM_EXIT = -0.02             # blended momentum below this exits a held position
VOL_FLOOR = 0.003                 # floor on hourly-return stdev, avoids blow-ups in quiet markets
MOM_WEIGHTS = (0.5, 0.3, 0.2)     # weights for 6h / 12h / 24h log returns
MOM_WINDOWS = (6, 12, 24)
EMA_SPAN = 24                     # 24h EMA/SMA trend filter
VOL_WINDOW = 24                   # window for hourly-return stdev
MIN_HISTORY = 25                  # bars of close history needed before a symbol can qualify
MAX_SLIPPAGE_BPS = 300
TRADE_FLOOR_BAR = 48               # by this many tradable bars we want >= TRADE_FLOOR_MIN orders
TRADE_FLOOR_MIN = 8
TRADE_FLOOR_TARGET = 10            # keep forcing rotations until we reach this many orders


class _Memory:
    """Per-run, in-process state carried across on_batch calls (not part of the wire protocol)."""

    def __init__(self):
        self.closes = {}            # symbol -> list of close floats, arrival order
        self.tradable_bars = 0      # count of non-warmup bars seen
        self.bars_since_rebalance = 10 ** 9
        self.target_set = set()     # symbols we are currently targeting to hold
        self.orders_sent = 0


_MEM = _Memory()


def _log_return(series, lag):
    if len(series) <= lag:
        return None
    a, b = series[-1 - lag], series[-1]
    if a <= 0 or b <= 0:
        return None
    import math

    return math.log(b / a)


def _hourly_log_returns(series, window):
    if len(series) < window + 1:
        return []
    import math

    tail = series[-(window + 1):]
    out = []
    for i in range(1, len(tail)):
        a, b = tail[i - 1], tail[i]
        if a > 0 and b > 0:
            out.append(math.log(b / a))
    return out


def _stdev(values):
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    return var ** 0.5


def _ema(series, span):
    if not series:
        return None
    if len(series) < span:
        return sum(series) / len(series)
    alpha = 2.0 / (span + 1)
    e = series[0]
    for v in series[1:]:
        e = alpha * v + (1 - alpha) * e
    return e


def _momentum_score(series):
    """(vol-normalised score, raw blended log return), or None if history is too short."""
    if len(series) < MIN_HISTORY:
        return None
    parts = []
    for lag, weight in zip(MOM_WINDOWS, MOM_WEIGHTS):
        r = _log_return(series, lag)
        if r is None:
            return None
        parts.append((r, weight))
    blended = sum(r * w for r, w in parts)
    vol = max(_stdev(_hourly_log_returns(series, VOL_WINDOW)), VOL_FLOOR)
    return blended / vol, blended


def _blended_for(sym):
    series = _MEM.closes.get(sym)
    if not series:
        return None
    scored = _momentum_score(series)
    return None if scored is None else scored[1]


def _update_history(batch):
    for bar in batch["bars"]:
        _MEM.closes.setdefault(bar["symbol"], []).append(float(bar["c"]))


def _qualifiers(universe):
    """Symbols passing the trend filter with positive momentum, best score first: (symbol, norm_score)."""
    out = []
    for sym in universe:
        series = _MEM.closes.get(sym)
        if not series:
            continue
        scored = _momentum_score(series)
        if scored is None:
            continue
        norm_score, blended = scored
        if blended <= 0:
            continue
        trend_series = series[:-1] if len(series) > EMA_SPAN else series
        ema = _ema(trend_series, EMA_SPAN)
        if ema is None or series[-1] <= ema:
            continue
        out.append((sym, norm_score))
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def _current_weight_bps(state, sym):
    held = state.positions.get(sym)
    if held is None or held.qty == 0 or state.equity <= 0:
        return 0
    return state.value(sym, held.qty) * BPS // state.equity


def _sell_order(state, sym):
    held = state.positions.get(sym)
    if held is None or held.qty <= 0:
        return None
    return {"side": "sell", "symbol": sym, "qty": held.qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}


def _buy_order(state, sym, cash_left, min_notional):
    """A buy order sized from cash_left (never from this reply's own sell proceeds), or None.

    Returns (order, spend) or None if there's no room / not enough cash to clear min_notional.
    """
    room = state.weight_room(sym)
    spend = min(cash_left, room)
    if spend < min_notional:
        return None
    return {"side": "buy", "symbol": sym, "notional_quote_units": int(spend), "max_slippage_bps": MAX_SLIPPAGE_BPS}, int(spend)


def on_batch(state, batch):
    _update_history(batch)

    if state.warming_up:
        return []

    _MEM.tradable_bars += 1
    _MEM.bars_since_rebalance += 1

    universe = list(state.symbols.keys())
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    order_cap = state.hello["caps"]["max_orders_per_bar"]

    orders = []
    cash_left = state.cash
    exited = set()

    # --- 1. risk exits, every bar, independent of the rebalance cadence ---
    held_syms = [s for s, h in state.positions.items() if h.qty > 0]
    for sym in held_syms:
        held = state.positions[sym]
        cur_value = state.value(sym, held.qty)
        stop_loss = cur_value <= held.cost * (BPS - STOP_LOSS_BPS) // BPS
        blended = _blended_for(sym)
        momentum_reversal = blended is not None and blended < MOMENTUM_EXIT
        if stop_loss or momentum_reversal:
            order = _sell_order(state, sym)
            if order is not None and len(orders) < order_cap:
                orders.append(order)
                exited.add(sym)
                _MEM.target_set.discard(sym)

    # --- 2. rebalance decision (at most every REBALANCE_EVERY tradable bars) ---
    # Hysteresis: a held symbol is only dropped if it falls out of *qualification* entirely
    # (fails the trend/momentum filter), not merely out of the top-3 ranking. This avoids
    # paying a full round-trip in fees+slippage+impact on every minor reshuffle of a noisy
    # top-3 ranking -- new symbols only fill slots left empty by an actual disqualification.
    qualifiers = _qualifiers(universe)
    qualifier_syms = [sym for sym, _ in qualifiers]
    qualifier_set = set(qualifier_syms)

    held_now = {s for s, h in state.positions.items() if h.qty > 0 and s not in exited}
    still_qualified_held = [s for s in qualifier_syms if s in held_now]
    kept = still_qualified_held[:TOP_N]
    open_slots = TOP_N - len(kept)
    fresh = [s for s in qualifier_syms if s not in kept][:max(open_slots, 0)]
    top_syms = [sym for sym in (kept + fresh) if sym not in exited]
    new_target_set = set(top_syms)

    # The set only counts as "changed" when a held symbol is dropped (disqualified) or a new
    # slot is actually filled -- not when the *ranking* among already-held symbols shifts.
    set_changed = (held_now - new_target_set) != set() or (new_target_set - held_now) != set()

    drift_trigger = False
    for sym in held_now | new_target_set:
        target_bps = TARGET_WEIGHT_BPS if sym in new_target_set else 0
        cur_bps = _current_weight_bps(state, sym)
        if abs(cur_bps - target_bps) > DRIFT_BPS:
            drift_trigger = True
            break

    due_for_rebalance = _MEM.bars_since_rebalance >= REBALANCE_EVERY
    should_rebalance = due_for_rebalance and (set_changed or drift_trigger)

    # Force a small rotation late in the window if we're short of the trade-count guardrail,
    # but only ever on a bar already due for rebalance -- never churn early just for the floor.
    total_orders_so_far = _MEM.orders_sent + len(orders)
    force_floor = (
        due_for_rebalance
        and _MEM.tradable_bars >= TRADE_FLOOR_BAR
        and total_orders_so_far < TRADE_FLOOR_TARGET
    )
    if force_floor:
        should_rebalance = True

    if should_rebalance:
        # Sell anything held that drops out of the new target set.
        for sym in list(held_now):
            if sym not in new_target_set and sym not in exited and len(orders) < order_cap:
                order = _sell_order(state, sym)
                if order is not None:
                    orders.append(order)
                    exited.add(sym)

        # Buy into (or top up) each target symbol from current cash only -- sells in this same
        # reply never fund buys, so cash_left is not reduced by the sells issued above.
        for sym in top_syms:
            if sym in exited or len(orders) >= order_cap:
                continue
            cur_bps = _current_weight_bps(state, sym)
            if sym in held_now and abs(cur_bps - TARGET_WEIGHT_BPS) <= DRIFT_BPS:
                continue  # already close enough to target -- skip to reduce churn
            result = _buy_order(state, sym, cash_left, min_notional)
            if result is None:
                continue
            order, spent = result
            orders.append(order)
            cash_left -= spent

        # If this rebalance was forced purely for the trade-count floor and nothing above
        # produced at least one buy+sell pair, rotate: sell the weakest held position (by
        # blended momentum) and buy the best qualifier not currently held.
        if force_floor and len(orders) < 2 and len(orders) < order_cap:
            still_held = [s for s in held_now if s not in exited]
            still_held.sort(key=lambda s: (_blended_for(s) if _blended_for(s) is not None else 0.0))
            unheld_qualifiers = [s for s in qualifier_syms if s not in held_now and s not in exited]
            if still_held and unheld_qualifiers:
                weakest, best_new = still_held[0], unheld_qualifiers[0]
                sell = _sell_order(state, weakest)
                if sell is not None:
                    orders.append(sell)
                    exited.add(weakest)
                if len(orders) < order_cap:
                    bought = _buy_order(state, best_new, cash_left, min_notional)
                    if bought is not None:
                        order, spent = bought
                        orders.append(order)
                        cash_left -= spent

        _MEM.target_set = new_target_set
        _MEM.bars_since_rebalance = 0

    if len(orders) > order_cap:
        orders = orders[:order_cap]

    _MEM.orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
