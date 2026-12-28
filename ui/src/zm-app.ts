import { LitElement, html, svg, css, nothing, PropertyValues } from 'lit';
import { state, property } from 'lit/decorators.js';
import type { Plan, Schema, TabId, Theme, HistoryDay, PlayKnobs, PlayTotals, Explain } from './types.js';
import { tokens } from './tokens.js';
import { compact, foldTall, foldWide, handheld, phone } from './layout.js';
import { api, type PlanReply } from './service/api.js';
import { loadTranslations, t } from './service/i18n.js';
import { STATIC_URL } from './service/ha.js';
import { sliceLive, refetchLive, liveFrom } from './service/loader.js';
import { PANEL_COLORS, chartData, headStats, nl, summaryView, type HeadStats } from './derive.js';
import { byKind, fleetDevices } from './service/drivers.js';
import './components/zm-overview.js';
import './components/zm-cijfers.js';
import './components/zm-log.js';
import './components/zm-forecast.js';
import './components/zm-settings.js';

const TAB_LABEL: Record<TabId, string> = { dashboard: 'Planning', devices: 'Apparaten', solar: 'Solar', cijfers: 'History', settings: 'Settings', diagnostics: 'Diagnose' };

// the scenario amount of a play plan: the grid cost over the horizon minus what the batteries hold more at the end than at the start
const amount = (summary: Explain['summary']): number | null => { const c = summary?.find((x) => x.code === 'cost')?.v; return c ? c.eur - (c.stock ?? 0) : null; };
// a plan's totals from now on: its amount, and per flow the kWh, index 12 being now and a value kW over a quarter
const kwh = (r: PlanReply, id: string): number => (r.series.find((s) => s.id === id)?.values ?? []).slice(12).reduce((a, v) => a + v, 0) * 0.25;
const totals = (r: PlanReply): PlayTotals => ({ eur: amount(r.explain?.summary), grid_buy: kwh(r, 'grid_buy'), grid_sell: kwh(r, 'grid_sell'), bat_charge: kwh(r, 'bat_charge'), bat_discharge: kwh(r, 'bat_discharge') });

export class ZmApp extends LitElement {
  @property({ type: Boolean }) embedded = false;  // inside the HA panel: hide our own logo (HA titles it)
  @property({ attribute: false }) theme: Theme | null = null;  // driven by HA in the panel; null = standalone toggle
  @property({ attribute: false }) hass: any = null;  // HA object in the panel; lets device telemetry read hass.states
  private _i18n = false;  // the translation dictionary is fetched once
  @state() private _tab: TabId = (localStorage.getItem('zm-tab') as TabId) ?? 'dashboard';
  @state() private _theme: Theme = 'light';
  @state() private _plan: Plan | null = null;
  @state() private _history: HistoryDay[] = [];
  @state() private _config: any = null;
  @state() private _schema: Schema | null = null;
  @state() private _actions: Record<string, any[]> = {};
  @state() private _tiles: Record<string, string[]> = {};
  @state() private _version = '';
  @state() private _add: any[] = [];  // the tiles of the add dialog
  @state() private _status: 'loading' | 'ok' | 'error' = 'loading';
  @state() private _error = '';
  @state() private _optimizing = true;
  @state() private _play = false;  // the scenario mode of the planning
  @state() private _knobs: PlayKnobs = { batteries: true, rte: null, cents: 0, strategy: null, weight: null };
  @state() private _playPlan: Plan | null = null;  // the scenario, sliced like the live plan once a run has filled its cache
  @state() private _scenTot: PlayTotals | null = null;  // the totals of the scenario run
  @state() private _nowTot: PlayTotals | null = null;  // the totals of the reference run without knobs
  @state() private _playErr = '';
  @property({ type: Boolean }) narrow = false;  // HA hides its sidebar: a phone needs a button to open it
  @state() private _pop = '';  // the header tile whose popup a tap opened, on a small screen
  private _d: any = null;
  private _p: any = null;  // the chart data of the scenario
  private _playQueue: Promise<void> = Promise.resolve();  // the play runs, one after the other
  private _unsubPlan: (() => void) | null = null;

  connectedCallback(): void {
    super.connectedCallback();
    const t = document.documentElement.getAttribute('data-zm-theme');
    this._theme = t === 'dark' ? 'dark' : 'light';
    void this._load();
    void this._subscribe();
    // HA closes the websocket 5 minutes after the tab hides; reload on every reconnect and on tab return
    this.hass?.connection?.addEventListener?.('ready', this._onReconnect);
    document.addEventListener('visibilitychange', this._onVisible);
    document.addEventListener('pointerdown', this._onOutside);
  }

  disconnectedCallback(): void {
    super.disconnectedCallback();
    this._unsubPlan?.();
    this._unsubPlan = null;
    this.hass?.connection?.removeEventListener?.('ready', this._onReconnect);
    document.removeEventListener('visibilitychange', this._onVisible);
    document.removeEventListener('pointerdown', this._onOutside);
  }

