export type TabId = 'dashboard' | 'devices' | 'solar' | 'cijfers' | 'settings' | 'diagnostics';
// a log line of the integration: its number, time in seconds, level, the part that logged it and the text
export interface LogLine { n: number; t: number; level: string; name: string; msg: string }
// what a device was sent in the last 24 hours, per route, and the last thing that went wrong
export interface DeviceCounts { name: string; connection: string; error: string; zensdk?: number; rejected?: number; failed?: number; mqtt?: number; ble?: number }
export type Theme = 'light' | 'dark';

// One SolverData series from /api/get_plan.
export interface PlanSeries {
  id: string;
  uom: string;
  source: string;
  known?: number | null;  // epoch seconds where the real values end; later ones are a forecast
  values: number[];
}

// One HA selector spec, e.g. { text: {} }, { number: { min: 0 } }, { select: { options: [...] } }.
export interface Selector {
  text?: { type?: string };
  number?: { min?: number; max?: number; step?: number; mode?: string; unit_of_measurement?: string };
  boolean?: Record<string, never>;
  entity?: Record<string, unknown>;
  device?: Record<string, unknown>;
  select?: { mode?: string; options: Array<{ value: string; label: string }> };
  button?: { label: string; command: string; icon?: string };
}

// One ConfigField descriptor from zenmaster/get_schema (dataclasses.asdict of ConfigField, minus cast).
export interface Field {
  id: string;
  selector: Selector;
  is_key: boolean;
  required: boolean;
  readonly: boolean;
  expert: boolean;
  hidden?: boolean;
  transient?: boolean;
  visible_when: Record<string, unknown> | null;
  section_key?: string | null;
  entry?: string;  // set by the UI when a card carries a field of another entry; it reads and saves there
}

// One entry of a consumer's ACTIONS list: a row button, enabled while the live status is in `when`.
export interface RowAction {
  id: string;
  label: string;
  icon: string;
  when: string[];
}

export type Schema = Record<string, Field[]>;

export interface SaveResult {
  ok: boolean;
  errors?: string[];
}

export interface Kpis {
  net_cost_eur: number;
}

export interface HistoryDay {
  day: string;
  solar: number;
  accu: number;
  net: number;
  export: number;
  load: number;  // kWh the house used, from the energy balance
  plan: { load: number; solar: number; import: number; export: number; cost: number } | null;  // what the plan at midnight expected of that day
  autarky: number | null;
  cost: number;  // € the grid cost that day, from the cost log
  save_battery: number;  // € the battery saved
  save_solar: number;  // € the solar panels saved
  missing: number;  // quarters of that day without a measurement
  accuracy: number | null;
}

export interface ConsumerSeries {
  id: string;  // the subentry id
  name?: string;  // the subentry title, what the user sees
  type: string;
  kind?: string;
  power: number[];
}

export interface BatterySeries {
  id: string;
  charge: number[];
  discharge: number[];
  soc: number[];
}

// why the plan is as it is (get_plan explain), sliced to a window like the series: at is the index in it
export interface Explain {
  binding: Array<{ at: number; code: string; id: string; uom: string; value: number }>;
  reduced: Record<string, number[]>;
  reasons: Record<string, Array<{ at: number; code: string; v: Record<string, number | string> }>>;
  summary?: Array<{ code: string; v: Record<string, any> }>;  // the plan as a whole, one entry per part
}

// the global knobs of the play mode: the batteries on or off, the round trip in percent (null: no change), every price shifted by cents
export interface PlayKnobs { batteries: boolean; rte: number | null; cents: number; strategy: string | null; weight: number | null }
// a plan's totals from now on: its amount and the kWh per flow
export interface PlayTotals { eur: number | null; grid_buy: number; grid_sell: number; bat_charge: number; bat_discharge: number }

export interface Plan {
  times: string[];
  start: number;  // epoch ms of times[0]
  now: number;
  series: Record<string, number[]>;
  kpis: Kpis;
  consumers: ConsumerSeries[];
  battery: BatterySeries | null;
  priceKnown?: number;  // epoch seconds where the real prices end
  explain?: Explain;
}
