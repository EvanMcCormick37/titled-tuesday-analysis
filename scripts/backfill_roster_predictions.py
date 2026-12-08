#!/usr/bin/env python3
"""Backfill `roster_predictions` for past events that have model predictions.

For every date in `historical_predictions` or `backtest` for the market whose results
are in its standings table, the pool is rebuilt from history before that date
(`as_of`) and the event is simulated with its actual field fixed. The field is everyone
in the standings, so it includes the few late joiners that the live run (round-1
pairings) would miss. Existing rows for a date are replaced.

    python scripts/backfill_roster_predictions.py                       # both Swiss markets
    python scripts/backfill_roster_predictions.py --market freestyle_friday
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import get_conn  # noqa: E402
from src.markets import FREESTYLE_FRIDAY, TITLED_TUESDAY  # noqa: E402
from src.roster import store  # noqa: E402
from src.roster.model import prepare_pool, simulate_roster  # noqa: E402

SPECS = {s.slug: s for s in (TITLED_TUESDAY, FREESTYLE_FRIDAY)}


def event_dates(spec) -> list[tuple[str, str]]:
    """(date, slug) for each predicted date that has results."""
    table = spec.model.standings_table
    with get_conn() as conn:
        predicted = {r[0] for q in ('historical_predictions', 'backtest') for r in conn.execute(
            f'SELECT DISTINCT tourn_date FROM {q} WHERE market = ?', (spec.slug,)).fetchall()}
        played = dict(conn.execute(
            f'SELECT substr(CAST(date AS TEXT), 1, 10), MIN(tournament_slug) FROM {table} '
            f'GROUP BY substr(CAST(date AS TEXT), 1, 10)').fetchall())
    return sorted((d, played[d]) for d in predicted if d in played)


def roster(spec, slug: str) -> list[str]:
    q = f'SELECT username FROM {spec.model.standings_table} WHERE tournament_slug = ?'
    if spec.model.played_filter:
        q += f' AND {spec.model.played_filter}'
    with get_conn() as conn:
        return [r[0] for r in conn.execute(q, (slug,)).fetchall()]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--market', choices=sorted(SPECS), action='append',
                    help='repeatable; default: both Swiss markets')
    ap.add_argument('--n-sims', type=int, default=100_000)
    args = ap.parse_args()

    store.init_schema()
    for slug_ in args.market or sorted(SPECS):
        spec = SPECS[slug_]
        dates = event_dates(spec)
        print(f'{spec.label}: {len(dates)} events')
        for d, event_slug in dates:
            t = time.monotonic()
            field = roster(spec, event_slug)
            run = simulate_roster(prepare_pool(spec, as_of=d), field, n_sims=args.n_sims)
            store.save(spec.slug, d, run.results, event_slug, len(field))
            print(f'  {d}  field {len(field):4d}  simulated {len(run.results):4d}  '
                  f'({len(run.not_in_pool)} with < 5 prior events left out)  {time.monotonic() - t:.0f}s',
                  flush=True)


if __name__ == '__main__':
    main()
