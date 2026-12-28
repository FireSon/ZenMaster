import { LitElement, html, css, svg, nothing } from 'lit';
import { property, state } from 'lit/decorators.js';
import { live } from 'lit/directives/live.js';
import { tokens } from '../tokens.js';
import { COMPACT, Media, PHONE, compact, foldTall, foldWide, handheld, phone } from '../layout.js';
import { api } from '../service/api.js';
import type { PlayKnobs, PlayTotals, Schema, Theme } from '../types.js';
import { chartColors, flowOption } from '../charts.js';
import { chartData, consumerCards, explainDevice, nl } from '../derive.js';
import { loadDay } from '../service/loader.js';
import { byKind, fleetDevices } from '../service/drivers.js';
import { ZendureBle } from '../service/ble.js';
import { t } from '../service/i18n.js';
import './zm-chart.js';
import './zm-group.js';
import './zm-ble-onboard.js';
import './zm-manage.js';

// "Grafiek" and "Apparaten": one card with the plan chart, the Controls tile left of it, and under it one row
// per battery and per consumer on the chart's time axis. The plan view fills a row with its planning, the
// tiles view with the device's readings; the name block on the left is the same in both.

const SCENARIO_ICON = svg`<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 3h6M10 3v6L4.5 18.5A2 2 0 0 0 6.2 21.5h11.6a2 2 0 0 0 1.7-3L14 9V3M7 15h10"></path></svg>`;
const LBL = 290;  // px: the name column, and the chart's left edge, so the rows and the plan share one time axis
const RSP = 54;   // px: the price axis right of the chart, kept free on every row
const NARROW = window.matchMedia('(max-width: 760px)');  // the phone: the chart and the rows scroll sideways under a narrow name column that stays put
const LBL_NARROW = 160;  // px: the name column in that layout
const LBL_PHONE = 124;  // px: the name column on a phone, the reading under the name
const LBL_COMPACT = 262;  // px: the name column on a phone on its side

// ConnectionType from device.py: 0 offline, 1 local broker, 2 cloud, 3 zensdk (http), 4 ble
const CONN_COLOR: Record<number, string> = { 0: '#e8645a', 1: '#4a90d9', 2: '#1fb89a', 3: '#3aa0c9', 4: '#4a90d9' };
const CONTROLLER_COLOR = '#9b7bd4';  // regulates itself: online, not steered
const NOGRID_COLOR = '#f2c94c';  // reachable, but no grid on its AC side
const PHASE_ORDER = ['L1', 'L2', 'L3', 'L1-3', ''];  // the device rows by phase; an unknown phase last

interface DevRow {
  id: string; name: string; model: string; eid: string; hasPack: boolean;
  net: number; wattColor: string; socPct: number; dim: boolean;
  kwhAvail: number | null; kwhCap: number;
  inAggr: number | null; outAggr: number | null; rte: number | null;
  solar: number | null; temp: number | null; tempColor: string; dot: string; online: boolean; phase: string;
}

export class ZmOverview extends LitElement {
  @property({ attribute: false }) d: any = null;
  @property() theme: Theme = 'light';
  @property() view: 'plan' | 'tiles' = 'plan';
  @property({ attribute: false }) config: any = null;
  @property({ attribute: false }) schema: Schema | null = null;
  @property({ attribute: false }) hass: any = null;
  @property({ attribute: false }) actions: Record<string, any[]> = {};
  @property({ attribute: false }) tiles: Record<string, string[]> = {};
  @property({ attribute: false }) add: any[] = [];  // the tile catalog of the add dialog
  @property() version = '';  // the integration's version, shown on the Controls card
  // the play mode of the plan view: the scenario's chart data beside d, its knobs, its amount and the reference's, and the error of the last run
  @property({ attribute: false }) play: any = null;
  @property({ type: Boolean }) playing = false;
  @property({ attribute: false }) knobs: PlayKnobs = { batteries: true, rte: null, cents: 0, strategy: null, weight: null };
  @property({ attribute: false }) scenTot: PlayTotals | null = null;
  @property({ attribute: false }) nowTot: PlayTotals | null = null;
  @property() playErr = '';

  @state() private _pendingMode: string | null = null;  // the option just picked, until the entity confirms it
  @state() private _activeOnly = localStorage.getItem('zm-active-only') === '1';  // the device rows: all, or only the ones that are not offline; kept per browser like the tab
  @state() private _manage = false;  // the add and edit dialog is open
  @state() private _manageSel = '';  // the device its pencil opened the dialog on
  @state() private _onboardName: string | null = null;
  @state() private _narrow = NARROW.matches;
  @state() private _ctlOpen = false;  // on the phone the controls start folded to their header
  @state() private _day: string | null = null;  // the past day shown, null for the live plan
  @state() private _dayD: any = null;
  @state() private _err: string | null = null;
  private get _shown() { return this._day ? this._dayD : this.d; }
  private get _playOn() { return this.playing && !this._day; }  // a past day shows as it went, without play
  private get _pd() { return this._playOn ? this.play : null; }  // the scenario shown beside the real plan, once a run gave one
  private _option: any = null;  // the chart option, rebuilt only when the plan or the theme changes, not on every hass update
  private _onePhase = false;  // a one-phase connection: no phase behind a name; set when the config changes, not on every call
  private _phone = new Media(this, PHONE);
  private _compact = new Media(this, COMPACT);
  // the devices tab of a small screen: a card per device instead of a row on the time axis, so no chart above it
  private get _cards() { return this.view === 'tiles' && (this._phone.matches || this._compact.matches); }
  private _lblWas = 0;  // the name column the chart option was built for
  private _onNarrow = () => { this._narrow = NARROW.matches; };
  private get _lbl() { return this._phone.matches ? LBL_PHONE : this._narrow ? LBL_NARROW : this._compact.matches ? LBL_COMPACT : LBL; }

