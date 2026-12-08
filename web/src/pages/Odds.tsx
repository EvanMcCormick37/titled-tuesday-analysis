import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { req } from '../api';
import { useApp } from '../App';
import { Empty, ErrorNote, Segmented } from '../components';
import { pct } from '../format';

type Row = { player: string; p_participate: number; p_given_play: number; p_top: number; yes_price: number; no_price: number };
type Data = { rows: Row[]; pool_size: number; tourn_date: string | null };

const CHART_ROWS = 150;
const PAGE_SIZE = 50;

function Bar({ value, max, adv }: { value: number; max: number; adv?: number }) {
  return (
    <div className="bar-track">
      <div className="bar" data-adv={adv} style={{ width: `${max > 0 ? (value / max) * 100 : 0}%` }} />
    </div>
  );
}

// If-plays advantage = P(top N | plays) / P(top N). Since P(top N) = P(plays) × P(top N | plays),
// this works out to 1 / P(plays): high values mark players whose attendance moves the price most.
function advantage(r: Row): number {
  if (r.p_top > 0) return r.p_given_play / r.p_top;
  return r.p_participate > 0 ? 1 / r.p_participate : Infinity;
}

// Upper bounds of the color steps; anything at or above the last bound takes the top step.
const ADV_BOUNDS = [1.25, 1.5, 2, 3];
const ADV_LABELS = ['Under 1.25×', '1.25–1.5×', '1.5–2×', '2–3×', '3× and up'];

function advStep(a: number): number {
  const i = ADV_BOUNDS.findIndex((b) => a < b);
  return i === -1 ? ADV_BOUNDS.length : i;
}

function AdvLegend() {
  return (
    <div className="adv-legend" aria-label="Bar color: if-plays advantage">
      <strong>If-plays advantage</strong>
      {ADV_LABELS.map((l, i) => (
        <span key={l}><i className="swatch" data-adv={i} />{l}</span>
      ))}
    </div>
  );
}

