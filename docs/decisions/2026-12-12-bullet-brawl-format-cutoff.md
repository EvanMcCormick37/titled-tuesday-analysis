# Bullet Brawl: history from the format break, no appearance gate, no skill prior

**Decision:** Bullet Brawl's score model samples history only from 2025-06-21 on (`data_cutoff`), puts everyone who has played since then in the pool (`min_appearances=1`), and keeps `skill_prior_events=0`.

## Why

On 2025-06-21 the prize pool fell from $2,500 to $1,000 and the field changed: winning scores fell from about 250 to about 165, and rank-1 scores to about 0.66 of their old level, while rank-20 scores stayed the same. Sampling pre-break scores gave Hikaru's rivals runaway results the current format can't produce. Over the 2025-08 to 2026-12 walk-forward backtest (71 events), the full-history model priced Hikaru at 53% to win when he played; he won 84% (32 of 38).

Walk-forward backtests at 50k sims. Log loss is per event, summed over N = 1, 3, 5, 8, with p_participate × P(top N | play), and finishers outside the pool charged at p = 1e-6.

| Model | Run | Log loss (71 events) | Top-8 finishes by players outside the pool | Hikaru P(win \| play) |
|---|---|---|---|---|
| Full history, gate 5 (previous production) | 21 | 46.6 | 12 | 53% |
| Cutoff, gate 5 | 22 | 64.5 | 71 | 71% |
| Cutoff, no gate | 23 | 50.5 | 13 | 70% |

- **The gate:** with only post-break history, a 5-appearance gate left out regular top-8 finishers, so the gate has to go with the cutoff. Without it, players with 1–4 appearances were close to calibrated.
- **The skill prior (run 24, the 49 events of 2026):**

  | Prior | VIP Brier | Skill vs baseline | Log loss | Predicted VIP wins per event (actual 0.98) | Predicted VIP top-8 finishes per event (actual 6.51) | Hikaru P(win \| play) (actual 90%) |
  |---|---|---|---|---|---|---|
  | 0 | 0.0263 | +1.29% | 48.3 | 0.98 | 6.34 | 70% |
  | 3 | 0.0263 | +1.47% | 52.4 (+8.5%, range +5 to +11%) | 0.77 | 4.77 | 57% |

  VIP Brier is a tie (−0.17%, range −1.8% to +1.4%). Prior 3 spreads probability over the roughly 1,400-player ungated pool, so it underprices the players actually traded in every price bin, and it is worse on log loss. So the prior stays at 0.

## Caveats

- Over the 2026 events the previous production model still has lower total log loss: 46.8 vs 48.3 (−3%, range −7% to +0.3%). It is better on the top-N markets, while the cutoff prices Hikaru much closer to his results. This decision gives up a little top-N accuracy for a winner market priced closer to the current format.
- `enrich_new_players` in `scripts/scraping/update_bullet_brawl.py` still needs 5 games before it adds a newcomer to `player_information`. An ungated newcomer is priced, but has no display name to match a Kalshi contract until then.