  // follow the phone layout when the screen turns or the window is resized past it
  connectedCallback() { super.connectedCallback(); NARROW.addEventListener('change', this._onNarrow); }
  disconnectedCallback() { super.disconnectedCallback(); NARROW.removeEventListener('change', this._onNarrow); }

  willUpdate(changed: Map<string, unknown>) {
    // a new option object resets the chart and drops its tooltip; hass changes several times a second; with play on the chart draws the scenario instead of the real plan
    if (changed.has('d') || changed.has('_dayD') || changed.has('_day') || changed.has('theme') || changed.has('_narrow') || changed.has('play') || changed.has('playing') || this._lblWas !== this._lbl) {
      this._lblWas = this._lbl;
      const o: any = this._shown ? flowOption(this._pd ?? this._shown, chartColors(this.theme), this._lbl) : null;
      // on the phone a smaller tooltip that stays inside the chart, which the sideways scroll would clip
      if (o && this._narrow) o.tooltip = { ...o.tooltip, confine: true, padding: 6, textStyle: { ...o.tooltip.textStyle, fontSize: 11 } };
      if (o && (this._phone.matches || this._compact.matches)) o.legend = { ...o.legend, itemGap: 6, textStyle: { ...o.legend.textStyle, fontSize: this._compact.matches ? 10 : 11 } };
      this._option = o;
    }
    // the connection's phases follow the config
    if (changed.has('config')) this._onePhase = String((Object.values(byKind(this.config, 'Distribution'))[0] as any)?.phases) === '1';
  }

  // a step through the days: the live plan, one step back today as it went from midnight, then the days before it, all from the recorder
  private async _step(days: number | null) {
    await this._run(async () => {
      const now = new Date(), cur = this._day ? new Date(this._day + 'T12:00') : new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
      const to = new Date(cur.getFullYear(), cur.getMonth(), cur.getDate() + (days ?? 0));
      if (days === null || to > now) { this._day = null; return; }
      const iso = `${to.getFullYear()}-${String(to.getMonth() + 1).padStart(2, '0')}-${String(to.getDate()).padStart(2, '0')}`;
      this._dayD = chartData(await loadDay(iso, this.config));
      this._day = iso;
    });
  }

  // an action of the overview: a failure shows above it instead of getting lost
  private async _run(job: () => Promise<unknown>) {
    this._err = null;
    try { await job(); } catch (e: any) { this._err = e?.message ?? String(e); }
  }

  // open or close the scenario; app runs it
  private _togglePlay = () => this.dispatchEvent(new CustomEvent('zm-play', { bubbles: true, composed: true }));

  // previous, the day shown (a click goes back to today), next, and the scenario, above the controls
  private _nav(inline: boolean) {
    const label = this._day ? new Date(this._day + 'T12:00').toLocaleDateString(this.hass?.locale?.language, { weekday: 'short', day: 'numeric', month: 'short' }) : t('ui.consumers.today', 'Vandaag');
    return html`<div class="nav ${inline ? 'inline' : ''}"><button @click=${() => this._step(-1)}><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M15 6l-6 6 6 6"></path></svg></button><button class="d" ?disabled=${!this._day} @click=${() => this._step(null)}>${label}</button><button ?disabled=${!this._day} @click=${() => this._step(1)}><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"></path></svg></button><button class=${this._playOn ? 'on' : ''} title=${t('ui.play.title', 'Scenario')} ?disabled=${!!this._day} @click=${this._togglePlay}>${SCENARIO_ICON}</button></div>`;
  }

