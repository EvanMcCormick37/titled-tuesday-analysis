"""Order planning for scripts/roster_snipe.py (src/roster/snipe.py)."""
import pandas as pd
import pytest

from kalshi_core import kalshi_order_price
from src.roster import snipe


def _levels(rows):
    """rows: (ticker, side, ask_c, qty, ev)"""
    df = pd.DataFrame([{'Market Ticker': t, 'Side': s, 'Ask Price ($)': a / 100, 'Quantity Available': q,
                        'EV': ev, 'Player Name': t, 'n': 1} for t, s, a, q, ev in rows])
    df['Order Price'] = df['Ask Price ($)'].apply(kalshi_order_price)
    df['ROI'] = df['EV'] / df['Order Price']
    return df


def test_aggregate_sweeps_levels_until_roi_or_cap():
    lv = _levels([('A', 'YES', 30, 50, 0.5), ('A', 'YES', 40, 100, 0.5), ('A', 'YES', 48, 100, 0.5)])
    o = snipe.aggregate(lv, 'buy', min_roi=1.1, cap=120)
    assert o.count == 120 and o.limit_c == 40 and o.levels == [(30, 50), (40, 70)]
    o = snipe.aggregate(lv, 'buy', min_roi=1.1, cap=1000)
    assert o.count == 150 and o.limit_c == 40          # 48¢ level fails ROI 1.1 at fair 50¢


def test_aggregate_respects_budget():
    lv = _levels([('A', 'YES', 30, 100, 0.5)])
    o = snipe.aggregate(lv, 'buy', 1.1, 200, budget=10.0)
    assert o.count == int(10.0 // kalshi_order_price(0.30)) and o.cost <= 10.0


def test_sells_only_close_held_contracts_at_profit_over_fair():
    # Held YES on a no-show (fair YES 0): any NO ask below fair NO (1.0) after fees is a sale.
    edges = _levels([('DEAD', 'NO', 97, 500, 1.0), ('DEAD', 'YES', 2, 500, 0.0),
                     ('OTHER', 'NO', 50, 100, 0.9)])
    sells = snipe.plan_sells(edges, {'DEAD': ('yes', 120)}, min_roi=1.0)
    assert [(o.ticker, o.side, o.count) for o in sells] == [('DEAD', 'no', 120)]


def test_buys_ranked_by_roi_and_capped_across_sweeps():
    edges = _levels([('LOW', 'YES', 40, 200, 0.5), ('HIGH', 'NO', 20, 300, 0.5)])
    buys = snipe.plan_buys(edges, 1.1, 1.0, cap=200, budget=1000, bought={('HIGH', 'no'): 150})
    assert [o.ticker for o in buys] == ['HIGH', 'LOW']
    assert buys[0].count == 50 and buys[1].count == 200


def test_buys_spend_budget_on_highest_roi_first():
    edges = _levels([('LOW', 'YES', 40, 200, 0.5), ('HIGH', 'NO', 20, 200, 0.5)])
    buys = snipe.plan_buys(edges, 1.1, 1.0, cap=200, budget=50, bought={})
    assert buys[0].ticker == 'HIGH' and sum(o.cost for o in buys) <= 50


def test_buys_drop_orders_below_min_expected_return():
    edges = _levels([('A', 'YES', 40, 10, 0.5)])
    assert snipe.plan_buys(edges, 1.1, 10.0, 200, 1000) == []


def test_remove_taken_subtracts_preview_sells():
    edges = _levels([('A', 'NO', 60, 100, 0.9)])
    sells = snipe.plan_sells(edges, {'A': ('yes', 40)})
    left = snipe.remove_taken(edges, sells)
    assert left['Quantity Available'].tolist() == [60]


def test_rests_only_on_rostered_players_at_fair_minus_edge():
    preds = pd.DataFrame({'p_participate': [1.0, 0.0], 'P_top1_given_play': [0.30, 0.0]},
                         index=['here', 'gone'])
    markets = [{'ticker': 'T-HERE', 'n': 1, 'yes_sub_title': 'Here'},
               {'ticker': 'T-GONE', 'n': 1, 'yes_sub_title': 'Gone'}]
    rests = snipe.plan_rests(markets, preds, {'Here': 'here', 'Gone': 'gone'}, {'here'},
                             lambda n, m: m.get(n), edge_c=15, count=200, expiration_ts=123)
    assert [(o.ticker, o.side, o.limit_c, o.expiration_ts) for o in rests] == [('T-HERE', 'no', 55, 123)]


def test_levels_from_book_matches_compute_edges_framing():
    ob = {'yes_dollars': [['0.0300', '50']], 'no_dollars': [['0.6000', '20']]}
    no = snipe.levels_from_book(ob, 'X', 'no', ev=1.0)
    yes = snipe.levels_from_book(ob, 'X', 'yes', ev=0.5)
    assert no['Ask Price ($)'].iloc[0] == pytest.approx(0.97)
    assert yes['Ask Price ($)'].iloc[0] == pytest.approx(0.40)
