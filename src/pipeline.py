"""
Top-level pipeline entry point for weekly top-N MC predictions.

Two public functions:

  run_raw()      — load data, build player pool, run baseline simulation.
                   Call once per session (or after DB updates).

  run_adjusted() — apply manual attendance adjustments and re-simulate.
                   Accepts an optional raw_run to reuse the pre-built pool;
                   otherwise rebuilds from scratch.

Both can persist results to the DB via save_to_db / save_official flags.
"""

from typing import NamedTuple

import numpy as np
import pandas as pd

from .config import N_SIMS, SCORE_COMPOSITE_SCALE
from .db import get_conn, get_engine, read_market_rows, replace_market_rows
from .data import load_and_prepare, market_player_to_username, match_player, resolve_player_names
from .markets import TITLED_TUESDAY, MarketSpec
from .simulation import build_player_pool_score, run_simulation_score, build_results

PRED_N_VALUES = [1, 3, 5, 8, 10]


class RawRun(NamedTuple):
    results_raw:     pd.DataFrame
    players:         list
    p_play:          np.ndarray   # raw p_participate per player (pool-sized)
    hist_composites: list
    hist_wts:        list
    p_raw:           pd.Series    # raw p_participate for all players (full index)


class AdjustedRun(NamedTuple):
    results:         pd.DataFrame
    players:         list
    p_play:          np.ndarray   # adjusted p_participate per player
    hist_composites: list
    hist_wts:        list


def run_raw(
    tourn_date: str,
    save_to_db: bool = False,
    n_sims: int = N_SIMS,
    spec: MarketSpec = TITLED_TUESDAY,
    as_of: str | None = None,
) -> RawRun:
    """Build player pool and run the baseline (unadjusted) simulation.

    save_to_db=True writes results to latest_model_predictions_raw.
    as_of restricts history to events before that date, to rebuild a past
    week's prediction. Leave it unset in production.
    """
    print(f'Predicting for tournament date: {tourn_date}')

    df, p_raw, app_counts = load_and_prepare(spec=spec, as_of=as_of)
    players, p_play_raw, hist_composites, hist_wts = build_player_pool_score(
        df, p_raw, app_counts, min_appearances=spec.model.min_appearances,
        prior_events=spec.model.skill_prior_events,
    )
    print(f'  Pool: {len(players):,} players | simulating {n_sims:,} tournaments (raw)...')

    plays_ct, topn_ct = run_simulation_score(
        players, p_play_raw, hist_composites, hist_wts,
        n_sims=n_sims, n_values=PRED_N_VALUES,
        noise_sigma=spec.model.score_noise_sigma * SCORE_COMPOSITE_SCALE,
    )
    results_raw = build_results(
        players, p_play_raw, plays_ct, topn_ct,
        n_sims=n_sims, n_values=PRED_N_VALUES,
    )

    if save_to_db:
        _save_raw_to_db(results_raw, tourn_date, spec)

    return RawRun(results_raw, players, p_play_raw, hist_composites, hist_wts, p_raw)


