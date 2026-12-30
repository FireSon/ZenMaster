import { LitElement, html, css, nothing } from 'lit';
import { property, state } from 'lit/decorators.js';
import { tokens } from '../tokens.js';
import { foldWide, phone } from '../layout.js';
import type { LogLine, DeviceCounts, HistoryDay } from '../types.js';
import { api } from '../service/api.js';
import { t } from '../service/i18n.js';

const LINES = 2000;  // as many as the integration keeps
type View = 'events' | 'writes' | 'check' | 'log';
const VIEWS: [View, string, string][] = [['events', 'ui.log.events', 'Gebeurtenissen'], ['writes', 'ui.log.seg_writes', 'Schrijfacties'], ['check', 'ui.log.seg_check', 'Plan'], ['log', 'ui.log.lines', 'Log']];
// how a device is connected, in words
const LINKS: Record<string, string> = { offline: 'Offline', local: 'Lokaal (broker)', zensdk: 'Lokaal (zenSDK)', cloud: 'Zendure-cloud, nog niet lokaal gekoppeld', ble: 'Bluetooth' };

// "Diagnostics": events, writes per device, plan against reality and the log, one at a time behind a segment control; fetched while the tab is open.
export class ZmLog extends LitElement {
  @property({ attribute: false }) days: HistoryDay[] = [];
  @state() private _lines: LogLine[] = [];
  @state() private _devices: DeviceCounts[] = [];
  @state() private _view: View = 'events';
  private _timer = 0;

  static styles = [
    tokens,
    css`
      :host { display: block; }
      .bar { display: flex; align-items: center; gap: 10px; margin: 18px 0 10px; }
      /* the segment control of the Solar tab */
      .seg { margin-left: auto; display: inline-flex; background: var(--zm-card-2); border: 1px solid var(--zm-border); border-radius: 999px; padding: 3px; gap: 2px; }
      .seg button { border: none; border-radius: 999px; padding: 6px 15px; font-family: var(--zm-font-display); font-weight: 500; font-size: var(--zm-fs-m); background: transparent; color: var(--zm-text-dim); cursor: pointer; }
      .seg button[aria-pressed='true'] { background: var(--zm-primary); color: #fff; }
      h3 { margin: 0; font-family: var(--zm-font-display); font-weight: 600; font-size: var(--zm-fs-l); color: var(--zm-text); }
      .copy { font-family: var(--zm-font-body); font-size: var(--zm-fs-m); color: var(--zm-text); background: var(--zm-card); border: 1px solid var(--zm-border); border-radius: 10px; padding: 6px 14px; cursor: pointer; }
      .card { background: var(--zm-card); border: 1px solid var(--zm-border); border-radius: 20px; box-shadow: var(--zm-shadow); padding: 10px 14px; overflow: auto; max-height: calc(100vh - 250px); }
      .line { display: grid; grid-template-columns: 70px 70px 190px 1fr; gap: 10px; padding: 2px 0; font-family: ui-monospace, Consolas, monospace; font-size: 12px; color: var(--zm-text); white-space: pre-wrap; word-break: break-word; }
      .line span:not(:last-child) { color: var(--zm-text-dim); }
      .WARNING span:nth-child(2) { color: #f5a623; }
      .ERROR span:nth-child(2), .CRITICAL span:nth-child(2) { color: #e8645a; }
      table { width: 100%; border-collapse: collapse; font-family: var(--zm-font-body); font-size: var(--zm-fs-m); color: var(--zm-text); }
      th, td { text-align: right; padding: 4px 8px; }
      th { color: var(--zm-text-dim); font-weight: 500; }
      th:first-child, td:first-child, th:last-child, td:last-child { text-align: left; }
      th.link, td.link { text-align: left; }
      .diff { color: var(--zm-text-dim); }
      .hint { font-family: var(--zm-font-body); font-size: var(--zm-fs-m); color: var(--zm-text-dim); }
      .empty { padding: 48px; text-align: center; color: var(--zm-text-faint); font-family: var(--zm-font-body); }
      @media ${phone} {
        .bar { flex-wrap: wrap; margin: 6px 4px 10px; }
        .copy { margin-left: auto; min-height: 38px; }
        .seg { margin-left: 0; width: 100%; }
        .seg button { flex: 1 1 auto; min-height: 38px; padding: 6px 4px; }
        /* a line: its time, level and part on top, the text under them over the full width */
        .line { grid-template-columns: auto auto minmax(0, 1fr); gap: 0 10px; padding: 6px 0; border-bottom: 1px solid var(--zm-border-2); }
        .line span:last-child { grid-column: 1 / -1; }
        th, td { white-space: nowrap; }
      }
      @media ${foldWide} { .bar { margin: 6px 0 10px; } .seg button { min-height: 36px; } .card { max-height: calc(100vh - 200px); } .line { grid-template-columns: 70px 70px 120px 1fr; } }
    `,
  ];

