"""Adaptive Kelly caps on how much the market maker offers.

Every resting bid is an offer to add to a position. These caps shrink the
size offered as the position grows, so a burst of takers can't fill us past a
fraction of the Kelly-optimal stake. Pure functions; `risk.check` applies them.

**Per contract and side.** Hold H contracts paying 1 with probability q, cash C,
and buy n more at effective price c (price plus the maker fee). Expected log
wealth q·log(C − nc + H + n) + (1 − q)·log(C − nc) stops rising when the total
held, T = H + n, reaches

    T* = B · (q − c) / (c · (1 − c)),     B = C + H·c

i.e. a stake T*·c = B · (q − c)/(1 − c), the textbook Kelly fraction of the
bankroll B (cash plus holdings, which is the account value). The cap is
k · T*, k the Kelly fraction. Two consequences:

- The cap depends on the price of the *next* contract, not on the average
  cost of the ones already held: money already spent is gone either way. A
  cheap earlier fill lowers the average cost but doesn't make the next
  contract a better bet. T* falls as c rises toward q (it is decreasing in c
  for any q), so the bid shrinks as it climbs toward fair value.
- Holding the opposite side counts negatively: a NO bid against a long YES
  position closes it first.

**Per player and side (the ladder).** A player's Winner/Top-3/5/8 contracts
win and lose together (if they win, every NO on them loses), so pricing each
on its own would stake up to four Kelly bets on one outcome. With `kelly_ladder`
on, the whole ladder shares the budget of its best single bet: money at risk
(cost of what is held, from Kalshi's average cost, plus every resting bid)
must stay within max over the ladder of k · B · f*. This is where the
dollar-cost-averaged price enters: it is what is actually at risk.
"""
from __future__ import annotations

from dataclasses import dataclass, field

MAKER_RATE = 0.0175


def eff_price(price_c: int, fee_rate: float = MAKER_RATE) -> float:
    """Cost of one contract in dollars, with the maker fee (charged only on some
    series; included always, to stay on the conservative side)."""
    p = price_c / 100
    return p + fee_rate * p * (1 - p)


def kelly_frac(q: float, price_c: int) -> float:
    """Full-Kelly fraction of bankroll to stake on a contract bought at `price_c`
    that pays $1 with probability q. 0 when there is no edge."""
    c = eff_price(price_c)
    if not 0 < c < 1:
        return 0.0
    return max(0.0, (q - c) / (1 - c))


def max_contracts(q: float, price_c: int, bankroll: float, k: float) -> float:
    """k · T*: the most contracts to hold on this side when the next is bought at
    `price_c`. See the module docstring."""
    c = eff_price(price_c)
    if bankroll <= 0 or not 0 < c < 1 or q <= c:
        return 0.0
    return k * bankroll * (q - c) / (c * (1 - c))


@dataclass
class KellyInputs:
    """What `risk.check` needs to apply the Kelly caps.

    bankroll  account value in dollars (cash + positions); 0 quotes nothing
    fair      (ticker, side) → probability the side pays, after fallback factors
    cost      ticker → dollars paid for the contracts held (whichever side)
    """
    bankroll: float
    fraction: float
    fair: dict[tuple[str, str], float] = field(default_factory=dict)
    cost: dict[str, float] = field(default_factory=dict)
    ladder: bool = True
