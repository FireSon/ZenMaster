import { LitElement, html, css, nothing } from 'lit';
import { property, state } from 'lit/decorators.js';
import { tokens } from '../tokens.js';
import { ZendureBle } from '../service/ble.js';
import { byKind } from '../service/drivers.js';
import { t } from '../service/i18n.js';
import { api } from '../service/api.js';

// the steps Home Assistant reports while it pairs a device; value is the attempt or the longest wait in seconds
const STEPS: Record<string, string> = {
  retry: 'Geen verbinding, poging {value}…',
  connected: 'Verbonden; wifi en broker versturen…',
  switch: 'Het apparaat schakelt over naar wifi (max. {value} s)…',
  wait: 'Wachten tot het apparaat zich op de broker meldt (max. {value} s)…',
  login: 'Inloggen op de broker testen…',
  login_ok: 'De broker laat het apparaat toe.',
};

// the text of an error; a connection to Home Assistant that is lost holds it one level deeper
const reason = (e: any): string => e?.message ?? e?.error?.message ?? String(e);
const CONNECTION_LOST = 3;  // its code in home-assistant-js-websocket
// why a pairing stopped, in the user's language when its code has a text; Home Assistant's own words start with the device's name
const why = (e: any, broker: string): string => t(`ui.ble.err_${e?.code ?? e?.error?.code}`, reason(e), { name: reason(e).split(':')[0], broker });

// BLE onboarding: provisions a Zendure (WiFi + MQTT broker) over Web Bluetooth or over Home Assistant's own Bluetooth, then registers it.
// The broker is ZenMaster's own (or the configured one); the network name and password are typed here and not stored in HA.
export class ZmBleOnboard extends LitElement {
  @property({ attribute: false }) config: any = null;
  @property() bleName = '';
  @property() driverId = '';
  @property() sn = '';  // the device Home Assistant's Bluetooth provisions
  @state() private _log: string[] = [];
  @state() private _busy = false;
  @state() private _done = false;
  @state() private _seconds: number | null = null;  // how long the running step takes, null when none runs
  @state() private _route: 'web' | 'ha' = ZendureBle.available() ? 'web' : 'ha';  // whose Bluetooth talks to the device

  private _ble = new ZendureBle();

  private get _driver(): any {
    const drivers = byKind(this.config, 'ZendureDriver');
    return drivers[this.driverId] ?? Object.values(drivers)[0] ?? {};
  }
  private get _iotUrl(): string { return this._driver.broker_host ?? ''; }
  // the browser remembers the network name and its password
  @state() private _ssid = (() => { try { return localStorage.getItem('zm-ble-ssid') ?? ''; } catch { return ''; } })();
  @state() private _pwd = (() => { try { return localStorage.getItem('zm-ble-psw') ?? ''; } catch { return ''; } })();

  @state() private _show = false;  // the password readable

