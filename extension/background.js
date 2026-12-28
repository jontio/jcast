/* jcast background script: pairing, and the connection to the TV for the
 * extension's own pages (the toolbar menu and the settings page).
 *
 * Video pages hold their own connections (content/main.js): Firefox on
 * Android stops this script, and the whole of the extension's own process,
 * whenever Android asks it to, and casting must not stop with it. Video pages
 * still come here to open the settings page, and a player in a frame of its
 * own talks to the page around it through here ('relay').
 *
 * Since it can be stopped at any moment, it keeps nothing that cannot be
 * rebuilt: settings live in storage and the TV connection is simply opened
 * again. Opening it, and getting it back quickly, is link.js.
 */
'use strict';

const { PROTOCOL, DEFAULT_PORT } = JCastLink;

const state = {
  tv: null,                                  // { host, port, token, name, client, device }
  settings: { casting: false, mutePhone: true },
  link: 'offline',                           // offline | connecting | online | rejected | version
  status: null,
};
const ports = new Set();
let pairing = null;
const knockId = Math.random().toString(36).slice(2, 10);   // see JCastLink.addresses

const ready = browser.storage.local.get(['tv', 'settings', 'knocks']).then((saved) => {
  state.tv = saved.tv || null;
  Object.assign(state.settings, saved.settings || {});
  // Knocking (see link.js) is trusted once it has worked in this very browser version.
  link.proven = saved.knocks === navigator.userAgent;
});

function linkInfo() {
  return { state: state.tv ? state.link : 'unpaired', paired: !!state.tv,
           receiver: state.tv ? (state.tv.name || state.tv.host) : '' };
}

function broadcast(message) {
  for (const port of ports) {
    try { port.postMessage(message); } catch (e) { ports.delete(port); }
  }
}


// --------------------------------------------------------------- TV link

