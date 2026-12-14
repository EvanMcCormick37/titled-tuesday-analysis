"""Sizing: each bid offers min(N, Kelly room).

Pure function over one market's full set of bid prices, so the per-player limit
(a player's Winner/Top-N ladder) sees everything at once:

    offer     N from quoting.offer_size: the most offered at once, scaling from
              max_size at the floor to min_size at the ceiling
    contract  held + offered contracts on (ticker, side) ≤ k · T* at the bid's
              price, so Kelly room = cap − position (a long position on the
              other side adds room: the bid closes it first)
    ladder    with kelly_ladder, per (player, side): cost of what is held +
              resting notional ≤ the Kelly budget of the ladder's best bet
              (sizes scaled down)

See kelly.py for the derivation.
"""
from __future__ import annotations

import math
from collections import defaultdict

from .kelly import KellyInputs, kelly_frac, max_contracts
from .oms import Slot
from .quoting import Quote


def _notional(q: Quote) -> float:
    return q.price * q.size / 100


def _scale(out: dict[Slot, Quote | None], slots: list[Slot], factor: float) -> None:
    for s in slots:
        q = out[s]
        if q is not None:
            size = math.floor(q.size * factor)
            out[s] = Quote(q.price, size) if size >= 1 else None


def size_bids(
    prices: dict[Slot, int | None],
    positions: dict[str, float],
    player_of: dict[str, str],
    k: KellyInputs,
    offer: dict[Slot, int] | None = None,
) -> dict[Slot, Quote | None]:
    """`offer` holds each bid's N; a slot missing from it is limited by Kelly alone."""
    out: dict[Slot, Quote | None] = {}
    for slot, price in prices.items():
        ticker, side, _ = slot
        fair = k.fair.get((ticker, side))
        if price is None or fair is None:
            out[slot] = None
            continue
        pos = positions.get(ticker, 0.0)
        held = pos if side == 'yes' else -pos
        size = math.floor(max_contracts(fair, price, k.bankroll, k.fraction) - held + 1e-9)
        if offer is not None and slot in offer:
            size = min(size, offer[slot])
        out[slot] = Quote(price, size) if size >= 1 else None
    if k.ladder:
        _ladder(out, positions, player_of, k)
    return out


def held_at_risk(positions: dict[str, float], player_of: dict[str, str],
                 k: KellyInputs) -> dict[tuple[str, str], float]:
    """Dollars paid for what is held, per (player, side): Kalshi's cost when known,
    otherwise $1 a contract (the most it can lose)."""
    at_risk: dict[tuple[str, str], float] = defaultdict(float)
    for ticker, player in player_of.items():
        pos = positions.get(ticker, 0.0)
        if abs(pos) < 1e-9:
            continue
        cost = k.cost.get(ticker)
        at_risk[(player, 'yes' if pos > 0 else 'no')] += abs(pos) if cost is None else cost
    return at_risk


def _ladder(out: dict[Slot, Quote | None], positions: dict[str, float],
            player_of: dict[str, str], k: KellyInputs) -> None:
    """A player's contracts on one side share the Kelly budget of the best of them."""
    groups: dict[tuple[str, str], list[Slot]] = defaultdict(list)
    for s, q in out.items():
        if q is not None:
            groups[(player_of.get(s[0], s[0]), s[1])].append(s)
    at_risk = held_at_risk(positions, player_of, k)
    for key, slots in groups.items():
        budget = max(k.fraction * k.bankroll * kelly_frac(k.fair.get((s[0], s[1]), 0.0), out[s].price)
                     for s in slots)
        room = budget - at_risk.get(key, 0.0)
        total = sum(_notional(out[s]) for s in slots)
        if total > room:
            _scale(out, slots, max(room, 0.0) / total)
