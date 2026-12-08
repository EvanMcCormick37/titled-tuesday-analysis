"""Kalshi bid-placement and taker strategies for weekly top-N markets.

Each strategy has a read-only `plan_*` function returning a `Plan`, which
`trade_plan.execute_plan` sends to Kalshi. The job worker uses those directly.
The original `place_bids` / `place_fade_no_bids` / `take_trades` /
`cancel_tt_bids` functions remain as print-based wrappers for the CLI scripts
and notebook.

Every `plan_*` takes a `spec`, defaulting to Titled Tuesday.
"""
from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from kalshi_core import KalshiClient, _to_kalshi_date, bid_cents, best_ask, apply_pullback, kalshi_order_price
from .data import market_player_to_username, match_player
from .db import read_market_rows
from .kalshi_markets import fetch_orderbooks, get_asks
from .markets import TITLED_TUESDAY, MarketSpec
from .trade_plan import CancelIntent, Emit, OrderIntent, Plan, execute_plan, format_plan, noop_emit, print_emit

_N_TO_COL: dict[int, str] = {
    1: "P_top1_given_play",
    3: "P_top3_given_play",
    5: "P_top5_given_play",
    8: "P_top8_given_play",
}

def _expiry_ts(tourn_date: str, spec: MarketSpec = TITLED_TUESDAY) -> int:
    return spec.bid_expiry_ts(tourn_date)


def _expiry_ts_after_start(tourn_date: str, minutes_after_start: int,
                           spec: MarketSpec = TITLED_TUESDAY) -> int:
    """Return the Unix TS `minutes_after_start` minutes after the event starts."""
    return spec.start_ts(tourn_date, minutes_after_start)


def _parse_kalshi_expiration(order: dict) -> int | None:
    """Parse an open-order's `expiration_time` ISO string to a Unix TS.

    Kalshi returns strings like '2026-10-06T15:00:00Z'. Returns None if the
    field is missing or unparseable.
    """
    raw = order.get("expiration_time")
    if not raw:
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    except (ValueError, AttributeError):
        return None


def _load_predictions(market: str = TITLED_TUESDAY.slug) -> pd.DataFrame:
    return read_market_rows("latest_model_predictions", market).set_index("username")


def _order_cents(order: dict) -> int | None:
    field = "no_price_dollars" if order.get("outcome_side") == "no" else "yes_price_dollars"
    try:
        return round(float(order[field]) * 100)
    except (KeyError, TypeError, ValueError):
        return None


def _best_competing_bid(ob: dict, side: str, own_orders: list[dict]) -> int | None:
    """Highest bid in cents on `side` that isn't one of our own resting orders.

    Our own buy orders are subtracted level by level, so re-running place_bids
    never matches (and then walks up from) its own previous bid.
    """
    own_qty: dict[int, float] = {}
    for o in own_orders:
        if o.get("action", "buy") != "buy":
            continue
        c = _order_cents(o)
        if c is not None:
            qty = float(o.get("remaining_count", o.get("count")) or 0)
            own_qty[c] = own_qty.get(c, 0.0) + qty
    best = None
    for price, qty in ob.get(f"{side}_dollars") or []:
        c = round(float(price) * 100)
        if float(qty) - own_qty.get(c, 0.0) > 0 and (best is None or c > best):
            best = c
    return best


def _cancel_intent(order: dict) -> CancelIntent:
    return CancelIntent(
        order_id=order["order_id"],
        ticker=order.get("ticker", ""),
        side=order.get("outcome_side") or order.get("side") or "",
        price_c=_order_cents(order),
        qty=order.get("remaining_count", order.get("count")),
    )


def _fetch_markets(
    client: KalshiClient, date_str: str, sleep_read: float, spec: MarketSpec,
) -> list[tuple[str, str, str, int]]:
    """Return (ticker, title, yes_sub_title, n) for every market on the date."""
    rows: list[tuple[str, str, str, int]] = []
    for tmpl, n in spec.event_templates.items():
        for m in client.get_markets_by_event(tmpl.format(date=date_str)):
            rows.append((m["ticker"], m.get("title", ""), m.get("yes_sub_title", ""), n))
        if sleep_read:
            time.sleep(sleep_read)
    return rows


