> **Status: manual run built (`scripts/roster_snipe.py`, described in `src/CLAUDE.md`); first live run 2026-12-08. Automation (below) not started.** This is a plan, not a description of the code. When a phase ships, move what it built into the relevant `CLAUDE.md`, record the main reasoning in `docs/decisions/`, and delete this file when the last phase ships.

# Roster snipe: automation

8 December 2026 · v2. Titled Tuesday only; Freestyle Friday may follow. Bullet Brawl is out of scope (an arena's roster keeps growing, and the market is small).

## Decisions so far (with the user, 2026-12-07)

- Takers on both sides, ranked by ROI, ROI and expected-return thresholds (not cents of edge), a cap of 200 contracts per contract and side, no Kelly sizing (the offered volume is too small).
- Sells first: any held contract whose sale beats its roster fair value, to free cash for the buys.
- Resting NO bids only, on rostered players only, 15¢ below fair NO, expiring 11:10 ET. They replace Fade NO bids. Rounds are 5+0 and the listed players are strong favourites in the early rounds, so early results don't move their prices.
- No cutoff at the first finished game: a 200-board round 1 always has an early forfeit. The user decides when to fire; 11:05 is the practical limit.
- No first-timer modelling and no unknown-account checks: chess.com requires titled players to play on their registered account, and first-timers don't contend for the top 8.
- Roster predictions are kept in their own table, `roster_predictions`, for every event, to score `P_top{n}_given_play` with attendance error removed.

## Evidence

Late joiners in 8 recent Swiss events took 1 of 64 top-8 places (table in v1, git history). Round-1 roster to order plan takes ~6 s in rehearsal. How quickly the API shows the round-1 pairings after the start is measured by the first live run.

## Remaining phases

1. **Scheduled roster forecast (Railway cron `tt-roster`, `50 14 * * 2` UTC).** The script sleeps until the spec's start time (Railway crons run in UTC; the start is 15:00 UTC in summer and 16:00 in winter), finds the slug, polls the roster and writes `roster_predictions`. Slug discovery: players' `/tournaments` lists (suspected stale), regulars' game archives, or a URL pasted on the dashboard (the user can paste).
2. **Automatic trading through the queue.** A standing weekly order (approved parameters and budget) makes the cron enqueue a `roster_snipe` job; tt-worker sends it with `src/roster/snipe.py`, so tt-worker stays the only process that trades.
3. **Backfill and scoring.** Rebuild past events with `as_of` from their round-1 rosters (still on the API) and score `roster_predictions` against results with `scripts/score_vip.py`.
4. **Dashboard:** a Roster panel on the Trade page (slug, roster size and age, roster fair vs market, fills), and a slug paste field.

## Settled 2026-12-07

- Buys need ROI > 1.1 and an expected return of at least $1 per order.
- Resting NO bids are all placed (200 each) regardless of free cash: Kalshi cancels resting bids itself when the balance can't cover them, and the account already rests far more than its cash.
- The raw and attendance-adjusted prediction tables keep their names (`latest_model_predictions_raw`, `latest_model_predictions`).