  connectedCallback() { super.connectedCallback(); void this._fetch(); this._timer = window.setInterval(() => void this._fetch(), 2000); }
  disconnectedCallback() { super.disconnectedCallback(); window.clearInterval(this._timer); }

  private async _fetch() {
    // only the lines numbered after the last one shown
    const reply = await api.getLog(this._lines[this._lines.length - 1]?.n ?? 0).catch(() => null);
    if (!reply) return;
    this._devices = reply.devices;
    if (reply.lines.length) this._lines = [...this._lines, ...reply.lines].slice(-LINES);
  }

  private _text(l: LogLine): string {
    return `${new Date(l.t * 1000).toLocaleTimeString()} ${l.level} ${l.name} ${l.msg}`;
  }

  // a list of lines, newest first
  private _card(lines: LogLine[]) {
    if (!lines.length) return html`<div class="card empty">${t('ui.log.empty', 'Nog geen regels.')}</div>`;
    return html`<div class="card">${[...lines].reverse().map((l) => html`<div class="line ${l.level}"><span>${new Date(l.t * 1000).toLocaleTimeString()}</span><span>${l.level}</span><span>${l.name}</span><span>${l.msg}</span></div>`)}</div>`;
  }

  // expected and measured of one day, with the difference
  private _cell(plan: number, real: number, digits: number) {
    return html`<td>${plan.toFixed(digits)} / ${real.toFixed(digits)} <span class="diff">(${real >= plan ? '+' : ''}${(real - plan).toFixed(digits)})</span></td>`;
  }

  // the chosen part: its title and what it shows
  private _part(): [string, unknown] {
    switch (this._view) {
      case 'events': return [t('ui.log.events', 'Gebeurtenissen'), this._card(this._lines.filter((l) => l.name === 'event'))];
      case 'writes': return [t('ui.log.writes', 'Schrijfacties, laatste 24 uur'), html`
        ${this._devices.length ? html`<div class="card"><table>
          <tr><th>${t('ui.log.device', 'Apparaat')}</th><th class="link">${t('ui.log.connection', 'Verbinding')}</th><th>zenSDK</th><th>${t('ui.log.rejected', 'Afgewezen')}</th><th>${t('ui.log.failed', 'Mislukt')}</th><th>MQTT</th><th>Bluetooth</th><th>${t('ui.log.error', 'Laatste fout')}</th></tr>
          ${this._devices.map((d) => html`<tr><td>${d.name}</td><td class="link">${t(`ui.log.link_${d.connection}`, LINKS[d.connection])}</td><td>${d.zensdk ?? 0}</td><td>${d.rejected ?? 0}</td><td>${d.failed ?? 0}</td><td>${d.mqtt ?? 0}</td><td>${d.ble ?? 0}</td><td>${d.error}</td></tr>`)}
        </table></div>` : html`<div class="card empty">${t('ui.log.no_devices', 'Geen apparaten.')}</div>`}`];
      case 'check': {
        const planned = this.days.filter((d) => d.plan).reverse();
        return [t('ui.log.check', 'Plan tegenover werkelijkheid'), html`
        ${planned.length ? html`<div class="card"><table>
          <tr><th>${t('ui.log.day', 'Dag')}</th><th>${t('ui.log.load', 'Verbruik')} kWh</th><th>${t('ui.log.solar', 'Zon')} kWh</th><th>${t('ui.log.import', 'Afname')} kWh</th><th>${t('ui.log.export', 'Teruglevering')} kWh</th><th>${t('ui.log.cost', 'Kosten')} €</th><th></th></tr>
          ${planned.map((d) => html`<tr><td>${d.day}</td>${this._cell(d.plan!.load, d.load, 1)}${this._cell(d.plan!.solar, d.solar, 1)}${this._cell(d.plan!.import, d.net, 1)}${this._cell(d.plan!.export, d.export, 1)}${this._cell(d.plan!.cost, d.cost, 2)}<td></td></tr>`)}
        </table></div>` : html`<div class="card empty">${t('ui.log.check_none', 'Nog geen dag met een plan van middernacht.')}</div>`}`];
      }
      case 'log': return [t('ui.log.lines', 'Log'), this._card(this._lines.filter((l) => l.name !== 'event'))];
    }
  }

  render() {
    const [title, content] = this._part();
    return html`
      <div class="bar">
        <h3>${title}</h3>
        ${this._view === 'check' ? html`<span class="hint">${t('ui.log.check_hint', 'verwacht om middernacht / gemeten (verschil)')}</span>` : nothing}
        ${this._view === 'log' ? html`<button class="copy" @click=${() => navigator.clipboard.writeText(this._lines.map((l) => this._text(l)).join('\n'))}>${t('ui.log.copy', 'Kopiëren')}</button>` : nothing}
        <div class="seg">${VIEWS.map(([id, key, label]) => html`<button aria-pressed=${this._view === id} @click=${() => (this._view = id)}>${t(key, label)}</button>`)}</div>
      </div>
      ${content}
    `;
  }
}

if (!customElements.get('zm-log')) customElements.define('zm-log', ZmLog);
