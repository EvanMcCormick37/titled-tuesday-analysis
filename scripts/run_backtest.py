#!/usr/bin/env python3
"""
Walk-forward joint backtest of MC ranking-signal variants.

For every event of --market from --start to the latest event in the DB, restricts
training data to everything before that date and runs the MC pipeline once per
selected model.

Titled Tuesday models (--models):
  score                (score*10000 + tiebreak)   — production default
  perf                 performance_rating (aroc-based Elo estimate)
  score_smooth         score-composite with WIDE gaussian smoothing   (sigma = 0.5 score-points)
  score_smooth_narrow  score-composite with NARROW gaussian smoothing (sigma ~ 2x tiebreak scale)

Bullet Brawl models:
  score, score_smooth_3, score_smooth_10   (gaussian sigma of 0, 3 and 10 score-points)

Freestyle Friday models:
  score, score_smooth_narrow, score_smooth   (as Titled Tuesday's; narrow is production)

Titled Tuesday attendance is computed from the single-session era only (>= 2025-09-02),
regardless of how far back skill history is allowed to reach.

Each run is recorded in data/backtests.db with its settings and git commit, so
runs can be compared in notebooks/backtest-explorer.ipynb. The `backtest` table in
the main database keeps the latest result per date and model for older notebooks.

Runs against the local SQLite file; use scripts/pull_snapshot.py to populate it.

Usage
-----
    python scripts/run_backtest.py --notes "baseline"
    python scripts/run_backtest.py --models score_smooth_narrow
    python scripts/run_backtest.py --start 2025-11-04 --sims 100000
    python scripts/run_backtest.py --sample 3         # quick smoke test
    python scripts/run_backtest.py --market bullet_brawl --notes "sigma comparison"
    python scripts/run_backtest.py --market freestyle_friday --models score_smooth_narrow
"""

import argparse
import sqlite3
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import numpy as np
import pandas as pd

from src.config import (
    DB_PATH, N_SIMS, DATA_START, SCORE_COMPOSITE_SCALE,
    SCORE_GAUSSIAN_KERNEL_SIGMA_WIDE, SCORE_GAUSSIAN_KERNEL_SIGMA_NARROW,
)
from src import backtest_runs
from src.data import load_and_prepare
from src.db import is_postgres
from src.markets import BULLET_BRAWL, FREESTYLE_FRIDAY, TITLED_TUESDAY, MarketSpec
from src.simulation import (
    build_player_pool_score, build_player_pool_perf,
    run_simulation_ranked, build_results,
)

N_VALUES           = [1, 3, 5, 8, 10]
BASE_SEED          = 42
MIN_APP: int | None = None   # --min-app; None uses each model's ModelConfig.min_appearances


@dataclass(frozen=True)
class BacktestProfile:
    spec: MarketSpec
    start: str
    attendance_start: str | None
    # Gaussian sigma per model, in composite-signal units (score * SCORE_COMPOSITE_SCALE + tiebreak).
    noise_sigma: dict[str, float]
    # ModelConfig fields a model variant changes (attendance_model, conflict_deduction,
    # skill_prior_events, ...). Models not listed use the market's ModelConfig.
    overrides: dict[str, dict] = field(default_factory=dict)

    def spec_for(self, model: str) -> MarketSpec:
        changes = self.overrides.get(model)
        return replace(self.spec, model=replace(self.spec.model, **changes)) if changes else self.spec


# Narrow-smoothing variants of the attendance and skill models, scored with scripts/score_vip.py.
_NARROW_VARIANTS = {
    'narrow_no_deduct':          {'conflict_deduction': False},
    'narrow_two_part':           {'attendance_model': 'two_part'},
    'narrow_two_part_no_deduct': {'attendance_model': 'two_part', 'conflict_deduction': False},
    'narrow_prior1':             {'skill_prior_events': 1.0},
    'narrow_prior3':             {'skill_prior_events': 3.0},
    'narrow_prior8':             {'skill_prior_events': 8.0},
    'narrow_two_part_prior3':    {'attendance_model': 'two_part', 'skill_prior_events': 3.0},
}
_NARROW_SIGMAS = {m: SCORE_GAUSSIAN_KERNEL_SIGMA_NARROW for m in _NARROW_VARIANTS}