  static styles = [
    tokens,
    css`
      :host { display: block; }
      .err { font-family: var(--zm-font-body); font-size: var(--zm-fs-s); color: #e8645a; }
      .top { position: relative; }
      .flow { display: block; width: 100%; height: 276px; }
      /* the steering of the distribution, in the chart's left margin */
      .nav { position: absolute; left: 0; top: 0; width: ${LBL - 46}px; height: 32px; display: flex; gap: 6px; }
      .nav.inline { position: static; width: 100%; max-width: 520px; margin-bottom: 8px; }
      .nav button { height: 34px; min-width: 38px; display: inline-flex; align-items: center; justify-content: center; border: 1px solid var(--zm-ctl-border); border-radius: 10px; background: linear-gradient(160deg, var(--zm-ctl-a), var(--zm-ctl-b)); color: #1fb89a; cursor: pointer; }
      .nav .d { flex: 1 1 auto; color: var(--zm-text); font-family: var(--zm-font-body); font-size: var(--zm-fs-m); font-weight: 800; }
      .nav button:hover:not(:disabled) { border-color: #1fb89a; }
      .nav button:disabled { opacity: 0.35; cursor: default; }
      .ctl { position: absolute; left: 0; top: 40px; bottom: 6px; width: ${LBL - 46}px; display: flex; flex-direction: column; gap: 16px; padding: 16px 16px 18px; border-radius: 18px; background: linear-gradient(160deg, var(--zm-ctl-a), var(--zm-ctl-b)); border: 1px solid var(--zm-ctl-border); box-shadow: var(--zm-shadow-sm); }
      .ctl.inline { position: static; width: 100%; max-width: 520px; margin-bottom: 14px; }
      .ctl .h { position: relative; display: flex; align-items: center; gap: 7px; font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 800; color: var(--zm-text-dim); }
      /* the scenario: its button in the navigation, and its panel in place of the controls, scrolling when it is taller */
      .nav button.on { background: #1fb89a; border-color: #1fb89a; color: #fff; }
      .ctl.sc { gap: 10px; overflow-y: auto; }
      .ctl.sc .grid { flex: none; }
      .ctl .x { margin-left: auto; padding: 0 2px; border: none; background: none; cursor: pointer; font-size: 18px; line-height: 1; color: var(--zm-text-dim); }
      .tot { width: 100%; border-collapse: collapse; font-family: var(--zm-font-body); font-size: var(--zm-fs-s); color: var(--zm-text); }
      .tot th { text-align: right; font-weight: 700; color: var(--zm-text-dim); }
      .tot td { padding: 3px 0; text-align: right; font-weight: 800; white-space: nowrap; }
      .tot th:first-child, .tot td:first-child { text-align: left; font-weight: 500; color: var(--zm-text-dim); }
      .ctl .fold { margin-left: auto; display: inline-flex; align-items: center; gap: 6px; padding: 0; border: none; background: none; cursor: pointer; font: inherit; color: var(--zm-text); }
      .ctl .fold svg { color: #1fb89a; transition: transform .15s; }
      .ctl .fold.open svg { transform: rotate(180deg); }
      .ctl .i { flex: none; width: 22px; height: 22px; border-radius: 7px; display: flex; align-items: center; justify-content: center; background: var(--zm-card); color: #1fb89a; }
      .ctl .s { margin-left: auto; font-size: var(--zm-fs-s); font-weight: 800; text-transform: uppercase; letter-spacing: 0.07em; color: var(--zm-text-faint); }
      .ctl .grid { flex: 1 1 auto; display: flex; flex-direction: column; justify-content: center; gap: 8px; }
      .ctl .fld { flex-direction: row; align-items: center; gap: 10px; }
      .ctl .fld > span { flex: none; width: 74px; }
      .ctl .box { flex: 1 1 auto; min-width: 0; height: 36px; }
      .fld { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
      .fld > span { font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 500; text-transform: uppercase; letter-spacing: 0.06em; color: var(--zm-text-dim); }
      .box { display: flex; align-items: center; height: 44px; padding: 0 10px; background: var(--zm-card); border: 1px solid var(--zm-ctl-border); border-radius: 12px; box-shadow: inset 0 1px 2px rgba(70,52,24,0.06); }
      .box:focus-within { border-color: #1fb89a; box-shadow: 0 0 0 3px rgba(31,184,154,0.18); }
      .box input, .box select { flex: 1 1 auto; min-width: 0; width: 100%; border: none; outline: none; background: transparent; padding: 0; font-family: var(--zm-font-body); font-weight: 800; font-size: var(--zm-fs-m); color: var(--zm-text); -moz-appearance: textfield; }
      .box select { font-size: var(--zm-fs-m); cursor: pointer; }
      .box input::-webkit-inner-spin-button, .box input::-webkit-outer-spin-button { -webkit-appearance: none; margin: 0; }
      .box em { font-style: normal; font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 700; color: var(--zm-text-dim); margin-left: 4px; }
      /* on the phone the chart and the rows scroll sideways as one; the name column stays, opaque over the lanes, without the battery bar and status */
      .narrow { overflow-x: auto; -webkit-overflow-scrolling: touch; }
      .narrow .wide { width: 1200px; }
      .narrow .lbl { position: sticky; left: 0; z-index: 2; background: var(--zm-card); }
      .narrow .row:nth-child(odd) .lbl { background: linear-gradient(var(--zm-zebra), var(--zm-zebra)), var(--zm-card); }
      .narrow .bat, .narrow .st { display: none; }
      /* the rows, zebra striped, each one name block, one lane on the time axis and the free price column */
      .rowsw { position: relative; margin-top: 8px; }
      .now { position: absolute; top: 0; bottom: 0; border-left: 1.6px solid #f47a20; opacity: 0.7; pointer-events: none; }
      .row { display: flex; align-items: stretch; height: 44px; }
      .row:nth-child(odd) { background: var(--zm-zebra); }
      .lbl { position: relative; flex: none; width: var(--lbl); display: flex; align-items: center; gap: 8px; padding: 0 12px 0 6px; }
      .lbl:hover { background: var(--zm-border-2); }
      .row.dim .lbl > :not(.dpop), .row.dim .lane { opacity: 0.6; }
      .nm { flex: 1 1 auto; min-width: 0; }
      .nm .n { display: flex; align-items: center; gap: 3px; min-width: 0; font-family: var(--zm-font-body); font-size: var(--zm-fs-m); font-weight: 800; color: var(--zm-text); }
      .nm .n a, .nm .n span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: inherit; text-decoration: none; text-underline-offset: 3px; }
      .nm .n a:hover { text-decoration: underline; color: #13967d; }
      .edit { flex: none; width: 20px; height: 20px; padding: 0; display: inline-flex; align-items: center; justify-content: center; border: none; border-radius: 6px; background: transparent; color: var(--zm-text-faint); cursor: pointer; opacity: 0; }
      .row:hover .edit, .edit:focus-visible { opacity: 1; }
      .lbl:hover .edit, .edit:hover, .edit:focus-visible { color: #13967d; background: var(--zm-teal-soft); }
      .narrow .edit { opacity: 1; }
      .nm .m .ph { flex: none; font-weight: 700; color: var(--zm-text-dim); }
      .nm .m { display: flex; align-items: center; gap: 5px; font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 700; color: var(--zm-text-dim); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .nm .m i { flex: none; width: 7px; height: 7px; border-radius: 50%; }
      .w { flex: none; width: 68px; text-align: right; font-family: var(--zm-font-display); font-weight: 600; font-size: var(--zm-fs-l); line-height: 1; }
      .w .u { font-size: var(--zm-fs-s); color: var(--zm-text-dim); }
      .bat { flex: none; width: 70px; height: 22px; margin-left: 10px; border: 1.5px solid var(--zm-text-faint); border-radius: 4px; padding: 2px; display: flex; position: relative; }
      .bat i { background: #1fb89a; border-radius: 2px; }
      .bat b { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; font-size: 12px; font-weight: 600; color: var(--zm-text); text-shadow: 0 0 2px var(--zm-bg, #000); }
      .st { flex: none; width: 70px; margin-left: 10px; text-align: right; font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 700; line-height: 1.2; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
      .dpop { display: none; position: absolute; left: calc(100% + 8px); top: -8px; z-index: 30; gap: 5px; background: var(--zm-card); border: 1px solid var(--zm-border); border-radius: 14px; box-shadow: var(--zm-shadow); padding: 8px; }
      .lbl:hover .dpop { display: flex; }
      /* the gap between the name block and the flyout belongs to the flyout, so it stays while the pointer crosses over to its buttons */
      .dpop::before { content: ''; position: absolute; left: -9px; top: 0; bottom: 0; width: 9px; }
      .dpop .acts { align-items: center; padding-right: 0; }
      .lane { flex: 1 1 auto; min-width: 0; display: flex; align-items: center; gap: 1px; border-left: 1px solid var(--zm-border); }
      .lane > i, .half > i { flex: 1 1 0; min-width: 0; border-radius: 2px; }
      /* with play on a lane is two halves: the real plan above the hairline, the scenario under it */
      .lane.split { flex-direction: column; align-items: stretch; justify-content: center; gap: 0; }
      .half { flex: none; height: 15px; display: flex; align-items: center; gap: 1px; }
      .half + .half { border-top: 1px solid var(--zm-border); }
      .lane.tiles { gap: 6px; padding-left: 12px; }
      .rsp { flex: none; width: ${RSP}px; }
      .dtile { flex: none; width: 82px; display: flex; flex-direction: column; align-items: center; text-align: center; gap: 2px; background: var(--zm-zebra); border: 1px solid rgba(70,52,24,0.07); border-radius: 10px; padding: 4px 3px; }
      .row:nth-child(odd) .dtile { background: var(--zm-zebra-tile); }
      .dtile .k { font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 700; text-transform: uppercase; letter-spacing: 0.03em; color: var(--zm-text-faint); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; }
      .dtile .v { font-family: var(--zm-font-display); font-weight: 600; font-size: var(--zm-fs-m); line-height: 1; }
      .dtile .v .u { font-size: var(--zm-fs-s); color: var(--zm-text-dim); }
      .acts { display: flex; gap: 6px; margin-left: auto; padding-right: 8px; }
      .foot { display: flex; gap: 8px; padding: 12px 6px 0; }
      .addbtn { display: inline-flex; align-items: center; gap: 6px; border: 1px solid var(--zm-border); background: var(--zm-card); color: var(--zm-text-dim); border-radius: 999px; padding: 6px 12px; font-family: var(--zm-font-body); font-size: var(--zm-fs-m); font-weight: 700; cursor: pointer; }
      .addbtn:hover { color: var(--zm-text); border-color: var(--zm-text-faint); }
      .addbtn:disabled { opacity: 0.5; cursor: default; }
      .empty { padding: 48px; text-align: center; color: var(--zm-text-faint); font-family: var(--zm-font-body); }
      @media ${handheld} {
        .nav button, .addbtn { min-height: 40px; }
        .addbtn { padding: 6px 16px; }
        /* no pointer to hover with: the readings of the flyout are on the devices tab */
        .lbl:hover .dpop { display: none; }
        .edit { opacity: 1; width: 32px; height: 32px; }
        .acts button { height: 40px !important; }
        .nav { height: auto; }
        .nav.inline, .ctl.inline { max-width: none; }
        .ctl.inline { padding: 8px 12px; gap: 10px; border-radius: 14px; margin-bottom: 10px; }
        .ctl.inline .h { min-height: 32px; }
        .ctl .fold { min-height: 32px; flex: 1 1 auto; justify-content: flex-end; }
        /* the devices: no time axis, so no sideways scroll; a card per device with its readings under its name */
        .tiles .wide { width: 100%; }
        .tiles .rowsw { margin-top: 0; }
        .tiles .row { height: auto; flex-wrap: wrap; border-radius: 12px; padding: 6px 4px 8px; }
        .tiles .lbl { position: static; width: 100%; padding: 0 4px; background: none !important; }
        .tiles .bat { display: flex; margin-left: 0; }
        .tiles .bat:empty { display: none; }
        .tiles .st { display: block; margin-left: 0; }
        .tiles .lane.tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(76px, 1fr)); gap: 6px; padding: 6px 4px 0; border-left: none; flex: 1 0 100%; }
        .tiles .dtile { width: auto; }
        .tiles .acts { grid-column: 1 / -1; padding: 0; margin: 0; }
        .tiles .acts button { flex: 1 1 0; }
        .tiles .rsp { display: none; }
        .tiles .dtile .k { letter-spacing: 0; font-size: 10px; }
      }
      @media ${phone} {
        .ctl .box { height: 42px; }
        .ctl .fld > span { width: 96px; }
        .plan.narrow .wide { width: 960px; }
        .foot { flex-wrap: wrap; }
        /* the planning: the name over the full column, the power and the charge under it */
        .plan .lbl { flex-wrap: wrap; align-content: center; gap: 2px 6px; padding: 0 6px 0 4px; }
        .plan .nm { flex: 1 0 100%; }
        .plan .nm .m, .plan .edit { display: none; }
        .plan .w { width: auto; font-size: var(--zm-fs-m); }
        .plan .bat { display: flex; width: 44px; height: 15px; margin: 0 0 0 auto; padding: 1px; border-width: 1px; }
        .plan .bat:empty { display: none; }
        .plan .bat b { font-size: 10px; }
      }
      @media ${compact} {
        .nav:not(.inline), .ctl:not(.inline) { width: ${LBL_COMPACT - 46}px; }
        .nav:not(.inline) button { min-height: 34px; }
        .tiles .rowsw > div { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 10px; align-items: start; }
        .tiles .row { background: var(--zm-zebra) !important; }
        .ctl:not(.inline) { padding: 10px 12px; gap: 8px; }
        .ctl:not(.inline) .fld > span { width: 62px; overflow: hidden; text-overflow: ellipsis; letter-spacing: 0; }
        .nm .n a, .nm .n span { max-width: 100%; }
        .lbl .edit { width: 26px; height: 26px; }
        .plan .bat { width: 54px; margin-left: 4px; }
        .plan .st { width: 72px; margin-left: 2px; }
      }
      /* a foldable, open: the cards two by two, so none lies across the fold */
      @media ${foldTall} { .tiles .rowsw > div { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; align-items: start; } .tiles .row { background: var(--zm-zebra) !important; } }
      @media ${foldWide} { .nav:not(.inline) button { min-height: 36px; } .tiles .rowsw > div { gap: 10px 12px; } }
    `,
  ];