  private async _loadHistory(): Promise<void> {
    try {
      this._history = (await api.getHistory()).days ?? [];
    } catch { /* history is optional: the trend simply stays empty */ }
  }

  private _onReconnect = () => {
    void this._load();
    if (!this._unsubPlan) void this._subscribe();  // the plan subscription died with the old socket
  };

  private _onVisible = () => {
    if (!document.hidden) void this._load();
  };

  // a tap beside an open popup closes it; one on its own tile is left to the tile
  private _onOutside = (e: Event) => {
    if (this._pop && !e.composedPath().some((n) => (n as Element).classList?.contains('zt'))) this._pop = '';
  };
  // a tap inside the popup itself leaves it open
  private _tap = (id: string) => (e: Event) => { if (!(e.target as Element).closest('.zpop')) this._pop = this._pop === id ? '' : id; };

  // a dynamic price provider turns the solver on; without one the planning is hidden and the fleet, the solar groups and the settings stay
  private get _solver(): boolean { return (this._config?.price?.provider ?? 'none') !== 'none'; }
  private _tabIds(): TabId[] {
    const tabs: TabId[] = this._solver ? ['dashboard', 'devices', 'solar', 'cijfers', 'settings'] : ['devices', 'solar', 'settings'];
    // the diagnostics tab is a setting on the ZenMaster card
    return this._config?.distribution?.diagnostics ? [...tabs, 'diagnostics'] : tabs;
  }

  private _window(tab: TabId): [number, number] {
    return tab === 'solar' ? [12, 99999] : [0, 108];   // devices: 3 h of history + 24 h; solar carries the forecast: now -> 7 d
  }

  private _reslice(): void {
    if (!this._config) return;
    const [a, b] = this._window(this._tab);
    this._plan = sliceLive(a, b, this._config);
    // the scenario on the same window, once a run has filled its cache
    if (this._playPlan) this._playPlan = sliceLive(a, b, this._config, 'play');
  }

  // the knobs as the command's values and series: no packs, another round trip, every price shifted
  private _playArgs(): [Record<string, Record<string, unknown>>, Record<string, number[]>] {
    const k = this._knobs, values: Record<string, Record<string, unknown>> = {}, series: Record<string, number[]> = {};
    if (!k.batteries) for (const id in fleetDevices(this._config)) values[id] = { kwh: 0 };
    if (k.rte != null) values.solver = { ac_in: k.rte / 100 };
    if (k.cents) for (const id of ['price_buy', 'price_sell']) series[id] = liveFrom(id).map((v) => v + k.cents / 100);
    if (k.strategy) values.distribution = { strategy: k.strategy, ...(k.weight != null ? { grid_weight: k.weight } : {}) };
    return [values, series];
  }

  // with play on, the reference run without knobs (when ref) and the scenario run, queued behind the runs before; a failure shows and keeps the last result
  private _playRun(ref: boolean): void {
    this._playQueue = this._playQueue.then(async () => {
      if (!this._play) return;
      this._playErr = '';
      try {
        if (ref) this._nowTot = totals(await api.play({}, {}));
        await refetchLive('play', async () => { const r = await api.play(...this._playArgs()); this._scenTot = totals(r); return r; });
        this._playPlan = sliceLive(...this._window(this._tab), this._config, 'play');
      } catch (e: any) { this._playErr = e?.message ?? String(e); }
    });
  }

  private async _subscribe(): Promise<void> {
    try {
      const p = api.subscribePlan(() => { void this._onPush(); });
      if (p) this._unsubPlan = await p;
    } catch { /* no plan events without a solver */ }
  }

  // the schema, the config and the plan; the plan is optional: without a solver the tabs that need it stay empty, the rest renders on the config alone
  private async _fetch(): Promise<void> {
    const bundle = await api.getSchema();
    this._schema = bundle.schema;
    this._config = bundle.config;
    this._actions = bundle.actions ?? {};
    this._tiles = bundle.tiles ?? {};
    this._add = bundle.add ?? [];
    this._version = bundle.version ?? '';
    try { await refetchLive(); this._reslice(); } catch { /* no plan */ }
    // a new live plan: the reference and the scenario again
    this._playRun(true);
  }

  private async _onPush(): Promise<void> {
    // the push also follows a config change made in HA's own dialogs, so the schema and config come along
    try { await this._fetch(); } catch { /* keep the last config and plan */ }
  }

  willUpdate(changed: PropertyValues) {
    if (changed.has('hass') && this.hass && !this._i18n) {  // field names and descriptions come from the integration's translations
      this._i18n = true;
      void loadTranslations(this.hass).then(() => this.requestUpdate());
    }
    if (changed.has('theme') && this.theme) this._theme = this.theme;  // follow HA's dark mode
    if (changed.has('_config') && this._config && !this._tabIds().includes(this._tab)) this._tab = 'devices';  // a hidden tab falls back to the devices
    if (changed.has('_tab')) this._reslice();  // re-slice the cached full plan for this tab's window
    if (changed.has('_plan') || changed.has('_tab') || changed.has('_history')) this._d = this._plan ? chartData(this._plan, this._history) : null;
    if (changed.has('_playPlan') || changed.has('_tab')) this._p = this._playPlan ? chartData(this._playPlan) : null;
  }