PROFILES = {
    TITLED_TUESDAY.slug: BacktestProfile(
        spec=TITLED_TUESDAY,
        start='2025-11-04',      # the first single-session Titled Tuesday
        attendance_start=DATA_START,
        noise_sigma={
            'score':               0.0,
            'perf':                0.0,
            'score_smooth':        SCORE_GAUSSIAN_KERNEL_SIGMA_WIDE,
            'score_smooth_narrow': SCORE_GAUSSIAN_KERNEL_SIGMA_NARROW,
            **_NARROW_SIGMAS,
        },
        overrides=_NARROW_VARIANTS,
    ),
    BULLET_BRAWL.slug: BacktestProfile(
        spec=BULLET_BRAWL,
        start='2025-08-02',      # six events after the 2025-06-21 format break, where history starts
        attendance_start=None,
        noise_sigma={
            'score':           0.0,
            'score_smooth_3':  3 * SCORE_COMPOSITE_SCALE,
            'score_smooth_10': 10 * SCORE_COMPOSITE_SCALE,
            'score_smooth_10_prior0': 10 * SCORE_COMPOSITE_SCALE,
            'score_smooth_10_prior3': 10 * SCORE_COMPOSITE_SCALE,
        },
        # skill_prior_events pulls players with little post-break history toward the field
        overrides={
            'score_smooth_10_prior0': {'skill_prior_events': 0.0},
            'score_smooth_10_prior3': {'skill_prior_events': 3.0},
        },
    ),
    FREESTYLE_FRIDAY.slug: BacktestProfile(
        spec=FREESTYLE_FRIDAY,
        start='2025-07-04',      # leaves the first 23 events (from 2025-01-24) as history
        attendance_start=None,
        noise_sigma={
            'score':               0.0,
            'score_smooth_narrow': SCORE_GAUSSIAN_KERNEL_SIGMA_NARROW,
            'score_smooth':        SCORE_GAUSSIAN_KERNEL_SIGMA_WIDE,
            **_NARROW_SIGMAS,
        },
        overrides=_NARROW_VARIANTS,
    ),
}


