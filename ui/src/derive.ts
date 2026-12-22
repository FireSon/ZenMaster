import type { Plan, HistoryDay, Explain } from './types.js';
import { t } from './service/i18n.js';

// Shapes the live Plan, and the 30-day history from get_history, into the data structure the chart builders and cards expect.

const Q = 0.25;

interface Kind { kind: 'hp' | 'boiler' | 'ev' | 'other'; label: string; color: string; name: string; }
// Keyed on the consumer's own kind first, then on its subentry type; the label is the configured name.
const KIND: Record<string, { kind: Kind['kind']; color: string; name: string }> = {
  washingmachine: { kind: 'other', color: '#3aa0c9', name: 'Wasmachine' },
  dryer: { kind: 'other', color: '#8f7ae5', name: 'Droger' },
  dishwasher: { kind: 'other', color: '#2fbf9f', name: 'Vaatwasser' },
  house: { kind: 'hp', color: '#f47a20', name: 'Warmtepomp' },
  boiler: { kind: 'boiler', color: '#f5a623', name: 'Boiler' },
  pool: { kind: 'hp', color: '#4aa3df', name: 'Zwembad' },
  electric_vehicle: { kind: 'ev', color: '#1fb89a', name: 'Laadpaal' },
  heating_heat_pump: { kind: 'hp', color: '#f47a20', name: 'Warmtepomp' },
  boiler_heat_pump: { kind: 'boiler', color: '#f5a623', name: 'Boiler' },
  boiler_electric: { kind: 'boiler', color: '#f5a623', name: 'Boiler' },
  pool_heat_pump: { kind: 'hp', color: '#4aa3df', name: 'Zwembad' },
};
export function kindOf(type: string, name: string, kind?: string): Kind {
  const key = KIND[kind ?? ''] ? kind ?? '' : type;
  const k = KIND[key] ?? { kind: 'other' as const, color: '#3aa0c9', name: type || 'Verbruiker' };
  return { ...k, name: t(`ui.kind.${key || 'consumer'}`, k.name), label: name };
}

const sum = (a: number[]) => a.reduce((x, y) => x + y, 0);
export const nl = (v: number, dec: number) => v.toFixed(dec).replace('.', ',');

// the explanation of a plan, its binding rows grouped per device and quarter once, so a row looks a quarter up instead of searching
export interface ExplainIndex { e: Explain; binding: Map<string, Explain['binding']> }
export function indexExplain(e: Explain | undefined): ExplainIndex | undefined {
  if (!e) return undefined;
  const binding = new Map<string, Explain['binding']>();
  for (const b of e.binding) binding.set(`${b.id}:${b.at}`, [...(binding.get(`${b.id}:${b.at}`) ?? []), b]);
  return { e, binding };
}