  private _ent(id?: string): any { return id ? this.hass?.states?.[id] : undefined; }

  // the phase behind a name: L1 to L3, or L1-3 for a device on all phases; nothing while it is not known or on a one-phase connection
  private _phase(eid: string | undefined): string {
    if (this._onePhase) return '';
    const s = String(this._ent(eid)?.state ?? '');
    return /^l[123]$/i.test(s) ? s.toUpperCase() : s === 'all' || s === 'Alle fasen' ? 'L1-3' : '';
  }

  // a consumer's phase from its config, for the sort and behind its name
  private _consPhase(id: string): string { return this._phase((this.config?.consumers ?? []).find((x: any) => x.id === id)?.phase); }

  private _optNum(id?: string): number | null {
    const s = this._ent(id);
    if (!s || s.state == null || s.state === '') return null;
    const n = Number(s.state);
    return Number.isFinite(n) ? n : null;
  }

  private _fmt(v: number | null, digits = 1): string | null { return v == null ? null : v.toFixed(digits); }

  // the battery fleet as rows, by phase and within a phase in the order of the config: a fixed order keeps the planning calm
  private _devices(): DevRow[] {
    const devices = fleetDevices(this.config);
    return Object.keys(devices).map((id) => {
      const e = devices[id];
      const net = Math.round((this._optNum(e.home_output) ?? 0) - (this._optNum(e.home_input) ?? 0));
      const kwhCap = Number(e.kwh) || 0;
      const socPct = Math.max(0, Math.min(100, this._optNum(e.soc) ?? 0));
      const rated = net < 0 ? Math.abs(Number(e.power_charge) || 0) : Number(e.power_discharge) || 0;
      const load = net !== 0 && rated > 0 ? Math.abs(net) / rated : 0;
      const temp = this._optNum(e.temp);
      const offline = [0, 3].includes(Number(e.state ?? 0));  // CREATED or OFFLINE
      return {
        id, name: e.name || id, model: e.family || e.model || '', eid: e.home_output ?? '', hasPack: kwhCap > 0,
        net, wattColor: net === 0 ? 'var(--zm-text-dim)' : load >= 0.97 ? '#e8645a' : load >= 0.85 ? '#f5a623' : '#13967d',
        socPct, dim: offline,
        kwhAvail: kwhCap > 0 ? kwhCap * socPct / 100 : null, kwhCap,
        inAggr: this._optNum(e.home_input_aggr), outAggr: this._optNum(e.home_output_aggr), rte: this._optNum(e.rte),
        solar: this._optNum(e.solar), temp, tempColor: temp != null && temp >= 58 ? '#e8645a' : temp != null && temp >= 50 ? '#f5a623' : 'var(--zm-text)',
        dot: offline ? CONN_COLOR[0] : Number(e.state) === 1 ? CONTROLLER_COLOR : Number(e.state) === 2 ? NOGRID_COLOR : CONN_COLOR[Number(e.connection ?? 1)], online: !offline, phase: this._phase(e.power_phase),
      };
    }).sort((a, b) => a.model.localeCompare(b.model, undefined, { numeric: true }));
  }

