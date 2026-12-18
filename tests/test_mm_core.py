"""Market maker: book, pricing, Kelly sizing and order-manager units. No DB, no network."""
from __future__ import annotations

import pytest

from src.mm import kelly, risk
from src.mm.book import Book
from src.mm.config import MMParams, is_mm_order
from src.mm.gateway import LiveGateway, book_side, cancel_in_chunks, yes_price
from src.mm.oms import BID, EXIT, OMS, RESTING, UNKNOWN, TokenBucket
from src.mm.quoting import Quote, bid_price, exit_quote, offer_size, side_fair

T = 'KXTITLEDTUESDAY-26NOV17-AAA'
# markup 1.5, max_discount 15; buffer pinned at 2 (default 6); follow every competing order
P = MMParams(buffer_c=2, min_follow_size=1)


def book(yes=(), no=()):
    b = Book(T)
    b.apply_snapshot({'yes_dollars_fp': [[f'{p / 100:.4f}', str(q)] for p, q in yes],
                      'no_dollars_fp': [[f'{p / 100:.4f}', str(q)] for p, q in no]})
    return b


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


# ── Book ─────────────────────────────────────────────────────────────────────

def test_book_snapshot_delta_and_ex_own():
    b = book(yes=[(20, 100), (25, 10)], no=[(60, 5)])
    assert b.best_bid('yes') == 25 and b.cross_price('yes') == 40 and b.cross_price('no') == 75
    b.apply_delta({'side': 'yes', 'price_dollars': '0.2500', 'delta_fp': '-10.00'})
    assert b.best_bid('yes') == 20
    b.apply_delta({'side': 'yes', 'price_dollars': '0.2700', 'delta_fp': '50.00'})
    assert b.best_bid_ex_own('yes', {27: 50}) == 20       # our own 27¢ is not a competitor
    assert b.best_bid_ex_own('yes', {27: 30}) == 27       # someone else also rests at 27¢


# ── Quoting: one bid, one tick above the best competing bid, floor ≤ price ≤ ceiling ──

def bp(b, side='yes', fair=0.30, own=None, p=P, **kw):
    return bid_price(b, side, fair, own or {}, p, **kw)


def test_bid_improves_one_tick():
    # fair 0.30 → floor max(20, 15) = 20¢, ceiling 28¢; competitor at 22¢ → bid 23¢.
    assert bp(book(yes=[(22, 50), (10, 5)])).price == 23


def test_bid_rests_at_ceiling_when_competitor_is_inside_buffer():
    r = bp(book(yes=[(29, 50)]))
    assert r.price == 28 and 'inside buffer' in r.note
    assert bp(book(yes=[(29, 50)]), p=MMParams(buffer_c=1, min_follow_size=1)).price == 29


def test_bid_never_goes_below_the_floor():
    # Empty book, or every competitor below the floor: rest at the floor (the old anchor price).
    assert bp(book()).price == 20
    r = bp(book(yes=[(15, 50)]))
    assert r.price == 20 and 'held at floor' in r.note
    # Cheap contracts: the floor wins over a ceiling below it (fair 3¢: floor 2¢, ceiling 1¢).
    assert bp(book(yes=[(5, 50)]), fair=0.03).price == 2
    assert bp(book(yes=[(5, 50)]), fair=0.06).price == 4                 # floor 4¢ = ceiling 4¢


def test_bid_never_counts_own_order_as_competitor():
    # Our bid rests at 23¢; the best *other* bid is 21¢ → step down to 22¢.
    assert bp(book(yes=[(23, 140), (21, 10)]), own={23: 140}).price == 22


def test_bid_never_crosses_the_book():
    # A NO bid at 75¢ means YES can be bought at 25¢: the bid must stay below it.
    assert bp(book(yes=[(24, 5)], no=[(75, 5)])).price == 24
    # Even below the floor if the opposite side has come down that far.
    assert bp(book(no=[(81, 5)])).price == 18


def test_no_side_is_symmetric():
    # fair YES 0.30 → fair NO 0.70 → floor max(46.7, 55) = 55¢, ceiling 68¢.
    assert bp(book(no=[(60, 10)]), side='no', fair=side_fair(0.30, 'no')).price == 61


