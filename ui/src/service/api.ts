import type { Schema, PlanSeries, SaveResult, HistoryDay, RowAction, Explain, LogLine, DeviceCounts } from '../types.js';

// Thin client for the UI <-> backend contract. Standalone (tools/ui_server.py) uses HTTP
// POST /api/<cmd>; inside HA the panel installs a websocket transport (same payloads).

type WsSend = (type: string, payload?: Record<string, unknown>) => Promise<any>;
let wsSend: WsSend | null = null;

// Called by the HA panel entry with hass.connection.sendMessagePromise.
export function setWsTransport(fn: WsSend): void {
  wsSend = fn;
}

type WsSubscribe = (onEvent: (event: any) => void, message: Record<string, unknown>, resubscribe?: boolean) => Promise<() => void>;
let wsSubscribe: WsSubscribe | null = null;
// Called by the HA panel entry with hass.connection.subscribeMessage (push). Null in standalone/HTTP mode.
export function setWsSubscribe(fn: WsSubscribe): void {
  wsSubscribe = fn;
}

async function post<T>(endpoint: string, body?: unknown): Promise<T> {
  const res = await fetch(`/api/${endpoint}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body ?? {}),
  });
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const j = await res.json();
      if (j && j.error) detail = String(j.error);
    } catch { /* non-JSON error body */ }
    throw new Error(`${endpoint}: ${detail}`);
  }
  return res.json() as Promise<T>;
}

async function call<T>(endpoint: string, payload?: Record<string, unknown>): Promise<T> {
  if (wsSend) return wsSend(`zenmaster/${endpoint}`, payload) as Promise<T>;
  return post<T>(endpoint, payload);
}

export type SchemaAction = 'add' | 'edit' | 'delete';

// get_schema now returns the field definitions AND the current values, both from the live
// coordinator (no config-file read). get_config is gone.
export interface SchemaBundle {
  schema: Schema;
  config: any;
  actions?: Record<string, RowAction[]>;  // the row buttons each consumer offers, in backend order
  tiles?: Record<string, string[]>;  // the entity fields each consumer shows as tiles on its row
  add?: any[];  // the tiles of the add dialog: consumer types, drivers and the solar group, each with its form
  version?: string;  // the integration's manifest version, shown on the Controls card
}

// a full plan as get_plan and play send it
export type PlanReply = { slot: number | null; series: PlanSeries[]; explain?: Explain };

export const api = {
  getSchema: () => call<SchemaBundle>('get_schema'),
  getPlan: () => call<PlanReply>('get_plan'),
  // a scenario on copies of the installation: values per id and attribute, series from index 12 on; nothing is applied
  play: (values: Record<string, Record<string, unknown>>, series: Record<string, number[]>) => call<PlanReply>('play', { values, series }),
  getHistory: () => call<{ days: HistoryDay[] }>('get_history'),
  getDay: (day: string) => call<PlanSeries[]>('get_day', { day }),
  // the log lines of the integration numbered after this one, and the counts per device
  getLog: (after: number) => call<{ lines: LogLine[]; devices: DeviceCounts[] }>('get_log', { after }),
  // The settings tab (distribution, price, zendure): one singleton edit at a time.
  saveSchema: (action: SchemaAction, section: string, payload?: Record<string, unknown>) =>
    call<SaveResult>('save_schema', { action, section, payload }),
  // Consumers, solar panels and devices are HA config subentries: the title is the name, the patch holds the fields.
  addSubentry: (subentryType: string, title: string, data?: Record<string, unknown>) =>
    call<SaveResult & { subentry_id?: string }>('subentry_add', { subentry_type: subentryType, title, data }),
  updateSubentry: (subentryId: string, patch: Record<string, unknown>) =>
    call<SaveResult>('subentry_update', { subentry_id: subentryId, patch }),
  deleteSubentry: (subentryId: string) => call<SaveResult>('subentry_delete', { subentry_id: subentryId }),
  // the action buttons on a consumer row: start, stop, skip, arm_off, arm_on
  consumerAction: (consumer: string, action: string) => call<SaveResult>('consumer_action', { consumer, action }),
  // a button field in the schema: its selector names the command, the answer may patch the card
  command: (cmd: string, payload?: Record<string, unknown>) => call<{ ok: boolean; patch?: Record<string, unknown> }>(cmd, payload),
  // push: subscribe to "plan updated" events; returns an unsubscribe fn, or null in standalone mode.
  subscribePlan: (onEvent: () => void): Promise<() => void> | null =>
    wsSubscribe ? wsSubscribe(onEvent, { type: 'zenmaster/subscribe_plan' }) : null,
  // pairs a device over Home Assistant's Bluetooth; each step comes in as an event, and a lost connection never starts it again
  provision: (payload: { sn: string; ssid: string; password: string }, onStep: (event: { step: string; value: number }) => void): Promise<unknown> =>
    wsSubscribe ? wsSubscribe(onStep, { type: 'zenmaster/zendure_provision', ...payload }, false) : call('zendure_provision', payload),
};