def run_adjusted(
    tourn_date: str,
    cut_players: list[str] | None = None,
    keep_players: list[str] | None = None,
    p_participate_overrides: dict[str, float] | None = None,
    p_nudges: dict[str, float] | None = None,
    global_nudge: float = 0.0,
    raw_run: RawRun | None = None,
    save_official: bool = False,
    n_sims: int = N_SIMS,
    spec: MarketSpec = TITLED_TUESDAY,
    as_of: str | None = None,
) -> AdjustedRun:
    """Apply attendance adjustments and run the adjusted simulation.

    Attendance adjustment priority (all accept player_information.player_name strings):
      global_nudge            → log-odds shift applied to every player (applied first)
      p_nudges                → per-player log-odds shift (additive on top of global_nudge)
      cut_players             → p_participate = 0.0  (overrides nudges)
      p_participate_overrides → p_participate = specified value (overrides cuts)
      keep_players            → p_participate = 1.0  (highest priority)

    Accepts an optional raw_run to reuse an already-built player pool.
    save_official=True writes adjusted results to latest_model_predictions and
    archives them in historical_predictions. as_of is passed to run_raw when
    no raw_run is given.
    """
    cut_players             = resolve_player_names(cut_players or [])
    keep_players            = resolve_player_names(keep_players or [])
    p_participate_overrides = resolve_player_names(p_participate_overrides or {})
    p_nudges                = resolve_player_names(p_nudges or {})

    if raw_run is None:
        raw_run = run_raw(tourn_date, save_to_db=False, n_sims=n_sims, spec=spec, as_of=as_of)

    players, p_play_raw, hist_composites, hist_wts, p_raw = (
        raw_run.players, raw_run.p_play, raw_run.hist_composites, raw_run.hist_wts, raw_run.p_raw
    )

    # ── Resolve player names → this market's usernames ───────────────────────
    name_map = market_player_to_username(p_raw.index, spec)

    nudges: dict[str, float] = {}
    for name, delta in p_nudges.items():
        u = match_player(name, name_map)
        if u is None:
            print(f'  Warning: p_nudges key {name!r} not in this market player pool')
        else:
            nudges[u] = float(delta)

    overrides: dict[str, float] = {}
    for name in cut_players:
        u = match_player(name, name_map)
        if u is None:
            print(f'  Warning: cut_players entry {name!r} not in this market player pool')
        else:
            overrides[u] = 0.0

    for name, val in p_participate_overrides.items():
        u = match_player(name, name_map)
        if u is None:
            print(f'  Warning: p_participate_overrides key {name!r} not in this market player pool')
        else:
            overrides[u] = float(val)

    for name in keep_players:
        u = match_player(name, name_map)
        if u is None:
            print(f'  Warning: keep_players entry {name!r} not in this market player pool')
        else:
            overrides[u] = 1.0

    # ── Apply adjustments ─────────────────────────────────────────────────────
    p_adjusted = p_raw.copy()
    altered: set[str] = set()

    if global_nudge != 0.0:
        clipped = p_adjusted.clip(lower=1e-7, upper=1.0 - 1e-7)
        logits = np.log(clipped / (1.0 - clipped))
        p_adjusted = 1.0 / (1.0 + np.exp(-np.clip(logits + global_nudge, -30, 30)))
        print(f'  Applying global log-odds nudge: {global_nudge:+.2f}')

    for username, delta in nudges.items():
        if username in p_adjusted.index:
            pv = float(np.clip(p_adjusted[username], 1e-7, 1.0 - 1e-7))
            logit = np.log(pv / (1.0 - pv))
            p_adjusted[username] = float(1.0 / (1.0 + np.exp(-np.clip(logit + delta, -30, 30))))
            altered.add(username)

    for username, val in overrides.items():
        if username in p_adjusted.index:
            p_adjusted[username] = val
            altered.add(username)

    if nudges:
        print(f'  Applying {len(nudges)} nudge(s) (log-odds shift)...')
    if overrides:
        n_cuts = sum(1 for v in overrides.values() if v == 0.0)
        print(f'  Applying {len(overrides)} hard override(s) ({n_cuts} cut(s) to 0, {len(overrides) - n_cuts} value(s))...')

    # ── Adjusted simulation ───────────────────────────────────────────────────
    p_play_adj = p_adjusted.loc[players].to_numpy(dtype=np.float64)
    print(f'  Simulating {n_sims:,} tournaments (adjusted)...')
    plays_ct_adj, topn_ct_adj = run_simulation_score(
        players, p_play_adj, hist_composites, hist_wts,
        n_sims=n_sims, n_values=PRED_N_VALUES,
        noise_sigma=spec.model.score_noise_sigma * SCORE_COMPOSITE_SCALE,
    )
    results = build_results(
        players, p_play_adj, plays_ct_adj, topn_ct_adj,
        n_sims=n_sims, n_values=PRED_N_VALUES,
    )

    if save_official:
        _save_adjusted_to_db(results, tourn_date, altered, spec)

    return AdjustedRun(results, players, p_play_adj, hist_composites, hist_wts)


