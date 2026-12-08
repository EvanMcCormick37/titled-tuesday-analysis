"""The starting roster of a chess.com Swiss, from the public API.

Round 1's pairing list (`/pub/tournament/{slug}/1` → `players`) is the field that
matters: late joiners almost never finish in the top 8 (docs/proposals/roster-snipe.md).
Before the pairings exist the endpoint returns 200 with an empty list.
"""
from __future__ import annotations

import re
import time

import requests

API = 'https://api.chess.com/pub/tournament'
# api.chess.com returns 403 to some User-Agents (e.g. ones naming python-requests); this one is accepted.
HEADERS = {'User-Agent': 'TT-attendance-research (personal project; contact via chess.com messages)'}
TIMEOUT_S = 8


def slug_from_url(url_or_slug: str, pattern: str) -> str:
    """The event slug in a pasted chess.com URL (or a bare slug)."""
    m = re.search(pattern, url_or_slug.strip().lower())
    if not m:
        raise ValueError(f'No event slug matching {pattern!r} in {url_or_slug!r}')
    return m.group(0)


def round1_players(slug: str, session: requests.Session | None = None) -> list[str]:
    """Usernames paired in round 1 (chess.com lowercases them); [] before the pairings.

    The `_` query parameter makes the CDN fetch from origin instead of serving a cached copy.
    """
    s = session or requests
    r = s.get(f'{API}/{slug}/1', params={'_': int(time.time() * 1000)},
              headers=HEADERS, timeout=TIMEOUT_S)
    r.raise_for_status()
    return [p['username'] for p in r.json().get('players', [])]
