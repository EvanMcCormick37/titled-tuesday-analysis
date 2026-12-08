#!/usr/bin/env python3
"""Trade Titled Tuesday off the starting roster, run by hand from the laptop.

1. Builds the player pool (start it ~10 minutes before the event).
2. Polls chess.com for the round-1 pairings of the pasted event.
3. Re-simulates with the roster fixed and saves the result to `roster_predictions`.
4. Shows the plan, and on Enter (with --live) sends, in this order:
     sells  held contracts whose sale beats their roster fair value (ROI > --sell-min-roi),
            highest ROI first; they free cash for the buys
     buys   fill-or-kill takers, ROI > --min-roi and expected return >= --min-expected-return,
            up to --max-qty per contract and side, highest ROI first until the budget is spent
            (re-planned on fresh books after the sells)
     rests  NO bids --rest-edge cents below fair NO on rostered players, expiring
            --rest-minutes after the start (11:10)
   A fill-or-kill that misses is re-planned on that contract's fresh book and sent once more.
5. Then it re-plans sells and buys on fresh books and asks again (Enter fires, q quits).
   There is no automatic cutoff.

Without --live nothing is sent. Rehearse against a past event's roster:

    python scripts/roster_snipe.py --roster-from titled-tuesday-blitz-november-03-2026-31201855

Tomorrow:

    python scripts/roster_snipe.py --slug <pasted chess.com URL> --live
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd
import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from kalshi_core import KalshiClient, _to_kalshi_date  # noqa: E402

from src.data import match_player  # noqa: E402
from src.kalshi_markets import get_event_markets  # noqa: E402
from src.markets import TITLED_TUESDAY  # noqa: E402
from src.roster import chesscom, snipe, store  # noqa: E402
from src.roster.model import prepare_pool, simulate_roster  # noqa: E402
from src.trade_plan import OrderIntent, Plan, execute_plan, print_emit  # noqa: E402
from src.trading import _load_predictions, compute_edges  # noqa: E402

LOG_DIR = PROJECT_ROOT / 'data' / 'roster'
TRADED_NS = (1, 3, 5, 8)


def _ts() -> str:
    return datetime.now().strftime('%H:%M:%S')


def balance(client: KalshiClient) -> float:
    b = client._get('/portfolio/balance', auth=True)
    if 'balance_dollars' in b:
        return float(b['balance_dollars'])
    return float(b['balance']) / 100


def holdings(client: KalshiClient, spec, event_date: str) -> dict[str, tuple[str, int]]:
    pos = client.get_positions()
    if pos.empty:
        return {}
    pattern = spec.ticker_pattern(_to_kalshi_date(event_date))
    out = {}
    for _, r in pos.iterrows():
        p = float(r.get('position_fp', 0) or 0)
        if p and pattern.search(r['ticker']):
            out[r['ticker']] = ('yes' if p > 0 else 'no', int(abs(p)))
    return out


def poll_roster(slug: str, spec, event_date: str, every: float, min_size: int) -> list[str]:
    session = requests.Session()
    start = spec.start_ts(event_date)
    last_print = 0.0
    while True:
        try:
            players = chesscom.round1_players(slug, session)
        except Exception as e:  # noqa: BLE001 — keep polling through transient errors
            players = []
            print(f'  {_ts()} roster fetch failed: {e}')
        if len(players) >= min_size:
            print(f'  {_ts()} ({time.time() - start:+.0f}s from start) round 1 has {len(players)} players')
            return players
        if time.monotonic() - last_print > 15:
            print(f'  {_ts()} ({time.time() - start:+.0f}s from start) round 1 lists {len(players)} players; polling')
            last_print = time.monotonic()
        time.sleep(every)


def show_players(markets, run, pre: pd.DataFrame | None) -> None:
    names = {}
    for m in markets:
        names.setdefault(m.get('yes_sub_title', ''), None)
    rostered = set(run.rostered)
    rows = []
    for name in names:
        u = match_player(name, run.name_map)
        status = ('unmatched' if u is None else 'PLAYING' if u in run.results.index
                  else 'playing, no model' if u in rostered else 'absent')
        row = {'player': name, 'status': status}
        for n in TRADED_NS:
            col = f'P_top{n}_given_play'
            row[f'top{n}'] = run.predictions.loc[u, col] * run.predictions.loc[u, 'p_participate'] \
                if u in run.predictions.index else float('nan')
            if pre is not None:
                row[f'pre{n}'] = (pre.loc[u, 'p_participate'] * pre.loc[u, col]) if u in pre.index else float('nan')
        rows.append(row)
    df = pd.DataFrame(rows).sort_values(['status', 'top1'], ascending=[False, False])
    print(df.to_string(index=False, float_format=lambda x: f'{x:.3f}'))


def show_orders(title: str, orders: list[snipe.Order]) -> None:
    print(f'\n{title}: {len(orders)} orders, ${sum(o.cost for o in orders):,.2f} '
          f'(expected return ${sum(o.expected_return for o in orders):,.2f})')
    for o in orders:
        print(f'  {o.kind:4s} {o.ticker:42s} {o.side.upper():3s} {o.count:4d} @ <={o.limit_c:2d}c  '
              f'ROI {o.roi:5.2f}  ER ${o.expected_return:7.2f}  {o.label}')


def send(client, event_date: str, o: snipe.Order) -> bool:
    plan = Plan('roster_snipe', event_date, orders=[OrderIntent(
        kind='place' if o.kind == 'rest' else 'take', ticker=o.ticker, side=o.side, count=o.count,
        price_c=o.limit_c, expiration_ts=o.expiration_ts, label=o.label)])
    return execute_plan(client, plan, print_emit, sleep_write=0).placed == 1


def fire_taker(client, event_date: str, o: snipe.Order, min_roi: float) -> snipe.Order | None:
    """Send one fill-or-kill; if it misses, re-plan on that contract's fresh book and send once more."""
    if send(client, event_date, o):
        return o
    ev = o.ev / o.count
    levels = snipe.levels_from_book(client.get_orderbook(o.ticker), o.ticker, o.side, ev, o.label, o.n)
    retry = snipe.aggregate(levels, o.kind, min_roi, o.count, budget=o.cost)
    if retry is None:
        print(f'    {o.ticker} {o.side.upper()}: edge gone on refresh')
        return None
    print(f'    retrying {o.ticker} {o.side.upper()} {retry.count} @ <={retry.limit_c}c')
    return retry if send(client, event_date, retry) else None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--slug', help='chess.com event URL or slug (live mode)')
    ap.add_argument('--roster-from', help="use this past event's round-1 roster immediately (rehearsal)")
    ap.add_argument('--date', help='event date (default: next Titled Tuesday on or after today)')
    ap.add_argument('--live', action='store_true', help='send orders (asks for Enter first)')
    ap.add_argument('--min-roi', type=float, default=1.1)
    ap.add_argument('--min-expected-return', type=float, default=1.0, help='dollars per order')
    ap.add_argument('--max-qty', type=int, default=200, help='contracts per contract and side')
    ap.add_argument('--budget', type=float, help='dollars for buys across the session (default: cash balance)')
    ap.add_argument('--sell-min-roi', type=float, default=1.0)
    ap.add_argument('--rest-edge', type=int, default=15, help='cents below fair NO')
    ap.add_argument('--rest-count', type=int, default=200)
    ap.add_argument('--rest-minutes', type=int, default=10, help='rest expiry, minutes after start')
    ap.add_argument('--no-rests', action='store_true')
    ap.add_argument('--n-sims', type=int, default=100_000)
    ap.add_argument('--poll', type=float, default=3.0, help='seconds between roster polls')
    ap.add_argument('--min-roster', type=int, default=200)
    args = ap.parse_args()
    if not (args.slug or args.roster_from):
        ap.error('--slug (live) or --roster-from (rehearsal) is required')
    if args.live and args.roster_from:
        ap.error('--roster-from is for rehearsal; it cannot be combined with --live')

    spec = TITLED_TUESDAY
    event_date = args.date or spec.next_event_on_or_after().isoformat()
    slug = chesscom.slug_from_url(args.roster_from or args.slug, spec.event_slug_pattern)
    rest_expiry = spec.start_ts(event_date, args.rest_minutes)
    mode = 'LIVE' if args.live else 'DRY RUN'
    rest_expiry_et = f'{datetime.fromtimestamp(rest_expiry, ZoneInfo(spec.timezone)):%H:%M} ET'
    print(f'[{mode}] {spec.label} {event_date}, event {slug}, rests expire {rest_expiry_et}')

    client = KalshiClient()
    t = time.monotonic()
    print(f'{_ts()} building player pool...')
    pool = prepare_pool(spec)
    markets = get_event_markets(client, spec, event_date)
    try:
        pre = _load_predictions(spec.slug)
    except Exception:  # noqa: BLE001 — comparison only
        pre = None
    print(f'{_ts()} pool of {len(pool.players):,} ready in {time.monotonic() - t:.0f}s; '
          f'{len(markets)} Kalshi contracts listed')
    if not markets:
        print('WARNING: no Kalshi contracts found for this date')

    print(f'{_ts()} waiting for round-1 pairings...')
    roster = (chesscom.round1_players(slug) if args.roster_from
              else poll_roster(slug, spec, event_date, args.poll, args.min_roster))
    t_roster = time.monotonic()
    run = simulate_roster(pool, roster, n_sims=args.n_sims)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%H%M%S')
    if not args.roster_from:     # a rehearsal's roster belongs to another event; keep it out
        store.save(spec.slug, event_date, run.results, slug, len(roster))
        (LOG_DIR / f'{spec.slug}-{event_date}-roster.json').write_text(json.dumps(
            {'slug': slug, 'fetched': datetime.now().isoformat(), 'roster': roster}))
    print(f'{_ts()} simulated {len(run.results)} rostered players in {time.monotonic() - t_roster:.1f}s '
          f'({len(run.not_in_pool)} rostered accounts have too little history and are left out)\n')
    show_players(markets, run, pre)

    log: dict = {'slug': slug, 'event_date': event_date, 'live': args.live, 'sweeps': []}
    bought: dict[tuple[str, str], int] = {}
    spent = 0.0
    rests_done = args.no_rests
    first = True

    while True:
        held = holdings(client, spec, event_date)
        edges, unmatched = compute_edges(client, event_date, spec=spec,
                                         preds=run.predictions, name_map=run.name_map)
        sells = snipe.plan_sells(edges, held, args.sell_min_roi)
        cash = balance(client)
        budget = cash if args.budget is None else min(cash, args.budget - spent)
        buys = snipe.plan_buys(snipe.remove_taken(edges, sells), args.min_roi,
                               args.min_expected_return, args.max_qty, budget, bought)
        rests = [] if rests_done else snipe.plan_rests(
            markets, run.predictions, run.name_map, set(run.results.index), match_player,
            args.rest_edge, args.rest_count, rest_expiry)
        print(f'\n{_ts()} cash ${cash:,.2f}, buy budget ${budget:,.2f}, holding {len(held)} contracts on this event'
              + (f', unmatched Kalshi names: {unmatched}' if unmatched else ''))
        show_orders('SELLS', sells)
        show_orders('BUYS (re-planned on fresh books after the sells)', buys)
        if not rests_done:
            show_orders(f'RESTING NO BIDS (expire {rest_expiry_et})', rests)
        if first:
            print(f'\nRoster to plan: {time.monotonic() - t_roster:.1f}s')
            first = False

        if not args.live:
            print('\n[DRY RUN] nothing sent.')
            return
        answer = input('\nEnter = FIRE, q = quit: ').strip().lower()
        if answer == 'q':
            break

        sweep = {'at': datetime.now().isoformat(), 'sells': [], 'buys': [], 'rests': []}
        for o in sells:
            done = fire_taker(client, event_date, o, args.sell_min_roi)
            if done:
                sweep['sells'].append(asdict(done))
        if sells:
            edges, _ = compute_edges(client, event_date, spec=spec,
                                     preds=run.predictions, name_map=run.name_map)
            cash = balance(client)
            budget = cash if args.budget is None else min(cash, args.budget - spent)
            buys = snipe.plan_buys(edges, args.min_roi, args.min_expected_return,
                                   args.max_qty, budget, bought)
            show_orders('BUYS (re-planned)', buys)
        for o in buys:
            done = fire_taker(client, event_date, o, args.min_roi)
            if done:
                bought[(done.ticker, done.side)] = bought.get((done.ticker, done.side), 0) + done.count
                spent += done.cost
                sweep['buys'].append(asdict(done))
        if not rests_done:
            # All of them, regardless of cash: Kalshi cancels resting bids itself when the
            # balance can no longer cover them.
            for o in rests:
                if send(client, event_date, o):
                    sweep['rests'].append(asdict(o))
                time.sleep(0.1)    # creates cost 10 of the 100 write tokens/s
            skipped = len(rests) - len(sweep['rests'])
            if skipped:
                print(f'  {skipped} resting bids rejected')
            rests_done = True
        log['sweeps'].append(sweep)
        (LOG_DIR / f'{spec.slug}-{event_date}-trades-{stamp}.json').write_text(json.dumps(log, indent=1))
        print(f'\n{_ts()} sweep done: {len(sweep["sells"])} sells, {len(sweep["buys"])} buys '
              f'(${sum(b["cost"] for b in sweep["buys"]):,.2f}), {len(sweep["rests"])} rests placed. '
              f'Bought ${spent:,.2f} this session. Re-planning on fresh books...')


if __name__ == '__main__':
    main()