def _save_raw_to_db(results_raw: pd.DataFrame, tourn_date: str, spec: MarketSpec) -> None:
    keep_cols = ['p_participate'] + [f'P_top{k}_given_play' for k in PRED_N_VALUES]
    out = results_raw[keep_cols].reset_index()
    out['tourn_date'] = tourn_date

    replace_market_rows(out, 'latest_model_predictions_raw', spec.slug)
    print(f'Saved {len(out):,} rows -> latest_model_predictions_raw (unadjusted)')


def _save_adjusted_to_db(
    results: pd.DataFrame,
    tourn_date: str,
    altered: set[str],
    spec: MarketSpec,
) -> None:
    keep_cols = ['p_participate'] + [f'P_top{k}_given_play' for k in PRED_N_VALUES]
    out = results[keep_cols].reset_index()
    out['tourn_date'] = tourn_date
    out['attendance_altered'] = out['username'].isin(altered).astype(int)

    replace_market_rows(out, 'latest_model_predictions', spec.slug)

    n_altered = int(out['attendance_altered'].sum())
    print(f'Saved {len(out):,} rows -> latest_model_predictions ({n_altered} attendance_altered)')

    _archive_predictions(out, tourn_date, spec)


def _archive_predictions(out: pd.DataFrame, tourn_date: str, spec: MarketSpec) -> None:
    """Replace this market's historical_predictions rows for tourn_date with `out`.

    Each recompute overwrites the week, so the archive holds the last official
    prediction before the event, the one that was traded.
    """
    from sqlalchemy import inspect, text
    with get_engine().begin() as sa_conn:
        if inspect(sa_conn).has_table('historical_predictions'):
            sa_conn.execute(
                text('DELETE FROM historical_predictions WHERE market = :m AND tourn_date = :d'),
                {'m': spec.slug, 'd': tourn_date},
            )
        out.assign(market=spec.slug).to_sql('historical_predictions', sa_conn,
                                            if_exists='append', index=False)
    print(f'Archived {len(out):,} rows -> historical_predictions ({tourn_date})')


def load_adj_run_from_db(tourn_date: str | None = None,
                         spec: MarketSpec = TITLED_TUESDAY) -> AdjustedRun:
    """Reconstruct AdjustedRun from saved DB predictions without re-simulating.

    Reads p_participate and P_top{N}_given_play from latest_model_predictions,
    then rebuilds pool arrays (players, hist_composites, hist_wts) from standings
    — fast (~5s), no MC simulation required.
    """
    saved = read_market_rows('latest_model_predictions', spec.slug)

    if saved.empty:
        raise RuntimeError('No rows in latest_model_predictions — run run_adjusted() first.')

    saved_date = saved['tourn_date'].iloc[0]
    if tourn_date and saved_date != tourn_date:
        print(f'Warning: saved predictions are for {saved_date}, not {tourn_date}')

    df, p_raw, app_counts = load_and_prepare(spec=spec)
    players, _, hist_composites, hist_wts = build_player_pool_score(
        df, p_raw, app_counts, min_appearances=spec.model.min_appearances,
        prior_events=spec.model.skill_prior_events,
    )

    results = saved.set_index('username')
    for n in PRED_N_VALUES:
        results[f'P_top{n}'] = results['p_participate'] * results[f'P_top{n}_given_play']
        results[f'ip_adv_top{n}'] = results[f'P_top{n}_given_play'] / results[f'P_top{n}']

    p_saved = results['p_participate']
    p_play = np.array([float(p_saved.get(u, 0.0)) for u in players], dtype=np.float64)

    print(f'Loaded {len(results):,} predictions from DB (tournament: {saved_date})')
    return AdjustedRun(results, players, p_play, hist_composites, hist_wts)


