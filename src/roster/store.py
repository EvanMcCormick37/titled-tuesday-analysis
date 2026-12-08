"""`roster_predictions`: one row per (market, tourn_date, rostered player in the pool).

Kept for every event, so `P_top{n}_given_play` can be scored against results with
attendance error removed. Created by `job_queue.init_schema()` and by
`scripts/roster_snipe.py`, so no migration is needed.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import text

from ..db import get_conn, get_engine

_COLS = ['P_top1_given_play', 'P_top3_given_play', 'P_top5_given_play',
         'P_top8_given_play', 'P_top10_given_play']

DDL = (
    'CREATE TABLE IF NOT EXISTS roster_predictions ('
    ' market TEXT NOT NULL,'
    ' tourn_date TEXT NOT NULL,'
    ' username TEXT NOT NULL,'
    ' p_participate REAL,'
    + ''.join(f' "{c}" REAL,' for c in _COLS) +
    ' slug TEXT,'
    ' roster_size INTEGER,'
    ' computed_at TEXT,'
    ' PRIMARY KEY (market, tourn_date, username))'
)


def init_schema() -> None:
    with get_conn() as conn:
        conn.execute(DDL)


def save(market: str, tourn_date: str, results: pd.DataFrame, slug: str, roster_size: int) -> None:
    """Replace this event's rows with `results` (indexed by username)."""
    init_schema()
    df = results[['p_participate', *_COLS]].reset_index().rename(columns={'index': 'username'})
    df = df.assign(market=market, tourn_date=tourn_date, slug=slug, roster_size=roster_size,
                   computed_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
    with get_engine().begin() as conn:
        conn.execute(text('DELETE FROM roster_predictions WHERE market = :m AND tourn_date = :d'),
                     {'m': market, 'd': tourn_date})
        df.to_sql('roster_predictions', conn, if_exists='append', index=False)