# ── Plans (read-only) ────────────────────────────────────────────────────────

def plan_place_bids(
    client: KalshiClient,
    tourn_date: str | None = None,
    count: int = 200,
    markup: float = 1.5,
    max_discount: float = 10,
    side_filter: str | None = None,
    sleep_read: float = 0.05,
    emit: Emit = noop_emit,
    spec: MarketSpec = TITLED_TUESDAY,
    match_on_best_available: bool = False,
) -> Plan:
    """Plan resting bids for all of the market's contracts on tourn_date.

    markup: divisor applied to fair price (bid = fair / markup).
    max_discount: maximum cents-off cap so bid >= fair - max_discount.
    side_filter: if "yes" or "no", only place bids on that side.
    match_on_best_available: if the best competing bid (excluding our own
        resting orders) is below the computed bid, rest one cent above it
        instead. With no competing bid, the computed bid is used.

    Always reads open orders, so a preview shows the real cancel-and-replace set.
    """
    if tourn_date is None:
        from .pipeline import next_tourn_date
        tourn_date = next_tourn_date(spec)
    expiry = _expiry_ts(tourn_date, spec)
    date_str = _to_kalshi_date(tourn_date)

    emit("phase", "Loading model predictions")
    preds = _load_predictions(spec.slug)
    player_to_username = market_player_to_username(preds.index, spec)

    emit("phase", "Fetching open orders")
    open_by_key: dict[tuple[str, str], list[dict]] = {}
    for o in client.get_open_orders():
        if o.get("action") == "sell" and o.get("outcome_side") == "yes":
            continue
        open_by_key.setdefault((o["ticker"], o.get("outcome_side", "yes")), []).append(o)

    emit("phase", "Fetching markets and orderbooks")
    markets = _fetch_markets(client, date_str, sleep_read, spec)
    books = fetch_orderbooks(client, [m[0] for m in markets])

    plan = Plan(strategy="place_bids", tourn_date=tourn_date)
    plan.stats["markets_scanned"] = len(markets)
    cancel_ids_seen: set[str] = set()

    for ticker, _title, subtitle, n in markets:
        username = match_player(subtitle, player_to_username)
        if username is None or username not in preds.index:
            plan.unmatched.append(subtitle)
            continue
        ob = books.get(ticker)
        if ob is None:
            plan.skipped.append({"ticker": ticker, "reason": "orderbook unavailable"})
            continue

        row = preds.loc[username]
        fair_yes = float(row["p_participate"]) * float(row[_N_TO_COL[n]])
        sides = [("yes", fair_yes), ("no", 1.0 - fair_yes)]
        if side_filter:
            sides = [(s, f) for s, f in sides if s == side_filter]

        for side, fair in sides:
            bid_c = bid_cents(fair, markup, max_discount)
            if bid_c is None:
                plan.skipped.append({
                    "ticker": ticker, "side": side,
                    "reason": f"{side.upper()} fair={fair:.4f} maps to invalid bid",
                })
                continue
            existing = open_by_key.get((ticker, side), [])
            meta = {"n": n, "fair": round(fair, 4)}
            if match_on_best_available:
                competing = _best_competing_bid(ob, side, existing)
                if competing is not None and competing + 1 < bid_c:
                    meta["computed_bid"] = int(bid_c)
                    meta["best_competing_bid"] = competing
                    bid_c = competing + 1
            bid_c = apply_pullback(bid_c, best_ask(ob, side))

            to_cancel: list[dict] = []
            if existing:
                price_field = "yes_price_dollars" if side == "yes" else "no_price_dollars"
                min_existing = min(round(float(o[price_field]) * 100) for o in existing)
                if bid_c <= min_existing:
                    to_cancel = existing

            for o in to_cancel:
                if o["order_id"] not in cancel_ids_seen:
                    cancel_ids_seen.add(o["order_id"])
                    plan.cancels.append(_cancel_intent(o))
            plan.orders.append(OrderIntent(
                kind="place", ticker=ticker, side=side, count=count, price_c=bid_c,
                expiration_ts=expiry, label=subtitle,
                meta={**meta, "replaces": len(to_cancel)},
            ))
    return plan