def load_raw_results_from_db(tourn_date: str | None = None,
                             spec: MarketSpec = TITLED_TUESDAY) -> pd.DataFrame:
    """Load raw (unadjusted) predictions from latest_model_predictions_raw.

    Returns DataFrame indexed by username with P_top{N} and ip_adv_top{N} columns added.
    """
    saved = read_market_rows('latest_model_predictions_raw', spec.slug)

    if saved.empty:
        raise RuntimeError('No rows in latest_model_predictions_raw — run run_raw() first.')

    saved_date = saved['tourn_date'].iloc[0]
    if tourn_date and saved_date != tourn_date:
        print(f'Warning: raw predictions are for {saved_date}, not {tourn_date}')

    results_raw = saved.set_index('username')
    for n in PRED_N_VALUES:
        results_raw[f'P_top{n}'] = results_raw['p_participate'] * results_raw[f'P_top{n}_given_play']
        results_raw[f'ip_adv_top{n}'] = results_raw[f'P_top{n}_given_play'] / results_raw[f'P_top{n}']

    print(f'Loaded {len(results_raw):,} raw predictions from DB (tournament: {saved_date})')
    return results_raw


def next_tourn_date(spec: MarketSpec = TITLED_TUESDAY) -> str:
    """Return the ISO date of the market's next event (one week after the latest in DB)."""
    with get_conn() as conn:
        last = conn.execute(
            f'SELECT MAX(date) FROM {spec.model.standings_table}'
        ).fetchone()[0]
    return (pd.Timestamp(last) + pd.Timedelta(weeks=1)).date().isoformat()


def load_adjustments(tourn_date: str, market: str = TITLED_TUESDAY.slug) -> dict:
    """Read manual_adjustments for `tourn_date` and shape them for run_adjusted().

    Returns a dict with the kwarg names run_adjusted() expects:
        cut_players, keep_players, p_participate_overrides, p_nudges, global_nudge.

    If a player has multiple rows of the same type, the most recently created
    row wins (ORDER BY created_at). This is the user's running "last edit wins"
    expectation from the notebook workflow.
    """
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT player_name, adjustment_type, value
              FROM manual_adjustments
             WHERE market = ? AND tourn_date = ?
             ORDER BY created_at ASC
            """,
            (market, tourn_date),
        ).fetchall()

    cut: dict[str, None] = {}        # dicts preserve insertion order so last-write-wins is natural
    keep: dict[str, None] = {}
    overrides: dict[str, float] = {}
    nudges: dict[str, float] = {}
    global_nudge: float = 0.0

    for name, kind, value in rows:
        if kind == 'cut':
            cut[name] = None
            keep.pop(name, None); overrides.pop(name, None); nudges.pop(name, None)
        elif kind == 'keep':
            keep[name] = None
            cut.pop(name, None); overrides.pop(name, None); nudges.pop(name, None)
        elif kind == 'override':
            if value is None:
                raise ValueError(f"manual_adjustments: 'override' row for {name!r} has NULL value")
            overrides[name] = float(value)
            cut.pop(name, None); keep.pop(name, None)
        elif kind == 'nudge':
            if value is None:
                raise ValueError(f"manual_adjustments: 'nudge' row for {name!r} has NULL value")
            nudges[name] = float(value)
        elif kind == 'global_nudge':
            if value is None:
                raise ValueError("manual_adjustments: 'global_nudge' row has NULL value")
            global_nudge = float(value)
        else:
            raise ValueError(f"manual_adjustments: unknown adjustment_type {kind!r}")

    return {
        'cut_players':             list(cut),
        'keep_players':            list(keep),
        'p_participate_overrides': overrides,
        'p_nudges':                nudges,
        'global_nudge':            global_nudge,
    }
