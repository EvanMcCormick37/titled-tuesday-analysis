"""Measure how quickly chess.com's public API shows a live event's roster.

Read-only, sends no orders. Phase 0 of docs/proposals/roster-snipe.md: the strategy
only works if the roster is visible within a few minutes of the start, so this logs,
every `--every` seconds from `--from` minutes before the start to `--until` minutes
after, what each candidate source returns:

  discover   /pub/player/{regular}/tournaments: in_progress / registered entries
             matching the market's slug pattern (finds the event's slug)
  archive    /pub/player/{regular}/games/{yyyy}/{mm}: newest game's `tournament`
             field (another way to find the slug, once a game has finished)
  event      /pub/tournament/{slug}: status, players listed, registered_user_count
  round1     /pub/tournament/{slug}/1: players paired in round 1 (the Swiss roster)

One JSON line per request goes to data/roster_probe/<market>-<date>.jsonl, with the
response's Last-Modified / Age / Cache-Control headers, so the lag between the start
and the roster appearing can be read off afterwards.

    python scripts/roster_probe.py --market titled_tuesday
    python scripts/roster_probe.py --market bullet_brawl --slug bullet-brawl-december-12-2026-31...
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.markets import BULLET_BRAWL, FREESTYLE_FRIDAY, TITLED_TUESDAY  # noqa: E402

SPECS = {s.slug: s for s in (TITLED_TUESDAY, BULLET_BRAWL, FREESTYLE_FRIDAY)}
API = 'https://api.chess.com/pub'
# api.chess.com returns 403 to some User-Agents (e.g. ones naming python-requests); this one is accepted.
HEADERS = {'User-Agent': 'TT-attendance-research (personal project; contact via chess.com messages)'}
OUT_DIR = Path(__file__).resolve().parent.parent / 'data' / 'roster_probe'


def regulars(spec, n: int) -> list[str]:
    """The market's most frequent players over its last ten events."""
    from src.db import get_conn
    table = spec.model.standings_table
    sql = (f'SELECT username, COUNT(*) AS c FROM {table} WHERE tournament_slug IN '
           f'(SELECT tournament_slug FROM {table} GROUP BY tournament_slug '
           f' ORDER BY MAX(date) DESC LIMIT 10) '
           f'GROUP BY username ORDER BY c DESC LIMIT ?')
    with get_conn() as conn:
        return [r[0] for r in conn.execute(sql, (n,)).fetchall()]


def fetch(session: requests.Session, url: str) -> tuple[dict, dict | None]:
    t0 = time.monotonic()
    try:
        r = session.get(url, timeout=10)
    except requests.RequestException as e:
        return {'error': str(e), 'ms': round((time.monotonic() - t0) * 1000)}, None
    meta = {'status': r.status_code, 'ms': round((time.monotonic() - t0) * 1000),
            'last_modified': r.headers.get('Last-Modified'), 'age': r.headers.get('Age'),
            'cache_control': r.headers.get('Cache-Control')}
    try:
        body = r.json() if r.status_code == 200 else None
    except ValueError:
        body = None
    return meta, body


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--market', choices=sorted(SPECS), default='titled_tuesday')
    ap.add_argument('--date', help='event date (default: next event on or after today)')
    ap.add_argument('--slug', help='event slug, if already known')
    ap.add_argument('--players', help='comma-separated usernames to use for discovery')
    ap.add_argument('--n-regulars', type=int, default=6)
    ap.add_argument('--from', dest='from_min', type=float, default=15, help='minutes before start')
    ap.add_argument('--until', type=float, default=20, help='minutes after start')
    ap.add_argument('--every', type=float, default=15, help='seconds between sweeps')
    args = ap.parse_args()

    spec = SPECS[args.market]
    event_date = args.date or spec.next_event_on_or_after().isoformat()
    start = spec.start_ts(event_date)
    pattern = re.compile(spec.event_slug_pattern)
    players = args.players.split(',') if args.players else regulars(spec, args.n_regulars)
    slug = args.slug

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f'{spec.slug}-{event_date}.jsonl'
    session = requests.Session()
    session.headers.update(HEADERS)
    print(f'{spec.label} {event_date}: start {datetime.fromtimestamp(start, timezone.utc):%H:%M} UTC, '
          f'discovery via {players}, logging to {out}')

    wait = start - args.from_min * 60 - time.time()
    if wait > 0:
        print(f'Sleeping {wait / 60:.1f} min until the probe window opens')
        time.sleep(wait)

    with out.open('a', encoding='utf-8') as f:
        def log(source: str, url: str, meta: dict, **found) -> None:
            now = time.time()
            rec = {'t': round(now, 1), 't_rel_s': round(now - start, 1), 'source': source,
                   'url': url, **meta, **found}
            f.write(json.dumps(rec) + '\n')
            f.flush()
            print(f'  {rec["t_rel_s"]:+7.0f}s {source:8s} {meta.get("status", "ERR")} '
                  + ' '.join(f'{k}={v}' for k, v in found.items()))

        while time.time() < start + args.until * 60:
            sweep = time.monotonic()
            today = date.today()
            for u in players:
                url = f'{API}/player/{u.lower()}/tournaments'
                meta, body = fetch(session, url)
                hits = []
                for bucket in ('in_progress', 'registered'):
                    for t in (body or {}).get(bucket, []):
                        m = pattern.search(t.get('url', '').lower())
                        if m:
                            hits.append({'bucket': bucket, 'slug': m.group(0), 'status': t.get('status')})
                log('discover', url, meta, player=u, hits=hits)
                if not slug and hits and any(h['bucket'] == 'in_progress' for h in hits):
                    slug = next(h['slug'] for h in hits if h['bucket'] == 'in_progress')

                url = f'{API}/player/{u.lower()}/games/{today.year}/{today.month:02d}'
                meta, body = fetch(session, url)
                games = (body or {}).get('games', [])
                newest = games[-1] if games else {}
                m = pattern.search((newest.get('tournament') or '').lower())
                log('archive', url, meta, player=u, newest_end=newest.get('end_time'),
                    newest_tournament=m.group(0) if m else None)

            if slug:
                url = f'{API}/tournament/{slug}'
                meta, body = fetch(session, url)
                body = body or {}
                log('event', url, meta, slug=slug, status=body.get('status'),
                    listed=len(body.get('players', [])),
                    registered=(body.get('settings') or {}).get('registered_user_count'))
                url = f'{API}/tournament/{slug}/1'
                meta, body = fetch(session, url)
                body = body or {}
                log('round1', url, meta, slug=slug, paired=len(body.get('players', [])),
                    groups=len(body.get('groups', [])))

            time.sleep(max(0.0, args.every - (time.monotonic() - sweep)))
    print(f'Done. {out}')


if __name__ == '__main__':
    main()
