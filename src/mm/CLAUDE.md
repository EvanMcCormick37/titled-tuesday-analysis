# Market maker (`src/mm/`, service `tt-market-maker`)

Replaces resting `place_bids` with an event-driven quoter. One asyncio process quotes every registered market over one Kalshi WebSocket and one shared token bucket (the account is on the Basic tier: 100 write tokens/s; creates and amends cost 10, cancels 2). Entry point: `scripts/market_maker.py`. Shadow mode unless `MM_LIVE=1`.

## Premises (don't relitigate without the user)

- **The model's fair value is trusted.** Market prices show where the competition is, not what a contract is worth. Being sold into is a disagreement about attendance, handled by the bounded wipe fallback and alerts, never by stopping trading.
- **Kalshi's book is bids only.** An offer to sell YES at p is a NO bid at 100 − p, so the best YES ask = 100 − best NO bid. Quoting both sides means a YES bid and a NO bid.
- **Kalshi keeps these markets open during the event.** The exchange never stops our quotes, which is why the cutoff has four layers.
- **Rate limit, not cost, is the constraint.** Resting and cancelling are free; maker fees apply only on series listed with them (0.0175 · C · P · (1 − P), versus 0.07 for takers; `kalshi_core.kalshi_order_price`).

## Quoting: one bid per contract and side

- **Sides quoted** (`quote_yes`, default **off**; `quote_no`, default **on**, per market): by default only NO bids rest, i.e. we only offer YES. Decided 2026-11-25: YES takers are mostly retail, while whoever sells YES (hits a YES bid) is more often a sharp or a bot, so YES bids get adversely selected. Switching a side off cancels its bid on the next cycle. Exits are separate and follow `exits_enabled` alone.
- **One resting bid** per contract and side (prefix `mmb-`), all prices integer cents in that side's frame. It replaced the anchor + scout pair on 2026-12-12 (`docs/decisions/2026-12-12-mm-single-bid.md`). Price (`quoting.bid_price`, pure):
  - one cent above the best *competing* bid, capped at the **ceiling** `fair − buffer_c` (default 6¢; raised from 2¢ on 2026-12-12 to keep a wider edge). With the floor at fair / 1.5 below 45¢ fair, the ceiling only clears the floor above 18¢ fair: cheaper contracts rest at the floor;
  - never below the **floor** `max(fair/markup, fair − max_discount)` (the old place_bids price), so a thin or empty book still shows a real price; on an empty book, a stale book, or with `follow_book` off (or `MM_SCOUTS=0`) the bid rests at the floor. On cheap contracts where the floor is above the ceiling, the floor wins;
  - always one tick inside the cross (post_only), and within `min_price_c`..`max_price_c`.
  - **Only sizeable competitors are followed** (`min_follow_size`, default 0 = the size at ceiling, `min_size`; 1 follows every order). A price level counts as competition only if others rest at least that many contracts there; smaller orders above it are ignored. This avoids price wars with small orders and stops anyone from walking our bid toward fair (and into a low-edge fill) with tiny orders. If no level qualifies, the bid rests at the floor. The quote sheet's "best followed" is the level being followed, and the note names any smaller bids skipped above it.
- **Size** = min(N, Kelly room) (`risk.size_bids`). **N** (`quoting.offer_size`) scales linearly with the bid price, from `max_size` (default 200) at the floor down to `min_size` (default 50) at the ceiling, so we offer most where the edge is widest and least near fair, where sharps and bots trade (decided 2026-12-12, `docs/decisions/2026-12-12-mm-offer-scaling.md`). A bid at or below the floor, or on a contract whose floor is above its ceiling, gets `max_size`. N limits each order, not the position: a filled bid is topped back up to N while the Kelly room allows. There is no position or notional limit.
- The ex-own book subtracts **all** of the account's resting orders (MM, place_bids, fade, manual), so the bid never outbids us.
- **Repricing:** a move up to beat a competitor applies at once; other book-driven moves must persist `min_dwell_ms`. A fair-value change (wipe, new model run, repost) reprices at once. At the same price the bid shrinks at once (a fill, a lower bankroll) but grows only past `resize_tolerance` (default 10%), so balance drift doesn't churn orders. The price-war governor (more than `war_max_reprices`/min) rests at the ceiling for `war_cooloff_s`, silently.
- **Exit layer** (`exits_enabled`, default **off**): when switched on, rests a sell of every position at fair value (a long YES is offered as a NO bid at 100 − fair), `client_order_id` prefix `mmx-`. Turned off on 2026-11-25: selling at fair gets adversely selected (the holdings that sell are the underpriced ones, the overpriced ones stay) and gives up edge, which the risk reduction no longer justifies. Switching it off cancels resting `mmx-` orders on the next cycle.
- Quoting is active only when the market is unpaused, not held (a model run that fails hard validation holds the market and raises a `model_invalid` alert), fair values are loaded, and the time is before the cutoff (minus 5 s).

## Kelly sizing (`kelly.py`, applied by `risk.size_bids`)

Caps held + offered contracts, on top of N, so a burst of takers can't fill us past a fraction of the Kelly stake (`kelly_fraction`, default 0.5; `kelly_ladder`, default on). Reasoning: `docs/decisions/2026-12-12-mm-kelly-sizing.md`.