def test_book_min_qty_skips_small_levels():
    b = book(yes=[(27, 3), (25, 40), (20, 100)])
    assert b.best_bid_ex_own('yes', {}, 40) == 25          # exactly the minimum counts
    assert b.best_bid_ex_own('yes', {}, 41) == 20
    assert b.best_bid_ex_own('yes', {25: 10}, 40) == 20    # our own size doesn't count toward it
    assert b.best_bid_ex_own('yes', {}, 101) is None


def test_bid_ignores_competitors_smaller_than_size_at_ceiling():
    # Default: follow levels of min_size (50) or more. fair 0.30 → floor 20¢, ceiling 28¢ (buffer 2).
    p = MMParams(buffer_c=2)
    assert p.follow_min_qty == 50
    r = bp(book(yes=[(26, 5), (22, 80)]), p=p)
    assert r.price == 23 and 'ignoring smaller bids up to 26¢' in r.note
    # A tiny order inside the buffer can't push us to the ceiling.
    assert bp(book(yes=[(29, 1), (21, 50)]), p=p).price == 22
    # Only small orders: rest at the floor.
    r = bp(book(yes=[(24, 10)]), p=p)
    assert r.price == 20 and '50+' in r.note
    # Tracks the size at ceiling unless set; 1 follows everything.
    assert MMParams(min_size=30).follow_min_qty == 30
    assert MMParams(min_follow_size=10).follow_min_qty == 10
    assert bp(book(yes=[(24, 10)]), p=MMParams(buffer_c=2, min_follow_size=1)).price == 25


def test_war_mode_rests_at_ceiling_and_stale_book_falls_back_to_floor():
    assert bp(book(yes=[(22, 5)]), war_mode=True).price == 28
    b = book(yes=[(22, 5)])
    b.stale = True
    assert bp(b).price == 20


def test_not_following_the_book_and_reposted_markup():
    assert bp(book(yes=[(22, 5)]), follow=False).price == 20
    assert bp(book(yes=[(22, 5)]), p=MMParams(follow_book=False)).price == 20
    assert bp(book(), markup=1.2).price == 25


def test_side_fair_applies_player_factors():
    assert side_fair(0.30, 'yes', yes_factor=0.67) == pytest.approx(0.201)
    assert side_fair(0.30, 'no', no_factor=0.67) == pytest.approx(0.469)


def test_retired_params_are_dropped():
    p = MMParams(anchor_volume=200, max_position=400, scouts_enabled=False, kelly_enabled=True, buffer_c=3)
    assert p.buffer_c == 3 and not hasattr(p, 'anchor_volume')
    with pytest.raises(ValueError):
        MMParams(not_a_param=1)


def test_exit_sells_the_position_at_fair():
    # Long 37.4 YES at fair 0.30 → sell YES at 30¢ = NO bid at 70¢ for 37.
    assert exit_quote(book(), 'no', 0.70, 37.4, P) == Quote(70, 37)
    assert exit_quote(book(), 'yes', 0.30, 37.4, P) is None          # nothing to close on YES
    # Long NO closes with a YES bid at YES fair.
    assert exit_quote(book(), 'yes', 0.30, -10, P) == Quote(30, 10)
    assert exit_quote(book(), 'no', 0.70, -10, P) is None
    assert exit_quote(book(), 'no', 0.70, 0.5, P) is None             # under one contract
    # Rounds in our favour: fair YES 30.5¢ → NO bid 69¢ = YES sell at 31¢.
    assert exit_quote(book(), 'no', 0.695, 5, P) == Quote(69, 5)
    # Someone bids YES 35¢ (above fair): rest one tick inside the cross, selling at 36¢.
    assert exit_quote(book(yes=[(35, 10)]), 'no', 0.70, 5, P) == Quote(64, 5)


def test_exit_counts_as_own_for_the_bid():
    m = OMS(TokenBucket(1e9, 1e9), real=True)
    m.set_target((T, 'no', EXIT), Quote(70, 20))
    (a,) = m.next_actions()
    assert a.order.coid.startswith('mmx-') and is_mm_order({'client_order_id': a.order.coid})
    m.on_result(a, True, {'order_id': 'X', 'remaining_count': '20'})
    assert m.own_levels(T, 'no') == {70: 20}