  private _dtile(k: string, v: unknown, u = '', color = 'var(--zm-text)') {
    const none = v == null || v === '';
    return html`<div class="dtile"><div class="k">${k}</div><div class="v" style="color:${none ? 'var(--zm-text-faint)' : color}">${none ? '-' : v}${!none && u ? html`<span class="u">${u}</span>` : nothing}</div></div>`;
  }

  private _devTiles(d: DevRow) {
    return html`
      ${this._dtile('kWh', d.hasPack && d.kwhAvail != null ? html`${d.kwhAvail.toFixed(1)}<span class="u">/${d.kwhCap.toFixed(1)}</span>` : null)}
      ${this._dtile(t('ui.devices.tile_in', 'In'), this._fmt(d.inAggr), 'kWh')}
      ${this._dtile(t('ui.devices.tile_out', 'Uit'), this._fmt(d.outAggr), 'kWh')}
      ${this._dtile('RTE', this._fmt(d.rte, 0), '%')}
      ${this._dtile(t('ui.devices.tile_solar', 'Zon'), d.solar == null ? null : String(Math.round(d.solar)), 'W', d.solar ? '#f5a623' : 'var(--zm-text-dim)')}
      ${this._dtile(t('ui.devices.tile_temp', 'Temp'), this._fmt(d.temp), '°C', d.tempColor)}`;
  }

  // the HA device page of the entity, opened inside HA's own router; standalone there is no HA to go to
  private _haHref(eid: string): string | null {
    const dev = eid ? this.hass?.entities?.[eid]?.device_id : undefined;
    return dev ? `/config/devices/device/${dev}` : null;
  }

  private _go = (e: Event) => {
    e.preventDefault();
    history.pushState(null, '', (e.currentTarget as HTMLAnchorElement).getAttribute('href') ?? '');
    window.dispatchEvent(new CustomEvent('location-changed'));
  };

  // the name links to the HA device; adding and editing go through the manage dialog, a device's pencil opens it on that device
  private _haName(name: string, eid: string, id = '') {
    const href = this._haHref(eid);
    return html`
      ${href ? html`<a href=${href} title=${t('ui.devices.open_ha', 'Open in Home Assistant')} @click=${this._go}>${name}</a>` : html`<span>${name}</span>`}
      ${id ? html`<button class="edit" title=${t('ui.common.edit', 'Bewerken')} @click=${() => { this._manageSel = id; this._manage = true; }}><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4L19 9a2.8 2.8 0 0 0-4-4L4 16z"></path><path d="M13.5 6.5l4 4"></path></svg></button>` : nothing}`;
  }

