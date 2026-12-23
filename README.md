# solana-hourly-clean-20261223

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/newerrap/solana-hourly-clean-20261223/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/newerrap/solana-hourly-clean-20261223/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

# Cross-Sectional Momentum with Trend Filter

This bot trades the 7-symbol universe (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on
hourly bars using a volatility-normalised, cross-sectional momentum strategy with a trend
confirmation filter, sized and risk-managed to respect the contest's caps and guardrails.

## Signal

For every symbol with at least 25 hourly closes of history, we compute a blended momentum
score from three log-return lookbacks — 6h, 12h and 24h, weighted 0.5 / 0.3 / 0.2 respectively
(shorter horizons dominate, since hourly crypto momentum decays quickly, while the 24h term
anchors against pure noise). That blended return is divided by a floored standard deviation of
recent hourly log returns (a 24-bar window, floored at 0.3% so a quiet, low-volatility symbol
doesn't produce an exaggerated score from a tiny denominator). This gives a volatility-adjusted
score that is comparable across symbols with very different realised volatility — a prerequisite
for ranking them against each other rather than trading each in isolation.

A symbol only qualifies to be held if, in addition to a positive blended return, its latest
close sits above its 24-period EMA (falling back to a simple average when history is shorter
than the EMA span). This trend filter exists to avoid buying a purely short-term momentum
blip inside a longer downtrend — we want participation confirmed by the medium-term trend, not
just a spike.

## Portfolio construction and rebalancing

The bot holds the top 3 qualifying symbols by score, each targeted at roughly 22% of equity —
comfortably under the 25% per-symbol cap, leaving headroom for price moves between rebalances
without immediately tripping the weight cap. If fewer than 3 symbols qualify, it holds fewer;
if none qualify, it holds cash.

Rebalancing is deliberately infrequent: at most once every 4 tradable bars, and only when the
held set actually needs to change (a holding stops qualifying, or an open slot needs filling)
or when a position has drifted more than 6 percentage points from its target weight. A key
refinement made after local testing (see below) is hysteresis on the held set: a symbol already
held is kept as long as it still *qualifies* at all, even if it has slipped out of the top-3
ranking — only outright disqualification (or a risk exit) frees its slot. Without this, a noisy
bar-to-bar re-ranking of near-tied momentum scores caused the bot to round-trip in and out of
the same names every few bars, paying fees and slippage for no real edge.

## Risk exits

Independent of the rebalance cadence, every bar checks two exit conditions on current holdings:
a stop-loss (current value against the position's cost basis down more than 6%) and a momentum
reversal exit (blended score below -2%, i.e. a meaningful negative move, not just a flip below
zero). Either triggers an immediate full-position sell, regardless of whether a rebalance is
otherwise due.

## Trade-count guardrail

The contest requires at least 8 trades. The strategy counts its own submitted orders; if by
tradable bar 48 fewer than 10 have been sent, it starts using its already-scheduled rebalance
points to force a small rotation — selling the weakest held position (by momentum) and buying
the best unheld qualifier — until the floor is comfortably cleared. This only ever happens on a
bar already due for rebalance, and never early, so it doesn't induce unnecessary churn when the
signal is naturally generating enough activity.

## Order sizing and sell/buy ordering

Sells are always full-quantity exits. Buys are sized in notional quote units from current cash
only, capped by both available cash and `state.weight_room` (so a buy never pushes a symbol over
the 25% weight cap) and skipped if the resulting notional would fall below the fee schedule's
minimum. Because a sell's proceeds never fund a buy within the same reply, sells issued earlier
in a bar are not counted as available cash for buys decided in that same bar — buy sizing always
reads `state.cash` as it stood at the start of the bar. All orders request 300 bps of maximum
slippage.

## Warmup and determinism

During any warmup window (`state.warming_up`), the bot builds its close-history buffers from the
incoming bars but returns no orders, since the market rejects trades placed during warmup
anyway. The strategy reads no wall clock, environment variable, or unseeded randomness anywhere
— every decision is a pure function of the batches received so far, so two runs on the same
input produce byte-identical actions.

## Local validation

The strategy was tuned against a local simulator (`../sim.py`, outside this submission) built
over the dev dataset's 136 hourly bars per symbol. An initial version suffered from excessive
churn caused by the top-3 ranking reshuffling on nearly every rebalance opportunity; adding the
held-set hysteresis described above reduced trade count and both net loss and max drawdown in
that window, while still clearing the trade-count and drawdown guardrails and beating an
equal-weight buy-and-hold baseline on the same data. That tuning was kept principled rather than
overfit to the dev window specifically — it addresses a structural overtrading problem in the
signal, not a dev-window-specific pattern — since the final evaluation runs on a different
forward 72-hour window with genuinely unknown future prices.