# ── Kelly sizing ─────────────────────────────────────────────────────────────

def test_kelly_cap_is_the_log_wealth_optimum():
    """With k = 1, holding max_contracts maximises expected log wealth, whatever is
    already held: the cap depends on the next contract's price, not the average cost."""
    import math
    q, price_c, cash, held = 0.70, 55, 1_000.0, 120
    c = kelly.eff_price(price_c)
    bankroll = cash + held * c

    def elog(total):
        n = total - held
        after = cash - n * c
        return q * math.log(after + total) + (1 - q) * math.log(after)

    best = max(range(held, 1_500), key=elog)
    assert kelly.max_contracts(q, price_c, bankroll, 1.0) == pytest.approx(best, abs=1)
    assert kelly.max_contracts(q, 70, bankroll, 1.0) == 0          # no edge after the fee
    assert kelly.max_contracts(q, 40, bankroll, 1.0) > kelly.max_contracts(q, 55, bankroll, 1.0)


def _k(bankroll=1_000.0, fair=None, cost=None, ladder=False, fraction=0.5):
    return kelly.KellyInputs(bankroll, fraction, fair or {}, cost or {}, ladder)


def test_bid_size_is_the_kelly_cap_minus_the_position():
    k = _k(fair={(T, 'no'): 0.70})
    cap = int(kelly.max_contracts(0.70, 55, 1_000, 0.5))
    prices = {(T, 'no', BID): 55}
    assert risk.size_bids(prices, {}, {T: 'a'}, k)[(T, 'no', BID)] == Quote(55, cap)
    assert risk.size_bids(prices, {T: -100.0}, {T: 'a'}, k)[(T, 'no', BID)].size == cap - 100
    assert risk.size_bids(prices, {T: -cap}, {T: 'a'}, k)[(T, 'no', BID)] is None
    assert risk.size_bids(prices, {T: 30.0}, {T: 'a'}, k)[(T, 'no', BID)].size == cap + 30   # closes YES first
    # Higher price, smaller cap: the bid shrinks as it climbs toward fair.
    assert risk.size_bids({(T, 'no', BID): 66}, {}, {T: 'a'}, k)[(T, 'no', BID)].size < cap
    assert risk.size_bids(prices, {}, {T: 'a'}, _k(bankroll=0.0, fair={(T, 'no'): 0.70})) \
        == {(T, 'no', BID): None}
    assert risk.size_bids({(T, 'no', BID): None}, {}, {T: 'a'}, k) == {(T, 'no', BID): None}


def test_offer_scales_from_max_at_floor_to_min_at_ceiling():
    p = MMParams()                                   # 200 at the floor, 50 at the ceiling, buffer 6
    assert (p.max_size, p.min_size, p.buffer_c) == (200, 50, 6)
    # NO fair 0.70: floor 55¢, ceiling 64¢.
    r = bid_price(book(no=[(59, 60)]), 'no', 0.70, {}, p)
    assert (r.price, r.floor, r.ceiling) == (60, 55, 64)
    assert offer_size(55, 55, 64, p) == 200 and offer_size(64, 55, 64, p) == 50
    assert offer_size(60, 55, 64, p) == 116                    # 200 − 150 × 5/9
    assert offer_size(54, 55, 64, p) == 200                    # pulled below the floor by the cross
    assert offer_size(4, 4, 3, p) == 200                       # cheap contract: floor above ceiling
    with pytest.raises(ValueError):
        MMParams(min_size=300)


def test_bid_offers_the_smaller_of_n_and_the_kelly_room():
    slot = (T, 'no', BID)
    prices, player_of = {slot: 55}, {T: 'a'}
    big = _k(bankroll=1e6, fair={(T, 'no'): 0.70})
    assert risk.size_bids(prices, {}, player_of, big, {slot: 200})[slot] == Quote(55, 200)          # N binds
    assert risk.size_bids(prices, {T: -500.0}, player_of, big, {slot: 200})[slot] == Quote(55, 200)  # N is per order
    small = _k(bankroll=1_000, fair={(T, 'no'): 0.70}, fraction=0.25)
    cap = int(kelly.max_contracts(0.70, 55, 1_000, 0.25))
    assert cap < 200
    assert risk.size_bids(prices, {}, player_of, small, {slot: 200})[slot] == Quote(55, cap)        # Kelly binds
    assert risk.size_bids(prices, {T: -100.0}, player_of, small, {slot: 200})[slot] == Quote(55, cap - 100)


