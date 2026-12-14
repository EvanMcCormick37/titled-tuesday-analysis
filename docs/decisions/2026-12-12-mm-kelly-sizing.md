# Kelly caps on market-maker size (2026-12-12)

**Problem.** The market maker offered a fixed anchor volume (200 contracts per side) regardless of how much it already held. A run of takers could keep refilling it into an oversized position on one player; only `max_position` (400 contracts, independent of price, edge and account size) stopped it.

**Decision.** Size every bid by fractional Kelly against the account value, per contract and per player ladder (`src/mm/kelly.py`), and make that the only limit on contracts offered: the fixed volume, `max_position` and the per-player and per-event notional limits were removed. Kalshi's order group stays as a circuit breaker on fills. The same day the anchor + scout pair became one bid (`2026-12-12-mm-single-bid.md`).

## Why the marginal price and not the average cost

Asked for: size against a Kelly threshold, "taking into account the dollar-cost-averaged price of each contract". Maximising expected log wealth with H contracts held, cash C, buying more at effective price c (q the fair value) gives a total holding of

    T* = (C + H·c) · (q − c) / (c (1 − c))

The average price paid for the H contracts drops out: that money is spent whatever happens next, and a cheap earlier fill doesn't make the next contract a better bet. Sizing the whole position as one bet at its blended price would let cheap early fills justify more size at worse prices, which works against the goal of not over-sizing. So the per-contract cap uses the price of the next contract, and C + H·c is taken as the account value from Kalshi.

The average cost is used where it is the right measure, money at risk: the per-player ladder budget counts held contracts at their cost.

## Why a shared ladder budget

A player's Winner/Top-3/5/8 contracts are nested: if they win, every NO on them loses. Single-contract Kelly on each would stake up to four full bets on one outcome. The ladder shares the budget of its best single bet (exact for perfectly correlated bets, conservative otherwise). Bets on different players get no joint limit: NO positions across players are diversified, since only N players can finish top N.

## Other choices

- Fraction 0.5 (half Kelly) by default: the model is trusted, but fair values still carry estimation error, and full Kelly on a misestimated edge over-bets.
- The maker fee (0.0175 · P · (1 − P)) is always included in c, though only some series charge it: conservative.
- No balance → quote nothing (fail closed). A failed refresh keeps the last value.
- A bid grows only when its Kelly size rises by more than 10% (`resize_tolerance`), since the bankroll moves every 30 s and each increase costs an amend and queue position. It shrinks at once.
- With size tied to positions only tt-mm tracks, the watchdog now cancels every MM order when tt-mm's heartbeat goes stale, instead of leaving the deep orders resting.
- A full multi-asset Kelly (`kalshi_core.portfolio_kelly` over MC scenarios) was not used: it needs the simulation draws and a numerical optimiser on every quote tick.