const link = new JCastLink.Link({
  where: () => JCastLink.addresses(state.tv, knockId),
  /* Is anything answering there? We may not read the reply, and do not need to. */
  knock(url, done) {
    const stop = new AbortController();
    fetch(url, { mode: 'no-cors', cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer', signal: stop.signal })
      .then(() => done(true), () => done(false));
    return () => stop.abort();
  },
  open: (url) => new WebSocket(url),
  hello: () => ({ t: 'hello', v: PROTOCOL, token: state.tv.token, name: state.tv.device,
                  ext: browser.runtime.getManifest().version, via: 'menu', k: knockId }),
  setTimeout: (fn, ms) => setTimeout(fn, ms),
  clearTimeout: (id) => clearTimeout(id),
  now: () => Date.now(),
  onState(next) {
    state.link = next;
    if (next !== 'online') state.status = null;
    broadcast({ type: 'link', link: linkInfo() });
  },
  onMessage: onTvMessage,
  onProven: () => browser.storage.local.set({ knocks: navigator.userAgent }),
});

/* The TV is wanted while there is one and one of the extension's own pages is
 * open, and it is only worth trying for while someone can see one. Video pages
 * do not count: they have connections of their own. With no page open we let
 * go of it, and Firefox can unload us. */
function wantLink() {
  let open = false, looking = false;
  for (const port of ports) {
    if (port.name === 'jcast-tab') continue;
    open = true;
    looking = looking || port.jcastLooking;
  }
  link.want(!!state.tv && open);
  link.look(looking);
}

function onTvMessage(m) {
  if (m.t === 'welcome') {
    if (m.receiver && state.tv && state.tv.name !== m.receiver) {
      state.tv.name = m.receiver;
      browser.storage.local.set({ tv: state.tv });
    }
  } else if (m.t === 'status') {
    state.status = m;
    broadcast({ type: 'status', status: m });
  } else if (m.t === 'error') {
    broadcast({ type: 'tv-error', error: m });
  }
}

function sendToTv(msg) {
  link.send(msg);
}

// The phone's network has come back: do not wait out a pause between attempts.
addEventListener('online', () => link.nudge());

// ------------------------------------------------------------- tabs, UI

browser.runtime.onConnect.addListener((port) => {
  port.jcastLooking = true;                  // a tab says otherwise when it goes to the background; the popup and
  ports.add(port);                           // the settings page are only open while someone looks at them
  port.onDisconnect.addListener(() => {
    ports.delete(port);
    wantLink();
  });
  port.onMessage.addListener((m) => ready.then(() => onPortMessage(m, port)));
  ready.then(() => {
    if (!ports.has(port)) return;
    if (port.name === 'jcast-tab') {         // a video page, here only to relay (see content/main.js)
      port.postMessage({ type: 'hello' });
      return;
    }
    port.postMessage({ type: 'settings', settings: state.settings });
    port.postMessage({ type: 'link', link: linkInfo() });
    if (state.status && state.link === 'online') port.postMessage({ type: 'status', status: state.status });
    wantLink();
    link.nudge();                            // a page has just opened: a good moment to try, or to check
  });
});

function onPortMessage(m, port) {
  if (m.type === 'cmd') {
    sendToTv(m.msg);
  } else if (m.type === 'looking') {         // a tab came to the front or went to the background
    if (!ports.has(port)) return;
    port.jcastLooking = !!m.on;
    wantLink();
    if (m.on) link.nudge();                  // someone is back: try now, or check the TV is still there
  } else if (m.type === 'relay') {           // between the frames of one tab: a player in a frame of its own
    const tab = tabOf(port);                 // and the page around it (see content/main.js)
    if (tab === null) return;
    for (const other of ports) {
      if (other === port || tabOf(other) !== tab) continue;
      try { other.postMessage(m); } catch (e) { ports.delete(other); }
    }
  } else if (m.type === 'set-settings') {
    saveSettings(m.settings);
  } else if (m.type === 'open-settings') {
    browser.runtime.openOptionsPage();
  }
  // 'hb' needs no action: receiving it is what keeps this script loaded.
}

function tabOf(port) {
  return port.sender && port.sender.tab ? port.sender.tab.id : null;
}

function saveSettings(change) {
  Object.assign(state.settings, change);
  browser.storage.local.set({ settings: state.settings });
  broadcast({ type: 'settings', settings: state.settings });
}

// Video pages change the settings in storage themselves.
browser.storage.onChanged.addListener((changes, area) => {
  if (area !== 'local' || !changes.settings) return;
  ready.then(() => {
    const next = Object.assign({ casting: false, mutePhone: true }, changes.settings.newValue || {});
    if (JSON.stringify(next) === JSON.stringify(state.settings)) return;
    state.settings = next;
    broadcast({ type: 'settings', settings: state.settings });
  });
});

// --------------------------------------------------------------- pairing

function endPairing() {
  const p = pairing;
  pairing = null;
  if (p) {
    clearTimeout(p.timer);
    try { p.sock.close(); } catch (e) { /* already gone */ }
  }
}

/* Step 1: reach the TV and ask it to show a code. */
function pairStart(host, port, device) {
  endPairing();
  return new Promise((resolve) => {
    let sock;
    try {
      sock = new WebSocket(JCastLink.addresses({ host, port }).socket);
    } catch (e) {
      resolve({ ok: false, error: 'bad_address', message: 'That does not look like an address.' });
      return;
    }
    const p = { sock, host, port, device, answer: null, timer: 0 };
    pairing = p;
    let settled = false;
    const finish = (result) => { if (!settled) { settled = true; clearTimeout(p.timer); resolve(result); } };
    p.timer = setTimeout(() => {
      finish({ ok: false, error: 'unreachable', message: 'No answer from that address.' });
      if (pairing === p) endPairing();
    }, 7000);
    sock.onopen = () => sock.send(JSON.stringify({ t: 'pair_request', name: device }));
    sock.onmessage = (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (m.t === 'pair_pending') finish({ ok: true, ttl: m.ttl });
      else if (p.answer) p.answer(m);
    };
    sock.onclose = () => {
      finish({ ok: false, error: 'unreachable', message: 'Could not reach a jcast receiver at that address.' });
      if (p.answer) p.answer({ t: 'error', code: 'closed', message: 'The connection to the TV was lost. Start again.' });
      if (pairing === p) pairing = null;
    };
    sock.onerror = () => {};
  });
}

/* Step 2: send the code the person read off the TV. */
function pairFinish(code) {
  return new Promise((resolve) => {
    const p = pairing;
    if (!p || p.sock.readyState !== 1) {
      resolve({ ok: false, error: 'pair_expired', message: 'That took too long. Start again.' });
      return;
    }
    const client = crypto.randomUUID();
    p.answer = async (m) => {
      if (m.t === 'paired') {
        p.answer = null;
        state.tv = { host: p.host, port: p.port, token: m.token, name: m.receiver, client, device: p.device };
        await browser.storage.local.set({ tv: state.tv });
        endPairing();
        link.reset();                          // this may be a different TV from the one we were talking to
        wantLink();
        broadcast({ type: 'link', link: linkInfo() });
        resolve({ ok: true, receiver: m.receiver });
      } else if (m.t === 'error') {
        p.answer = null;
        resolve({ ok: false, error: m.code, message: m.message });
      }
    };
    p.sock.send(JSON.stringify({ t: 'pair', code, client, name: p.device }));
  });
}

async function unpair() {
  state.tv = null;
  await browser.storage.local.remove('tv');
  saveSettings({ casting: false });
  wantLink();
  state.status = null;
  broadcast({ type: 'link', link: linkInfo() });
}

browser.runtime.onMessage.addListener((m) => {
  if (!m || typeof m.type !== 'string') return undefined;
  return ready.then(() => {
    switch (m.type) {
      case 'get-state':
        return { tv: state.tv && { host: state.tv.host, port: state.tv.port, name: state.tv.name, device: state.tv.device },
                 link: linkInfo(), settings: state.settings, status: state.status };
      case 'pair-start': return pairStart(String(m.host || '').trim(), Number(m.port) || DEFAULT_PORT, String(m.device || 'Phone'));
      case 'pair-finish': return pairFinish(String(m.code || ''));
      case 'pair-cancel': endPairing(); return { ok: true };
      case 'unpair': return unpair().then(() => ({ ok: true }));
      case 'set-settings': saveSettings(m.settings || {}); return { ok: true };
      case 'open-settings':                  // from a video page's button
        return browser.runtime.openOptionsPage().then(() => ({ ok: true }), () => ({ ok: false }));
      case 'retry':
        wantLink();
        link.retry();
        return { ok: true };
      case 'tv-stop':
        sendToTv({ t: 'cmd', cid: 'panel', seq: Date.now(), op: 'stop' });
        return { ok: true };
      default: return undefined;
    }
  });
});

browser.runtime.onInstalled.addListener(async (details) => {
  await ready;
  if (details.reason === 'install' && !state.tv) browser.runtime.openOptionsPage();
});