def test_kelly_ladder_shares_one_budget_and_counts_held_cost():
    t3 = 'KXTITLEDTUESTOP-26NOV17T3-AAA'
    fair = {(T, 'no'): 0.70, (t3, 'no'): 0.50}
    budget = 0.5 * 1_000 * max(kelly.kelly_frac(0.70, 55), kelly.kelly_frac(0.50, 35))
    prices = {(T, 'no', BID): 55, (t3, 'no', BID): 35}
    player_of = {T: 'a', t3: 'a'}

    out = risk.size_bids(prices, {}, player_of, _k(fair=fair, ladder=True))
    resting = sum(q.price * q.size / 100 for q in out.values() if q)
    assert resting <= budget and resting > budget - 2

    # $50 already at risk on Player A's NO top-3 (at its average cost) comes off the budget.
    out = risk.size_bids(prices, {t3: -100.0}, player_of, _k(fair=fair, cost={t3: 50.0}, ladder=True))
    assert sum(q.price * q.size / 100 for q in out.values() if q) <= budget - 50
    # Held cost beyond the budget: nothing more is offered on that side.
    out = risk.size_bids(prices, {t3: -400.0}, player_of, _k(fair=fair, cost={t3: 200.0}, ladder=True))
    assert all(q is None for q in out.values())


# ── OMS ──────────────────────────────────────────────────────────────────────

def oms(cap=1000.0, refill=1000.0):
    clock = Clock()
    return OMS(TokenBucket(cap, refill, clock=clock), clock=clock, cancel_reserve=4), clock


def ack(o, a, **resp):
    o.on_result(a, True, {'order_id': f'id-{a.order.coid}', 'remaining_count': f'{a.size}', **resp})


def test_oms_create_amend_decrease_cancel():
    m, _ = oms()
    slot = (T, 'yes', BID)
    m.set_target(slot, Quote(23, 140))
    [a] = m.next_actions()
    assert a.kind == 'create' and a.order.coid.startswith('mmb-')
    assert m.next_actions() == []                         # one request in flight per slot
    ack(m, a)
    m.set_target(slot, Quote(24, 120))
    [a] = m.next_actions()
    assert a.kind == 'amend' and (a.price, a.size) == (24, 120)
    m.on_result(a, True, {'remaining_count': '120'})
    m.set_target(slot, Quote(24, 100))
    [a] = m.next_actions()
    assert a.kind == 'decrease'
    m.on_result(a, True, {'remaining_count': '100'})
    m.set_target(slot, None)
    [a] = m.next_actions()
    assert a.kind == 'cancel' and a.priority == 0
    m.on_result(a, True, {})
    assert slot not in m.orders


def test_oms_partly_filled_order_is_cancelled_then_recreated():
    m, _ = oms()
    slot = (T, 'yes', BID)
    m.set_target(slot, Quote(20, 200))
    [a] = m.next_actions()
    ack(m, a)
    ev = m.on_fill({'trade_id': 't1', 'client_order_id': a.order.coid, 'count_fp': '50',
                    'yes_price_dollars': '0.2000'})
    assert ev.tier == BID and ev.remaining == 150 and not ev.fully_filled
    assert m.on_fill({'trade_id': 't1', 'client_order_id': a.order.coid, 'count_fp': '50'}) is None
    m.set_target(slot, Quote(19, 200))
    [c] = m.next_actions()
    assert c.kind == 'cancel'                              # amend total would be ambiguous after fills
    m.on_result(c, True, {})
    [n] = m.next_actions()
    assert n.kind == 'create' and n.price == 19


