/* jcast on a video's page: watches the video here, asks the TV to play it,
 * passes on what the person does (pause, play, seek, speed), and keeps this
 * page's muted copy in step with the TV.
 *
 * The decisions live in core.js, the knowledge of each site's page in
 * youtube.js and sites.js, the connection to the TV in link.js, and the
 * button in ui.js. This file connects them to the page's events.
 *
 * The page holds its own connection to the TV. The extension's background
 * script used to, but Android stops that part of Firefox when it likes, and
 * casting went with it. Settings live in the extension's storage, which pages
 * can read and write, so the background script is only needed for opening the
 * settings page and for the case below.
 *
 * A site may keep its player in a frame of its own, fetched from somewhere
 * else (Dailymotion does). The page around it cannot reach the video then,
 * so this script runs in both: the copy in the player's frame does the
 * casting, and the copy in the page tells it which video the page is about
 * and shows the button for it. They talk through the background script, which
 * passes 'relay' messages between the frames of one tab; if it does not
 * answer, the frame shows the button itself.
 */
(() => {
  'use strict';
  if (globalThis.__jcastStarted) return;
  const inFrame = window.top !== window;
  const here = globalThis.JCastSites.forPage(inFrame);
  if (!here) return;                      // a frame that is nobody's player
  globalThis.__jcastStarted = true;

  const Core = globalThis.JCastCore, Page = here.page, UI = globalThis.JCastUI, Net = globalThis.JCastLink;

  const TICK_MS = 250;
  const PAUSE_CONFIRM_MS = 160;   // a pause is passed on only if the page did not go to the background right then
  const VISIBILITY_GUARD_MS = 400;
  const HOLD_AFTER_RETURN_MS = 1500;
  const HOLD_AFTER_AD_MS = 2000;
  const PAUSE_FOR_AD_MS = 15000;  // an advert appearing this soon after a pause explains the pause
  const FRESH_MS = 1500;          // a video that has only just appeared starts from the top
  const SEEK_SEND_SPACING_MS = 120;
  const OFFLINE_PATIENCE_MS = 15000;
  const BACKGROUND_PATIENCE_MS = 5000;    // the background script answers by then, or Firefox has stopped it
  const STOPPED = 'Firefox has stopped part of jcast, so its settings cannot open. Casting still works. ' +
                  'To get the settings back, close Firefox completely and open it again.';

  const random = crypto.getRandomValues(new Uint32Array(2));
  const tracker = new Core.Tracker('tab-' + random[0].toString(36) + random[1].toString(36));
  const clock = new Core.ClockFilter();
  const follower = new Core.Follower();

  let port = null, reconnectTimer = 0;     // to the background script, only for a player in a frame (see the top)
  let relayHeard = false;                 // the background script has answered on that port
  const startedAt = performance.now();
  let dead = false;                       // the extension was reloaded or removed under us
  let loaded = false;                     // the settings have been read
  let tv = null;                          // the paired TV: { host, port, token, name, device }
  let tvLink = null;                      // our connection to it (link.js)
  // Goes with our knocks and greeting, so the TV can count which knocks of ours reached it.
  const knockId = random[0].toString(36);
  let link = { state: 'offline', paired: false, receiver: '' };
  let settings = { casting: false, mutePhone: true };
  let cur = null;                         // the video on this page right now, or null
  let curId = null, idSeenAt = 0;
  let requestedId = null;                 // the video we asked the TV for, or joined on it
  const failed = new Set();               // videos the TV could not play: these stay on the phone
  const parked = new Set();               // videos the TV dropped (stopped there, replaced, connection lost):
                                          // not cast again by themselves, but pressing play casts them again
  let lastNudgeAt = -1e9;                 // when we last told the phone's player to play or pause
  let pauseChecking = false;              // leave the phone's video alone while we work out what a pause meant
  let seenPaused = null, seenEl = null;   // paused or not, as the video's last play or pause event said
  let unseenSince = null;                 // since when the video has not been as its events said
  let attachedBoot = null;                // which run of the receiver we are mirroring (it changes if it restarts)
  let heardFromTv = false;                // a report has arrived since we (re)connected; older ones are history
  let attached = false;                   // this page's video is the one on the TV
  let explicitUntil = 0;                  // a deliberate "cast this" starts from where the phone is
  let recovering = false;                 // putting a video back after the receiver restarted
  let ownPauseUntil = 0, ownPlayUntil = 0; // we just paused/played the phone's video ourselves: not a request
  let weMuted = false;
  let selfRate = null;                    // the speed we last set on the element ourselves
  let selfSeek = null;                    // { target, until } for our own corrective seeks
  let speedSetting = null;                // the speed the person chose on the page, as last seen
  let visibilityChangedAt = -1e9, holdUntil = 0, wasAd = false;
  let offlineSince = null;
  let pauseTimer = 0, seekTimer = 0, pendingSeek = null, tickQueued = false, volumeTimer = 0, pendingVolume = null;
  let ui = null, greeted = null;
  let watched = null;                     // the video we listen to directly (see watch)
  let pagePauseAt = -1e9;                 // when a pause on this page was last passed on to the TV
  let guest = null;                       // in the page: what the player's frame wants shown, { model, at }
  let pageSent = '', pageSentAt = -1e9;

  const now = () => performance.now();

  // ---------------------------------------------------------------- the TV

  const DEFAULTS = { casting: false, mutePhone: true };
  // In a page whose player is in a frame of its own, the frame holds the connection.
  const ownsLink = !(here.framed && !inFrame);

  function linkInfo(state) {
    return { state: tv ? state : 'unpaired', paired: !!tv, receiver: tv ? (tv.name || tv.host) : '' };
  }

  function start(saved) {
    loaded = true;
    tv = saved.tv || null;
    settings = Object.assign({}, DEFAULTS, saved.settings || {});
    if (ownsLink) {
      tvLink = new Net.Link({
        where: () => Net.addresses(tv, knockId),
        /* Is anything answering there? We may not read the reply, and do not need to. */
        knock(url, done) {
          const stop = new AbortController();
          fetch(url, { mode: 'no-cors', cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer', signal: stop.signal })
            .then(() => done(true), () => done(false));
          return () => stop.abort();
        },
        open: (url) => new WebSocket(url),
        hello: () => ({ t: 'hello', v: Net.PROTOCOL, token: tv.token, name: tv.device, ext: version(), via: 'page', k: knockId }),
        setTimeout: (fn, ms) => setTimeout(fn, ms),
        clearTimeout: (id) => clearTimeout(id),
        now: () => Date.now(),
        onState: (state) => { setLink(linkInfo(state)); queueTick(); },
        onMessage: onTvMessage,
        onProven: () => store({ knocks: navigator.userAgent }),
      });
      // Knocking is trusted once it has worked in this very browser version (see link.js).
      tvLink.proven = saved.knocks === navigator.userAgent;
      tvLink.look(!document.hidden);
      tvLink.want(!!tv);
    }
    setLink(linkInfo(tvLink ? tvLink.state : 'offline'));
    tick();
  }

  function version() {
    try { return browser.runtime.getManifest().version; } catch (e) { return '?'; }
  }

  function store(values) {
    try { browser.storage.local.set(values).catch(() => {}); } catch (e) { /* the extension is gone */ }
  }

  /* Settings changed in another tab, the toolbar menu or the settings page. */
  function onStorage(changes, area) {
    if (area !== 'local' || dead) return;
    if (changes.settings) {
      const wasCasting = settings.casting;
      settings = Object.assign({}, DEFAULTS, changes.settings.newValue || {});
      if (settings.casting && !wasCasting) explicitUntil = now() + 4000;
    }
    if (changes.tv) {
      const next = changes.tv.newValue || null;
      const same = !!tv && !!next && tv.host === next.host && tv.port === next.port && tv.token === next.token;
      tv = next;
      if (tvLink && !same) {
        tvLink.want(!!tv);
        if (tv) tvLink.reset();           // paired again, perhaps with another TV
      }
      setLink(linkInfo(tvLink ? tvLink.state : 'offline'));
    }
    queueTick();
  }

  function saveSettings(change) {
    settings = Object.assign({}, settings, change);
    try {
      browser.storage.local.get('settings')
        .then((saved) => browser.storage.local.set({ settings: Object.assign({}, DEFAULTS, saved.settings || {}, change) }))
        .catch(() => {});
    } catch (e) { /* the extension is gone */ }
  }

  function onTvMessage(m) {
    if (m.t === 'welcome') {
      if (m.receiver && tv && tv.name !== m.receiver) {
        tv = Object.assign({}, tv, { name: m.receiver });
        store({ tv });
        setLink(linkInfo(tvLink.state));
      }
    } else if (m.t === 'status') {
      clock.add(m.now, now());
      tracker.onStatus(m);
      heardFromTv = true;
      judgeTv();
    } else if (m.t === 'error') {
      if (m.code === 'bad_video' && cur) leaveToPhone(cur.id, 'The TV cannot play this kind of video.', failed);
    }
    tick();
  }

  function send(cmd) {
    const msg = tracker.command(cmd, now());
    if (tvLink) tvLink.send(msg);          // if the TV is not there, the tracker sends it again later
  }

  /* Someone is looking at this page again, or not any more. Only while someone
   * is does the page try for the TV (see link.js). */
  function wake() {
    if (dead) return;
    if (tvLink) tvLink.look(!document.hidden);
    if (here.framed && !port && !document.hidden) connect();
  }

  function setLink(next) {
    const was = link.state;
    link = next;
    if (next.state === 'online' && was !== 'online') {
      clock.reset();
      offlineSince = null;
      tracker.hurry();                    // a pause tapped while we were reconnecting should not wait any longer
    } else if (next.state !== 'online') {
      heardFromTv = false;                // whatever the TV last said no longer describes it
      if (offlineSince === null) offlineSince = now();
    }
  }

  /* The settings page can only be opened by the background script. If that does
   * not answer, Android has had Firefox stop it: say so, and how to get it back. */
  function openSettings() {
    let answered = false;
    const stopped = () => { if (!answered && !dead && ui) ui.toast(STOPPED, true); answered = true; };
    const timer = setTimeout(stopped, BACKGROUND_PATIENCE_MS);
    try {
      browser.runtime.sendMessage({ type: 'open-settings' }).then((r) => {
        clearTimeout(timer);
        if (r && r.ok) answered = true; else stopped();
      }, () => { clearTimeout(timer); stopped(); });
    } catch (e) {
      clearTimeout(timer);
      stopped();
    }
  }

  // ------------------------------------------------------- the background

  /* Only a player in a frame of its own needs this: it is how the frame and
   * the page around it talk (see the top of this file). */
  function connect() {
    clearTimeout(reconnectTimer);
    reconnectTimer = 0;
    if (dead || port) return;
    let p;
    try {
      p = browser.runtime.connect({ name: 'jcast-tab' });
    } catch (e) {
      dead = true;                        // "extension context invalidated": nothing more to do on this page
      shutdown();
      return;
    }
    port = p;
    p.onMessage.addListener((m) => {
      if (m.type === 'hello') relayHeard = true;
      else if (m.type === 'relay') onRelay(m);
      tick();
    });
    p.onDisconnect.addListener(() => {
      if (port !== p) return;
      port = null;
      // The background script was unloaded; connecting wakes it again, once someone is looking.
      if (!document.hidden) reconnectTimer = setTimeout(connect, 1000);
    });
  }

  function post(message) {
    if (!port) return;
    try { port.postMessage(message); } catch (e) { /* onDisconnect will reconnect */ }
  }

  // ---------------------------------------------- a player in its own frame

  function onRelay(m) {
    if (inFrame) {
      // A page that found a video of its own does the casting itself.
      if (m.what === 'page') here.setPage(m.busy ? null : m.page);
      else if (m.what === 'tap' && typeof own[m.name] === 'function') own[m.name](m.value);
    } else if (m.what === 'ui') {
      guest = { model: m.model || {}, at: now() };
      showGuest();
    } else if (m.what === 'toast') {
      if (ui) ui.toast(String(m.text || ''), !!m.bad);
    } else if (m.what === 'close') {
      if (ui) ui.close();
    }
  }

  /* In the page: tell the player's frame which video this page is about, when
   * that changes and once a second besides (the frame may have only just
   * arrived, and it takes silence to mean the page has gone). */
  function sharePage(t) {
    const page = here.info();
    const text = JSON.stringify([page, !!cur]);
    if (text === pageSent && t - pageSentAt < 1000) return;
    pageSent = text;
    pageSentAt = t;
    post({ type: 'relay', what: 'page', page, busy: !!cur });
    // And straight to the player's frame, which needs no background script to hear it.
    for (const w of here.players()) {
      try { w.postMessage({ jcast: 'page', page, busy: !!cur }, '*'); } catch (e) { /* the frame is going */ }
    }
  }

  /* In a player's frame: the page around it says which video it is about. */
  function onWindowMessage(e) {
    const d = e.data;
    if (!d || d.jcast !== 'page' || !here.from(e)) return;
    here.setPage(d.busy || !d.page ? null : { id: String(d.page.id || ''), title: String(d.page.title || ''), live: !!d.page.live });
  }

  /* Is the player's frame doing the casting, with us showing its button? */
  function guestActive() {
    return !!guest && !!guest.model.show && !cur && now() - guest.at < 3000;
  }

  function showGuest() {
    if (!guestActive()) return;
    if (!ui) {
      if (!document.documentElement) return;
      ui = UI.create(handlers);
    }
    ui.update(guest.model);
  }

  /* In the player's frame: the button is drawn by the page around us. */
  function remoteUi() {
    let last = '', sentAt = -1e9;
    return {
      update(model) {
        const tv = model.tv;
        const key = JSON.stringify([model, tv && Math.floor(tv.pos || 0)], (k, v) => (k === 'pos' ? undefined : v));
        const t = now();
        if (key === last && t - sentAt < 1000) return;
        last = key;
        sentAt = t;
        post({ type: 'relay', what: 'ui', model });
      },
      toast(text, bad) { post({ type: 'relay', what: 'toast', text, bad: !!bad }); },
      close() { post({ type: 'relay', what: 'close' }); },
      destroy() { post({ type: 'relay', what: 'ui', model: { show: false } }); },
      remote: true,
    };
  }

  // ------------------------------------------------------------- the video

  /* Has the TV dropped the video we asked for? Then stop mirroring it. */
  function judgeTv() {
    const s = tracker.status;
    if (!s || !tracker.settled || !requestedId) return;
    const tvId = s.video ? s.video.id : null;
    if (tvId === requestedId && s.state === 'error') {
      leaveToPhone(requestedId, 'The TV could not play this: ' + ((s.error && s.error.message) || 'unknown problem'), failed);
    } else if (tvId !== requestedId) {
      const here = cur && cur.id === requestedId;
      const why = s.state === 'idle' ? 'Stopped on the TV' : 'The TV is playing something else';
      const id = requestedId;
      requestedId = null;
      if (here && attached && s.state === 'idle' && attachedBoot && s.boot && s.boot !== attachedBoot) {
        // Nobody stopped it: the receiver restarted and forgot. Put the video
        // back on the TV from where the phone has got to. Once: this run of the
        // receiver is the one we mirror now, and if it goes idle that is a stop.
        attachedBoot = s.boot;
        explicitUntil = now() + 4000;
        recovering = true;
        return;
      }
      if (here && attached) leaveToPhone(id, why, parked);
    }
  }

  /* The TV is no longer playing this video. Pause the phone's copy (so it does
   * not burst into sound by itself), give it its sound back, and say why. */
  function leaveToPhone(id, message, list) {
    list.add(id);
    if (requestedId === id) requestedId = null;
    const here = cur && cur.id === id;
    if (here && attached) {
      attached = false;
      detach(true);
    }
    if (here && ui) ui.toast(message, list === failed);
  }

  /* Ask the TV to play this page's video.
   * A video that has only just been opened starts from the top. One that was
   * already on the phone ("Play this on the TV") starts from where the phone
   * is. Either way the TV plays: casting a video means playing it. Only when
   * putting a video back after the receiver restarted do we keep a pause. */
  function requestLoad(explicit) {
    const el = cur.el;
    const t = now();
    const fresh = !explicit && t - idSeenAt < FRESH_MS;
    let pos = 0;
    if (!cur.live && !fresh && el.readyState >= 1 && isFinite(el.currentTime)) pos = el.currentTime;
    requestedId = cur.id;
    speedSetting = Page.speedSetting();
    const rate = speedSetting !== null ? speedSetting : (selfRate === null ? el.playbackRate : 1);
    if (speedSetting === null) rememberSpeed(rate);
    send({ op: 'load', video: { id: cur.id, title: cur.title, duration: cur.duration, live: cur.live },
           pos, paused: recovering && el.paused, rate: rate > 0 ? rate : 1 });
    recovering = false;
  }

  /* A site with no speed setting of its own to ask: keep track of it for the adapter. */
  function rememberSpeed(rate) {
    if (!Page.noteRate) return;
    Page.noteRate(rate > 0 ? rate : 1);
    speedSetting = Page.speedSetting();
  }

  function attach() {
    follower.reset();
    speedSetting = Page.speedSetting();
    if (speedSetting === null) rememberSpeed(tracker.view().rate);    // joined a video already on the TV
    attachedBoot = tracker.status ? tracker.status.boot : null;
    if (greeted !== cur.id && ui) {
      greeted = cur.id;
      ui.toast('Playing on ' + (link.receiver || 'the TV'));
    }
  }

  /* Stop mirroring: give the phone its sound and normal speed back.
   * `pause` is for when the TV dropped the video, so the phone does not
   * suddenly start playing out loud by itself. */
  function detach(pause) {
    cancelPauseCheck();
    const el = Page.video();
    if (!el) return;
    if (pause && !el.paused) {
      ownPauseUntil = now() + 700;
      Page.pause();
    }
    setRate(el, Page.speedSetting() || speedSetting || 1);
    if (weMuted) {
      weMuted = false;
      el.muted = false;
    }
  }

  function setRate(el, rate) {
    rate = Math.max(0, Math.min(4, rate));
    if (rate > 0 && rate < 0.0625) rate = 0.0625;
    if (Math.abs(el.playbackRate - rate) < 1e-4) return;
    selfRate = rate;
    try { el.playbackRate = rate; } catch (e) { selfRate = null; }
  }

  function keepMuted(el) {
    if (settings.mutePhone && !el.muted) {
      el.muted = true;
      weMuted = true;
    }
  }

  function follow(t) {
    const s = tracker.status;
    if (!s || !s.video || s.video.id !== cur.id || !tracker.settled || document.hidden || pauseChecking) return;
    const el = cur.el;
    // The video was started or stopped and its event has not come through yet: the person may
    // just have pressed play or pause. Correcting it now would undo what they pressed. (An
    // event should take milliseconds; after a second, go by the video as it is.)
    if (el !== seenEl) { seenEl = el; seenPaused = el.paused; }
    if (el.paused !== seenPaused) {
      if (unseenSince === null) unseenSince = t;
      if (t - unseenSince < 1000) return;
      seenPaused = el.paused;
    }
    unseenSince = null;
    if (cur.live) {                       // live: there is no position to match, only play and pause
      const pause = s.paused && !el.paused;
      const play = !s.paused && el.paused && !el.ended && s.state !== 'ended';
      if ((pause || play) && t - lastNudgeAt > 900) {
        lastNudgeAt = t;
        // Marked as ours, like the nudges below: otherwise a pause we copied from the TV could be
        // taken for the person's and sent back, after the TV had already been started again.
        if (pause) { ownPauseUntil = t + 700; Page.pause(); } else { ownPlayUntil = t + 700; Page.play(); }
      }
      return;
    }
    follower.observeRate(el.playbackRate);
    const act = follower.step(
      { state: s.state, paused: s.paused, moving: s.moving, pos: Core.tvPosition(s, clock, t), rate: s.rate || 1 },
      { pos: el.currentTime, paused: el.paused, ended: el.ended, seeking: el.seeking, ready: el.readyState >= 1 }, t);
    if ((act.pause || act.play) && t - lastNudgeAt > 900) {   // do not nag the player every tick
      lastNudgeAt = t;
      // Mark it as ours. Comparing with the TV's state is not enough by itself: the
      // TV may have changed again by the time the page tells us about this.
      if (act.pause) { ownPauseUntil = t + 700; Page.pause(); } else { ownPlayUntil = t + 700; Page.play(); }
    }
    if (act.seek !== undefined) {
      selfSeek = { target: act.seek, until: t + 4000 };
      Page.seek(act.seek);
    }
    if (act.rate !== undefined) setRate(el, act.rate);
  }

  function noteSpeedSetting() {
    const setting = Page.speedSetting();
    if (setting === null) return;
    const previous = speedSetting;
    speedSetting = setting;
    if (!attached || previous === null) return;
    const want = Core.intent.rate(tracker.view(), setting, previous, context());
    if (want) send(Object.assign({ op: 'set' }, want));
  }

  function context() {
    const t = now();
    return {
      hidden: document.hidden || t - visibilityChangedAt < VISIBILITY_GUARD_MS,
      ad: !!(cur && cur.ad) || Page.adShowing(),
      held: t < holdUntil,
      live: !!(cur && cur.live),
    };
  }

  function tick() {
    tickQueued = false;
    if (dead || !loaded) return;
    const t = now();
    cur = Page.current();
    watch(cur ? cur.el : null);
    if (here.framed && !inFrame) sharePage(t);
    const id = cur ? cur.id : null;
    if (id !== curId) {
      curId = id;
      idSeenAt = t;
      follower.reset();
      cancelPauseCheck();
    }
    const ad = !!(cur && cur.ad);
    if (wasAd && !ad) holdUntil = Math.max(holdUntil, t + HOLD_AFTER_AD_MS);
    if (ad && !wasAd && attached && t - pagePauseAt < PAUSE_FOR_AD_MS && tracker.view().paused) {
      // A site pauses its video to make room for an advert, and the advert may take a
      // moment to appear. That pause went to the TV as if the person had asked for it,
      // and nobody would ask for it back: the advert's end is not a request either.
      send({ op: 'set', paused: false });
    }
    if (ad) pagePauseAt = -1e9;
    wasAd = ad;

    const online = link.state === 'online' && heardFromTv;
    // An advert in the video's own element (YouTube's way) hides which video this is and how
    // far in, so the TV waits for it. One in an element of its own holds nothing up: the TV
    // starts, and the phone's copy joins in when its advert is over.
    if (settings.casting && online && cur && cur.onWatchPage && (!ad || cur.adAside) && !document.hidden
        && cur.id !== requestedId && !failed.has(cur.id) && !parked.has(cur.id)) {
      const s = tracker.status;
      if (tracker.settled && s.video && s.video.id === cur.id && s.state !== 'idle' && s.state !== 'error') {
        requestedId = cur.id;             // the TV is already on this video: join it rather than restart it
        holdUntil = Math.max(holdUntil, t + 800);
      } else if (tracker.settled || tracker.view().videoId !== cur.id) {
        requestLoad(t < explicitUntil);
        explicitUntil = 0;
      }
    }

    // Stay attached through a brief loss of connection, so the phone does not
    // burst into sound over a Wi-Fi hiccup; give up if the TV stays away. Time
    // spent in the background does not count: after an hour in a pocket the
    // connection is always gone, and it is back moments after the page is.
    if (attached && offlineSince !== null && !document.hidden && t - offlineSince > OFFLINE_PATIENCE_MS && cur) {
      tracker.drop();
      leaveToPhone(cur.id, 'Lost the connection to the TV', parked);
    }
    const view = tracker.view();
    const should = !!(settings.casting && link.paired && cur && requestedId === cur.id
                      && !failed.has(cur.id) && !parked.has(cur.id)
                      && view.videoId === cur.id && view.state !== 'idle' && view.state !== 'error');
    if (should !== attached) {
      attached = should;
      if (attached) attach(); else detach(false);
    }
    if (attached) {
      keepMuted(cur.el);
      noteSpeedSetting();
      if (online && !ad) follow(t);
    }
    for (const msg of tracker.resend(t)) if (tvLink) tvLink.send(msg);
    render(t);
  }

  function queueTick() {
    if (tickQueued) return;
    tickQueued = true;
    setTimeout(tick, 0);
  }

  // ---------------------------------------------------------------- events

  const mine = (e) => { const v = Page.video(); return !!v && e.target === v; };

  /* Media events can be caught on the window on their way down to the element
   * (see below), except from inside a shadow tree, which lets none of them
   * out. A video in one is listened to directly. */
  function watch(el) {
    const target = el && el.getRootNode() !== document ? el : null;
    if (target === watched) return;
    if (watched) for (const [type, fn] of listeners) watched.removeEventListener(type, fn, true);
    watched = target;
    if (watched) for (const [type, fn] of listeners) watched.addEventListener(type, fn, true);
  }

  function onPause(e) {
    if (mine(e)) seenPaused = true;
    if (!mine(e) || !attached) return;
    cancelPauseCheck();
    if (now() < ownPauseUntil) {            // the echo of our own pause
      ownPauseUntil = 0;
      return;
    }
    // Wait a moment: when the phone is locked or the browser goes to the
    // background, the site pauses the video. That is not a request to pause the TV.
    // Until we know, do not "correct" the pause by starting the video again: not for a set
    // time, but until the check below has run. On a busy page the regular tick can come first,
    // and it used to start the video again and so lose the pause.
    pauseChecking = true;
    const pausedVideo = curId;
    pauseTimer = setTimeout(() => {
      pauseChecking = false;
      const el = Page.video();
      if (!el || !attached || !el.paused) return;
      // YouTube pauses the old video when another one is opened; that pause is not about the new one.
      const playing = Page.videoData();
      if (!playing || playing.id !== pausedVideo) return;
      // The player was closed (the person left the video): the TV carries on, as it would
      // with any cast. It can be stopped from the jcast button.
      if (el.readyState === 0) return;
      const ctx = context();
      ctx.ended = el.ended;
      ctx.nearEnd = el.duration > 0 && el.duration - el.currentTime < 0.35;
      const want = Core.intent.pause(tracker.view(), ctx);
      if (want) {
        send(Object.assign({ op: 'set' }, want));
        pagePauseAt = now();
      }
    }, PAUSE_CONFIRM_MS);
  }

  function cancelPauseCheck() {
    clearTimeout(pauseTimer);
    pauseChecking = false;
  }

  function onPlay(e) {
    if (!mine(e)) return;
    seenPaused = false;
    cancelPauseCheck();
    if (now() < ownPlayUntil) {             // the echo of our own play
      ownPlayUntil = 0;
      return;
    }
    if (!attached) {
      // Pressing play on a video the TV had dropped puts it back on the TV.
      if (settings.casting && cur && parked.has(cur.id) && !document.hidden) {
        parked.delete(cur.id);
        explicitUntil = now() + 4000;
      }
      queueTick();
      return;
    }
    const want = Core.intent.play(tracker.view(), context());
    if (want) send(Object.assign({ op: 'set' }, want));
    pagePauseAt = -1e9;
  }

  function onSeeking(e) {
    if (!mine(e) || !attached) return;
    const t = now();
    const target = e.target.currentTime;
    const ctx = context();
    ctx.ours = !!selfSeek && t < selfSeek.until && Math.abs(target - selfSeek.target) < 0.5;
    const want = Core.intent.seek(tracker.view(), target, Core.tvPosition(tracker.status, clock, t), ctx);
    if (!want) return;
    // Dragging the timeline fires many of these; send the first at once and then the latest.
    pendingSeek = want.pos;
    if (!seekTimer) {
      flushSeek();
      seekTimer = setTimeout(() => { seekTimer = 0; if (pendingSeek !== null) flushSeek(); }, SEEK_SEND_SPACING_MS);
    }
  }

  function flushSeek() {
    send({ op: 'set', pos: pendingSeek });
    pendingSeek = null;
  }

  function onRateChange(e) {
    if (!mine(e)) return;
    if (selfRate !== null && Math.abs(e.target.playbackRate - selfRate) < 1e-4) {
      e.stopImmediatePropagation();       // our own small correction: the site need not hear of it
      return;
    }
    selfRate = null;
    if (Page.noteRate) Page.noteRate(e.target.playbackRate);
    noteSpeedSetting();
  }

  function onVolumeChange(e) {
    if (mine(e) && attached) keepMuted(e.target);
  }

  function onVisibility() {
    visibilityChangedAt = now();
    cancelPauseCheck();
    if (!document.hidden) {
      holdUntil = Math.max(holdUntil, visibilityChangedAt + HOLD_AFTER_RETURN_MS);
      follower.reset();
      if (offlineSince !== null) offlineSince = visibilityChangedAt;   // patience starts now
      queueTick();
    }
    wake();
  }

  function onPageShow() {                 // also fires when the page is brought back with the Back button
    if (document.hidden) return;
    wake();
    if (tvLink) tvLink.nudge();
  }

  function onOnline() {                   // the phone's network has come back: do not wait out a pause
    if (tvLink) tvLink.nudge();
  }

  const listeners = [
    ['pause', onPause], ['play', onPlay], ['seeking', onSeeking], ['ratechange', onRateChange],
    ['volumechange', onVolumeChange],
    ['playing', queueTick], ['seeked', queueTick], ['loadstart', queueTick], ['loadedmetadata', queueTick],
    ['durationchange', queueTick], ['emptied', queueTick], ['ended', queueTick], ['waiting', queueTick],
  ];
  // Media events do not bubble, but they can be caught on the way down. Listening
  // on the window means it does not matter when the site creates or swaps the element.
  for (const [type, fn] of listeners) window.addEventListener(type, fn, true);
  document.addEventListener('visibilitychange', onVisibility, true);
  window.addEventListener('pageshow', onPageShow, true);
  window.addEventListener('online', onOnline, true);
  const timer = setInterval(tick, TICK_MS);
  const heartbeat = setInterval(() => post({ type: 'hb' }), 20000);
  // An extension that is updated or removed leaves this script running with nothing behind it.
  const alive = setInterval(() => {
    try { if (browser.runtime.getManifest()) return; } catch (e) { /* fall through */ }
    dead = true;
    shutdown();
  }, 2000);

  function shutdown() {
    clearInterval(timer);
    clearInterval(heartbeat);
    clearInterval(alive);
    clearTimeout(reconnectTimer);
    if (tvLink) tvLink.want(false);
    try { browser.storage.onChanged.removeListener(onStorage); } catch (e) { /* the extension is gone */ }
    for (const [type, fn] of listeners) window.removeEventListener(type, fn, true);
    watch(null);
    document.removeEventListener('visibilitychange', onVisibility, true);
    window.removeEventListener('pageshow', onPageShow, true);
    window.removeEventListener('online', onOnline, true);
    window.removeEventListener('message', onWindowMessage);
    if (attached) detach(false);
    if (ui) ui.destroy();
  }

  // -------------------------------------------------------------------- ui

  const own = {
    primary() {                           // what it does follows what render() says it does
      if (!link.paired || link.state === 'rejected') { openSettings(); return; }
      if (cur) { failed.delete(cur.id); parked.delete(cur.id); }   // asked for by name: try (again)
      if (!settings.casting) {
        explicitUntil = now() + 4000;
        saveSettings({ casting: true });
      } else if (link.state === 'offline') {
        if (tvLink) tvLink.retry();       // "Try again"
        return;                           // the panel stays open, to show how it goes
      } else if (link.state !== 'online') {
        stopCasting();
      } else if (cur && cur.onWatchPage && !attached) {
        requestedId = null;               // "Play this on the TV": cast it from where the phone is
        explicitUntil = now() + 4000;
        queueTick();
      } else {
        stopCasting();
      }
      if (ui) ui.close();
    },
    secondary() {
      stopCasting();
      if (ui) ui.close();
    },
    volume(value) {
      pendingVolume = value;
      if (volumeTimer) return;
      volumeTimer = setTimeout(() => {
        volumeTimer = 0;
        if (pendingVolume !== null) send({ op: 'set', volume: pendingVolume });
        pendingVolume = null;
      }, 90);
    },
    mute() {
      const s = tracker.status;
      if (s) send({ op: 'set', muted: !s.muted });
    },
    settings() { openSettings(); },
  };
  // What a tap on the button does. While the player's frame is casting, the taps are its to act on.
  const handlers = {};
  for (const name of Object.keys(own)) {
    handlers[name] = (value) => (guestActive() ? post({ type: 'relay', what: 'tap', name, value }) : own[name](value));
  }

  function stopCasting() {
    if (attached) send({ op: 'stop' });
    requestedId = null;
    // Off here at once (saveSettings does that), not when the storage says so a
    // moment later: a tick in between would take the video for one that still wants casting.
    saveSettings({ casting: false });
  }

  function render(t) {
    const onVideo = !!(cur && cur.onWatchPage);
    const s = tracker.status;
    const online = link.state === 'online' && heardFromTv;
    const tvBusy = !!s && s.state !== 'idle' && online;
    const show = onVideo || (link.paired && settings.casting && tvBusy);
    // In a player's frame: if the background script is not there to pass the button to the
    // page around us (Android has had Firefox stop it), show it here, in the player.
    if (inFrame && ui && ui.remote && !relayHeard && t - startedAt > BACKGROUND_PATIENCE_MS) ui = null;
    if (guest && t - guest.at > 3000) guest = null;     // the player's frame has gone
    if (guestActive()) return;                          // it says what the button shows
    if (!ui) {
      if (!show || !document.documentElement) return;
      ui = UI.create(handlers);
    }
    const name = link.receiver || 'the TV';
    let mode, headline, primary, secondary = '';
    if (!link.paired) {
      mode = 'off'; headline = 'Set up jcast to play on your TV'; primary = 'Set up jcast';
    } else if (!settings.casting) {
      mode = link.state === 'online' ? 'ready' : 'off';
      headline = 'Play on ' + name; primary = onVideo ? 'Play this on ' + name : 'Turn casting on';
    } else if (link.state === 'rejected') {
      mode = 'trouble'; headline = name + ' no longer knows this phone'; primary = 'Pair again'; secondary = 'Turn casting off';
    } else if (link.state === 'offline') {
      mode = 'trouble'; headline = 'Cannot reach ' + name; primary = 'Try again'; secondary = 'Turn casting off';
    } else if (link.state !== 'online') {
      mode = link.state === 'connecting' ? 'connecting' : 'trouble';
      headline = link.state === 'connecting' ? 'Connecting to ' + name : 'Cannot reach ' + name;
      primary = 'Turn casting off';
    } else if (attached) {
      mode = 'casting'; headline = 'Playing on ' + name; primary = 'Stop casting';
    } else if (onVideo) {
      mode = 'ready'; headline = 'Not on the TV'; primary = 'Play this on ' + name; secondary = 'Turn casting off';
    } else {
      mode = tvBusy ? 'casting' : 'ready'; headline = 'Casting is on'; primary = 'Turn casting off';
    }
    ui.update({
      show, link: link.paired ? link.state : 'unpaired', receiver: link.paired ? name : 'jcast', mode, headline, primary, secondary,
      tv: s && online ? {
        state: s.state, title: s.video ? s.video.title : '', pos: Core.tvPosition(s, clock, t), duration: s.duration,
        volume: s.volume, muted: s.muted, error: s.error ? s.error.message : '',
      } : null,
    });
  }

  // In a player's frame the page around it draws the button, if the background script relays for us.
  if (inFrame) ui = remoteUi();
  if (here.framed) connect();
  if (inFrame) window.addEventListener('message', onWindowMessage);
  try {
    browser.storage.onChanged.addListener(onStorage);
    browser.storage.local.get(['tv', 'settings', 'knocks']).then(start, () => { dead = true; shutdown(); });
  } catch (e) {
    dead = true;
    shutdown();
  }
})();