  private async _load() {
    if (!this._config) this._status = 'loading';  // only the first load blanks the tab; a reload keeps the open popups and drafts
    this._error = '';
    try {
      await this._fetch();
      void this._loadHistory();  // the 30 days change once a day: on load, save, tab return and reconnect, not per tab click or plan push
      this._status = 'ok';
    } catch (e: any) {
      this._error = e?.message ?? String(e);
      this._status = 'error';
    }
  }

  private _toggleTheme() {
    this._theme = this._theme === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-zm-theme', this._theme);
  }

  static styles = [
    tokens,
    css`
      :host { display: block; min-height: 100vh; }
      .wrap { padding: 0 32px 80px; }
      header.top { display: flex; align-items: center; gap: 20px; padding: 0 0 14px; flex-wrap: nowrap; }
      .logo { flex: none; display: inline-flex; align-items: center; gap: 8px; }
      .logo img { height: 80px; width: 80px; display: block; }
      .logo .wordmark { display: flex; flex-direction: column; font-family: var(--zm-font-display); font-weight: 700; font-size: 24px; line-height: 1; letter-spacing: 0.01em; text-transform: uppercase; white-space: nowrap; }
      .opt { display: flex; align-items: center; justify-content: center; width: 44px; height: 44px; border-radius: 50%; cursor: pointer; transition: background .3s, box-shadow .3s, color .3s, border-color .3s; }
      .opts { display: flex; align-items: center; gap: 10px; margin-left: 6px; }
      .menu { display: none; }
      /* the live figures next to the logo, one tile each with its own colour (--c) and tint (--t) */
      /* the tiles keep their own width; only when even that does not fit they wrap, right-aligned */
      .kpis { margin-left: auto; display: flex; align-items: center; justify-content: flex-end; gap: 10px; flex-wrap: wrap; min-width: 0; }
      .kpi { flex: none; position: relative; display: flex; flex-direction: column; justify-content: center; gap: 5px; min-width: 104px; height: 62px; padding: 9px 12px 11px 9px; border-radius: 18px; background: linear-gradient(155deg, var(--zm-card) 45%, var(--t)); border: 1px solid var(--zm-border); box-shadow: var(--zm-shadow-sm); overflow: hidden; }
      .kpi::after { content: ''; position: absolute; left: 0; top: 12px; bottom: 12px; width: 3px; border-radius: 0 3px 3px 0; background: var(--c); opacity: 0.85; }
      .kpi.wide { flex-direction: row; align-items: flex-start; gap: 14px; padding-top: 12px; }  /* the label line level with the top of the stripe */
      .kpi .col { display: flex; flex-direction: column; gap: 8px; }
      .kpi .h { display: flex; align-items: center; gap: 7px; min-height: 16px; font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 800; color: var(--zm-text-dim); }
      .kpi .i { flex: none; width: 16px; height: 16px; border-radius: 6px; display: flex; align-items: center; justify-content: center; background: var(--t); color: var(--c); }
      .kpi .v { font-family: var(--zm-font-display); font-weight: 600; font-size: var(--zm-fs-l); line-height: 1; letter-spacing: -0.01em; color: var(--c); }
      .kpi .v small { font-size: var(--zm-fs-s); font-weight: 500; color: var(--zm-text-dim); }
      .kpi .v.n { min-width: 7.5ch; font-variant-numeric: tabular-nums; }  /* a sign and five digits plus the unit, so the tile keeps its width */
      .kpi .ph div { min-width: calc(20px + 5ch); font-variant-numeric: tabular-nums; }  /* a phase: its label, a sign and four digits */
      .kpi .ph { display: flex; flex-direction: column; gap: 1px; font-family: var(--zm-font-display); font-weight: 600; font-size: var(--zm-fs-s); line-height: 1.1; color: var(--c); }
      .kpi .ph span { display: inline-block; width: 20px; font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 800; color: var(--zm-text-dim); }
      .zt { position: relative; display: flex; }
      .zpop { display: none; position: absolute; top: calc(100% + 8px); left: 50%; transform: translateX(-50%); z-index: 20; width: 210px; background: var(--zm-card); border: 1px solid var(--zm-border); border-radius: 14px; box-shadow: var(--zm-shadow); padding: 10px 12px; }
      .zt:hover .zpop, .zt:focus-within .zpop { display: block; }
      .zpop .zh { font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--zm-text-dim); margin-bottom: 6px; }
      .zpop .zr { display: flex; align-items: center; gap: 8px; margin-top: 5px; font-family: var(--zm-font-display); font-size: var(--zm-fs-m); color: var(--zm-text); }
      .zpop .zr i { flex: none; width: 4px; height: 16px; border-radius: 2px; }
      .zpop .zr span { flex: 1 1 auto; font-weight: 500; }
      .zpop .zr b { font-weight: 600; }
      .zpop .zr small { font-size: var(--zm-fs-s); color: var(--zm-text-dim); }
      /* the summary of the plan on the saving tile: wider, kept inside the window on the right */
      .zpop.sum { width: 760px; max-width: calc(100vw - 32px); left: auto; right: 0; transform: none; padding: 12px 14px; font-family: var(--zm-font-body); font-size: var(--zm-fs-s); color: var(--zm-text); }
      .sum .big { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
      .sum .big div { background: var(--zm-card-2); border-radius: 10px; padding: 7px 10px; }
      .sum .big small { display: block; color: var(--zm-text-dim); }
      .sum .big b { font-family: var(--zm-font-display); font-size: var(--zm-fs-l); font-weight: 600; color: #1fb89a; }
      .sum .sh { display: flex; align-items: center; gap: 6px; margin-top: 12px; padding-top: 9px; border-top: 1px solid var(--zm-border); font-family: var(--zm-font-display); font-size: var(--zm-fs-m); font-weight: 600; }
      .sum .sh svg { flex: none; color: #1fb89a; }
      .sum .sr { display: flex; justify-content: space-between; gap: 12px; padding: 2px 0; }
      .sum .sr span { color: var(--zm-text-dim); }
      .sum .sr b { font-weight: 600; white-space: nowrap; }
      .sum .sn { padding: 2px 0; font-size: 11px; color: var(--zm-text-faint); }
      .sum .sn.obj { margin: -2px 0 8px; }
      .sum table { width: 100%; border-collapse: collapse; margin-top: 4px; }
      .sum td { padding: 2px 0; }
      .sum td.l0 { color: var(--zm-text-dim); }
      .sum td.r { text-align: right; white-space: nowrap; }
      .sum tr.hd td { color: var(--zm-text-faint); font-size: 11px; }
      /* the sections in two columns the browser balances, a section never split; one column on a narrow screen */
      .sum .cols { columns: 2; column-gap: 22px; }
      .sum .sec { break-inside: avoid; }
      @media (max-width: 820px) { .sum .cols { columns: 1; } }
      /* the tabstrip is the top of the card the tab's content sits in */
      /* the tabstrip low: little padding, text and icons a size down */
      .tabs { display: flex; gap: 5px; padding: 5px; background: linear-gradient(180deg, var(--zm-card-2), var(--zm-tabbar)); border: 1px solid var(--zm-border); border-radius: 20px 20px 0 0; }
      .tab { flex: 1 1 0; min-width: 0; display: flex; align-items: center; justify-content: center; gap: 8px; padding: 5px 10px; border: none; border-radius: 12px; background: transparent; cursor: pointer; font-family: var(--zm-font-display); font-weight: 500; font-size: var(--zm-fs-m); letter-spacing: 0.01em; color: var(--zm-text-dim); transition: background .15s, color .15s, box-shadow .15s; }
      .tab svg { width: 17px; height: 17px; flex: none; opacity: 0.8; }
      .tab:hover { color: var(--zm-text); background: var(--zm-card); box-shadow: 0 1px 3px rgba(70,52,24,0.08); }
      .tab[aria-selected='true'] { color: #fff; background: linear-gradient(145deg, #2cc7a8, #13967d); box-shadow: 0 4px 14px rgba(31,184,154,0.35), inset 0 1px 0 rgba(255,255,255,0.25); }
      .tab[aria-selected='true'] svg { opacity: 1; }
      .tabbody { background: var(--zm-card); border: 1px solid var(--zm-border); border-top: none; border-radius: 0 0 20px 20px; box-shadow: var(--zm-shadow); padding: 18px; }
      .status { font-family: var(--zm-font-body); font-size: var(--zm-fs-m); color: var(--zm-text-dim); padding: 6px 0; }
      .err { margin: 16px 0; padding: 12px 16px; border-radius: 12px; background: rgba(232,100,90,0.1); border: 1px solid rgba(232,100,90,0.35); color: #e8645a; font-family: var(--zm-font-body); font-size: var(--zm-fs-m); }
      @keyframes zm-optpulse {
        0%,100% { box-shadow: 0 0 0 4px color-mix(in srgb, var(--zm-primary) 18%, transparent), 0 6px 18px color-mix(in srgb, var(--zm-primary) 42%, transparent); }
        50% { box-shadow: 0 0 0 7px color-mix(in srgb, var(--zm-primary) 9%, transparent), 0 6px 22px color-mix(in srgb, var(--zm-primary) 55%, transparent); }
      }
      @media (max-width: 760px) {
        .wrap { padding: 0 14px 90px; }
        header.top { padding: 0 0 2px; gap: 10px; justify-content: space-between; flex-wrap: wrap; }
        .logo img { height: 36px; width: 36px; }
        .logo .wordmark { display: none; }
        .tabs { position: fixed; left: 0; right: 0; bottom: 0; z-index: 60; gap: 0; border-radius: 18px 18px 0 0; border-width: 1px 0 0 0; padding: 7px 2px; padding-bottom: calc(7px + env(safe-area-inset-bottom)); box-shadow: 0 -4px 22px rgba(0,0,0,0.1); }
        .tab { flex-direction: column; gap: 3px; padding: 8px 6px; font-size: var(--zm-fs-s); }
        .tab[aria-selected='true'] { background: transparent; color: var(--zm-primary); box-shadow: none; }
        .tab svg { width: 27px; height: 27px; }
        .tabbody { border-top: 1px solid var(--zm-border); border-radius: 20px; padding: 12px; }
        .kpis { margin-left: 0; flex-wrap: wrap; }
        /* the optimize button on the logo's line, right, as large as the logo; the tiles on a line of their own below */
        .opts { order: 1; margin-left: auto; }
        .opt { width: 36px; height: 36px; }
        .kpis { order: 2; flex-basis: 100%; }
      }
      /* the tiles fill the width in as few lines as they fit, and a tap opens a tile's popup over the full width */
      @media ${handheld} {
        .kpis { justify-content: stretch; gap: 8px; }
        .kpi, .zt { flex: 1 1 auto; }
        .kpi { min-width: 0; height: 52px; padding: 7px 10px 8px 11px; border-radius: 14px; }
        .kpi.wide { gap: 10px; padding-top: 7px; justify-content: space-between; }
        .kpi .col { gap: 5px; }
        .kpi .h { gap: 5px; white-space: nowrap; }
        .kpi .v.n { min-width: 0; }
        .zt .zpop { display: none; position: fixed; left: 12px; right: 12px; top: auto; bottom: calc(84px + env(safe-area-inset-bottom)); transform: none; width: auto; max-width: none; max-height: 62vh; overflow-y: auto; z-index: 70; }
        .zt.open .zpop { display: block; }
        .sum .sr b { white-space: normal; text-align: right; }
        .zt:not(.open) .zpop { display: none; }
        .menu { display: flex; align-items: center; justify-content: center; flex: none; width: 40px; height: 40px; margin-right: -6px; padding: 0; border: none; background: none; color: var(--zm-text-dim); cursor: pointer; }
      }
      @media ${phone} {
        .wrap { padding: 0 10px calc(90px + env(safe-area-inset-bottom)); }
        header.top { padding: 4px 0 10px; }
        .tab { padding: 6px 1px; font-size: 10px; letter-spacing: -0.01em; min-height: 48px; }
        .tab svg { width: 24px; height: 24px; }
        .tab span { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .tabbody { padding: 10px; border-radius: 18px; }
        .opt { width: 40px; height: 40px; }
      }
      /* a phone on its side: the header on one line, the tabs where they are, higher to the touch */
      @media ${compact} {
        .wrap { padding: 0 14px 20px; }
        header.top { gap: 12px; padding: 4px 0 8px; }
        .logo img { height: 40px; width: 40px; }
        .logo .wordmark { display: none; }
        .opt { width: 40px; height: 40px; }
        .tab { min-height: 38px; }
        .tabbody { padding: 12px; }
        .zt .zpop { left: auto; right: 12px; bottom: 12px; width: min(620px, 64vw); max-height: 80vh; }
      }
      /* a foldable, open: more air than a phone, and popups the size of their text beside the fold instead of across it */
      @media ${foldTall} {
        .wrap { padding-left: 16px; padding-right: 16px; }
        .tab { font-size: 11px; }
        .tabbody { padding: 14px; }
        .zt .zpop { left: auto; width: min(620px, calc(100vw - 24px)); }
      }
      @media ${foldWide} { .wrap { padding-bottom: calc(24px + env(safe-area-inset-bottom)); } .tab { min-height: 44px; min-width: 0; gap: 5px; padding-left: 4px; padding-right: 4px; font-size: 12.5px; } }
      @media (max-width: 760px) and (max-height: 500px) and (pointer: coarse) {
        .tab { flex-direction: row; gap: 5px; min-height: 40px; padding: 2px; }
        .tab svg { width: 18px; height: 18px; }
        .tabs { padding-top: 3px; padding-bottom: calc(3px + env(safe-area-inset-bottom)); }
        .wrap { padding-bottom: calc(60px + env(safe-area-inset-bottom)); }
        .zt .zpop { bottom: calc(56px + env(safe-area-inset-bottom)); max-height: 75vh; }
      }
    `,
  ];

