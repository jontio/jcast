/* jcast in-page controls: the round button on a video's page and the panel it opens.
 *
 * Everything lives in a closed shadow root so the site's styles cannot reach
 * in and ours cannot leak out. This file only draws and reports taps; what
 * the taps mean is decided in main.js.
 */
(function (root) {
  'use strict';

  const ICON = '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.8" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4.5" width="18" height="12" rx="2.2"/>' +
    '<path d="M8.5 20h7"/><path d="M10.4 8.4v4.2l3.8-2.1z" fill="currentColor" stroke="none"/></svg>';

  const CSS = `
    :host { all: initial; }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    .wrap { --bg: #151b1e; --panel: #1b2327; --line: #2c373c; --text: #e9eef0; --dim: #9aa7ac;
            --accent: #3ddbb4; --ink: #06241c; --danger: #ff6b5e;
            font: 15px/1.4 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; color: var(--text); }
    .fab { position: fixed; right: 14px; bottom: calc(78px + env(safe-area-inset-bottom, 0px)); z-index: 2147483000;
           width: 48px; height: 48px; border-radius: 50%; border: 1px solid var(--line); padding: 0; cursor: pointer;
           background: rgba(21, 27, 30, .94); color: var(--text); display: grid; place-items: center;
           box-shadow: 0 4px 14px rgba(0, 0, 0, .38); transition: transform .15s, background .2s, color .2s, opacity .2s; }
    .fab:active { transform: scale(.93); }
    .fab:focus-visible, button:focus-visible, input:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .wrap[data-mode="casting"] .fab { background: var(--accent); color: var(--ink); border-color: transparent; }
    .wrap[data-mode="ready"] .fab { color: var(--accent); }
    .wrap[data-mode="off"] .fab { color: var(--dim); }
    .wrap[data-mode="trouble"] .fab::after, .wrap[data-mode="connecting"] .fab::after {
           content: ""; position: absolute; top: 3px; right: 3px; width: 11px; height: 11px; border-radius: 50%;
           border: 2px solid var(--bg); background: var(--danger); }
    .wrap[data-mode="connecting"] .fab::after { background: #f2c14e; animation: pulse 1.2s ease-in-out infinite; }
    @keyframes pulse { 50% { opacity: .35; } }
    .toast { position: fixed; right: 72px; bottom: calc(86px + env(safe-area-inset-bottom, 0px)); z-index: 2147483000;
             max-width: min(70vw, 340px); padding: 8px 13px; border-radius: 18px; background: rgba(21, 27, 30, .96);
             border: 1px solid var(--line); box-shadow: 0 4px 14px rgba(0, 0, 0, .38); font-size: 14px;
             opacity: 0; transform: translateX(8px); transition: opacity .2s, transform .2s; pointer-events: none; }
    .toast.show { opacity: 1; transform: none; }
    .toast.bad { border-color: var(--danger); }
    .scrim { position: fixed; inset: 0; z-index: 2147483001; background: rgba(0, 0, 0, .45); }
    .sheet { position: fixed; z-index: 2147483002; left: 0; right: 0; bottom: 0; background: var(--panel);
             border-radius: 18px 18px 0 0; padding: 10px 18px calc(16px + env(safe-area-inset-bottom, 0px));
             box-shadow: 0 -8px 30px rgba(0, 0, 0, .45); animation: rise .18s ease-out; }
    @keyframes rise { from { transform: translateY(24px); opacity: 0; } }
    @media (min-width: 701px) {
      .fab { right: 24px; bottom: 24px; }
      .toast { right: 84px; bottom: 32px; }
      .sheet { left: auto; right: 24px; bottom: 84px; width: 360px; border-radius: 16px; padding-bottom: 16px; }
      .scrim { background: transparent; }
      .grab { display: none; }
    }
    @media (prefers-reduced-motion: reduce) { .sheet, .fab, .toast { animation: none; transition: none; } }
    [hidden] { display: none !important; }
    .grab { width: 36px; height: 4px; border-radius: 2px; background: var(--line); margin: 0 auto 10px; }
    header { display: flex; align-items: center; gap: 12px; padding-bottom: 12px; }
    header .tv { color: var(--accent); display: grid; place-items: center; }
    header .who { flex: 1; min-width: 0; }
    .name { font-weight: 600; font-size: 16px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .link { font-size: 13px; color: var(--dim); }
    .link::before { content: ""; display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px;
                    background: var(--dim); }
    .wrap[data-link="online"] .link::before { background: var(--accent); }
    .wrap[data-link="offline"] .link::before, .wrap[data-link="rejected"] .link::before { background: var(--danger); }
    .wrap[data-link="connecting"] .link::before { background: #f2c14e; }
    .x { background: none; border: 0; color: var(--dim); width: 40px; height: 40px; border-radius: 50%; font-size: 24px;
         line-height: 1; cursor: pointer; }
    .now { border-top: 1px solid var(--line); padding: 14px 0 4px; }
    .label { font-size: 11px; letter-spacing: .12em; font-weight: 700; color: var(--accent); }
    .title { font-size: 16px; font-weight: 600; margin: 3px 0 2px; display: -webkit-box; -webkit-line-clamp: 2;
             -webkit-box-orient: vertical; overflow: hidden; }
    .meta { font-size: 13px; color: var(--dim); min-height: 18px; }
    .meta.bad { color: var(--danger); }
    .bar { height: 3px; border-radius: 2px; background: var(--line); margin-top: 9px; overflow: hidden; }
    .bar i { display: block; height: 100%; width: 0; background: var(--accent); border-radius: 2px; }
    .actions { display: flex; flex-direction: column; gap: 8px; padding: 14px 0 6px; }
    .btn { width: 100%; min-height: 46px; border-radius: 12px; border: 1px solid transparent; font: inherit; font-weight: 600;
           cursor: pointer; background: var(--accent); color: var(--ink); }
    .btn.quiet { background: transparent; color: var(--text); border-color: var(--line); }
    .btn:active { filter: brightness(.9); }
    .vol { display: flex; align-items: center; gap: 12px; padding: 10px 0 2px; color: var(--dim); font-size: 13px; }
    .vol input { flex: 1; accent-color: var(--accent); height: 28px; margin: 0; min-width: 0; }
    .vol output { width: 2.4em; text-align: right; color: var(--text); font-variant-numeric: tabular-nums; }
    .mute { background: none; border: 1px solid var(--line); color: var(--text); border-radius: 10px; min-width: 64px;
            height: 34px; font: inherit; font-size: 13px; cursor: pointer; }
    .mute[aria-pressed="true"] { background: var(--danger); border-color: transparent; color: #2b0b07; font-weight: 600; }
    footer { display: flex; justify-content: flex-end; padding-top: 8px; }
    .text { background: none; border: 0; color: var(--dim); font: inherit; font-size: 14px; padding: 8px 4px; cursor: pointer; }
  `;

  const HTML = `
    <div class="wrap" data-mode="off" data-link="offline">
      <button class="fab" type="button" aria-haspopup="dialog" aria-expanded="false" aria-label="jcast: play on TV">${ICON}</button>
      <div class="toast" role="status" aria-live="polite"></div>
      <div class="scrim" hidden></div>
      <div class="sheet" role="dialog" aria-label="jcast" hidden>
        <div class="grab"></div>
        <header>
          <div class="tv">${ICON}</div>
          <div class="who"><div class="name"></div><div class="link"></div></div>
          <button class="x" type="button" aria-label="Close">&times;</button>
        </header>
        <section class="now" hidden>
          <div class="label">ON THE TV</div>
          <div class="title"></div>
          <div class="meta"></div>
          <div class="bar"><i></i></div>
        </section>
        <div class="actions">
          <button class="btn primary" type="button"></button>
          <button class="btn quiet secondary" type="button" hidden></button>
        </div>
        <div class="vol" hidden>
          <span>TV volume</span>
          <input type="range" min="0" max="100" step="1" aria-label="TV volume">
          <output></output>
          <button class="mute" type="button" aria-pressed="false">Mute</button>
        </div>
        <footer><button class="text settings" type="button">Settings</button></footer>
      </div>
    </div>`;

  function clock(seconds) {
    if (typeof seconds !== 'number' || !isFinite(seconds) || seconds < 0) return '-:--';
    const s = Math.floor(seconds), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    const two = (n) => String(n).padStart(2, '0');
    return h ? `${h}:${two(m)}:${two(r)}` : `${m}:${two(r)}`;
  }

  const STATE_WORDS = { loading: 'Loading', playing: 'Playing', paused: 'Paused', buffering: 'Buffering',
                        ended: 'Finished', idle: 'Nothing playing', error: 'Problem' };
  const LINK_WORDS = { online: 'Connected', connecting: 'Connecting…', offline: 'Not reachable',
                       unpaired: 'Not set up', rejected: 'Needs pairing again', version: 'Needs updating' };

  /* handlers: { primary(), secondary(), volume(n), mute(), settings() } */
  function create(handlers) {
    const host = document.createElement('div');
    host.id = 'jcast-root';
    const shadow = host.attachShadow({ mode: 'closed' });
    const style = document.createElement('style');
    style.textContent = CSS;
    shadow.appendChild(style);
    // The markup is a constant from this file; parse it without touching innerHTML.
    const parsed = new DOMParser().parseFromString(HTML, 'text/html');
    shadow.appendChild(document.importNode(parsed.body.firstElementChild, true));

    const $ = (sel) => shadow.querySelector(sel);
    const wrap = $('.wrap'), fab = $('.fab'), sheet = $('.sheet'), scrim = $('.scrim'), toastEl = $('.toast');
    const volume = $('.vol input');
    let open = false, shown = null, toastTimer = 0, dragging = false, last = '';

    // Keep our taps and keys to ourselves, so the site does not also react to them.
    for (const type of ['click', 'dblclick', 'mousedown', 'mouseup', 'pointerdown', 'pointerup', 'touchstart', 'touchend',
                        'keydown', 'keyup', 'keypress', 'wheel']) {
      host.addEventListener(type, (e) => e.stopPropagation());
    }

    function setOpen(value) {
      open = value;
      sheet.hidden = scrim.hidden = !open;
      fab.setAttribute('aria-expanded', String(open));
      if (open) $('.primary').focus({ preventScroll: true });
    }
    fab.addEventListener('click', () => setOpen(!open));
    scrim.addEventListener('click', () => setOpen(false));
    $('.x').addEventListener('click', () => setOpen(false));
    sheet.addEventListener('keydown', (e) => { if (e.key === 'Escape') { setOpen(false); fab.focus(); } });
    $('.primary').addEventListener('click', () => handlers.primary());
    $('.secondary').addEventListener('click', () => handlers.secondary());
    $('.settings').addEventListener('click', () => { setOpen(false); handlers.settings(); });
    $('.mute').addEventListener('click', () => handlers.mute());
    volume.addEventListener('input', () => { dragging = true; $('.vol output').textContent = volume.value; handlers.volume(Number(volume.value)); });
    volume.addEventListener('change', () => { dragging = false; });

    function mount() {
      const parent = document.documentElement;
      if (parent && host.parentNode !== parent) parent.appendChild(host);
    }

    /* model: { show, link, receiver, mode, tv: {state,title,pos,duration,volume,muted,error}|null,
     *          headline, primary, secondary, } */
    function update(model) {
      if (model.show !== shown) {
        shown = model.show;
        if (shown) mount(); else { setOpen(false); host.remove(); }
      }
      if (!shown) return;
      if (!host.isConnected) mount();           // the site rebuilt the page around us
      const tv = model.tv;
      const key = JSON.stringify([model.link, model.receiver, model.mode, model.primary, model.secondary, model.headline,
                                  tv && [tv.state, tv.title, Math.floor(tv.pos || 0), tv.duration, tv.volume, tv.muted, tv.error]]);
      if (key === last) return;
      last = key;
      wrap.dataset.mode = model.mode;
      wrap.dataset.link = model.link;
      fab.setAttribute('aria-label', 'jcast: ' + model.headline);
      fab.title = model.headline;
      $('.name').textContent = model.receiver || 'jcast';
      $('.link').textContent = LINK_WORDS[model.link] || model.link;
      const now = $('.now');
      const busy = !!tv && tv.state !== 'idle';
      now.hidden = !busy;
      if (busy) {
        $('.title').textContent = tv.title || 'Untitled video';
        const meta = $('.meta');
        const failed = tv.state === 'error';
        meta.classList.toggle('bad', failed);
        meta.textContent = failed ? (tv.error || 'The TV could not play this video.')
          : `${STATE_WORDS[tv.state] || tv.state} · ${clock(tv.pos)}${tv.duration ? ' / ' + clock(tv.duration) : ''}`;
        const frac = tv.duration > 0 ? Math.max(0, Math.min(1, tv.pos / tv.duration)) : 0;
        $('.bar i').style.width = (frac * 100).toFixed(1) + '%';
      }
      $('.primary').textContent = model.primary;
      const second = $('.secondary');
      second.hidden = !model.secondary;
      second.textContent = model.secondary || '';
      const vol = $('.vol');
      vol.hidden = !(busy && model.link === 'online');
      if (!vol.hidden && tv) {
        if (!dragging) { volume.value = String(tv.volume); $('.vol output').textContent = String(tv.volume); }
        const mute = $('.mute');
        mute.setAttribute('aria-pressed', String(!!tv.muted));
        mute.textContent = tv.muted ? 'Muted' : 'Mute';
      }
    }

    function toast(text, bad) {
      if (!shown) return;
      toastEl.textContent = text;
      toastEl.classList.toggle('bad', !!bad);
      toastEl.classList.add('show');
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => toastEl.classList.remove('show'), bad ? 6000 : 3200);
    }

    return { update, toast, close: () => setOpen(false), get isOpen() { return open; },
             destroy() { clearTimeout(toastTimer); host.remove(); } };
  }

  root.JCastUI = { create, clock };
})(globalThis);