def plan_fade_no_bids(
    client: KalshiClient,
    tourn_date: str,
    discount_cents: int = 15,
    count: int = 200,
    minutes_after_start: int = 10,
    min_bid_cents: int = 1,
    max_bid_cents: int = 99,
    sleep_read: float = 0.05,
    emit: Emit = noop_emit,
    spec: MarketSpec = TITLED_TUESDAY,
) -> Plan:
    """Plan resting NO bids at (fair_NO_given_plays − discount) cents, expiring
    `minutes_after_start` minutes after the event starts.

    Strategy — fade retail overpayment of YES when a low-attendance star shows
    up on the roster. Prices NO using `P_top{N}_given_play`, ignoring
    p_participate, because the fade assumes the player has already shown up.

    Only NO bids expiring at or after tournament start are managed, so the
    pre-start place_bids NO orders are never cancelled by this strategy:
        - No existing post-start NO bid              → place at target
        - Existing post-start NO bid at target       → leave it (idempotent)
        - Existing post-start NO bid at other price  → cancel + replace
    """
    expiry = _expiry_ts_after_start(tourn_date, minutes_after_start, spec)
    expiry_iso = datetime.fromtimestamp(expiry, ZoneInfo(spec.timezone)).isoformat()
    tourn_start_ts = _expiry_ts_after_start(tourn_date, 0, spec)
    date_str = _to_kalshi_date(tourn_date)

    emit("phase", "Loading model predictions")
    preds = _load_predictions(spec.slug)
    player_to_username = market_player_to_username(preds.index, spec)

    emit("phase", "Fetching open NO orders")
    open_by_ticker: dict[str, list[dict]] = {}
    for o in client.get_open_orders():
        if o.get("outcome_side") != "no" or o.get("action") == "sell":
            continue
        open_by_ticker.setdefault(o["ticker"], []).append(o)

    emit("phase", "Fetching markets")
    markets = _fetch_markets(client, date_str, sleep_read, spec)

    plan = Plan(strategy="fade_no_bids", tourn_date=tourn_date,
                stats={"markets_scanned": len(markets), "expires": expiry_iso},
                extra={"expiry_iso": expiry_iso})

    for ticker, _title, subtitle, n in markets:
        username = match_player(subtitle, player_to_username)
        if username is None or username not in preds.index:
            plan.unmatched.append(subtitle)
            continue

        p_cond = float(preds.loc[username, _N_TO_COL[n]])
        fair_no_cents = round((1.0 - p_cond) * 100)
        target_bid = fair_no_cents - discount_cents

        if target_bid < min_bid_cents or target_bid > max_bid_cents:
            plan.skipped.append({
                "ticker": ticker, "subtitle": subtitle,
                "reason": f"target bid {target_bid}¢ outside [{min_bid_cents},{max_bid_cents}] "
                          f"(P(top-{n}|plays)={p_cond:.3f})",
            })
            continue

        existing_post_start = [
            o for o in open_by_ticker.get(ticker, [])
            if (ts := _parse_kalshi_expiration(o)) is not None and ts >= tourn_start_ts
        ]
        if any(round(float(o.get("no_price_dollars", 0)) * 100) == target_bid
               for o in existing_post_start):
            plan.skipped.append({
                "ticker": ticker, "subtitle": subtitle,
                "reason": f"NO bid already resting at {target_bid}¢ with post-start expiry",
            })
            continue

        plan.cancels.extend(_cancel_intent(o) for o in existing_post_start)
        plan.orders.append(OrderIntent(
            kind="place", ticker=ticker, side="no", count=count, price_c=target_bid,
            expiration_ts=expiry, label=subtitle,
            meta={"n": n, "p_cond": p_cond, "fair_no_cents": fair_no_cents,
                  "cancel": [o["order_id"] for o in existing_post_start]},
        ))
    plan.orders.sort(key=lambda o: o.price_c)
    return plan