  private _tabIcon(id: TabId) {
    switch (id) {
      case 'dashboard': return html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 3v16.5a1 1 0 0 0 1 1H21"></path><path d="M7 15l4-5 3 3 5-6"></path></svg>`;
      case 'cijfers': return html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 12a8.5 8.5 0 1 0 2.6-6.1L3.5 8.5"></path><path d="M3.5 3.5v5h5"></path><path d="M12 7.5V12l3 2"></path></svg>`;
      case 'devices': return html`<svg viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="6.5" width="17" height="11" rx="3" fill-opacity="0.18"></rect><path d="M22 10.5v3" fill="none"></path><rect x="5.5" y="9.5" width="7" height="5" rx="1.4" stroke="none"></rect></svg>`;
      case 'solar': return html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="4"></circle><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4"></path></svg>`;
      case 'diagnostics': return html`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="3.5" width="16" height="17" rx="2.5"></rect><path d="M8 8.5h8M8 12h8M8 15.5h5"></path></svg>`;
      case 'settings': return html`<svg viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path
        d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65
           0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65
           0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65
           1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0
           4h-.09a1.65 1.65 0 0 0-1.51 1z" fill-opacity="0.16"></path><circle cx="12" cy="12" r="3" fill="none"></circle></svg>`;
    }
  }

