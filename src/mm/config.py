"""Market-maker parameters.

Defaults live here. A market's overrides are stored as JSON in
`mm_control.params` and re-read every few seconds, so they can be tuned from
the dashboard without restarting tt-mm. `MMParams` validates both.

Prices are integer cents throughout the market maker; sizes are whole contracts.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Parameters of the old anchor + scout system and its fixed size limits. Stored
# overrides may still carry them; they are dropped on load.
RETIRED_PARAMS = frozenset({'anchor_volume', 'scouts_enabled', 'min_scout', 'max_position',
                            'max_player_notional', 'max_event_notional', 'kelly_enabled'})


class MMParams(BaseModel):
    model_config = ConfigDict(extra='forbid')

    @model_validator(mode='before')
    @classmethod
    def _drop_retired(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k not in RETIRED_PARAMS}
        return data

    @model_validator(mode='after')
    def _sizes_ordered(self) -> 'MMParams':
        if self.min_size > self.max_size:
            raise ValueError('Size at ceiling (min_size) must not exceed size at floor (max_size)')
        return self

    # ── Sides quoted ─────────────────────────────────────────────────────────
    quote_yes: bool = Field(False, title='Quote YES bids',
                            description='Rest YES bids (buy YES). Off by default: whoever sells YES '
                                        'into them is more often a sharp or a bot')
    quote_no: bool = Field(True, title='Quote NO bids',
                           description='Rest NO bids (i.e. offer YES at 100 − price), which retail '
                                       'YES takers lift')

    # ── Bid price: one tick above the best competing bid, between floor and ceiling ──
    follow_book: bool = Field(True, title='Follow the book',
                              description='Bid one cent above the best competing bid. Off: always rest at the floor')
    buffer_c: int = Field(6, ge=1, le=20, title='Buffer (¢)',
                          description='Ceiling: never bid above fair − buffer, so every fill keeps at least '
                                      'this much edge (the floor can sit closer to fair on contracts under 18¢)')
    markup: float = Field(1.5, ge=1.0, le=10.0, title='Floor markup',
                          description='Floor = max(fair / markup, fair − max discount): the bid never goes '
                                      'below it, and rests there on an empty or stale book')
    max_discount: float = Field(15, ge=0, le=50, title='Floor max discount (¢)',
                                description='The floor is never more than this many cents below fair')
    min_follow_size: int = Field(0, ge=0, le=10_000, title='Min size to follow',
                                 description='Only outbid a price level where others rest at least this '
                                             'many contracts; smaller orders above it are ignored, so tiny '
                                             'orders cannot start a price war or push the bid toward fair. '
                                             '0 = the size at ceiling; 1 = follow every order')
    min_dwell_ms: int = Field(200, ge=0, le=5_000, title='Min dwell (ms)',
                              description='A move must persist this long before repricing, unless outbid')
    war_max_reprices: int = Field(8, ge=1, le=100, title='Price-war reprices/min',
                                  description='Above this, rest at the ceiling for the cool-off')
    war_cooloff_s: int = Field(120, ge=10, le=3_600, title='Price-war cool-off (s)')

    # ── Size offered: min(N, Kelly), N scaling with price between floor and ceiling ──
    max_size: int = Field(200, ge=1, le=10_000, title='Size at floor',
                          description='Contracts offered when the bid rests at the floor (the old anchor price)')
    min_size: int = Field(50, ge=1, le=10_000, title='Size at ceiling',
                          description='Contracts offered at the ceiling (fair − buffer); in between, the size '
                                      'scales linearly with price. The Kelly cap can cut either further')
    # Kelly (src/mm/kelly.py) caps held + offered contracts on top of N.
    kelly_fraction: float = Field(0.5, gt=0, le=1, title='Kelly fraction',
                                  description='Held + offered contracts stay within this fraction of the full '
                                              'Kelly stake for the account value (0.5 = half Kelly). '
                                              'Nothing is quoted while the balance is unknown')
    kelly_ladder: bool = Field(True, title="Share a player's Kelly budget",
                               description="A player's Winner/Top-N contracts on one side share the "
                                           'budget of the best of them (they win and lose together); '
                                           'money at risk counts held contracts at their average cost')
    resize_tolerance: float = Field(0.1, ge=0, le=1, title='Resize tolerance',
                                    description='A resting bid grows only when its Kelly size is this much '
                                                'larger (0.1 = 10%), so balance drift does not churn orders. '
                                                'It always shrinks at once')

    @property
    def follow_min_qty(self) -> int:
        """Smallest competing level the bid follows (`min_follow_size`, 0 = `min_size`)."""
        return self.min_follow_size or self.min_size

    # ── Exit layer: resting sells of what we hold, at fair value ─────────────
    exits_enabled: bool = Field(False, title='Exit orders enabled',
                                description='Rest a sell of every position at fair value (a long YES '
                                            'is offered as a NO bid at 100 − fair). Off by default: '
                                            'selling at fair sells the underpriced holdings and keeps the overpriced ones')

    # ── Fallback on wipes (per player, as a ratio) ────────────────────────────
    wipe_ratio: float = Field(0.33, gt=0, lt=1, title='Wipe cut',
                              description="Each wipe multiplies the player's fair value on that side by (1 − cut)")
    wipe_min_qty: int = Field(10, ge=1, title='Wipe min qty',
                              description='A fully filled bid smaller than this never counts as a wipe')
    max_wipes: int = Field(2, ge=1, le=10, title='Wipes before pull',
                           description='This many wipes pull the player until reposted')
    wipe_mirror: bool = Field(True, title='Mirror on NO side',
                              description='A wiped NO bid cuts the NO fair value the same way')

    # ── Price bounds and the exchange circuit breaker ────────────────────────
    min_price_c: int = Field(2, ge=1, le=50, title='Lowest bid (¢)')
    max_price_c: int = Field(97, ge=50, le=99, title='Highest bid (¢)')
    order_group_limit: int = Field(2_000, ge=1, title='Order-group limit (contracts / 15 s)',
                                   description='Kalshi cancels the market\'s orders if more than this fills in 15 s')

    # ── Timing ───────────────────────────────────────────────────────────────
    cutoff_minutes_before_start: int = Field(120, ge=0, le=24 * 60, title='Cutoff (min before start)')


DEFAULT_PARAMS = MMParams()

# Prefixes on client_order_id. Everything the market maker manages carries one,
# so its startup cancel and the watchdog never touch fade or manual orders.
# mma-/mms- are the retired anchor and scout tiers, kept so leftovers still get cancelled.
BID_PREFIX = 'mmb-'
EXIT_PREFIX = 'mmx-'
LEGACY_PREFIXES = ('mma-', 'mms-')
MM_PREFIXES = (BID_PREFIX, EXIT_PREFIX, *LEGACY_PREFIXES)


def is_mm_order(order: dict, prefixes: tuple[str, ...] = MM_PREFIXES) -> bool:
    return str(order.get('client_order_id') or '').startswith(prefixes)
