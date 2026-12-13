# Model and data layer (`src/`)

The market maker (`src/mm/`) and the attendance researcher (`src/research/`) have their own `CLAUDE.md`. The trade queue modules (`trade_plan`, `trading`, `strategies`, `job_queue`, `job_runner`) are described in the root `CLAUDE.md`, because the API and the worker both depend on their rules.

## Key modules

- **`config.py`**: MC hyperparameters (`N_SIMS`, `SKILL_DECAY`, `PARTICIPATION_DECAY`), local DB path, attendance cutoffs. **No `TOURN_DATE` constant**: use `pipeline.next_tourn_date(spec)` (one week after the latest date in the market's standings table).
- **`db.py`**: dual backend chosen at import from `$DATABASE_URL` (`postgres(ql)://` → psycopg3, else SQLite at `config.DB_PATH`). `get_conn()` translates `?` → `%s` on Postgres; `get_engine()` for pandas. Write predictions with `replace_market_rows`.
- **`data.py`**: `load_and_prepare()`: decay-weighted skill history and EWMA participation, with `attendance_conflicts` weeks removed from the denominator, so `p_participate` is a conflict-free attendance rate. Takes `as_of` to rebuild a past week from earlier history only (leave unset in production).
- **`simulation.py`**: MC kernels. Production uses `build_player_pool_score()` (composite `score * 10000 + tiebreak`) with `run_simulation_ranked`; the perf pool is for backtests.
- **`pipeline.py`**: `run_raw`, `run_adjusted`, `load_adjustments`, `next_tourn_date`. `run_adjusted(save_official=True)` also archives to `historical_predictions`. Adjustment priority: `p_nudges` (log-odds shifts, after `global_nudge`) → `cut_players` → `p_participate_overrides` → `keep_players`; last write wins per (player, type).
- **`attendance.py`**: attendance helpers, including `_compute_conflict_rates` (a player's historical attendance on conflict weeks). **`attendance_model.py`**: the optional two-part attendance model (below).
- **`markets/`**: one `MarketSpec` per weekly event (see "Multiple markets" in the root `CLAUDE.md`).
- **`kalshi_markets.py`** / **`kalshi_tt.py`**: Kalshi helpers per spec; positions join the kalshi-core `fills` table for fee-inclusive cost. Import `KalshiClient` from `kalshi_core`, not from here.
- **`portfolio.py`**: portfolio MC and Kelly sizing. tt-worker runs `scripts/portfolio_pnl.py` as a subprocess for the Portfolio page's `pnl` snapshot, only when positions or predictions change.
- **`backtest_runs.py`**: backtest scoring; **`vip_players.py`**: the fixed cohort of traded players used to judge models.
- **`bullet_brawl_ingest.py`**: Bullet Brawl standings ingestion and username capitalization (see `scripts/scraping/CLAUDE.md`).

## Roster snipe (`roster/`, `scripts/roster_snipe.py`)

Trades Titled Tuesday off the starting roster in the first minutes of the event. Run by hand from the laptop for now; making it automatic is in `docs/proposals/roster-snipe.md`.

- **Roster:** round 1's pairing list from `/pub/tournament/{slug}/1` (`roster/chesscom.py`), polled with a cache-busting query parameter. Before the pairings exist it returns an empty list. Late joiners almost never finish top 8, so they're ignored.
- **Model** (`roster/model.py`): the production score model with `p_play` = 1 for rostered pool players and 0 for everyone else. The pool is built before the start (~8 s); the simulation of ~400 players takes ~3 s. Rostered accounts outside the pool (< 5 appearances) are left out. A player's Kalshi name maps to their rostered account before any absent account of theirs. Results go to `roster_predictions` (`roster/store.py`).
- **Orders** (`roster/snipe.py`, pure functions over `trading.compute_edges(preds=..., name_map=...)`), sent one at a time through `execute_plan`, in this order:
  1. **Sells**: held contracts whose sale beats their roster fair value (ROI > 1.0 by default), highest ROI first. On Kalshi buying the opposite side closes a position, so a sell is a taker on the other side, capped at the contracts held.
  2. **Buys**: fill-or-kill takers sweeping every ask level with ROI > `--min-roi`, up to 200 contracts per contract and side, dropped if the expected return is under `--min-expected-return` (default $1). Fired in descending ROI until the budget (cash, or `--budget`) is spent. Re-planned on fresh books after the sells. A missed fill-or-kill is re-planned on that contract's fresh book and sent once more.
  3. **Rests**: NO bids 15¢ below fair NO, on rostered players only, expiring at the start + 10 min (11:10 ET), all placed regardless of cash (Kalshi cancels resting bids itself when the balance can no longer cover them). This replaces Fade NO bids.
- No automatic cutoff: you decide whether to fire. Each further sweep re-plans sells and buys on fresh books; rests are placed once.
- **Backfill:** `scripts/backfill_roster_predictions.py` fills `roster_predictions` for past Titled Tuesday and Freestyle Friday events that have rows in `historical_predictions` or `backtest`. Each date uses history before it only (`prepare_pool(spec, as_of=date)`), and its field is everyone in the standings, so it includes the few late joiners a live run would miss.

## Model settings (`ModelConfig` in `markets/base.py`)

- `score_noise_sigma` (score points) sets a market's Gaussian smoothing in `run_raw` and `run_adjusted`. Titled Tuesday's is 0.01 (100 composite units, `SCORE_GAUSSIAN_KERNEL_SIGMA_NARROW`), which randomizes tiebreaks without moving anyone across a score bucket; Bullet Brawl's is 10, the winner of its sigma backtest; Freestyle Friday uses Titled Tuesday's 0.01. **Never set it to 0**: replayed results would keep their exact historical tiebreaks, so ties resolve deterministically. The `ModelConfig` default is 0.01 for that reason.
- `played_filter` is the SQL condition for a row that counts as attending; Bullet Brawl uses `games > 0` (registered but never paired is not attending).
- Optional, off by default (Freestyle Friday uses the first and third):
- `data_cutoff` is where a market's history starts (scores, attendance, conflict deductions, and the appearance count for `min_appearances`). Bullet Brawl's is 2025-06-21, the format break when the prize pool fell from $2,500 to $1,000 and winning scores fell from ~250 to ~165. Sampling older scores gave rivals runaway results the current format can't produce, and underpriced Hikaru (53% predicted vs 84% actual wins over the 2025-08 to 2026-12 backtest).
- `min_appearances` is how many events since `data_cutoff` a player needs to enter the simulation pool: 5 by default, 1 (no gate) for Bullet Brawl, so a strong player who rarely shows up is still priced. `scripts/run_backtest.py --min-app N` overrides it.
  - `attendance_model='two_part'` (`attendance_model.py`): a walk-forward logistic model of the choice to play, fitted on conflict-free weeks from a fast and a slow attendance rate, weeks since last played, appearances and past conflict rate.
  - `conflict_deduction=False` keeps past conflict weeks in the attendance denominator.
  - `skill_prior_events=k` mixes the field's recent results into each player's skill history with weight k / (k + effective events), so players with little or old history are pulled toward the field. Bullet Brawl leaves it at 0: with the cutoff and no gate, k = 3 underpriced the traded players (0.77 predicted wins per event vs 0.98) and Hikaru (57% vs 90%) over 2026 (`docs/decisions/2026-12-12-bullet-brawl-format-cutoff.md`).
- `scripts/run_backtest.py` compares these as `narrow_*` variants (`BacktestProfile.overrides`); with `--market bullet_brawl` it runs the sigma comparison and the `score_smooth_10_prior0` / `score_smooth_10_prior3` pair. Add a market's backtest to `PROFILES` in that script.

## Player names

Chess.com usernames (in standings) map to display names via `player_information.player_name`; Kalshi contracts are labelled with display names. `is_default=1` marks the most-recently-active Titled Tuesday username per player.

Players sometimes use a different account per event, so trading and `run_adjusted` use `data.market_player_to_username(usernames, spec)`: among a player's accounts in the market's predictions, the one seen most recently in that market wins. `data.match_player` looks a Kalshi name up exactly, then falls back to an unambiguous word-set match (e.g. "Renato Terry" for "Renato Terry Celis"). Names that still don't match show as unmatched on the Edges page; add them to `_PLAYER_ALIASES` in `data.py`.