  static styles = [
    tokens,
    css`
      :host { display: block; }
      .pop-bg { position: fixed; inset: 0; background: rgba(20,18,14,0.34); backdrop-filter: blur(2px); display: flex; align-items: center; justify-content: center; z-index: 200; padding: 20px; }
      .pop { background: var(--zm-card); border: 1px solid var(--zm-border); border-radius: 20px; box-shadow: 0 24px 60px rgba(0,0,0,0.28); padding: 20px 22px; width: 380px; max-width: 100%; animation: zm-rise 0.22s ease both; }
      .head { display: flex; align-items: center; gap: 10px; margin-bottom: 14px; }
      .head h3 { margin: 0; flex: 1 1 auto; font-family: var(--zm-font-display); font-weight: 600; font-size: var(--zm-fs-l); color: var(--zm-text); }
      .x { flex: none; border: none; background: var(--zm-card-2); width: 30px; height: 30px; border-radius: 50%; cursor: pointer; color: var(--zm-text-dim); display: flex; align-items: center; justify-content: center; }
      .row { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
      .row label { font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 700; text-transform: uppercase; letter-spacing: 0.03em; color: var(--zm-text-faint); }
      .tabs { display: flex; gap: 4px; background: var(--zm-card-2); border-radius: 12px; padding: 3px; margin-bottom: 8px; }
      .tabs button { flex: 1 1 0; border: none; border-radius: 9px; padding: 6px 4px; background: transparent; color: var(--zm-text-dim); font-family: var(--zm-font-body); font-size: var(--zm-fs-s); font-weight: 800; cursor: pointer; }
      .tabs button[aria-selected='true'] { background: var(--zm-primary); color: #fff; }
      .tabs button:disabled { opacity: 0.45; cursor: default; }
      .hint { font-family: var(--zm-font-body); font-size: var(--zm-fs-m); color: var(--zm-text-dim); margin: 4px 0 12px; word-break: break-all; }
      input.zin { width: 100%; background: var(--zm-card); color: var(--zm-text); border: 1px solid var(--zm-border); border-radius: 7px; font-family: var(--zm-font-body); font-weight: 700; font-size: var(--zm-fs-m); padding: 4px 9px; box-sizing: border-box; }
      .psw { position: relative; }
      .psw input { padding-right: 38px; }
      .psw input.masked { -webkit-text-security: disc; }
      .psw button { position: absolute; right: 0; top: 0; bottom: 0; width: 36px; border: none; background: none; color: var(--zm-text-dim); cursor: pointer; display: flex; align-items: center; justify-content: center; }
      .psw button[aria-pressed='true'] { color: var(--zm-primary); }
      .btn { width: 100%; border: none; border-radius: 11px; background: var(--zm-primary); color: #fff; font-family: var(--zm-font-display); font-weight: 600; font-size: var(--zm-fs-m); padding: 11px; cursor: pointer; box-shadow: 0 2px 8px var(--zm-primary-soft); }
      .btn:disabled { opacity: 0.5; cursor: default; }
      .log { margin-top: 12px; max-height: 220px; overflow: auto; background: var(--zm-card-2); border-radius: 10px; padding: 8px 10px; font-family: ui-monospace, monospace; font-size: var(--zm-fs-s); color: var(--zm-text-dim); white-space: pre-wrap; word-break: break-all; }
      .unavail { font-family: var(--zm-font-body); font-size: var(--zm-fs-m); color: #e8645a; }
    `,
  ];

  private _say(m: string) { this._log = [...this._log, m]; }
  private _close() {
    if (this._done) this.dispatchEvent(new CustomEvent('zm-saved', { bubbles: true, composed: true }));  // refresh only on close, not while onboarding
    this.dispatchEvent(new CustomEvent('close', { bubbles: true, composed: true }));
  }

