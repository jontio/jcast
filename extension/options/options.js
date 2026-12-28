/* jcast settings page: pair with a TV, and a couple of preferences. */
'use strict';

const $ = (id) => document.getElementById(id);
const LINK_WORDS = { online: 'Connected', connecting: 'Connecting…', offline: 'Not reachable',
                     rejected: 'Pair again', version: 'Update needed', unpaired: 'Not set up' };
const LINK_HELP = {
  offline: 'jcast cannot reach the TV computer. Check that it is switched on and that this device is on the same Wi-Fi.',
  rejected: 'The TV no longer recognises this device. Forget this TV, then connect and pair again.',
  version: 'This extension and the receiver on the TV computer are different versions. Update both to the latest jcast.',
};

let view = 'loading';        // paired | connect | code
let snapshot = null;

function ask(message) { return browser.runtime.sendMessage(message); }

// Updates are installed by hand, so say which one this is.
$('about').textContent = 'jcast extension ' + browser.runtime.getManifest().version;

function show(next) {
  view = next;
  $('paired').hidden = next !== 'paired';
  $('connect-form').hidden = next !== 'connect';
  $('code-form').hidden = next !== 'code';
}

function fail(id, message) {
  const el = $(id);
  el.textContent = message || '';
  el.hidden = !message;
}

function render() {
  if (!snapshot) return;
  $('mute').checked = !!snapshot.settings.mutePhone;
  if (snapshot.tv) {
    if (view !== 'paired') show('paired');
    const state = snapshot.link.state;
    $('tv-name').textContent = snapshot.tv.name || snapshot.tv.host;
    $('tv-address').textContent = snapshot.tv.host + (snapshot.tv.port === 8750 ? '' : ':' + snapshot.tv.port);
    $('tv-link').textContent = LINK_WORDS[state] || state;
    $('tv-link').dataset.state = state;
    $('tv-help').textContent = LINK_HELP[state] || '';
    $('tv-help').hidden = !LINK_HELP[state];
    $('retry').hidden = state === 'online' || state === 'connecting';
  } else if (view === 'loading' || view === 'paired') {
    show('connect');
  }
}

async function refresh() {
  snapshot = await ask({ type: 'get-state' });
  render();
}

/* Accept what people actually type: with or without http://, a port, a trailing slash. */
function parseAddress(text) {
  let host = text.trim().replace(/^[a-z]+:\/\//i, '').replace(/\/.*$/, '');
  let port = null;
  const m = host.match(/^(.*):(\d{1,5})$/);
  if (m && !m[1].includes(':')) { host = m[1]; port = Number(m[2]); }
  return { host, port };
}

$('connect-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  fail('connect-error', '');
  const typed = parseAddress($('host').value);
  if (!typed.host) { fail('connect-error', 'Enter the TV computer\'s address.'); return; }
  const port = typed.port || Number($('port').value) || 8750;
  const button = $('connect-button');
  button.disabled = true;
  button.textContent = 'Connecting…';
  const result = await ask({ type: 'pair-start', host: typed.host, port, device: $('device').value.trim() || 'Phone' });
  button.disabled = false;
  button.textContent = 'Connect';
  if (!result || !result.ok) {
    fail('connect-error', ((result && result.message) || 'Could not connect.') +
         ' Check the address, and that this device is on the same Wi-Fi as the TV computer.');
    return;
  }
  fail('code-error', '');
  $('code').value = '';
  show('code');
  $('code').focus();
});

$('code').addEventListener('input', () => {
  const digits = $('code').value.replace(/\D/g, '').slice(0, 6);
  $('code').value = digits.length > 3 ? digits.slice(0, 3) + ' ' + digits.slice(3) : digits;
});

$('code-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const code = $('code').value.replace(/\D/g, '');
  if (code.length !== 6) { fail('code-error', 'The code has six digits.'); return; }
  const button = $('code-button');
  button.disabled = true;
  const result = await ask({ type: 'pair-finish', code });
  button.disabled = false;
  if (result && result.ok) {
    await refresh();
    return;
  }
  if (result && result.error === 'pair_wrong') {
    fail('code-error', 'That code is not right. Check the TV and try again.');
    $('code').select();
  } else {
    show('connect');
    fail('connect-error', (result && result.message) || 'That did not work. Connect again to get a new code.');
  }
});

$('code-back').addEventListener('click', () => { ask({ type: 'pair-cancel' }); show('connect'); });
$('forget').addEventListener('click', async () => { await ask({ type: 'unpair' }); view = 'loading'; await refresh(); });
$('retry').addEventListener('click', () => ask({ type: 'retry' }));
$('mute').addEventListener('change', () => ask({ type: 'set-settings', settings: { mutePhone: $('mute').checked } }));

// A live connection to the background script: it pushes changes, and our
// heartbeat keeps it loaded while someone is half-way through pairing. It is
// also told whether anyone can see this page: left open in a background tab,
// it must not keep the phone trying for the TV (see link.js).
let livePort = null;
document.addEventListener('visibilitychange', () => {
  if (livePort) { try { livePort.postMessage({ type: 'looking', on: !document.hidden }); } catch (e) { /* reconnecting */ } }
});

function listen() {
  let port;
  try { port = browser.runtime.connect({ name: 'jcast-settings' }); } catch (e) { return; }
  livePort = port;
  port.postMessage({ type: 'looking', on: !document.hidden });
  port.onMessage.addListener((m) => {
    if (!snapshot) return;
    if (m.type === 'link') snapshot.link = m.link;
    else if (m.type === 'settings') snapshot.settings = m.settings;
    else return;
    if (m.type === 'link' && !!m.link.paired !== !!snapshot.tv) { refresh(); return; }
    render();
  });
  port.onDisconnect.addListener(() => { if (livePort === port) livePort = null; setTimeout(listen, 1000); });
  const beat = setInterval(() => { try { port.postMessage({ type: 'hb' }); } catch (e) { clearInterval(beat); } }, 15000);
}

(async () => {
  try {
    const info = await browser.runtime.getPlatformInfo();
    $('device').value = info.os === 'android' ? 'My phone' : 'My computer';
  } catch (e) {
    $('device').value = 'My phone';
  }
  await refresh();
  listen();
})();