// a shadow price or reduced cost as money per its unit
const eur = (v: number, uom: string) => `€ ${nl(Math.abs(v), 2)}${uom === 'EUR/C' ? '/°C' : '/kWh'}`;
const hhmm = (s: number) => { const d = new Date(s * 1000); return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`; };

// the text of a binding row, by its code; {v} the money, {id} the phase
const BIND: Record<string, string> = {
  balance: 'Energie kost nu {v}', phase: 'Fase {id} vol: {v}', max_output: "Maximale levering accu's bereikt: {v}",
  soc: 'Een kWh in de accu is {v} waard', own_solar: 'Eigen panelen volledig benut: {v}', inverter: 'Omvormer op maximum: {v}',
  comfort_floor: 'Op de ondergrens van het comfort: {v}', comfort_ceiling: 'Op de bovengrens: {v}', comfort_target: 'Onder de doeltemperatuur: {v}',
  knee: 'Boven de knik, minder warmte per kWh: {v}', heat_balance: 'Een graad warmer is {v} waard', mass: 'Een graad in de massa is {v} waard',
};
const HOUSE = ['balance', 'phase', 'max_output'];

// the text of a placement reason: the code with its numbers, then the rule, what cut it short and what a full phase skipped
const REASON: Record<string, string> = {
  appliance_window: 'Goedkoopste venster vóór {deadline}: {price}', appliance_no_window: 'Geen venster vóór {deadline}: fase vol',
  ev_maximum: 'Laden op maximum: {kw} kW', ev_solar: 'Laden op zonoverschot: {kw} kW',
  ev_price: 'Loont onder de prijsgrens van {price}: {kw} kW', ev_ready_by: 'Kwartier {rank} van {of} op prijs, {price}: {kw} kW', ev_v2h: 'Loont onder de prijsgrens van {price}: {kw} kW',
  boiler_block: 'Goedkoopste blok van de dag: {price}', boiler_fill: 'Vullen tot {target} °C', boiler_disinfect: 'Desinfectie tot {target} °C', boiler_no_fill: 'Geen vulling: boven blijft {t_min} °C tot morgen',
};
const EXTRA: Record<string, string> = {
  rule_start_time: 'ingestelde starttijd', rule_evening: 'avondregel, klaar om 08:00', rule_day: 'dagregel, binnen 4 uur en vóór 17:00',
  cut_phase: 'ingekort: fase vol',
};
function reasonText(r: Explain['reasons'][string][number]): string {
  const v = r.v, p: Record<string, string | number> = { ...v };
  if (typeof v.price === 'number') p.price = eur(v.price, 'EUR/kWh');
  if (typeof v.deadline === 'number') p.deadline = hhmm(v.deadline);
  const out = [t(`ui.explain.${r.code}`, REASON[r.code] ?? r.code, p)];
  for (const k of [v.rule ? `rule_${v.rule}` : '', v.cut ? `cut_${v.cut}` : '']) if (k) out.push(t(`ui.explain.${k}`, EXTRA[k] ?? k));
  if (Number(v.skipped) > 0) out.push(t('ui.explain.skipped', '{n} goedkopere vensters overgeslagen: fase vol', { n: v.skipped }));
  return out.join(' · ');
}

// the text of a reduced cost per kind of series: positive, more would cost more than it brings; negative, it runs at its maximum
const REDUCED: Record<string, [string, string]> = {
  power: ['Meer verbruik kost {v} meer dan het oplevert', 'Op maximum vermogen: meer zou {v} opleveren'],
  charge: ['Laden kost {v} meer dan het oplevert', 'Laadt op maximum: meer zou {v} opleveren'],
  discharge: ['Ontladen levert {v} minder op dan het kost', 'Ontlaadt op maximum: meer zou {v} opleveren'],
};

// why one device does what it does in quarter i: its placement reason, its own rows that bind, and what the quarter costs more than it brings
export function explainDevice(x: ExplainIndex | undefined, i: number, id: string, power: number): string[] {
  if (!x) return [];
  const out: string[] = [];
  // a reason holds from its quarter on while the device draws, so a block shows it over its whole length
  const r = (x.e.reasons[`${id}_power`] ?? []).filter((y) => y.at <= i).pop();
  if (r && (r.at === i || Math.abs(power) >= 0.02)) out.push(reasonText(r));
  for (const b of x.binding.get(`${id}:${i}`) ?? []) out.push(t(`ui.explain.${b.code}`, BIND[b.code] ?? b.code, { v: eur(b.value, b.uom) }));
  for (const kind in REDUCED) {
    const v = x.e.reduced[`${id}_${kind}`]?.[i] ?? 0;
    if (Math.abs(v) >= 0.005) out.push(t(`ui.explain.reduced_${kind}_${v > 0 ? 'up' : 'max'}`, REDUCED[kind][v > 0 ? 0 : 1], { v: eur(v, 'EUR/kWh') }));
  }
  return out;
}

// the summary of the whole plan as sections with a heading: rows of label and value, a note, and a table with one alignment letter per column
export interface SummarySection { key: string; title: string; rows: Array<[string, string, string[]?]>; note?: string; table?: { align: string; head?: string[]; rows: string[][] } }
export interface SummaryView { cost: [string, string] | null; sections: SummarySection[] }
const LIMIT: Record<string, string> = {
  phase: 'Fase {name} vol', inverter: 'Omvormer {name} op max', own_solar: 'Eigen panelen {name} vol benut', max_output: "Maximale levering accu's",
  comfort_floor: 'Op comfort-ondergrens', comfort_ceiling: 'Op de bovengrens', comfort_target: 'Onder de doeltemperatuur', knee: 'Boven de knik',
};
const HEAT_LIMITS = ['comfort_floor', 'comfort_ceiling', 'comfort_target', 'knee'];
export function summaryView(summary: Explain['summary'], config: any): SummaryView | null {
  if (!summary?.length) return null;
  const name = (id: string) => config?.[id]?.name ?? (config?.consumers ?? []).find((c: any) => c.id === id || `${c.id}_power` === id)?.name ?? id;
  const WD = t('ui.weekdays', 'zo,ma,di,wo,do,vr,za').split(',');
  const at = (s: number) => `${WD[new Date(s * 1000).getDay()]} ${hhmm(s)}`;
  const kwh = (v: number) => eur(v, 'EUR/kWh');
  const kw = (n: number) => t('ui.summary.quarters', '{n} kw', { n });
  const money = (v: number) => `€ ${nl(Math.abs(v), 2)}`;
  const of = (code: string) => summary.filter((x) => x.code === code).map((x) => x.v);
  const sections: SummarySection[] = [];

  // what the plan costs or earns over its horizon
  const c = of('cost')[0];
  const cost: [string, string] | null = c ? [t(c.eur < 0 ? 'ui.summary.plan_revenue' : 'ui.summary.plan_cost', c.eur < 0 ? 'Plan {hours} uur levert op' : 'Plan {hours} uur kost', { hours: c.hours }), money(c.eur)] : null;

  // the batteries: both ways with their price, the spread against loss and wear, and the two largest windows per way
  const b = of('battery')[0];
  if (b) {
    const way = (w: string) => t(`ui.summary.${w}`, w === 'charge' ? 'Laden' : 'Ontladen');
    // per window why: its price after loss or wear against the value of a stored kWh, and the next best quarter
    const why = (w: any): string[] => [
      ...(w.value != null ? [t(`ui.summary.why_${w.way}`, w.way === 'charge' ? 'stroom {price}, met verlies {bound} ≤ {value} waarde in de accu' : 'stroom {price} − slijtage = {bound} ≥ {value} waarde in de accu', { price: money(w.price), bound: money(w.bound), value: money(w.value) })] : []),
      ...(w.alt_at != null ? [w.even ? t('ui.summary.alt_even', 'even goed alternatief: {at}', { at: at(w.alt_at) }) : t(`ui.summary.alt_next_${w.way}`, w.way === 'charge' ? 'volgend beste: {at}, {eur} duurder' : 'volgend beste: {at}, {eur} minder opbrengst', { at: at(w.alt_at), eur: kwh(w.alt_eur) })] : []),
    ];
    const windows = of('battery_window').map((w): [string, string, string[]] => [`${way(w.way)} ${at(w.start)}-${hhmm(w.end)}`, `${nl(w.kwh, 1)} kWh`, why(w)]);
    sections.push({ key: 'battery', title: t('ui.summary.sec_battery', "Accu's"), rows: [[way('charge'), `${nl(b.charge_kwh, 1)} kWh · ${kwh(b.charge_price)}`], [way('discharge'), `${nl(b.discharge_kwh, 1)} kWh · ${kwh(b.discharge_price)}`],
      [t('ui.summary.spread', 'Verschil'), kwh(b.discharge_price - b.charge_price), [t('ui.summary.battery_note', 'tegen {loss}% verlies en {wear} slijtage', { loss: Math.round(b.loss * 100), wear: kwh(b.wear) })]], ...windows] });
  }

  // per pack whether it runs full or empty, in one row
  const packs = new Map<string, string[]>();
  for (const code of ['battery_full', 'battery_empty']) for (const v of of(code)) {
    const row = packs.get(v.id) ?? [config?.[v.id]?.name ?? v.name ?? name(v.id), '-', '-'];
    row[code === 'battery_full' ? 1 : 2] = `${kw(v.quarters)} · ${money(v.max)}`;
    packs.set(v.id, row);
  }
  if (packs.size) sections.push({ key: 'packs', title: t('ui.summary.sec_packs', 'Vol of leeg'), rows: [], table: { align: 'lrr', head: [t('ui.summary.col_pack', 'Accu'), t('ui.summary.col_full', 'vol'), t('ui.summary.col_empty', 'leeg')], rows: [...packs.values()] },
    note: t('ui.summary.packs_note', 'kw = kwartieren; bedrag = wat een kWh meer zou opleveren') });

  // the limits that keep a cheaper plan out; those of a heating device go to its own section
  const heats = of('heating'), heatIds = heats.map((h) => h.id);
  const limits = of('limit');
  const limitRow = (v: any): [string, string] => [t(`ui.summary.limit_${v.limit}`, LIMIT[v.limit] ?? v.limit, { name: name(v.id) }), `${kw(v.quarters)} · ${eur(v.max, v.uom).replace('/kWh', '')}`];
  const rest = limits.filter((v) => !(heatIds.includes(v.id) && HEAT_LIMITS.includes(v.limit)));
  if (rest.length) sections.push({ key: 'limits', title: t('ui.summary.sec_limits', 'Grenzen'), rows: rest.map(limitRow) });

  // per heating device: the heat it buys and at which price, against the plan's average, and its own limits
  for (const h of heats) sections.push({ key: 'heating', title: t('ui.summary.sec_heating', 'Verwarming · {name}', { name: config?.[h.id]?.name ?? h.name ?? name(h.id) }),
    rows: [[t('ui.summary.heat', 'Stookt'), `${nl(h.kwh, 1)} kWh · ${kwh(h.price)}`], [t('ui.summary.avg', 'Gemiddelde prijs plan'), kwh(h.avg_price)], ...limits.filter((v) => v.id === h.id && HEAT_LIMITS.includes(v.limit)).map(limitRow)] });

  // per consumer outside the LP: its reason
  const cons = of('consumer');
  if (cons.length) sections.push({ key: 'consumers', title: t('ui.summary.sec_consumers', 'Verbruikers'), rows: cons.map((v) => [name(v.series), reasonText(v.reason)]) });
  return { cost, sections };
}

// what holds for the whole house in quarter i: the price of energy, a full phase, the delivery cap of the batteries
export function explainHouse(x: ExplainIndex | undefined, i: number): string[] {
  return (x?.e.binding ?? []).filter((b) => b.at === i && HOUSE.includes(b.code)).map((b) => t(`ui.explain.${b.code}`, BIND[b.code], { v: eur(b.value, b.uom), id: b.id }));
}
// a hass state as a finite number, null when it is missing or not a number
export const stateNum = (hass: any, id?: string): number | null => { const n = id && hass?.states?.[id] ? Number(hass.states[id].state) : NaN; return Number.isFinite(n) ? n : null; };
// one colour per solar group, in config order: the header hint and the solar table use the same
export const PANEL_COLORS = ['#f47a20', '#1fb89a', '#f5a623', '#3aa0c9'];

function consumersOf(plan: Plan) {
  return plan.consumers.map((c) => { const k = kindOf(c.type, c.name || c.id, c.kind); return { id: c.id, label: k.label, kind: k.kind, color: k.color, power: c.power }; });
}

export function chartData(plan: Plan, history?: HistoryDay[]): any {
  const s = plan.series;
  const N = plan.times.length;
  const bat = plan.battery;
  const charge = bat ? bat.charge : new Array(N).fill(0);
  const discharge = bat ? bat.discharge : new Array(N).fill(0);
  const soc = bat ? bat.soc : new Array(N).fill(0);
  const load = s['load'] ?? new Array(N).fill(0);
  const solar = s['solar'] ?? new Array(N).fill(0);
  const grid_buy = s['grid_buy'] ?? new Array(N).fill(0);
  const grid_sell = s['grid_sell'] ?? new Array(N).fill(0);
  const price_buy = s['price_buy'] ?? new Array(N).fill(0);
  const price_sell = s['price_sell'] ?? new Array(N).fill(0);
  const consumers = consumersOf(plan);

  // Savings vs "no optimization": buy net load at buy price, no battery arbitrage.
  let baseline = 0;
  for (let i = 0; i < N; i++) {
    const net = load[i] + consumers.reduce((a, c) => a + c.power[i], 0) - solar[i];
    baseline += (net >= 0 ? net * price_buy[i] : net * price_sell[i]) * Q;
  }
  const metCost = plan.kpis.net_cost_eur;
  const save = Math.max(0, baseline - metCost);

  // realised history per calendar day, straight from the recorder (get_history)
  const hist = history ?? [];
  const sav30: number[] = [], aut30: number[] = [], cum30: number[] = [], dayLbl: number[] = [];
  const solar30: number[] = [], accu30: number[] = [], net30: number[] = [], acc30: number[] = [];
  const cost30: number[] = [], savBat30: number[] = [], savSol30: number[] = [], miss30: number[] = [];
  let cum = 0;
  hist.forEach((h, k) => {
    // the savings are the cost log's: the battery's and the panels' together
    sav30.push(+(h.save_battery + h.save_solar).toFixed(2));
    cost30.push(h.cost);
    savBat30.push(h.save_battery);
    savSol30.push(h.save_solar);
    miss30.push(h.missing);
    cum += h.save_battery + h.save_solar;
    cum30.push(+cum.toFixed(2));
    aut30.push(h.autarky ?? 0);
    dayLbl.push(k + 1);
    solar30.push(h.solar);
    accu30.push(h.accu);
    net30.push(h.net);
    acc30.push(h.accuracy ?? 0);
  });

  const slotMs = 15 * 60 * 1000;
  const dayBase = plan.start;  // clock time of series slot 0
  const WD = t('ui.weekdays', 'zo,ma,di,wo,do,vr,za').split(',');
  const todayKey = new Date(dayBase).toDateString();

  // the forecast charts: the real 15-min solar series averaged into clock-hour buckets, with the
  // day starts (index + weekday label) so the axis and its dividers follow the real calendar.
  const hourStart = new Date(dayBase); hourStart.setMinutes(0, 0, 0);
  const hourBuckets = (hours: number, id = 'solar', digits = 2) => {
    const total = new Array(hours).fill(0), n = new Array(hours).fill(0);
    (s[id] ?? []).forEach((v: number, i: number) => {
      const b = Math.floor((dayBase + i * slotMs - hourStart.getTime()) / 3600000);
      if (b >= 0 && b < hours) { total[b] += v || 0; n[b] += 1; }
    });
    const cats: string[] = [], days: { at: number; label: string }[] = [];
    for (let b = 0; b < hours; b++) {
      const dt = new Date(hourStart.getTime() + b * 3600000);
      cats.push(String(dt.getHours()).padStart(2, '0') + ':00');
      if (b === 0 || dt.getHours() === 0) days.push({ at: b, label: dt.toDateString() === todayKey ? t('ui.app.today', 'vandaag') : WD[dt.getDay()] });
    }
    return { kw: total.map((t, b) => +(n[b] ? t / n[b] : 0).toFixed(digits)), cats, days };
  };
  // the buy price per clock hour: solid while it is the real price, dashed where the shape model takes over
  const known = (plan.priceKnown ?? 0) * 1000;
  const priceLines = (hours: number) => {
    const a: (number | null)[] = [], b: (number | null)[] = [];
    hourBuckets(hours, 'price_buy', 3).kw.forEach((v, h) => { const real = hourStart.getTime() + (h + 1) * 3600000 <= known; a.push(real ? v : null); b.push(real ? null : v); });
    const n = a.filter((v) => v !== null).length;
    if (n) b[n - 1] = a[n - 1];  // the dashed line starts where the solid one ends
    return { a, b, n };
  };
  const fc48 = hourBuckets(48);
  const fcSolar = fc48.kw, fcCats = fc48.cats, fcDays = fc48.days;
  const { a: fcPriceA, b: fcPriceB } = priceLines(48);

  const fc7 = hourBuckets(168);
  const fc7Solar = fc7.kw, fc7Cats = fc7.cats, fc7Days = fc7.days;
  const { a: fc7PriceA, b: fc7PriceB, n: fc7Known } = priceLines(168);

  const cij = {
    sav30, aut30, cum30, dayLbl, solar30, accu30, net30, acc30, cost30, savBat30, savSol30, miss30,
    comp: { save: nl(save, 2) },
  };

  // expected solar yield per calendar day (kWh) from the real 7-day forecast series (kW per 15-min slot)
  const perDay = new Map<string, { label: string; kwh: number }>();
  (s['solar'] ?? []).forEach((kw: number, i: number) => {
    const dt = new Date(dayBase + i * slotMs);
    const key = dt.toDateString();
    const cur = perDay.get(key) ?? { label: key === todayKey ? t('ui.consumers.today', 'Vandaag') : WD[dt.getDay()], kwh: 0 };
    cur.kwh += (kw || 0) * 0.25;
    perDay.set(key, cur);
  });
  const solarPerDay = [...perDay.values()].map((v) => ({ label: v.label, kwh: +v.kwh.toFixed(1) }));

  return {
    series: s,  // every plan series by id, for the rows that read their own (a battery's charge and discharge)
    explain: indexExplain(plan.explain),  // why the plan is as it is, for the tooltips of the chart and the rows
    N, NOW: plan.now, times: plan.times, start: plan.start, price_buy, price_sell, solar, load, consumers,
    charge, discharge, soc, grid_buy, grid_sell,
    cij, fcSolar, fcCats, fcDays, fcPriceA, fcPriceB, fc7Solar, fc7PriceA, fc7PriceB, fc7Known, fc7Cats, fc7Days, solarPerDay,
  };
}

// buying from the grid is red, exporting is green: the meter as a whole and every phase by its own sign
const gridColor = (w: number) => (w > 0 ? '#e8645a' : '#13967d');

export interface HeadStats { p1: string; p1Color: string; p1Dir: string; phases: { w: string; color: string }[]; power: string; powerColor: string; solar: string; panels: { name: string; w: string }[]; save: string; cost: string | null; costExpected: string | null; cons: string; }
export function headStats(d: any, hass?: any, config?: any): HeadStats {
  const i = d.NOW;
  const consNow = d.consumers.reduce((a: number, c: any) => a + c.power[i], 0);
  // Plan fallback (kW); in HA, override with live HA entities (W -> kW).
  let p1 = d.grid_buy[i] - d.grid_sell[i];
  let power = d.discharge[i] - d.charge[i];
  let cons = consNow;
  let phases: { w: string; color: string }[] = [];
  let panels: { name: string; w: string }[] = [];
  let solar = d.solar[i];
  let save = d.cij.comp.save;
  let cost: string | null = null;  // what the cost log booked since midnight; only in HA
  let costExpected: string | null = null;  // that plus the plan over the rest of today; only in HA
  const stateW = (id: string | undefined) => stateNum(hass, id);
  if (hass && config) {
    // the P1 meter, straight from the two sensors the distribution publishes: import minus export
    const dist = config.distribution ?? {};
    const imp = stateW(dist.grid_import), exp = stateW(dist.grid_export);
    if (imp != null || exp != null) p1 = ((imp ?? 0) - (exp ?? 0)) / 1000;
    // the meter per phase as the distribution computes it; shown only when all three are there
    const ph = [stateW(dist.grid_l1), stateW(dist.grid_l2), stateW(dist.grid_l3)];
    if (ph.every((v) => v != null)) phases = ph.map((v) => ({ w: nl(v as number, 0), color: gridColor(v as number) }));
    // the fleet, from the distribution's own power sensors
    const dis = stateW(dist.discharge_power), chg = stateW(dist.charge_power);
    if (dis != null || chg != null) power = ((dis ?? 0) - (chg ?? 0)) / 1000;
    // the consumers together, each from its own measured power entity
    const watts = (config.consumers ?? []).map((c: any) => measuredW(hass, c.power_entity)).filter((v: number) => Number.isFinite(v));
    if (watts.length) cons = watts.reduce((a: number, v: number) => a + v, 0) / 1000;
    // Total solar = sum of the solar groups' distinct power entities (shared inverter counts once).
    const ids = [...new Set((config.solar_panels ?? []).map((g: any) => g.power_entity).filter(Boolean))] as string[];
    if (ids.length) {
      let sum = 0, any = false;
      for (const id of ids) { const v = measuredW(hass, id); if (Number.isFinite(v)) { sum += v; any = true; } }
      if (any) solar = sum / 1000;
    }
    // every solar group with its own reading, for the hint on the solar tile
    panels = (config.solar_panels ?? []).map((g: any) => { const w = measuredW(hass, g.power_entity); return { name: g.name || g.id, w: nl(Number.isFinite(w) ? w : 0, 0) }; });
    // the saving comes from the backend: realised since midnight plus the plan's margin over the rest of today
    const booked = stateW(config.distribution?.savings_today);
    if (booked != null) save = nl(booked, 2);
    const spent = stateW(config.distribution?.cost_today);
    if (spent != null) cost = nl(spent, 2);
    const due = stateW(config.distribution?.cost_expected);
    if (due != null) costExpected = nl(due, 2);
  }
  return {
    p1: nl(p1 * 1000, 0),
    p1Color: gridColor(p1),
    p1Dir: p1 > 0 ? t('ui.app.import', 'import') : t('ui.app.export', 'export'),
    phases,
    power: (power > 0 ? '+' : '') + nl(power * 1000, 0),
    powerColor: '#13967d',
    solar: nl(solar * 1000, 0),
    panels,
    save,
    cost,
    costExpected,
    cons: nl(cons * 1000, 0),
  };
}

const ACT_META: Record<string, { l: string; c: string }> = { start: { l: 'Start', c: '#13967d' }, pause: { l: 'Pauze', c: '#f5a623' }, stop: { l: 'Stop', c: '#e8645a' }, skip: { l: 'Skip', c: '#3aa0c9' }, arm_off: { l: 'Niet armen', c: '#f5a623' }, arm_on: { l: 'Weer beheren', c: '#f5a623' } };

// One control card per configured consumer (merging plan runtime where the consumer has a
// power series; inactive otherwise), so every consumer gets a tile even if not scheduled.
const STATE_NL: Record<string, [string, string]> = {
  running: ['Draait', '#13967d'], armed: ['Wacht', '#f5a623'], planned: ['Gepland', '#3aa0c9'],
  ready: ['Klaar', '#13967d'], aborted: ['Gestopt', '#e8645a'], none: ['Uit', 'var(--zm-text-dim)'],
  unmanaged: ['Niet beheerd', '#f5a623'],
};

// Reads the measured power straight from the consumer's own HA entity; kW sensors are scaled to W.
export function measuredW(hass: any, eid?: string): number {
  const st = eid ? hass?.states?.[eid] : null;
  const v = st ? Number(st.state) : NaN;
  if (!Number.isFinite(v)) return NaN;
  return String(st.attributes?.unit_of_measurement ?? '').toLowerCase() === 'kw' ? v * 1000 : v;
}

export function consumerCards(d: any, consumers?: any[], hass?: any, actions?: Record<string, any[]>, tiles?: Record<string, string[]>) {
  const i = d.NOW;
  const byId = new Map<string, any>(d.consumers.map((c: any) => [c.id, c]));
  const list = consumers ?? d.consumers.map((c: any) => ({ id: c.id, type: c.kind }));
  // the slots of the day shown only: today for the live plan, that day for a past one; the live window also holds the last three hours and tomorrow
  const today = new Date(d.NOW >= 0 ? Date.now() : d.start).toDateString();
  const isToday = Array.from({ length: d.N }, (_, j) => new Date(d.start + j * Q * 3600000).toDateString() === today);
  return list.map((cfg: any) => {
    const k = kindOf(cfg.type, cfg.name || cfg.id, cfg.kind);
    const planC = byId.get(cfg.id);
    const power: number[] = planC ? planC.power : new Array(d.N).fill(0);
    const eToday = sum(power.filter((_, j) => isToday[j])) * Q;
    let nextIdx = -1; for (let j = i + 1; j < d.N; j++) { if (power[j] > 0.02) { nextIdx = j; break; } }
    const state = String(hass?.states?.[cfg.state]?.state ?? 'none');
    const [fallback, color] = STATE_NL[state] ?? STATE_NL.none;
    const label = t(`ui.state.${STATE_NL[state] ? state : 'none'}`, fallback);
    const next = nextIdx >= 0 ? d.times[nextIdx] : '';
    const watts = measuredW(hass, cfg.power_entity);
    return {
      id: cfg.id, label: k.label, color: k.color, iconColor: k.color,
      sub: k.name,
      powerW: Number.isFinite(watts) ? watts.toFixed(0) : '-',
      statusLabel: (state === 'armed' || state === 'planned') && next ? t('ui.consumers.until', '{state} tot {time}', { state: label, time: next }) : label,
      statusColor: color,
      energyToday: nl(eToday, 1), nextLabel: next || '-', hasNext: !!next,
      // the entity fields its type shows on the row, read live from HA; an unlinked field shows '-'
      entityTiles: (tiles?.[cfg.id] ?? []).map((fid) => {
        const st = cfg[fid] ? hass?.states?.[cfg[fid]] : null;
        const v = st ? Number(st.state) : NaN;
        return { k: t(`field.${fid}.name`, fid), v: Number.isFinite(v) ? nl(v, 1) : (st?.state ?? '-'), u: st?.attributes?.unit_of_measurement ? ' ' + st.attributes.unit_of_measurement : '' };
      }),
      actions: (actions?.[cfg.id] ?? []).map((a: any) => {
        const on = !a.when?.length || a.when.includes(state);   // dimmed, not hidden: every row keeps the same strip
        const c = ACT_META[a.id]?.c ?? '#3aa0c9';
        return { id: a.id, label: a.label, icon: a.icon, enabled: on, fg: c, bg: 'color-mix(in srgb, ' + c + ' 12%, transparent)', bd: 'transparent' };
      }),
    };
  });
}