def test_oms_full_fill_reports_wipe_and_late_fill_after_close():
    m, _ = oms()
    slot = (T, 'no', BID)
    m.set_target(slot, Quote(55, 200))
    [a] = m.next_actions()
    ack(m, a)
    m.on_user_order({'order_id': f'id-{a.order.coid}', 'status': 'executed', 'remaining_count_fp': '0.00',
                     'last_updated_ts_ms': 5})
    ev = m.on_fill({'trade_id': 't9', 'order_id': f'id-{a.order.coid}', 'count_fp': '200',
                    'client_order_id': a.order.coid, 'yes_price_dollars': '0.4500'})
    assert ev.fully_filled and ev.price == 55 and ev.order_size == 200


def test_token_bucket_throttles_and_keeps_reserve_for_cancels():
    m, clock = oms(cap=12, refill=10)
    for i in range(3):
        m.set_target((f'{T}{i}', 'yes', BID), Quote(20, 10))
    first = m.next_actions()
    assert len(first) == 0                                # 12 − 10 < reserve 4
    clock.t = 0.2                                         # bucket is capped at 12
    m.cancel_reserve = 0
    assert len(m.next_actions()) == 1
    clock.t = 1.2
    assert len(m.next_actions()) == 1


def test_oms_unknown_after_5xx_resolves_by_reconcile():
    m, _ = oms()
    slot = (T, 'yes', BID)
    m.set_target(slot, Quote(20, 200))
    [a] = m.next_actions()
    m.on_result(a, False, error='timeout', status=None)
    assert m.orders[slot].state == UNKNOWN and m.next_actions() == []
    orphans = m.reconcile([{'client_order_id': a.order.coid, 'order_id': 'X', 'ticker': T,
                            'yes_price_dollars': '0.2000', 'remaining_count_fp': '200.00'},
                           {'client_order_id': 'mms-stray', 'order_id': 'Y', 'ticker': T}], is_mm_order)
    assert m.orders[slot].state == RESTING and m.orders[slot].order_id == 'X'
    assert [o['order_id'] for o in orphans] == ['Y']


def test_external_orders_count_as_own():
    m, _ = oms()
    m.reconcile([{'order_id': 'manual', 'ticker': T, 'outcome_side': 'yes', 'action': 'buy',
                  'yes_price_dollars': '0.2400', 'remaining_count': 30}], is_mm_order)
    assert m.own_levels(T, 'yes') == {24: 30.0}
    m.on_user_order({'order_id': 'manual', 'status': 'canceled', 'ticker': T}, is_mm_order)
    assert m.own_levels(T, 'yes') == {}


def test_live_gateway_converts_no_bids_to_yes_frame_asks():
    assert book_side('no') == 'ask' and yes_price('no', 55) == 45

    class C:
        order_body = staticmethod(__import__('kalshi_core').KalshiClient.order_body)

        def create_order(self, **kw):
            self.kw = kw
            return {'order_id': '1', 'remaining_count': '5.00'}

    c = C()
    m, _ = oms()
    m.set_target((T, 'no', BID), Quote(55, 5))
    [a] = m.next_actions()
    r = LiveGateway(c).execute(a, expiration_ts=123, group='g')
    assert r.ok and c.kw['book_side'] == 'ask' and c.kw['yes_price_c'] == 45
    body = C.order_body(**c.kw)
    assert body['post_only'] is True and body['expiration_time'] == 123 and body['side'] == 'ask'
    assert body['client_order_id'].startswith('mmb-') and body['order_group_id'] == 'g'


def test_cancel_in_chunks_paces_and_retries_429():
    class Throttled(Exception):
        response = type('R', (), {'status_code': 429})()

    class C:
        def __init__(self):
            self.calls, self.fail_next = [], 2

        def batch_cancel_orders(self, part):
            if self.fail_next:
                self.fail_next -= 1
                raise Throttled()
            self.calls.append(len(part))

    c, sleeps = C(), []
    pairs = [(f'o{i}', 'T') for i in range(45)]
    assert cancel_in_chunks(c, pairs, sleep=sleeps.append) == 45
    assert c.calls == [20, 20, 5]
    assert sleeps[:2] == [1.0, 2.0]                     # backoff on the two 429s

    c2 = C()
    c2.fail_next = 99
    with pytest.raises(Throttled):
        cancel_in_chunks(c2, pairs, retries=2, sleep=lambda s: None)
