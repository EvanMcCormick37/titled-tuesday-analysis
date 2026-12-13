"""The production score model, re-run with the roster fixed.

Rostered players in the pool play with probability 1 and everyone else doesn't
play, so `P_top{n}_given_play` is conditioned on the actual field instead of
averaged over random fields. Rostered accounts outside the pool (< 5 appearances)
are left out: they have too little history to simulate and don't contend for the
top 8 that Kalshi lists.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from ..config import N_SIMS, SCORE_COMPOSITE_SCALE
from ..data import load_and_prepare, market_player_to_username
from ..db import get_conn
from ..markets import MarketSpec
from ..simulation import build_player_pool_score, build_results, run_simulation_score

N_VALUES = [1, 3, 5, 8, 10]


@dataclass
class Pool:
    spec: MarketSpec
    players: list[str]
    hist: list
    wts: list


@dataclass
class RosterRun:
    results: pd.DataFrame          # rostered pool players: p_participate = 1, P_top{n}_given_play
    predictions: pd.DataFrame      # every pool player (absent: p_participate = 0), for compute_edges
    name_map: dict[str, str]       # Kalshi display name → username, rostered accounts first
    rostered: list[str]            # roster usernames in their stored capitalization
    not_in_pool: list[str]         # rostered accounts the model doesn't simulate


def prepare_pool(spec: MarketSpec, as_of: str | None = None) -> Pool:
    """The player pool `run_raw` would use, without simulating. Build it before the start.

    as_of restricts history to events before that date, to rebuild a past event.
    """
    df, p_raw, app_counts = load_and_prepare(spec=spec, as_of=as_of)
    players, _, hist, wts = build_player_pool_score(
        df, p_raw, app_counts, min_appearances=spec.model.min_appearances,
        prior_events=spec.model.skill_prior_events)
    return Pool(spec, players, hist, wts)


def _known_casing() -> dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute('SELECT username FROM player_information').fetchall()
    return {r[0].lower(): r[0] for r in rows}


def simulate_roster(pool: Pool, roster: list[str], n_sims: int = N_SIMS) -> RosterRun:
    spec = pool.spec
    by_lower = {u.lower(): i for i, u in enumerate(pool.players)}
    casing = _known_casing()
    idx, rostered, not_in_pool = [], [], []
    for u in dict.fromkeys(x.lower() for x in roster):
        if u in by_lower:
            idx.append(by_lower[u])
            rostered.append(pool.players[by_lower[u]])
        else:
            name = casing.get(u, u)
            not_in_pool.append(name)
            rostered.append(name)

    players = [pool.players[i] for i in idx]
    p_play = np.ones(len(players))
    plays_ct, topn_ct = run_simulation_score(
        players, p_play, [pool.hist[i] for i in idx], [pool.wts[i] for i in idx],
        n_sims=n_sims, n_values=N_VALUES,
        noise_sigma=spec.model.score_noise_sigma * SCORE_COMPOSITE_SCALE)
    results = build_results(players, p_play, plays_ct, topn_ct, n_sims=n_sims, n_values=N_VALUES)
    given = [f'P_top{n}_given_play' for n in N_VALUES]
    results = results[['p_participate', *given]]

    playing = set(players)
    absent = [u for u in pool.players if u not in playing]
    predictions = pd.concat([
        results,
        pd.DataFrame(0.0, index=pd.Index(absent, name='username'), columns=results.columns),
    ])
    # A player's name maps to an account on the roster before any absent account of theirs.
    # A rostered account outside the pool maps too, and has no prediction, so it's never traded.
    name_map = {**market_player_to_username(pool.players, spec),
                **market_player_to_username(rostered, spec)}
    return RosterRun(results, predictions, name_map, rostered, not_in_pool)