  private _content() {
    switch (this._tab) {
      case 'dashboard': return html`<zm-overview view="plan" .d=${this._d} .theme=${this._theme} .config=${this._config} .schema=${this._schema} .hass=${this.hass} .actions=${this._actions} .tiles=${this._tiles} .add=${this._add} .version=${this._version}
        .play=${this._p} .playing=${this._play} .knobs=${this._knobs} .scenTot=${this._scenTot} .nowTot=${this._nowTot} .playErr=${this._playErr} @zm-play=${() => { this._play = !this._play; this._playRun(true); }} @zm-knobs=${(e: CustomEvent) => { this._knobs = e.detail; this._playRun(false); }}></zm-overview>`;
      case 'cijfers': return html`<zm-cijfers .d=${this._d} .theme=${this._theme}></zm-cijfers>`;
      case 'diagnostics': return html`<zm-log .days=${this._history}></zm-log>`;
      case 'devices': return html`<zm-overview view="tiles" .d=${this._d} .theme=${this._theme} .config=${this._config} .schema=${this._schema} .hass=${this.hass} .actions=${this._actions} .tiles=${this._tiles} .add=${this._add} .version=${this._version}></zm-overview>`;
      case 'settings': return html`<zm-settings .schema=${this._schema} .config=${this._config} .hass=${this.hass} ></zm-settings>`;
      case 'solar': return html`<zm-forecast .d=${this._d} .theme=${this._theme} .schema=${this._schema} .config=${this._config} .hass=${this.hass} .add=${this._add}></zm-forecast>`;
    }
    return nothing;
  }

