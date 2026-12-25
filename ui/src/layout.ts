import { unsafeCSS, type ReactiveController, type ReactiveControllerHost } from 'lit';

// The small screens. Everything here stops short of a tablet (600 px wide and up) and of a mouse, so those keep their layout.
// PHONE: upright, or a small one on its side: one column, the tabs at the bottom, larger touch targets.
export const PHONE = '(max-width: 599px), (max-width: 760px) and (max-height: 500px) and (pointer: coarse)';
// COMPACT: wide enough for the desktop layout but low, a large phone on its side: the same layout with a low header.
export const COMPACT = '(min-width: 761px) and (max-width: 959px) and (max-height: 500px) and (pointer: coarse)';

// the same queries for a css`` block
export const phone = unsafeCSS(PHONE);
export const compact = unsafeCSS(COMPACT);
export const handheld = unsafeCSS(`${PHONE}, ${COMPACT}`);

// follows a media query and renders its host when the answer changes: the screen turns, or the window is resized
export class Media implements ReactiveController {
  private _q: MediaQueryList;
  constructor(private _host: ReactiveControllerHost, query: string) { this._q = window.matchMedia(query); _host.addController(this); }
  get matches(): boolean { return this._q.matches; }
  private _on = () => this._host.requestUpdate();
  hostConnected() { this._q.addEventListener('change', this._on); }
  hostDisconnected() { this._q.removeEventListener('change', this._on); }
}