def _ensure_table(conn: sqlite3.Connection) -> None:
    cols = ',\n            '.join(
        [f'P_top{k}_given_play  REAL' for k in N_VALUES]
    )
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS backtest (
            market             TEXT NOT NULL DEFAULT 'titled_tuesday',
            tourn_date         TEXT,
            model              TEXT,
            username           TEXT,
            p_participate      REAL,
            {cols},
            played             INTEGER,
            actual_rank        REAL,
            PRIMARY KEY (market, tourn_date, model, username)
        )
    """)
    conn.commit()


def _run_one_model(
    kind: str, df, p_participate, app_counts,
    n_sims: int, seed: int, noise_sigma: float, prior_events: float = 0.0, min_app: int = 5,
) -> pd.DataFrame:
    if kind == 'perf':
        pool = build_player_pool_perf(df, p_participate, app_counts, min_appearances=min_app)
    else:
        pool = build_player_pool_score(df, p_participate, app_counts, min_appearances=min_app,
                                       prior_events=prior_events)

    players, p_play, hist_signals, hist_wts = pool
    if len(players) < max(N_VALUES):
        return pd.DataFrame()

    plays_ct, topn_ct = run_simulation_ranked(
        players, p_play, hist_signals, hist_wts,
        n_sims=n_sims, n_values=N_VALUES, seed=seed,
        noise_sigma=noise_sigma,
    )
    return build_results(
        players, p_play, plays_ct, topn_ct,
        n_sims=n_sims, n_values=N_VALUES,
    )


def _fetch_actuals(conn: sqlite3.Connection, spec: MarketSpec, tourn_date: str) -> pd.DataFrame:
    """Return {username -> rank} for players who played on tourn_date."""
    played = f' AND {spec.model.played_filter}' if spec.model.played_filter else ''
    return pd.read_sql_query(
        f'SELECT username, rank FROM {spec.model.standings_table} WHERE date(date) = ?{played}',
        conn, params=(tourn_date,),
    ).set_index('username')


def _write(
    conn: sqlite3.Connection, store: sqlite3.Connection, run_id: int, market: str,
    tourn_date: str, model: str, results: pd.DataFrame, actuals: pd.DataFrame,
) -> int:
    out = results[['p_participate'] +
                  [f'P_top{k}_given_play' for k in N_VALUES]].copy()
    out['played']      = out.index.isin(actuals.index).astype(int)
    out['actual_rank'] = out.index.map(actuals['rank']).astype(float)
    out = out.reset_index().rename(columns={'index': 'username'})
    out.insert(0, 'model',      model)
    out.insert(0, 'tourn_date', tourn_date)

    conn.execute(
        'DELETE FROM backtest WHERE market = ? AND tourn_date = ? AND model = ?',
        (market, tourn_date, model),
    )
    out.assign(market=market).to_sql('backtest', conn, if_exists='append', index=False)
    backtest_runs.save_predictions(store, run_id, out)
    return len(out)


def run_backtest(
    market: str = TITLED_TUESDAY.slug,
    start_date: str | None = None,
    n_sims: int     = N_SIMS,
    base_seed: int  = BASE_SEED,
    sample: int     = None,
    attendance_start: str | None = None,
    models: tuple | None = None,
    notes: str     = None,
) -> int:
    """Run the walk-forward backtest and return its run_id.

    start_date and models default to the market's profile. attendance_start is used
    as given: None computes attendance from full history with any season shift.
    """
    if is_postgres():
        raise RuntimeError('Backtests run on the local SQLite snapshot. Unset DATABASE_URL.')

    profile = PROFILES[market]
    start_date = start_date or profile.start
    models = tuple(models or profile.noise_sigma)
    unknown = set(models) - set(profile.noise_sigma)
    if unknown:
        raise ValueError(f'{market} has no models {sorted(unknown)}; choose from {list(profile.noise_sigma)}')
    model_config = profile.spec.model
    settings = {
        'start_date': start_date, 'attendance_start': attendance_start, 'n_sims': n_sims,
        'base_seed': base_seed, 'sample': sample, 'n_values': N_VALUES, 'min_appearances': MIN_APP if MIN_APP is not None else model_config.min_appearances,
        'noise_sigma': {m: profile.noise_sigma[m] for m in models},
        'skill_decay': model_config.skill_decay,
        'participation_decay': model_config.participation_decay,
        'min_participation_rate': model_config.min_participation_rate,
        'data_cutoff': model_config.data_cutoff,
        'season_shift_applied': attendance_start is None and model_config.season_shift_date is not None,
        'played_filter': model_config.played_filter,
        'overrides': {m: profile.overrides[m] for m in models if m in profile.overrides},
    }
    store = backtest_runs.connect()
    run_id = backtest_runs.start_run(store, market, models, settings, notes)
    print(f'Backtest run {run_id}')
    try:
        _run_events(run_id, store, profile, start_date, n_sims, base_seed, sample, attendance_start, models)
    except BaseException as exc:
        backtest_runs.finish_run(store, run_id, f'{type(exc).__name__}: {exc}')
        raise
    finally:
        store.commit()
    backtest_runs.finish_run(store, run_id)
    store.close()
    return run_id


def _run_events(run_id, store, profile, start_date, n_sims, base_seed, sample, attendance_start, models) -> None:
    t0 = time.time()
    spec = profile.spec

    conn = sqlite3.connect(DB_PATH)
    _ensure_table(conn)
    rows = conn.execute(
        f'SELECT DISTINCT date(date) AS d FROM {spec.model.standings_table} WHERE date(date) >= ? ORDER BY d',
        (start_date,),
    ).fetchall()
    dates = [r[0] for r in rows]
    if sample:
        dates = dates[:sample]
    n_total = len(dates)
    print(f'{n_total} tournament dates ({dates[0]} - {dates[-1]}) '
          f'| attendance_start={attendance_start} | sims={n_sims:,} '
          f'| models={list(models)}\n')

    for i, t_date in enumerate(dates):
        print(f'[{i+1:>3}/{n_total}] {t_date}')

        # One load per distinct attendance setup among the models.
        loads = {}
        for model in models:
            m = profile.spec_for(model).model
            key = (m.attendance_model, m.conflict_deduction)
            if key not in loads:
                loads[key] = load_and_prepare(as_of=t_date, attendance_start=attendance_start,
                                              spec=profile.spec_for(model))
        df, p_participate, app_counts = next(iter(loads.values()))
        if df.empty:
            print('  SKIP: no historical data before this date')
            continue

        actuals = _fetch_actuals(conn, spec, t_date)
        if actuals.empty:
            print('  SKIP: no actuals for this date')
            continue

        if 'perf' in models:
            n_perf_avail = df['performance_rating'].notna().sum()
            n_perf_total = len(df)
            perf_coverage = n_perf_avail / n_perf_total if n_perf_total else 0
            if perf_coverage < 0.90:
                print(f'  WARN: perf-rating coverage {perf_coverage:.1%} '
                      f'({n_perf_avail:,}/{n_perf_total:,} hist rows)')

        for j, model in enumerate(models):
            m = profile.spec_for(model).model
            df, p_participate, app_counts = loads[(m.attendance_model, m.conflict_deduction)]
            results = _run_one_model(
                model, df, p_participate, app_counts,
                n_sims=n_sims, seed=base_seed + i * 10 + j,
                noise_sigma=profile.noise_sigma[model],
                prior_events=m.skill_prior_events,
                min_app=MIN_APP if MIN_APP is not None else m.min_appearances,
            )
            if results.empty:
                print(f'  SKIP {model}: pool too small')
                continue
            n_written = _write(conn, store, run_id, spec.slug, t_date, model, results, actuals)
            n_played  = int(results.index.isin(actuals.index).sum())
            print(f'  {model:5s}: pool={len(results):,}  '
                  f'played={n_played:,}  rows_written={n_written:,}')

        conn.commit()
        backtest_runs.record_event(store, run_id)
        print(f'  elapsed={time.time()-t0:>6.1f}s')

    conn.close()
    print(f'\nDone. Total time: {time.time()-t0:.1f}s')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--market',           choices=sorted(PROFILES), default=TITLED_TUESDAY.slug)
    parser.add_argument('--start',            help="default: the market's first backtest date")
    parser.add_argument('--attendance-start', help="default: the market's attendance window")
    parser.add_argument('--sims',             type=int, default=N_SIMS)
    parser.add_argument('--sample',           type=int, default=None)
    parser.add_argument('--models',           nargs='+', help="which model variants to run (default: all for the market)")
    parser.add_argument('--min-app',          type=int, default=None,
                        help="appearances a player needs to enter the pool (default: the market's setting)")
    parser.add_argument('--notes', help='what this run is testing; shown in the run list')
    args = parser.parse_args()
    MIN_APP = args.min_app      # read by _run_one_model and recorded in the run's settings

    run_backtest(
        market           = args.market,
        start_date       = args.start,
        n_sims           = args.sims,
        sample           = args.sample,
        attendance_start = args.attendance_start or PROFILES[args.market].attendance_start,
        models           = args.models,
        notes            = args.notes,
    )