def plan_take_trades(
    client: KalshiClient,
    tourn_date: str,
    min_roi: float = 1.1,
    min_qty: int = 10,
    max_qty: int = 200,
    best_per_event: bool = False,
    sleep_read: float = 0.05,
    emit: Emit = noop_emit,
    spec: MarketSpec = TITLED_TUESDAY,
    min_expected_return: float = 0.0,
) -> Plan:
    """Plan fill-or-kill taker orders on levels whose ROI clears `min_roi` and
    whose expected return clears `min_expected_return`.

    best_per_event: if True, only the single highest-ROI trade per N-category.
        If False, every qualifying level per (ticker, side).
    min_qty: levels with fewer available contracts are skipped as iceberg decoys.
    max_qty: cap on contracts purchased per level.
    min_expected_return: minimum expected profit in dollars for the order, i.e.
        (EV − fee-inclusive price) × the contracts it would buy (capped at max_qty).
    """
    emit("phase", "Fetching live asks")
    df, unmatched = compute_edges(client, tourn_date, sleep_read=sleep_read, spec=spec)
    plan = Plan(strategy="take_trades", tourn_date=tourn_date, unmatched=unmatched,
                stats={"levels_scanned": len(df), "edge_count": 0, "thin_skipped": 0,
                       "small_return_skipped": 0})
    if df.empty:
        return plan

    order_qty  = df["Quantity Available"].clip(upper=max_qty).astype(int)
    has_volume = df["Quantity Available"] >= min_qty
    has_edge   = df["ROI"] > min_roi
    has_return = (df["EV"] - df["Order Price"]) * order_qty >= min_expected_return
    plan.stats["thin_skipped"] = int((has_edge & ~has_volume).sum())
    plan.stats["small_return_skipped"] = int((has_edge & has_volume & ~has_return).sum())

    qualifying = df[has_edge & has_volume & has_return]
    if best_per_event:
        edge = qualifying.sort_values("ROI", ascending=False).drop_duplicates(subset=["n"]).copy()
    else:
        edge = qualifying.sort_values("Ask Price ($)").drop_duplicates(
            subset=["Market Ticker", "Side"]).copy()

    edge["order_qty"] = edge["Quantity Available"].clip(upper=max_qty).astype(int)
    plan.stats["edge_count"] = len(edge)
    plan.stats["mode"] = "best-per-event" if best_per_event else "all-qualifying"

    for _, row in edge.sort_values("ROI", ascending=False).iterrows():
        plan.orders.append(OrderIntent(
            kind="take", ticker=row["Market Ticker"], side=row["Side"].lower(),
            count=int(row["order_qty"]), price_c=round(row["Ask Price ($)"] * 100),
            label=row["Player Name"],
            meta={"n": int(row["n"]), "roi": round(float(row["ROI"]), 3),
                  "ev": round(float(row["EV"]), 3),
                  "expected_return": round((float(row["EV"]) - float(row["Order Price"]))
                                           * int(row["order_qty"]), 2),
                  "available": int(row["Quantity Available"])},
        ))
    return plan


def plan_cancel_bids(
    client: KalshiClient,
    tourn_date: str,
    emit: Emit = noop_emit,
    spec: MarketSpec = TITLED_TUESDAY,
) -> Plan:
    """Plan cancelling every resting order on this market for `tourn_date`."""
    pattern = spec.ticker_pattern(_to_kalshi_date(tourn_date))

    emit("phase", "Fetching open orders")
    all_orders = client.get_open_orders()
    matched = [o for o in all_orders if pattern.search(o.get("ticker", ""))]
    return Plan(
        strategy="cancel_bids", tourn_date=tourn_date,
        cancels=[_cancel_intent(o) for o in matched],
        stats={"open_orders": len(all_orders), "matched_orders": len(matched)},
        extra={"orders": matched},
    )


