import type { Plan, ConsumerSeries, BatterySeries, Kpis, Explain } from '../types.js';
import { api, type PlanReply } from './api.js';

// Maps the live get_plan output into a uniform Plan.
// Dashboard/planning render off the resulting series map regardless of source.

const SLOT_MIN = 15;

function computeKpis(series: Record<string, number[]>): Kpis {
  const q = SLOT_MIN / 60;
  const col = (id: string) => series[id] ?? [];
  const buy = col('grid_buy');
  const sell = col('grid_sell');
  const pb = col('price_buy');
  const ps = col('price_sell');
  let cost = 0;
  for (let i = 0; i < buy.length; i++) cost += (buy[i] * (pb[i] ?? 0) - sell[i] * (ps[i] ?? 0)) * q;
  return { net_cost_eur: cost };
}

function buildPlan(series: Record<string, number[]>, times: string[], start: number, now: number, config: any): Plan {
  let battery: BatterySeries | null = null;
  if (series['bat_charge']) {
    battery = {
      id: 'bat',
      charge: series['bat_charge'] ?? [],
      discharge: series['bat_discharge'] ?? [],
      soc: series['bat_soc'] ?? [],
    };
  }
  const consumers: ConsumerSeries[] = (config?.consumers ?? [])
    .filter((c: any) => series[`${c.id}_power`])
    .map((c: any) => ({ id: c.id, name: c.name, type: c.type, kind: c.kind, power: series[`${c.id}_power`] }));
  return { times, start, now, series, kpis: computeKpis(series), consumers, battery };
}

// get_plan sends every SolverData's full buffer; index 12 = the quarter of the last run (3h history before). The full set is
// cached client-side and each view slices its own window out of it (no refetch on tab switch).
const HISTORY = 12;
const SLOT_MS = SLOT_MIN * 60 * 1000;
// one cached full plan: the live one, and the scenario of the play mode beside it
interface Cache {
  full: Record<string, number[]>;
  known: number;  // where the real prices end, from the price series
  slot0: number;  // epoch ms of index 0 of the cached plan, from the quarter the solver ran in
  explain: Explain | null;  // the explanation of the cached plan, on the same indices as its series
}
export type Which = 'live' | 'play';
const _cache: Record<Which, Cache> = { live: { full: {}, known: 0, slot0: 0, explain: null }, play: { full: {}, known: 0, slot0: 0, explain: null } };

function windowTimes(t0: number, count: number): string[] {
  const out: string[] = [];
  for (let i = 0; i < count; i++) {
    const d = new Date(t0 + i * SLOT_MS);
    out.push(`${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`);
  }
  return out;
}

// Re-fetch a full plan into its cache: the live one on first load and each push, the scenario with get set to a play run.
export async function refetchLive(which: Which = 'live', get: () => Promise<PlanReply> = api.getPlan): Promise<void> {
  const plan = await get(), c = _cache[which];
  const full: Record<string, number[]> = {};
  for (const item of plan.series) full[item.id] = item.values;
  c.full = full;
  c.known = plan.series.find((x) => x.id === 'price_buy')?.known ?? 0;
  c.explain = plan.explain ?? null;
  // the quarter the solver ran in; before the first run there is none yet, then now
  c.slot0 = ((plan.slot ?? Math.floor(Date.now() / SLOT_MS)) - HISTORY) * SLOT_MS;
}

// a live series from the quarter of the last run on, the part a scenario can change
export const liveFrom = (id: string): number[] => _cache.live.full[id]?.slice(HISTORY) ?? [];

// the explanation for one window: the quarters shifted to it, the reduced costs sliced like the series
function sliceExplain(explain: Explain | null, start: number, end: number): Explain | undefined {
  if (!explain) return undefined;
  const at = <T extends { at: number }>(xs: T[]) => xs.filter((x) => x.at >= start && x.at < end).map((x) => ({ ...x, at: x.at - start }));
  const reasons: Explain['reasons'] = {}, reduced: Explain['reduced'] = {};
  for (const id in explain.reasons) reasons[id] = at(explain.reasons[id]);
  for (const id in explain.reduced) reduced[id] = explain.reduced[id].slice(start, end);
  return { binding: at(explain.binding), reduced, reasons, summary: explain.summary };  // the summary holds for the whole plan, it is not sliced
}

// Build a Plan for one window [start, end) by slicing a cached full series (clamped per series).
export function sliceLive(start: number, end: number, config: any, which: Which = 'live'): Plan {
  const c = _cache[which], series: Record<string, number[]> = {};
  let count = 0;
  for (const id in c.full) {
    const v = c.full[id].slice(start, end);
    series[id] = v;
    if (v.length > count) count = v.length;
  }
  const t0 = c.slot0 + start * SLOT_MS;
  return { ...buildPlan(series, windowTimes(t0, count), t0, Math.max(0, HISTORY - start), config), priceKnown: c.known, explain: sliceExplain(c.explain, start, end) };
}

// one day as it really went (get_day): the quarters of that day from midnight, without a now; today stops at the quarter of now
export async function loadDay(day: string, config: any): Promise<Plan> {
  const series: Record<string, number[]> = {};
  const t0 = new Date(`${day}T00:00`).getTime(), past = Math.ceil((Date.now() - t0) / SLOT_MS);
  for (const item of await api.getDay(day)) series[item.id] = item.values.slice(0, past);
  return buildPlan(series, windowTimes(t0, Object.values(series)[0]?.length ?? 96), t0, -1, config);
}