- **Bankroll** = Kalshi account value (`/portfolio/balance`: cash + `portfolio_value`), fetched at startup and every 30 s in live and shadow mode. Unknown (never fetched) means a bankroll of 0: **nothing is quoted**; a failed refresh keeps the last value.
- **Per contract and side:** Kelly room = k · B · (q − c) / (c (1 − c)) − contracts held on that side, q the side's fair value after fallback factors, c the bid price plus the maker fee. Holding the opposite side adds room (the bid closes it first). The cap falls as the price climbs toward fair. This is the exact single-bet Kelly optimum; the average cost of what is already held does not enter it.
- **Per player and side (`kelly_ladder`):** a player's Winner/Top-N contracts share the budget of the best of them, max k · B · f*. Money at risk = cost of held contracts (Kalshi's `market_exposure`, i.e. the average cost, kept current between 60 s position refreshes by `Engine._update_cost`) + resting notional; bid sizes scale down to fit.
- Nothing limits exposure across different players except each one's own Kelly budget (NO bets across players diversify: only N can finish top N). The order group (`order_group_limit` contracts per 15 s) remains as Kalshi's circuit breaker on fills.
- Exits skip sizing. Status reports `bankroll` and `held_cost`; each quote-sheet side has `offer_n` (N) and `kelly_cap` (contracts to hold at the bid price, before the ladder budget).
- Retired parameters (`anchor_volume`, `scouts_enabled`, `min_scout`, `max_position`, `max_player_notional`, `max_event_notional`, `kelly_enabled`) are dropped when stored overrides load (`config.RETIRED_PARAMS`).

## Fair value and fallbacks

- Fair value: `latest_model_predictions` (`p_participate × P_top{N}_given_play`), used only when the prior event's `pipeline_runs` row is `completed` and no recompute is running; validated as a unit (`fair_value.validate`). A new version reprices everything and clears fallback factors.
- Wipe (a bid fully filled, order size at least `wipe_min_qty`): the player's fair value on that side is multiplied by `1 − wipe_ratio` across **all** their markets (`mm_player_overrides`). `max_wipes` wipes pull the player until **Repost** on the Market maker page (optionally with a per-player floor markup). New model runs clear factors, not pulls. Fills of at least `wipe_min_qty` raise a `bid_fill` alert; every fill is recorded in `mm_fills`.

## Orders, cutoff and failure handling

- Orders: `post_only`, `client_order_id` prefixed `mmb-`/`mmx-` (the MM, its startup cancel and the watchdog only touch those, plus the retired `mma-`/`mms-` so leftovers get cancelled), expiration = cutoff (`cutoff_minutes_before_start`, default 120), one order group per market. Price changes amend only if never filled, else cancel + recreate (amend count semantics after fills are ambiguous). Amending price loses queue position; decreasing keeps it.
- Cutoff in four layers: order expiry, strategy clock, tt-mm cancel-all + verify, tt-worker watchdog (+1 min). If tt-mm's heartbeat is >20 s old the watchdog cancels **every** MM order on the event: bids are sized against positions only tt-mm tracks.
- **Stale books:** a WebSocket drop or an `orderbook_delta` seq gap marks every book stale. Bids fall back to the floor (priced off fair value alone). A gap triggers `get_snapshot`; a drop reconnects with backoff and resubscribes.

## Control, storage, API

- Control: Market maker page (pause/resume, parameters stored as JSON overrides in `mm_control.params` and hot-reloaded, player repost/pull, alerts, fills, live quote sheet). The kill switch also pauses the MM. `place_bids` is legacy and refused while the MM is live and unpaused on that market.
- Parameters and their defaults: `MMParams` in `src/mm/config.py` (per-market overrides validated by pydantic, `extra='forbid'`).
- Tables (`mm_control`, `mm_player_overrides`, `mm_alerts`, `mm_status`, `mm_fills`) are created by `job_queue.init_schema()`, so no migration is needed.
- Journal: JSONL of every WS message and action, one file per UTC day in `MM_JOURNAL_DIR`.
- API: `GET /api/markets/{slug}/mm` (status, quotes, alerts, fills), `POST …/mm/pause`, `PUT …/mm/params`, `POST …/mm/players/{username}/repost|pull`, `POST …/mm/alerts/ack-all`, `POST /api/mm/alerts/{id}/ack`.

## Modules and tests

- `config` (`MMParams`, order-id prefixes, retired params), `book` (WS books + ex-own view), `quoting` (pure bid pricing), `fair_value`, `kelly` (Kelly caps), `risk` (`size_bids`: Kelly sizing per contract and ladder), `oms` (target diffing, token bucket, order states), `gateway` (`LiveGateway` / `ShadowGateway`), `engine` (the asyncio process), `watchdog` (run by tt-worker), `store` (`mm_*` tables), `journal`.
- **kalshi-core has generalised copies** of `book`, `oms`, `gateway` and the fee maths (`kalshi_core.Book`, `OMS`, `LiveGateway`, `cancel_in_chunks`…). This package still uses its own. When you fix a bug in one, check the other.
- Tests: `tests/test_mm_core.py` (pricing, book, Kelly sizing, OMS) and `tests/test_mm_engine.py` (engine with a fake gateway).
