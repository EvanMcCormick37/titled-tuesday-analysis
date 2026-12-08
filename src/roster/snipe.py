"""Order planning for the roster snipe: sells, then ROI-ranked taker buys, then resting NO bids.

Pure functions over the `compute_edges` frame (one row per ask level: Market Ticker,
Side 'YES'|'NO', Ask Price ($), Quantity Available, EV, Order Price, ROI, ...), so
they can be tested without Kalshi.

On Kalshi a position is net: buying NO while holding YES sells the YES. So a sell is
a taker buy of the opposite side, capped at the contracts held.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import pandas as pd

from kalshi_core import kalshi_order_price


@dataclass
class Order:
    kind: str                 # 'sell' | 'buy' | 'rest'
    ticker: str
    side: str                 # 'yes' | 'no', the side bought
    count: int
    limit_c: int              # fill-or-kill limit (takers) or bid price (rests)
    cost: float               # fee-inclusive dollars (takers); count × price (rests)
    ev: float                 # expected value of the contracts, in dollars
    label: str = ''
    n: int | None = None
    levels: list[tuple[int, int]] = field(default_factory=list)   # (price_c, qty) taken
    expiration_ts: int | None = None                               # rests only

    @property
    def roi(self) -> float:
        return self.ev / self.cost if self.cost else 0.0

    @property
    def expected_return(self) -> float:
        return self.ev - self.cost


def _price_c(ask_dollars: float) -> int:
    return math.ceil(round(ask_dollars * 100, 6))


def aggregate(levels: pd.DataFrame, kind: str, min_roi: float, cap: int,
              budget: float | None = None) -> Order | None:
    """Sweep one contract-side's ask levels, cheapest first, while ROI > min_roi.

    Stops at `cap` contracts and, if given, `budget` fee-inclusive dollars. Returns one
    fill-or-kill order at the worst level taken (Kalshi fills the better levels first).
    """
    if levels.empty or cap <= 0:
        return None
    levels = levels.sort_values('Ask Price ($)')
    first = levels.iloc[0]
    count, cost, ev, worst, taken = 0, 0.0, 0.0, 0, []
    for _, row in levels.iterrows():
        if row['ROI'] <= min_roi:
            break
        q = min(int(row['Quantity Available']), cap - count)
        if budget is not None:
            q = min(q, int((budget - cost) // row['Order Price']))
        if q <= 0:
            break
        count += q
        cost += q * row['Order Price']
        ev += q * row['EV']
        worst = _price_c(row['Ask Price ($)'])
        taken.append((worst, q))
    if count == 0:
        return None
    return Order(kind, first['Market Ticker'], first['Side'].lower(), count, worst,
                 round(cost, 4), round(ev, 4), str(first.get('Player Name', '')),
                 int(first['n']) if 'n' in first else None, taken)


def _groups(edges: pd.DataFrame):
    return edges.groupby(['Market Ticker', 'Side'], sort=False) if not edges.empty else []


def plan_sells(edges: pd.DataFrame, holdings: dict[str, tuple[str, int]],
               min_roi: float = 1.0) -> list[Order]:
    """Close held contracts whose sale beats their roster fair value, highest ROI first.

    holdings: ticker → (side held 'yes'|'no', contracts). Selling YES = buying NO.
    """
    out = []
    for (ticker, side), levels in _groups(edges):
        held = holdings.get(ticker)
        if not held or side.lower() == held[0]:
            continue
        o = aggregate(levels, 'sell', min_roi, held[1])
        if o:
            out.append(o)
    return sorted(out, key=lambda o: o.roi, reverse=True)


def remove_taken(edges: pd.DataFrame, orders: list[Order]) -> pd.DataFrame:
    """The edges left after `orders` take their levels (for previewing later phases)."""
    if edges.empty or not orders:
        return edges
    edges = edges.copy()
    for o in orders:
        for price_c, q in o.levels:
            m = ((edges['Market Ticker'] == o.ticker) & (edges['Side'] == o.side.upper())
                 & (edges['Ask Price ($)'].map(_price_c) == price_c))
            edges.loc[m, 'Quantity Available'] -= q
    return edges[edges['Quantity Available'] >= 1]


def plan_buys(edges: pd.DataFrame, min_roi: float, min_expected_return: float, cap: int,
              budget: float, bought: dict[tuple[str, str], int] | None = None) -> list[Order]:
    """Taker buys ranked by ROI, highest first, spending at most `budget`.

    Each contract-side takes up to `cap` contracts in total across sweeps (`bought`
    holds what earlier sweeps took). An order the remaining budget can only partly
    afford is shrunk, and dropped if its expected return then falls below the minimum.
    """
    bought = bought or {}
    candidates = []
    for (ticker, side), levels in _groups(edges):
        room = cap - bought.get((ticker, side.lower()), 0)
        o = aggregate(levels, 'buy', min_roi, room)
        if o and o.expected_return >= min_expected_return:
            candidates.append((o, levels, room))
    out, left = [], budget
    for o, levels, room in sorted(candidates, key=lambda c: c[0].roi, reverse=True):
        if o.cost > left:
            o = aggregate(levels, 'buy', min_roi, room, budget=left)
            if not o or o.expected_return < min_expected_return:
                continue
        out.append(o)
        left -= o.cost
    return out


def plan_rests(markets: list[dict], predictions: pd.DataFrame, name_map: dict[str, str],
               rostered: set[str], match, edge_c: int, count: int,
               expiration_ts: int | None = None) -> list[Order]:
    """Resting NO bids `edge_c` cents below fair NO, on rostered players only.

    markets: Kalshi contracts with `ticker`, `n`, `yes_sub_title`. `match` is
    `data.match_player`. Fair NO = 1 − P(top N), the player being certain to play.
    """
    out = []
    for m in markets:
        name = m.get('yes_sub_title', '')
        u = match(name, name_map)
        col = f'P_top{m["n"]}_given_play'
        if u is None or u not in rostered or u not in predictions.index or col not in predictions:
            continue
        fair_no = 1.0 - float(predictions.loc[u, col]) * float(predictions.loc[u, 'p_participate'])
        price = min(99, math.floor(round(fair_no * 100 - edge_c, 6)))
        if price < 1:
            continue
        out.append(Order('rest', m['ticker'], 'no', count, price, count * price / 100,
                         count * fair_no, name, int(m['n']), expiration_ts=expiration_ts))
    return sorted(out, key=lambda o: o.roi, reverse=True)


def levels_from_book(ob: dict, ticker: str, side: str, ev: float, label: str = '',
                     n: int | None = None) -> pd.DataFrame:
    """One contract-side's ask levels from a raw order book, priced like `compute_edges`."""
    key = 'no_dollars' if side == 'yes' else 'yes_dollars'   # YES asks = 1 − NO bids
    rows = [{'Market Ticker': ticker, 'Side': side.upper(), 'Player Name': label, 'n': n,
             'Ask Price ($)': 1.0 - float(p), 'Quantity Available': float(q)}
            for p, q in (ob.get(key) or [])]
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df['EV'] = ev
    df['Order Price'] = df['Ask Price ($)'].apply(kalshi_order_price)
    df['ROI'] = df['EV'] / df['Order Price']
    return df
