"""Bid pricing: a pure function of book, fair value and parameters.

Every quote is a bid on one side of a contract (YES or NO), priced in that
side's own cents, so the logic is identical for both sides. A YES "offer" at p
is simply a NO bid at 100 − p, handled by quoting the NO side with fair 1 − FV.

One resting bid per (ticker, side):

    floor   = max(fair / markup, fair − max_discount)       (the old place_bids price)
    ceiling = fair − buffer
    price   = one tick above the best *competing* bid (a level where others rest at
              least `min_follow_size` contracts; 0 = the size at ceiling), capped at the ceiling,
              never below the floor; the floor itself on an empty or stale book

and always one tick inside the cross (post_only).

    N = max_size at the floor, scaling linearly down to min_size at the ceiling
        (`offer_size`); `risk.size_bids` offers min(N, Kelly cap − position)
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .book import Book
from .config import MMParams


@dataclass(frozen=True)
class Quote:
    price: int
    size: int


@dataclass(frozen=True)
class BidPrice:
    price: int | None
    note: str = ''
    floor: int | None = None
    ceiling: int | None = None


def offer_size(price: int, floor: int, ceiling: int, p: MMParams) -> int:
    """N: max_size at the floor, min_size at the ceiling, linear in between.
    A bid at or below the floor (or a ceiling at or under the floor) gets max_size."""
    span = ceiling - floor
    if span <= 0 or price <= floor:
        return p.max_size
    if price >= ceiling:
        return p.min_size
    return math.floor(p.max_size - (p.max_size - p.min_size) * (price - floor) / span + 1e-9)


def side_fair(fair_yes: float, side: str, yes_factor: float = 1.0, no_factor: float = 1.0) -> float:
    """Fair value of a bid on `side`, after the player's fallback factors.

    A YES-side wipe scales the YES fair value down; a NO-side wipe scales the NO
    fair value down (equivalently, pushes YES up). Both can be active.
    """
    fy = fair_yes * yes_factor
    fn = (1.0 - fy) * no_factor
    return min(max(fy if side == 'yes' else fn, 0.0), 1.0)


def exit_quote(book: Book, side: str, fair: float, position: float, p: MMParams) -> Quote | None:
    """Resting sell of a position at fair value, expressed as a bid on `side`.

    `side` is the closing side: a long YES (position > 0) closes with a NO bid,
    a long NO with a YES bid. `fair` is that side's fair value. The price is
    floored in the bid's frame, so the sell is never below fair in the held
    contract's frame. A crossing price is pulled back to rest one tick inside
    the cross, which sells above fair; post_only would otherwise reject it.
    """
    held = position if side == 'no' else -position
    size = math.floor(held + 1e-9)
    if size < 1 or fair <= 0:
        return None
    price = math.floor(fair * 100 + 1e-6)
    cross = book.cross_price(side)
    if cross is not None and price >= cross:
        price = cross - 1
    price = min(price, p.max_price_c)
    return Quote(price, size) if price >= 1 else None


def floor_price(fair: float, p: MMParams, markup: float | None = None) -> int | None:
    """kalshi_core.bid_cents's rule, computed in cents with a float guard
    (bid_cents(0.70, 1.5, 15) floors 54.999… to 54)."""
    if fair <= 0:
        return None
    fair_c = fair * 100
    c = math.floor(max(fair_c / (markup or p.markup), fair_c - p.max_discount) + 1e-6)
    return c if 1 <= c <= 99 else None


def bid_price(
    book: Book,
    side: str,
    fair: float,
    own: dict[int, float],
    p: MMParams,
    *,
    markup: float | None = None,
    war_mode: bool = False,
    follow: bool = True,
) -> BidPrice:
    floor = floor_price(fair, p, markup)
    if floor is None:
        return BidPrice(None, 'fair maps to no valid bid')
    ceiling = min(math.floor(fair * 100 - p.buffer_c + 1e-9), p.max_price_c)

    price, note = floor, 'floor'
    if not (follow and p.follow_book):
        note = 'floor (not following the book)'
    elif book.stale:
        note = 'floor (stale book)'
    elif war_mode:
        price, note = ceiling, 'price war: resting at ceiling'
    else:
        best = book.best_bid_ex_own(side, own, p.follow_min_qty)
        top = book.best_bid_ex_own(side, own)
        if best is None:
            note = ('floor (no competing bid)' if top is None
                    else f'floor (no competing bid of {p.follow_min_qty}+)')
        elif best + 1 <= ceiling:
            price, note = best + 1, f'improve {best}¢'
        else:
            price, note = ceiling, f'competitor {best}¢ inside buffer'
        if top is not None and best != top:
            note += f'; ignoring smaller bids up to {top}¢'
    if price < floor:
        price, note = floor, f'{note}; held at floor'

    cross = book.cross_price(side)
    if cross is not None and price >= cross:
        price = cross - 1                          # never cross (post_only would reject)
    price = min(price, p.max_price_c)
    if price < p.min_price_c:
        return BidPrice(None, 'below min price')
    return BidPrice(price, note, floor, ceiling)