  // the popup of the saving tile: why this plan, the saving and the plan's cost on top, then one section per part with a heading
  private _summary(s: HeadStats) {
    const v = summaryView(this._plan?.explain?.summary, this._config);
    if (!v) return nothing;
    const ico = (body: unknown) => html`<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;
    const ICONS: Record<string, unknown> = {
      battery: svg`<rect x="3" y="7" width="16" height="10" rx="2"></rect><path d="M21 11v2M7 10v4M11 10v4"></path>`,
      packs: svg`<rect x="3" y="7" width="16" height="10" rx="2"></rect><path d="M21 11v2M8 12h6"></path>`,
      limits: svg`<rect x="3" y="9" width="18" height="6" rx="1"></rect><path d="M7 9l-2 6M12 9l-2 6M17 9l-2 6M6 15v4M18 15v4"></path>`,
      heating: svg`<path d="M12 3c1 3 5 5 5 10a5 5 0 0 1-10 0c0-2 1-3.5 2-4.5 0 2 1 3 2 3 0-3 0-5.5 1-8.5z"></path>`,
      consumers: svg`<path d="M9 7.5V3M15 7.5V3"></path><path d="M6 7.5h12v3.5a6 6 0 0 1-12 0z"></path><path d="M12 17v4"></path>`,
    };
    const cell = (c: string, j: number, align: string) => html`<td class="${align[j] === 'r' ? 'r' : ''} ${j === 0 ? 'l0' : ''}">${c}</td>`;
    // minimizing consumption, a kWh from the grid weighs more in the plan than it costs
    const dist: any = Object.values(byKind(this._config, 'Distribution'))[0] ?? {};
    const objective = dist.strategy === 'consumption' ? t('ui.summary.objective_consumption', "Minste netaankoop: inkoop + weging {w} − verkoop + slijtage + comfortboete − restwaarde accu's; de weging is geen echte kost", { w: `€ ${nl(dist.grid_weight ?? 10, 2)}/kWh` }) : t('ui.summary.objective', "Goedkoopste plan: inkoop − verkoop + slijtage + comfortboete − restwaarde accu's");
    return html`<div class="zpop sum"><div class="zh">${t('ui.summary.title', 'Waarom dit plan')}</div>
      <div class="sn obj">${objective}</div>
      <div class="big"><div><small>${t('ui.summary.saving', 'Besparing vandaag')}</small><b>€ ${s.save}</b></div>${s.cost != null ? html`<div><small>${t('ui.summary.cost_today', 'Kosten vandaag')}</small><b>€ ${s.cost}</b></div>` : nothing}${s.costExpected != null ? html`<div><small>${t('ui.summary.cost_expected', 'Verwachte kosten vandaag')}</small><b>€ ${s.costExpected}</b></div>` : nothing}${v.cost ? html`<div><small>${v.cost[0]}</small><b>${v.cost[1]}</b></div>` : nothing}</div>
      <div class="cols">${v.sections.map((sec) => html`<div class="sec"><div class="sh">${ico(ICONS[sec.key])}${sec.title}</div>
        ${sec.rows.map(([l, r, sub]) => html`<div class="sr"><span>${l}</span><b>${r}</b></div>${(sub ?? []).map((x) => html`<div class="sn">${x}</div>`)}`)}
        ${sec.note && sec.rows.length ? html`<div class="sn">${sec.note}</div>` : nothing}
        ${sec.table ? html`<table>${sec.table.head ? html`<tr class="hd">${sec.table.head.map((c, j) => cell(c, j, sec.table!.align))}</tr>` : nothing}${sec.table.rows.map((row) => html`<tr>${row.map((c, j) => cell(c, j, sec.table!.align))}</tr>`)}</table>` : nothing}
        ${sec.note && !sec.rows.length ? html`<div class="sn">${sec.note}</div>` : nothing}</div>`)}</div>
    </div>`;
  }

  // the header tiles: the meter with its phases, the fleet, solar with a hint per group, the consumers and the costs with the saving; the icon leads the label line
  private _kpis(s: HeadStats) {
    const icon = (body: unknown) => html`<span class="i"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">${body}</svg></span>`;
    // the cost tile's icon leads its first column: the costs, or the saving where there are none
    const coin = icon(svg`<circle cx="12" cy="12" r="8.5"></circle><path d="M15 9.2a3.6 3.6 0 1 0 0 5.6M7.5 11h5M7.5 13h5"></path>`);
    return html`
      <div class="kpi wide" style="--c:${s.p1Color};--t:var(--zm-blue-soft)">
        <div class="col"><div class="h">${icon(svg`<rect x="4" y="3" width="16" height="18" rx="3"></rect><path d="M8 8h8M8 12h4"></path>`)}P1</div><div class="v n">${s.p1}<small> W</small></div></div>
        ${s.phases.length ? html`<div class="ph">${s.phases.map((p, i) => html`<div style="color:${p.color}"><span>L${i + 1}</span>${p.w}</div>`)}</div>` : nothing}
      </div>
      <div class="kpi wide" style="--c:${s.powerColor};--t:var(--zm-teal-soft)">
        <div class="col"><div class="h">${icon(svg`<path d="M13 2L4.5 13.5h6.5L10 22l9-12h-7z"></path>`)}${t('ui.app.power', 'Vermogen')}</div><div class="v n">${s.power}<small> W</small></div></div>
      </div>
      <div class="zt ${this._pop === 'solar' ? 'open' : ''}" tabindex="0" @click=${this._tap('solar')}>
        <div class="kpi wide" style="--c:#f5a623;--t:var(--zm-amber-soft)">
          <div class="col"><div class="h">${icon(svg`<circle cx="12" cy="12" r="4"></circle><path d="M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6L19 19M19 5l-1.4 1.4M6.4 17.6L5 19"></path>`)}${t('ui.app.solar', 'Zon')}</div><div class="v">${s.solar}<small> W</small></div></div>
        </div>
        ${s.panels.length ? html`<div class="zpop"><div class="zh">${t('ui.app.solar_groups', 'Zonnepanelen · nu')}</div>
          ${s.panels.map((p, i) => html`<div class="zr"><i style="background:${PANEL_COLORS[i % PANEL_COLORS.length]}"></i><span>${p.name}</span><b>${p.w}<small> W</small></b></div>`)}</div>` : nothing}
      </div>
      <div class="kpi wide" style="--c:#f47a20;--t:var(--zm-orange-soft)">
        <div class="col"><div class="h">${icon(svg`<path d="M9 7.5V3M15 7.5V3"></path><path d="M6 7.5h12v3.5a6 6 0 0 1-12 0z"></path><path d="M12 17v4"></path>`)}${t('ui.app.consumers', 'Verbruikers')}</div><div class="v">${s.cons}<small> W</small></div></div>
      </div>
      <div class="zt ${this._pop === 'cost' ? 'open' : ''}" tabindex="0" @click=${this._tap('cost')}>
        <div class="kpi wide" style="--c:#1fb89a;--t:var(--zm-teal-soft)">
          ${s.cost != null ? html`<div class="col"><div class="h">${coin}${t('ui.app.cost', 'Kosten')}</div><div class="v">€${s.cost}</div></div>` : nothing}
          ${s.costExpected != null ? html`<div class="col"><div class="h">${t('ui.app.expected', 'Verwacht')}</div><div class="v">€${s.costExpected}</div></div>` : nothing}
          <div class="col"><div class="h">${s.cost == null ? coin : nothing}${t('ui.app.savings', 'Besparing')}</div><div class="v">€${s.save}</div></div>
        </div>
        ${this._summary(s)}
      </div>`;
  }