  private async _start() {
    this._busy = true; this._log = []; this._done = false;
    // the keyboard of a phone leaves a space behind a word, which is not seen in the field and names another network
    this._ssid = this._ssid.trim();
    const iotUrl = this._iotUrl, ssid = this._ssid, pwd = this._pwd;
    if (pwd !== pwd.trim()) this._say(t('ui.ble.log_psw_space', 'Let op: er staat een spatie voor of achter het wachtwoord.'));
    try { localStorage.setItem('zm-ble-ssid', ssid); localStorage.setItem('zm-ble-psw', pwd); } catch { /* private window */ }
    if (this._route === 'ha') return this._startHa(ssid, pwd);
    const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
    const token = Array.from({ length: 16 }, () => chars[Math.floor(Math.random() * chars.length)]).join('');
    const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
    let paired = '';
    // the device answers the network with a result: anything but 0 is that it did not get onto it, which ends the waiting
    let refuse: (e: Error) => void = () => {};
    const refused = new Promise<never>((_, reject) => (refuse = reject));
    refused.catch(() => undefined);
    // what goes to the device, with the Wi-Fi password and the token masked, so the log can be shown or shared
    this._ble.onSend = (m) => this._say('→ ' + JSON.stringify(m, (k, v) => (k === 'password' || k === 'token' ? '***' : v)));
    this._ble.onMessage = (m) => {
      // the own broker lets this device in from its new address for 10 minutes
      if (m?.deviceId && m.deviceId !== paired) { paired = m.deviceId; void api.command('zendure_pair', { device_id: paired }).catch(() => undefined); }
      if (m?.method === 'BLESPP') void this._ble.write({ method: 'BLESPP_OK' });
      if (m?.method === 'Token' && m.result) refuse(new Error(t('ui.ble.refused', 'het apparaat komt niet op de wifi; controleer het netwerk en het wachtwoord')));
      this._say('← ' + (typeof m === 'string' ? m : JSON.stringify(m)));
    };
    try {
      this._say(t('ui.ble.log_broker', 'Broker: {url}', { url: iotUrl || t('ui.ble.empty', '(leeg)') }));
      this._say(t('ui.ble.log_connecting', 'Verbinden… (kies het apparaat in de browser)'));
      await this._ble.connect(this.bleName || undefined);
      this._say(t('ui.ble.log_connected', 'Verbonden: {name}', { name: this._ble.name || '?' }));
      await sleep(2000);
      await this._ble.write({ messageId: 101, method: 'deviceInfo', slaveSN: 'jump', timeZone: 'GMT+08:00' });
      await sleep(2000);
      // a configured broker that does not let the device in stops the pairing here, before the device leaves where it is
      if (paired) {
        if (this._driver.mqtt_connection === 'external') this._say(t('ui.ble.step_login', STEPS.login));
        if (((await api.command('zendure_login', { sn: this.sn, device_id: paired })) as any)?.tested) this._say(t('ui.ble.step_login_ok', STEPS.login_ok));
      }
      await this._ble.write({ AM: 3, homeId: 64847, iotUrl, messageId: 1002, method: 'token', password: pwd, ssid, timeZone: 'GMT+08:00', token });
      await sleep(2000);
      // station switches it over; a device that is already gone from Bluetooth may be on its way to the network
      try {
        if (!this._ble.connected) { this._say(t('ui.ble.log_reconnect_station', 'Herverbinden voor station…')); await this._ble.reconnect(); }
        this._say(t('ui.ble.log_station', 'Station-command versturen…'));
        await this._ble.write({ messageId: 1003, method: 'station' });
      } catch (e: any) {
        this._say(t('ui.ble.log_gone', 'Bluetooth is weg, het apparaat schakelt mogelijk al om ({error})', { error: reason(e) }));
      }
      this._say(t('ui.ble.log_provisioned', 'Provisioning verstuurd; 25 s wachten terwijl het apparaat omschakelt…'));
      await Promise.race([sleep(25000), refused]);
      // done once Home Assistant sees the device on the broker or the network
      this._say(t('ui.ble.step_wait', STEPS.wait, { value: 90 }));
      await Promise.race([this._arrived(), refused]);
      this._say(t('ui.ble.step_done', 'Klaar: het apparaat is verbonden.'));
      this._done = true;
    } catch (e: any) {
      this._say(t('ui.ble.log_error', 'Fout: {error}', { error: why(e, this._iotUrl) }));
    } finally {
      this._ble.disconnect();
      this._busy = false;
    }
  }

  // answers once Home Assistant sees the device; a connection to Home Assistant lost meanwhile, as when the phone sleeps, is asked again
  private async _arrived() {
    const deadline = Date.now() + 90000;
    for (;;) {
      try {
        await api.command('zendure_arrived', { sn: this.sn });
        return;
      } catch (e: any) {
        if (e?.error?.code !== CONNECTION_LOST || Date.now() > deadline) throw e;
        await new Promise((r) => setTimeout(r, 2000));
      }
    }
  }