  private _devRow(d: DevRow) {
    return html`
      <div class="row ${d.dim ? 'dim' : ''}">
        <div class="lbl">
          <div class="nm"><div class="n">${this._haName(d.name, d.eid, d.id)}</div><div class="m"><i style="background:${d.dot}"></i>${d.phase ? html`<span class="ph">${d.phase}</span>` : nothing}${d.model}</div></div>
          <div class="w" style="color:${d.wattColor}">${d.net > 0 ? '+' : ''}${d.net}<span class="u"> W</span></div>
          <div class="bat">${d.hasPack ? html`<i style="width:${d.socPct}%"></i><b>${Math.round(d.socPct)}%</b>` : nothing}</div>
          ${this.view === 'plan' ? html`<div class="dpop">${this._devTiles(d)}</div>` : nothing}
        </div>
        <div class="lane ${this.view === 'tiles' ? 'tiles' : ''} ${this._pd ? 'split' : ''}">${this.view === 'tiles' ? this._devTiles(d) : this._devLane(d.id)}</div>
        <div class="rsp"></div>
      </div>`;
  }

  // icons by the name the backend sends; an unknown name still gets a button, with the label as its tooltip
  private _actIcon(a: any) {
    switch (a.icon) {
      case 'play': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M7 5l12 7-12 7z"></path></svg>`;
      case 'pause': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1"></rect><rect x="14" y="5" width="4" height="14" rx="1"></rect></svg>`;
      case 'stop': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2.5"></rect></svg>`;
      case 'skip': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M6 5l9 7-9 7z"></path><rect x="16" y="5" width="2.6" height="14" rx="1"></rect></svg>`;
      case 'ban': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><circle cx="12" cy="12" r="8"></circle><path d="M6.4 6.4l11.2 11.2"></path></svg>`;
      case 'check': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 13l4 4L19 7"></path></svg>`;
      case 'bolt': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><path d="M13 2L4 14h7l-1 8 9-12h-7z"></path></svg>`;
      case 'clock': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="12" cy="12" r="8"></circle><path d="M12 8v4l3 2"></path></svg>`;
      case 'euro': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M17 6.5A6.5 6.5 0 1 0 17 17.5"></path><path d="M5 10h8M5 14h8"></path></svg>`;
      case 'sun': return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="12" cy="12" r="4"></circle><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"></path></svg>`;
      default: return html`<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="12" r="4"></circle></svg>`;
    }
  }

  private async _act(id: string, action: string) {
    await this._run(async () => {
      await api.consumerAction(id, action);
      this.dispatchEvent(new CustomEvent('zm-saved', { bubbles: true, composed: true }));  // arm_off changes the config the row reads
    });
  }

  // a battery's plan in this lane: discharge up in teal, charging (over AC and from its own panels) in blue, scaled to its own peak; each bar shows its quarter and power on hover
  private _devLane(id: string) {
    return this._lanes((d) => {
      const s = d?.series ?? {};
      const out: number[] = s[`${id}_discharge`] ?? [], ac: number[] = s[`${id}_charge`] ?? [], dc: number[] = s[`${id}_solar_in`] ?? [];
      return out.map((v, i) => v - (ac[i] ?? 0) - (dc[i] ?? 0));
    }, (v) => (v > 0 ? '#1fb89a' : '#3aa0c9'), id);
  }

  // one bar per quarter scaled to the peak, at most h px, with the power under the mouse and why the plan d put it there as its tooltip, under the head lines
  private _lane(values: number[], color: (v: number) => string, id: string, d: any = this._shown, peak = Math.max(0.001, ...values.map(Math.abs)), h = 30, head: string[] = []) {
    const times: string[] = d?.times ?? [];
    return values.map((v, i) => {
      const why = explainDevice(d?.explain, i, id, v), off = Math.abs(v) < 0.02;
      // an empty quarter with an explanation keeps a transparent full-height bar, so it can be hovered
      const title = off && !why.length ? nothing : [...head, off ? times[i] : `${times[i]} · ${nl(v, 2)} kW`, ...why].join('\n');
      return html`<i title=${title} style="height:${off ? (why.length ? h : 0) : Math.max(3, Math.round(Math.abs(v) / peak * h))}px;background:${off ? 'transparent' : color(v)}"></i>`;
    });
  }

  // the lane of the shown plan; with a scenario its top half the real plan and its bottom half the scenario, both on their common peak
  private _lanes(of: (d: any) => number[], color: (v: number) => string, id: string) {
    if (!this._pd) return this._lane(of(this._shown), color, id);
    const a = of(this.d), b = of(this._pd), peak = Math.max(0.001, ...a.map(Math.abs), ...b.map(Math.abs));
    return html`<div class="half">${this._lane(a, color, id, this.d, peak, 14, [t('ui.play.now', 'Nu')])}</div><div class="half">${this._lane(b, color, id, this._pd, peak, 14, [t('ui.play.scenario', 'Scenario')])}</div>`;
  }

  // a consumer's plan in this lane: its power per quarter, scaled to its own peak like a battery's lane; each bar shows its quarter and power on hover
  private _consLane(c: any) {
    return this._lanes((d) => d?.consumers?.find((x: any) => x.id === c.id)?.power ?? [], () => c.color, c.id);
  }

  private _consRow(c: any) {
    const tiles = [{ k: t('ui.consumers.today', 'Vandaag'), v: c.energyToday, u: ' kWh' }, ...(c.hasNext ? [{ k: t('ui.consumers.next', 'Volgende'), v: c.nextLabel, u: '' }] : []), ...c.entityTiles];
    const cfg = (this.config?.consumers ?? []).find((x: any) => x.id === c.id);
    const eid = cfg?.state ?? '';
    return html`
      <div class="row">
        <div class="lbl">
          <div class="nm"><div class="n">${this._haName(c.label, eid)}</div><div class="m">${(ph => ph ? html`<span class="ph">${ph}</span>` : nothing)(this._consPhase(c.id))}${c.sub}</div></div>
          <div class="w" style="color:${c.iconColor}">${c.powerW}<span class="u"> W</span></div>
          <div class="st" style="color:${c.statusColor}">${c.statusLabel}</div>
          ${this.view === 'plan' ? html`<div class="dpop">${tiles.map((x: any) => this._dtile(x.k, x.v, x.u))}${c.actions.length ? this._acts(c) : nothing}</div>` : nothing}
        </div>
        ${this.view === 'tiles'
          ? html`<div class="lane tiles">${tiles.map((x: any) => this._dtile(x.k, x.v, x.u))}${this._acts(c)}</div>`
          : html`<div class="lane ${this._pd ? 'split' : ''}">${this._consLane(c)}</div>`}
        <div class="rsp"></div>
      </div>`;
  }