  render() {
    const dark = this._theme === 'dark';
    const logoBase = this.embedded ? STATIC_URL : '/ui';  // assets served from the component in HA, from /ui standalone
    const optId = Object.values(byKind(this._config, 'Distribution'))[0]?.optimize;
    const opt = optId ? this.hass?.states?.[optId]?.state === 'on' : this._optimizing;
    const toggleOpt = () => {
      if (optId && this.hass?.callService) this.hass.callService('switch', 'toggle', { entity_id: optId });
      else this._optimizing = !this._optimizing;
    };
    const stats = this._d ? headStats(this._d, this.hass, this._config) : null;
    const TABIDS = this._tabIds();
    return html`
      <div class="wrap" @zm-saved=${() => this._load()}>
        <header class="top">
          ${this.embedded && this.narrow ? html`<button class="menu" title=${this.hass?.localize?.('ui.sidebar.sidebar_toggle') || 'Menu'} @click=${() => this.dispatchEvent(new CustomEvent('hass-toggle-menu', { bubbles: true, composed: true }))}>
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 6h16M4 12h16M4 18h16"></path></svg>
          </button>` : nothing}
          <div class="logo" title="Energy mastered. Zen at home.">
            <img src="${logoBase}/logo.png" alt="ZenMaster" />
            <div class="wordmark"><span style="color:#ff8a3d">Zen</span><span style="color:var(--zm-text)">Master</span></div>
          </div>

          <div class="kpis">${stats ? this._kpis(stats) : nothing}</div>

          <div class="opts">
            ${this.embedded ? nothing : html`<button class="opt" title=${dark ? t('ui.app.theme_light', 'Licht thema') : t('ui.app.theme_dark', 'Donker thema')} @click=${this._toggleTheme}
              style="background:var(--zm-card);border:1.5px solid var(--zm-border);color:var(--zm-text-dim)">
              ${dark
                ? html`<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.2 6.2 0 0 0 10.5 10.5z"></path></svg>`
                : html`<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4.5"></circle><path d="M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6l1.4 1.4M19 5l-1.4 1.4M6.4 17.6l-1.4 1.4"></path></svg>`}
            </button>`}
            ${!this._solver ? nothing : html`<button class="opt" title=${opt ? t('ui.app.system_active', 'Systeem actief, klik om te pauzeren') : t('ui.app.system_paused', 'Systeem gepauzeerd, klik om te activeren')} @click=${toggleOpt}
              style="background:${opt ? 'linear-gradient(145deg,#ff9a4d,#f47a20)' : 'var(--zm-card-2)'};border:1.5px solid ${opt ? 'transparent' : 'var(--zm-border)'};color:${opt ? '#fff' : 'var(--zm-text-faint)'};box-shadow:${opt ? '0 0 0 4px color-mix(in srgb, var(--zm-primary) 18%, transparent), 0 6px 18px color-mix(in srgb, var(--zm-primary) 45%, transparent)' : 'none'};animation:${opt ? 'zm-optpulse 2.4s ease-in-out infinite' : 'none'}">
              <svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3.5v8"></path><path d="M6.4 7.2a8 8 0 1 0 11.2 0"></path></svg>
            </button>`}
          </div>
        </header>

        <nav class="tabs" role="tablist">
          ${TABIDS.map((id) => html`<button class="tab" role="tab" aria-selected=${this._tab === id} @click=${() => { this._tab = id; localStorage.setItem('zm-tab', id); }}>${this._tabIcon(id)}<span>${t(`ui.tab.${id}.label`, TAB_LABEL[id])}</span></button>`)}
        </nav>
        <div class="tabbody">
          ${this._status === 'error'
            ? html`<div class="err">${t('ui.app.load_failed', 'Laden mislukt: {error}', { error: this._error })} <button style="margin-left:10px;border:1px solid rgba(232,100,90,0.5);background:transparent;color:#e8645a;border-radius:999px;padding:4px 14px;font-family:var(--zm-font-body);font-size: var(--zm-fs-m);font-weight:700;cursor:pointer" @click=${() => this._load()}>${t('ui.app.retry', 'Opnieuw')}</button></div>`
            : this._status === 'loading'
              ? html`<div class="status">${t('ui.app.loading', 'laden…')}</div>`
              : this._content()}
        </div>
      </div>
    `;
  }
}

if (!customElements.get('zm-app')) customElements.define('zm-app', ZmApp);