  // Home Assistant's Bluetooth does the same sequence in one call: it tells each step, and answers once the device is on the broker or with why it is not
  private async _startHa(ssid: string, pwd: string) {
    this._seconds = 0;
    const timer = setInterval(() => (this._seconds! += 1), 1000);
    try {
      this._say(t('ui.ble.log_broker', 'Broker: {url}', { url: this._iotUrl || t('ui.ble.empty', '(leeg)') }));
      this._say(t('ui.ble.log_ha', 'Home Assistant verbindt via Bluetooth…'));
      await api.provision({ sn: this.sn, ssid, password: pwd }, ({ step, value }) => {
        this._say(t(`ui.ble.step_${step}`, STEPS[step], { value }));
        this._seconds = 0;
      });
      this._say(t('ui.ble.step_done', 'Klaar: het apparaat is verbonden.'));
      this._done = true;
    } catch (e: any) {
      this._say(t('ui.ble.log_error', 'Fout: {error}', { error: why(e, this._iotUrl) }));
    } finally {
      clearInterval(timer);
      this._seconds = null;
      this._busy = false;
    }
  }

  render() {
    const available = ZendureBle.available();
    const web = this._route === 'web';
    return html`
      <div class="pop-bg" @click=${this._close}>
        <div class="pop" @click=${(e: Event) => e.stopPropagation()}>
          <div class="head">
            <h3>${t('ui.ble.title', 'Apparaat koppelen via Bluetooth')}</h3>
            <button class="x" @click=${this._close}><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"></path></svg></button>
          </div>
          <div class="tabs">
            <button aria-selected=${web} ?disabled=${!available || this._busy} @click=${() => (this._route = 'web')}>${t('ui.ble.route_web', 'Deze browser')}</button>
            <button aria-selected=${!web} ?disabled=${this._busy} @click=${() => (this._route = 'ha')}>${t('ui.ble.route_ha', 'Home Assistant')}</button>
          </div>
          <div class="hint">${web ? t('ui.ble.hint_web', 'Via de Bluetooth van dit apparaat; houd het naast de accu.') : t('ui.ble.hint_ha', 'Via de Bluetooth van Home Assistant of een Bluetooth-proxy.')}</div>
          ${!available ? html`<div class="unavail">${t('ui.ble.unavailable', 'Web Bluetooth is hier niet beschikbaar. Vereist HTTPS (of localhost) en Chrome/Edge.')}</div>` : nothing}
          <div class="hint">${t('ui.ble.broker', 'Broker')}: ${this._iotUrl || t('ui.ble.no_url', '(onbekend)')}${this.bleName ? ' · ' + this.bleName : ''}</div>
          <div class="row">
            <label>${t('ui.ble.wifi_ssid', 'Wifi-netwerk')}</label>
            <input class="zin" type="text" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" .value=${this._ssid} @input=${(e: Event) => (this._ssid = (e.target as HTMLInputElement).value)} />
          </div>
          <div class="row">
            <label>${t('ui.ble.wifi_psw', 'Wifi-wachtwoord')}</label>
            <!-- a text field masked by its style: in a password field the browser can fill in a password of its own -->
            <div class="psw">
              <input class="zin ${this._show ? '' : 'masked'}" type="text" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck="false" .value=${this._pwd} @input=${(e: Event) => (this._pwd = (e.target as HTMLInputElement).value)} />
              <button type="button" aria-pressed=${this._show} title=${t('ui.ble.show_psw', 'Wachtwoord tonen')} aria-label=${t('ui.ble.show_psw', 'Wachtwoord tonen')} @click=${() => (this._show = !this._show)}><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"></path><circle cx="12" cy="12" r="3"></circle></svg></button>
            </div>
          </div>
          <button class="btn" ?disabled=${this._busy || !this._ssid || !this._iotUrl} @click=${this._done ? this._close : this._start}>${this._busy ? t('ui.ble.busy', 'Bezig…') : this._done ? t('ui.common.close', 'Sluiten') : t('ui.ble.connect', 'Verbinden')}</button>
          ${this._log.length ? html`<div class="log">${this._log.join('\n')}${this._seconds === null ? nothing : ` ${this._seconds} s`}</div>` : nothing}
        </div>
      </div>
    `;
  }
}

if (!customElements.get('zm-ble-onboard')) customElements.define('zm-ble-onboard', ZmBleOnboard);