export default function Odds() {
  const { market } = useApp();
  const N_OPTIONS = market.n_values.map((v) => [v, v === 1 ? 'Winner' : `Top ${v}`] as const);
  const [n, setN] = useState<number>(1);
  const [adjusted, setAdjusted] = useState<'adjusted' | 'raw'>('adjusted');
  const [view, setView] = useState<'chances' | 'prices' | 'table'>('chances');

  const [page, setPage] = useState(0);
  // A new position or source re-ranks the players, so go back to the first page.
  useEffect(() => setPage(0), [market.slug, n, adjusted]);

  const base = `/markets/${market.slug}/predictions?n=${n}&adjusted=${adjusted === 'adjusted'}`;
  const q = useQuery({
    queryKey: ['predictions', market.slug, n, adjusted, 'chart'],
    queryFn: () => req<Data>(`${base}&limit=${CHART_ROWS}`),
    placeholderData: keepPreviousData,
    enabled: view !== 'table',
  });
  const tq = useQuery({
    queryKey: ['predictions', market.slug, n, adjusted, 'page', page],
    queryFn: () => req<Data>(`${base}&limit=${PAGE_SIZE}&offset=${page * PAGE_SIZE}`),
    placeholderData: keepPreviousData,
    enabled: view === 'table',
  });
  const active = view === 'table' ? tq : q;
  const rows = q.data?.rows ?? [];
  const tableRows = tq.data?.rows ?? [];
  const pageCount = Math.max(1, Math.ceil((tq.data?.pool_size ?? 0) / PAGE_SIZE));
  const label = N_OPTIONS.find(([v]) => v === n)![1];
  const maxP = Math.max(0, ...rows.map((r) => r.p_top));
  const maxYes = Math.max(0, ...rows.map((r) => r.yes_price));

  return (
    <section className="card stack">
      <div className="row between wrap">
        <h2>Odds · {label}</h2>
        <div className="row wrap">
          <Segmented label="Position" value={n} options={N_OPTIONS} onChange={setN} />
          <Segmented label="Source" value={adjusted} options={[['adjusted', 'Adjusted'], ['raw', 'Raw']]} onChange={setAdjusted} />
          <Segmented label="View" value={view} options={[['chances', 'Chances'], ['prices', 'Fair prices'], ['table', 'Table']]} onChange={setView} />
        </div>
      </div>
      {active.error && <ErrorNote error={active.error} />}
      {active.data && <p className="muted">{active.data.pool_size.toLocaleString()} players{active.data.tourn_date ? ` · ${active.data.tourn_date.slice(0, 10)}` : ''}</p>}
      {active.data && active.data.pool_size === 0 && <Empty>No predictions yet. Run the pipeline, then recompute.</Empty>}

      {view === 'chances' && rows.length > 0 && (
        <div className="stack">
          <AdvLegend />
          <div className="chart scroll" role="img" aria-label={`Chance of ${label} by player, colored by if-plays advantage. Exact values are in the Table view.`}>
            {rows.map((r) => {
              const adv = advantage(r);
              return (
                <div key={r.player} className="chart-row"
                     title={`P(plays) ${pct(r.p_participate)} · P(${label} | plays) ${pct(r.p_given_play)} · if-plays advantage ${adv.toFixed(2)}×`}>
                  <span className="chart-name">{r.player}</span>
                  <Bar value={r.p_top} max={maxP} adv={advStep(adv)} />
                  <span className="num">{pct(r.p_top)}</span>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {view === 'prices' && rows.length > 0 && (
        <div className="chart two scroll">
          <div className="chart-row head"><span /><span>YES fair price</span><span /><span>NO fair price</span><span /></div>
          {rows.map((r) => (
            <div key={r.player} className="chart-row">
              <span className="chart-name">{r.player}</span>
              <Bar value={r.yes_price} max={maxYes} />
              <span className="num">{r.yes_price.toFixed(1)}¢</span>
              <Bar value={r.no_price} max={100} />
              <span className="num">{r.no_price.toFixed(1)}¢</span>
            </div>
          ))}
        </div>
      )}

      {view === 'table' && tableRows.length > 0 && (
        <div className="stack">
        <div className="table-wrap">
          <table>
            <thead><tr><th className="num">#</th><th>Player</th><th className="num">P(plays)</th><th className="num">P(top | plays)</th><th className="num">P(top)</th><th className="num">If-plays adv.</th><th className="num">YES ¢</th><th className="num">NO ¢</th></tr></thead>
            <tbody>
              {tableRows.map((r, i) => (
                <tr key={r.player}>
                  <td className="num muted">{page * PAGE_SIZE + i + 1}</td><td>{r.player}</td><td className="num">{pct(r.p_participate, 2)}</td>
                  <td className="num">{pct(r.p_given_play, 2)}</td><td className="num">{pct(r.p_top, 2)}</td>
                  <td className="num">{Number.isFinite(advantage(r)) ? `${advantage(r).toFixed(2)}×` : '—'}</td>
                  <td className="num">{r.yes_price.toFixed(1)}</td><td className="num">{r.no_price.toFixed(1)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="pager" aria-label="Table pages">
          <button type="button" aria-label="First page" disabled={page === 0} onClick={() => setPage(0)}>«</button>
          <button type="button" aria-label="Previous page" disabled={page === 0} onClick={() => setPage(page - 1)}>‹</button>
          <span className="muted">
            {page * PAGE_SIZE + 1}–{page * PAGE_SIZE + tableRows.length} of {(tq.data?.pool_size ?? 0).toLocaleString()}
          </span>
          <button type="button" aria-label="Next page" disabled={page >= pageCount - 1} onClick={() => setPage(page + 1)}>›</button>
          <button type="button" aria-label="Last page" disabled={page >= pageCount - 1} onClick={() => setPage(pageCount - 1)}>»</button>
        </div>
        </div>
      )}
    </section>
  );
}
