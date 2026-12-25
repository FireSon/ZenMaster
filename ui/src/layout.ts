import { unsafeCSS, type ReactiveController, type ReactiveControllerHost } from 'lit';

// The small screens. Everything here stops short of a tablet (600 px wide and up) and of a mouse, so those keep their layout.
// FOLD: the inner screen of a foldable phone, the iPhone Duo first. Its size is that of a small tablet and Safari does not tell
// that it is a foldable, but its pixels are as dense as a phone's (3 per px, where a tablet has 2 or less).
const FOLD = '(pointer: coarse) and (min-resolution: 2.5dppx)';
// held upright: the phone layout with room for two columns
export const FOLD_TALL = `(min-width: 600px) and (max-width: 760px) and (min-height: 501px) and ${FOLD}`;
// held on its side: the desktop layout with a low header
export const FOLD_WIDE = `(min-width: 761px) and (max-width: 1000px) and (min-height: 501px) and (max-height: 760px) and ${FOLD}`;
// PHONE: upright, or a small one on its side: one column, the tabs at the bottom, larger touch targets.
export const PHONE = `(max-width: 599px), (max-width: 760px) and (max-height: 500px) and (pointer: coarse), ${FOLD_TALL}`;
// COMPACT: wide enough for the desktop layout but low, a large phone on its side: the same layout with a low header.
export const COMPACT = `(min-width: 761px) and (max-width: 959px) and (max-height: 500px) and (pointer: coarse), ${FOLD_WIDE}`;

// the same queries for a css`` block
export const phone = unsafeCSS(PHONE);
export const compact = unsafeCSS(COMPACT);
export const foldTall = unsafeCSS(FOLD_TALL);
export const foldWide = unsafeCSS(FOLD_WIDE);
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