# ── Shared edge calculation ──────────────────────────────────────────────────

def compute_edges(
    client: KalshiClient,
    tourn_date: str,
    sleep_read: float = 0.05,
    verbose: bool = False,
    spec: MarketSpec = TITLED_TUESDAY,
    preds: pd.DataFrame | None = None,
    name_map: dict[str, str] | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Fetch live asks for `tourn_date` and enrich with model EV/ROI/Expected Return.

    Returns (df, unmatched_player_names).

    `preds` (indexed by username, with `p_participate` and `P_top{n}_given_play`)
    replaces `latest_model_predictions`, e.g. the roster-conditioned predictions
    from `scripts/roster_snipe.py`; `name_map` replaces the Kalshi-name lookup.

    DataFrame columns (one row per ask level, kept rows have matched usernames
    and computable EV):
        Market Ticker, Market Title, Player Name, Side, Ask Price ($),
        Quantity Available, n, username, EV, Order Price, Total Cost,
        Expected Return, ROI

    Shared between `take_trades` (filter → fire) and the Edges view (filter → display).
    """
    if verbose:
        print("Loading model predictions from DB...")
    preds = _load_predictions(spec.slug) if preds is None else preds.copy()
    if name_map is None:
        name_map = market_player_to_username(preds.index, spec)
    for n in [1, 3, 5, 8, 10]:
        col_given = f"P_top{n}_given_play"
        if col_given in preds.columns:
            preds[f"P_top{n}"] = preds["p_participate"] * preds[col_given]

    if verbose:
        print(f"Fetching live asks for {tourn_date}...")
    all_asks = get_asks(client, spec, tourn_date)
    if verbose:
        print(f"Fetched {len(all_asks)} orderbook levels.")

    if not all_asks:
        return pd.DataFrame(), []

    df = pd.DataFrame(all_asks)
    df["username"] = df["Player Name"].map(lambda name: match_player(name, name_map))

    unmatched = df[df["username"].isna()]["Player Name"].unique().tolist()
    df = df[df["username"].notna()].copy()

    evs = []
    for _, row in df.iterrows():
        col = f"P_top{int(row['n'])}"
        if row["username"] not in preds.index or col not in preds.columns:
            evs.append(None)
            continue
        p_yes = float(preds.loc[row["username"], col])
        evs.append(p_yes if row["Side"] == "YES" else 1.0 - p_yes)

    df["EV"] = evs
    df = df[df["EV"].notna()].copy()
    df["Order Price"]     = df["Ask Price ($)"].apply(kalshi_order_price)
    df["Total Cost"]      = df["Quantity Available"] * df["Order Price"]
    df["Expected Return"] = (df["EV"] - df["Order Price"]) * df["Quantity Available"].astype(int)
    df["ROI"]             = df["EV"] / df["Order Price"]
    return df, unmatched


# ── Print-based wrappers (CLI scripts, notebook) ────────────────────────────

def place_bids(
    client: KalshiClient,
    tourn_date: str | None = None,
    count: int = 200,
    markup: float = 1.5,
    max_discount: float = 10,
    side_filter: str | None = None,
    sleep_read: float = 0.05,
    sleep_write: float = 0.10,
    dry_run: bool = True,
    match_on_best_available: bool = False,
) -> dict:
    """Plan and (unless dry_run) place resting bids. Returns {placed, cancelled, skipped, unmatched}."""
    plan = plan_place_bids(client, tourn_date, count, markup, max_discount, side_filter,
                           sleep_read, emit=print_emit,
                           match_on_best_available=match_on_best_available)
    print(format_plan(plan, dry_run))
    if dry_run:
        return {"placed": 0, "cancelled": 0, "skipped": len(plan.skipped), "unmatched": plan.unmatched}
    result = execute_plan(client, plan, print_emit, sleep_write=sleep_write)
    print(f"\nDone. Placed {result.placed}, cancelled {result.cancelled}, skipped {len(plan.skipped)}.")
    return {"placed": result.placed, "cancelled": result.cancelled,
            "skipped": len(plan.skipped), "unmatched": plan.unmatched}


def cancel_tt_bids(
    client: KalshiClient,
    tourn_date: str,
    dry_run: bool = True,
) -> dict:
    """Cancel all resting TT bids. Returns {matched, cancelled, orders}."""
    plan = plan_cancel_bids(client, tourn_date, emit=print_emit)
    print(format_plan(plan, dry_run))
    result = execute_plan(client, plan, print_emit, sleep_write=0) if not dry_run else None
    return {"matched": len(plan.cancels),
            "cancelled": result.cancelled if result else 0,
            "orders": plan.extra["orders"]}


def place_fade_no_bids(
    client: KalshiClient,
    tourn_date: str,
    discount_cents: int = 15,
    count: int = 200,
    minutes_after_start: int = 10,
    min_bid_cents: int = 1,
    max_bid_cents: int = 99,
    sleep_read: float = 0.05,
    sleep_write: float = 0.10,
    dry_run: bool = True,
) -> dict:
    """Plan and (unless dry_run) place fade NO bids.

    Returns {placed, cancelled, skipped, unmatched, expiry_iso, plan}.
    """
    plan = plan_fade_no_bids(client, tourn_date, discount_cents, count, minutes_after_start,
                             min_bid_cents, max_bid_cents, sleep_read, emit=print_emit)
    print(format_plan(plan, dry_run))
    rows = [{"ticker": o.ticker, "subtitle": o.label, "bid_c": o.price_c, **o.meta}
            for o in plan.orders]
    base = {"skipped": len(plan.skipped), "unmatched": plan.unmatched,
            "expiry_iso": plan.extra["expiry_iso"], "plan": rows}
    if dry_run:
        return {"placed": 0, "cancelled": 0, **base}
    result = execute_plan(client, plan, print_emit, sleep_write=sleep_write)
    print(f"\nDone. Placed {result.placed}, cancelled {result.cancelled}, skipped {len(plan.skipped)}.")
    return {"placed": result.placed, "cancelled": result.cancelled, **base}


def take_trades(
    client: KalshiClient,
    tourn_date: str,
    min_roi: float = 1.1,
    min_qty: int = 10,
    max_qty: int = 200,
    sleep_read: float = 0.05,
    best_per_event: bool = False,
    dry_run: bool = True,
    budget_remaining: float | None = None,
    min_expected_return: float = 0.0,
) -> dict:
    """Plan and (unless dry_run) fire taker orders.

    budget_remaining: if set, cancels the batch if proposed exposure exceeds this.

    Returns {placed, failed, skipped, unmatched, edge_count, exposure, budget_exceeded}.
    On a live run `exposure` counts only orders that actually filled.
    """
    plan = plan_take_trades(client, tourn_date, min_roi, min_qty, max_qty, best_per_event,
                            sleep_read, emit=print_emit, min_expected_return=min_expected_return)
    print(format_plan(plan, dry_run))
    base = {"unmatched": plan.unmatched, "edge_count": plan.stats["edge_count"],
            "skipped": plan.stats["levels_scanned"] - plan.stats["edge_count"]}

    if budget_remaining is not None and plan.exposure > budget_remaining:
        print(f"\n  Budget check: proposed ${plan.exposure:.2f} exceeds remaining "
              f"${budget_remaining:.2f}. Cancelling batch.")
        return {"placed": 0, "failed": 0, "exposure": 0.0, "budget_exceeded": True, **base}
    if dry_run:
        return {"placed": 0, "failed": 0, "exposure": plan.exposure, "budget_exceeded": False, **base}

    result = execute_plan(client, plan, print_emit)
    print(f"\nDone. Placed {result.placed}, failed {result.failed}, skipped {base['skipped']}.")
    return {"placed": result.placed, "failed": result.failed,
            "exposure": result.filled_exposure, "budget_exceeded": False, **base}
