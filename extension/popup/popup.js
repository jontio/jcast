/* jcast toolbar popup: a quick look at the TV, and the on/off switch. */
'use strict';

const $ = (id) => document.getElementById(id);
const LINK_WORDS = { online: 'Connected', connecting: 'Connecting…', offline: 'Not reachable',
                     rejected: 'Pair again', version: 'Update needed', unpaired: 'Not set up' };
const STATE_WORDS = { loading: 'Loading', playing: 'Playing', paused: 'Paused', buffering: 'Buffering',
                      ended: 'Finished', error: 'Could not play' };
let snapshot = null;

function ask(message) { return browser.runtime.sendMessage(message); }

// Updates are installed by hand, so say which one this is.
$('about').textContent = 'jcast extension ' + browser.runtime.getManifest().version;

function render() {
  if (!snapshot) return;
  const paired = !!snapshot.tv;
  const state = snapshot.link.state;
  const casting = !!snapshot.settings.casting;
  $('tv-name').textContent = paired ? (snapshot.tv.name || snapshot.tv.host) : 'jcast';
  $('tv-link').textContent = LINK_WORDS[state] || state;
  $('tv-link').dataset.state = state;
  $('summary').textContent = !paired ? 'No TV connected yet'
    : casting ? 'Casting is on: videos you open play on the TV' : 'Casting is off';
  $('toggle').textContent = !paired ? 'Set up jcast' : casting ? 'Turn casting off' : 'Turn casting on';
  const tv = state === 'online' ? snapshot.status : null;
  const busy = !!tv && tv.state !== 'idle';
  $('now').hidden = !busy;
  $('stop').hidden = !busy;
  if (busy) {
    $('now-title').textContent = (tv.video && tv.video.title) || 'Untitled video';
    $('now-state').textContent = STATE_WORDS[tv.state] || tv.state;
  }
}

$('toggle').addEventListener('click', async () => {
  if (!snapshot) return;
  if (!snapshot.tv) { browser.runtime.openOptionsPage(); window.close(); return; }
  const casting = !snapshot.settings.casting;
  if (!casting && snapshot.status && snapshot.status.state !== 'idle') await ask({ type: 'tv-stop' });
  await ask({ type: 'set-settings', settings: { casting } });
});
$('stop').addEventListener('click', () => ask({ type: 'tv-stop' }));
$('settings').addEventListener('click', () => { browser.runtime.openOptionsPage(); window.close(); });

(async () => {
  snapshot = await ask({ type: 'get-state' });
  render();
  const port = browser.runtime.connect({ name: 'jcast-popup' });
  // The TV is only tried for while someone can see a page of ours (see link.js).
  const looking = () => { try { port.postMessage({ type: 'looking', on: !document.hidden }); } catch (e) { /* closing */ } };
  document.addEventListener('visibilitychange', looking);
  looking();
  port.onMessage.addListener((m) => {
    if (m.type === 'link') snapshot.link = m.link;
    else if (m.type === 'settings') snapshot.settings = m.settings;
    else if (m.type === 'status') snapshot.status = m.status;
    render();
  });
})();