  // a consumer's control buttons, in its tiles lane and in its flyout
  private _acts(c: any) {
    return html`<div class="acts">${c.actions.map((a: any) => html`<button title=${t(`action.${a.id}`, a.label)} ?disabled=${!a.enabled} @click=${() => this._act(c.id, a.id)} style="width:70px;height:28px;padding:0;display:flex;align-items:center;justify-content:center;border:1.5px solid ${a.bd};background:${a.bg};color:${a.fg};border-radius:8px;cursor:${a.enabled ? 'pointer' : 'default'};opacity:${a.enabled ? 1 : 0.32}">${this._actIcon(a)}</button>`)}</div>`;
  }

  private async _saveMaxKw(v: number) {
    await this._run(async () => {
      await api.saveSchema('edit', 'distribution', { max_kw: v });
      this.dispatchEvent(new CustomEvent('zm-saved', { bubbles: true, composed: true }));
    });
  }

  // Modus, Handmatig and Correctie are the distribution's entities, Max net its max_kw setting
  private _controls(inline: boolean) {
    if (this._playOn && this.view === 'plan') return this._scenario(inline);
    const e: any = Object.values(byKind(this.config, 'Distribution'))[0] ?? {};
    const mode = this._ent(e.mode), mp = this._ent(e.manual_power), sc = this._ent(e.setpoint_correction);
    const setNum = (eid: string) => (ev: Event) => this.hass?.callService?.('number', 'set_value', { entity_id: eid, value: Number((ev.target as HTMLInputElement).value) });
    const pick = (ev: Event) => {
      // show the chosen option right away, otherwise every render pulls it back to the old state
      const option = (ev.target as HTMLSelectElement).value;
      this._pendingMode = option;
      window.setTimeout(() => { this._pendingMode = null; }, 2000);
      this.hass?.callService?.('select', 'select_option', { entity_id: e.mode, option });
    };
    // with optimize on the solver sets the mode each quarter: the select is off and its name says so
    const opt = this.hass?.states?.[e.optimize]?.state === 'on';
    const modeName = (o: string) => opt ? `⚙ ${this.hass?.formatEntityState?.(mode, o) ?? o} · ${t('ui.devices.by_solver', 'solver')}` : this.hass?.formatEntityState?.(mode, o) ?? o;
    // on the phone the header folds the fields away and shows the mode instead of the version
    const foldable = inline && (this._narrow || this._cards), folded = foldable && !this._ctlOpen;
    return html`
      <div class="ctl ${inline ? 'inline' : ''}">
        <div class="h"><span class="i"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"></path></svg></span>${t('ui.devices.controls', 'Controls')}${folded ? nothing : html`<span class="s">${this.version ? `v${this.version}` : t('ui.devices.steering', 'sturing')}</span>`}${foldable ? html`<button class="fold ${folded ? '' : 'open'}" @click=${() => { this._ctlOpen = !this._ctlOpen; }}>${folded && mode ? modeName(mode.state) : nothing}<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"></path></svg></button>` : nothing}</div>
        ${folded ? nothing : html`<div class="grid">
          <label class="fld"><span>${t('ui.devices.mode', 'Modus')}</span><div class="box"><select .value=${live(this._pendingMode ?? mode?.state ?? '')} ?disabled=${!mode || opt} @change=${pick}>${(mode?.attributes?.options ?? []).map((o: string) => html`<option value=${o} ?selected=${o === mode.state}>${modeName(o)}</option>`)}</select></div></label>
          <label class="fld"><span>${t('ui.devices.manual', 'Handmatig')}</span><div class="box"><input type="number" .value=${String(mp?.state ?? '')} ?disabled=${!mp} @change=${setNum(e.manual_power)} /><em>W</em></div></label>
          <label class="fld"><span>${t('ui.devices.max_grid', 'Max net')}</span><div class="box"><input type="number" .value=${String(e.max_kw ?? '')} @change=${(ev: Event) => this._saveMaxKw(Number((ev.target as HTMLInputElement).value))} /><em>kW</em></div></label>
          <label class="fld"><span>${t('ui.devices.correction', 'Correctie')}</span><div class="box"><input type="number" .value=${String(sc?.state ?? '')} ?disabled=${!sc} @change=${setNum(e.setpoint_correction)} /><em>W</em></div></label>
        </div>`}
      </div>`;
  }

  // the scenario beside the chart, in place of the controls: its knobs, the plan of now against the scenario, and the error of the last run
  private _scenario(inline: boolean) {
    const k = this.knobs, val = (ev: Event) => (ev.target as HTMLInputElement).value;
    const set = (patch: Partial<PlayKnobs>) => this.dispatchEvent(new CustomEvent('zm-knobs', { detail: { ...k, ...patch }, bubbles: true, composed: true }));
    const kwh = (v?: number) => (v == null ? '-' : `${nl(v, 1)} kWh`);
    const rows: [string, (x: PlayTotals | null) => string][] = [
      [t('ui.play.plan_cost', 'Kosten plan'), (x) => (x?.eur == null ? '-' : `€ ${nl(x.eur, 2)}`)],
      [t('ui.play.from_grid', 'Van het net'), (x) => kwh(x?.grid_buy)],
      [t('ui.play.to_grid', 'Naar het net'), (x) => kwh(x?.grid_sell)],
      [t('ui.play.charge', 'Laden'), (x) => kwh(x?.bat_charge)],
      [t('ui.play.discharge', 'Ontladen'), (x) => kwh(x?.bat_discharge)],
    ];
    return html`
      <div class="ctl sc ${inline ? 'inline' : ''}">
        <div class="h"><span class="i">${SCENARIO_ICON}</span>${t('ui.play.title', 'Scenario')}<button class="x" title=${t('ui.play.close', 'Sluiten')} @click=${this._togglePlay}>×</button></div>
        <div class="grid">
          <label class="fld"><span>${t('ui.play.batteries', "Accu's")}</span><div class="box"><select .value=${live(k.batteries ? 'on' : 'off')} @change=${(ev: Event) => set({ batteries: val(ev) === 'on' })}><option value="on">${t('ui.play.on', 'Aan')}</option><option value="off">${t('ui.play.off', 'Uit')}</option></select></div></label>
          <label class="fld"><span>RTE</span><div class="box"><input type="number" placeholder="84" .value=${k.rte == null ? '' : String(k.rte)} @change=${(ev: Event) => set({ rte: val(ev) === '' ? null : Number(val(ev)) })} /><em>%</em></div></label>
          <label class="fld"><span>${t('ui.play.price', 'Prijs')}</span><div class="box"><input type="number" placeholder="0" .value=${k.cents ? String(k.cents) : ''} @change=${(ev: Event) => set({ cents: Number(val(ev)) })} /><em>ct</em></div></label>
          <label class="fld"><span>${t('ui.play.strategy', 'Optimalisatie')}</span><div class="box"><select .value=${live(k.strategy ?? '')} @change=${(ev: Event) => set({ strategy: val(ev) || null })}><option value="">${t('ui.play.as_now', 'Zoals nu')}</option><option value="cost">Minimize cost</option><option value="consumption">Minimize consumption</option></select></div></label>
          ${k.strategy === 'consumption' ? html`<label class="fld"><span>${t('ui.play.weight', 'Weging')}</span><div class="box"><input type="number" placeholder="10" .value=${k.weight == null ? '' : String(k.weight)} @change=${(ev: Event) => set({ weight: val(ev) === '' ? null : Number(val(ev)) })} /><em>€/kWh</em></div></label>` : nothing}
        </div>
        <table class="tot"><tr><th></th><th>${t('ui.play.now', 'Nu')}</th><th>${t('ui.play.scenario', 'Scenario')}</th></tr>${rows.map(([label, of]) => html`<tr><td>${label}</td><td>${of(this.nowTot)}</td><td>${of(this.scenTot)}</td></tr>`)}</table>
        ${this.playErr ? html`<div class="err">${this.playErr}</div>` : nothing}
      </div>`;
  }

  render() {
    const d = this._shown;
    const devs = this._devices();
    const cards = d ? consumerCards(d, this.config?.consumers ?? [], this.hass, this.actions, this.tiles).sort((a: any, b: any) => PHASE_ORDER.indexOf(this._consPhase(a.id)) - PHASE_ORDER.indexOf(this._consPhase(b.id))) : [];
    // the now line runs from the chart through the rows, in the middle of the current quarter
    const frac = d ? (d.NOW + 0.5) / d.N : 0;
    // on the phone the controls sit above the chart instead of in its left margin
    return html`
      ${this._err ? html`<div class="err">${this._err}</div>` : nothing}
      ${this._narrow && this.view === 'plan' ? this._nav(true) : nothing}
      ${!d || this._narrow || this._cards ? this._controls(true) : nothing}
      <div class="${this._narrow ? 'narrow' : ''} ${this.view}" style="--lbl:${this._lbl}px"><div class="wide">
      ${d && !this._cards ? html`<div class="top"><zm-chart class="flow" .option=${this._option}></zm-chart>${this._narrow || this.view !== 'plan' ? nothing : this._nav(false)}${this._narrow ? nothing : this._controls(false)}</div>` : nothing}
      ${!devs.length && !cards.length
        ? html`<div class="empty">${t('ui.devices.empty', 'Geen Zendure-devices in de config.')}</div>`
        : html`<div class="rowsw">
            <div>${devs.filter((x) => !this._activeOnly || x.online).map((x) => this._devRow(x))}${cards.map((c: any) => this._consRow(c))}</div>
            ${d && this.view === 'plan' && d.NOW >= 0 ? html`<div class="now" style="left:calc(${this._lbl}px + (100% - ${this._lbl + RSP}px) * ${frac})"></div>` : nothing}
          </div>`}
      </div></div>
      <div class="foot">
        <button class="addbtn" @click=${() => (this._manage = true)}>${t('ui.manage.open', 'Beheren')}</button>
        ${devs.length ? html`<button class="addbtn" @click=${() => { this._activeOnly = !this._activeOnly; localStorage.setItem('zm-active-only', this._activeOnly ? '1' : '0'); }}>${this._activeOnly ? t('ui.devices.show_all', 'Alle apparaten') : t('ui.devices.show_active', 'Actieve apparaten')}</button>` : nothing}
        ${ZendureBle.available() ? html`<button class="addbtn" title=${t('ui.ble.title', 'Apparaat koppelen via Bluetooth')} @click=${() => (this._onboardName = '')}>${t('ui.devices.pair', 'Koppelen')}</button>` : nothing}
      </div>
      ${this._manage ? html`<zm-manage .config=${this.config} .schema=${this.schema} .add=${this.add} .hass=${this.hass} .sel=${this._manageSel} @close=${() => { this._manage = false; this._manageSel = ''; }}></zm-manage>` : nothing}
      ${this._onboardName !== null
        ? html`<zm-ble-onboard .config=${this.config} .driverId=${Object.keys(byKind(this.config, 'ZendureDriver'))[0] ?? ''} .bleName=${this._onboardName} @close=${() => (this._onboardName = null)}></zm-ble-onboard>`
        : nothing}
    `;
  }
}

if (!customElements.get('zm-overview')) customElements.define('zm-overview', ZmOverview);
