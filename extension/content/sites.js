/* jcast page adapters for the sites other than YouTube: Vimeo, Dailymotion,
 * Twitch, TED, the Internet Archive and BBC iPlayer.
 *
 * These pages are driven through the plain <video> element that every one of
 * their players is built on. What differs from site to site is small and is
 * all in the table below: which addresses are a video and how its key is read
 * from them (the receiver's half of that is sites.py), which of several
 * <video> elements is the real one (adverts get an element of their own), and
 * how the page's title is tidied.
 *
 * A video's key is "site:id", for example "vimeo:22439234". YouTube's keys are
 * bare ids and YouTube keeps its own adapter (youtube.js).
 */
(function (root) {
  'use strict';

  // Words that follow twitch.tv/ without being a channel. The receiver's list is the same.
  const TWITCH_PAGES = new Set(['directory', 'videos', 'search', 'settings', 'subscriptions', 'inventory', 'wallet',
    'drops', 'downloads', 'jobs', 'turbo', 'store', 'login', 'signup', 'privacy', 'p', 'u', 'user', 'team', 'moderator',
    'popout', 'embed', 'clip', 'friends', 'following', 'activate', 'prime', 'bits']);

  const first = (re, path) => { const m = re.exec(path); return m ? m[1] : null; };

  /* host:   the pages of the site (a video's own page is where the jcast button goes)
   * id:     the video a page's address is about, or null
   * frames: where the site keeps its player, if that is a frame from somewhere else (see main.js)
   * main:   the real video, where a page has more than one <video>; ads: the ones that are adverts
   * deep:   the player hides its <video> in a shadow tree
   * start:  the player's own play button, for one that gives its <video> nothing to play until that is pressed
   * live:   which ids are live broadcasts; ownTitle: the page's title says more than its sharing title
   * suffix: the site's name on the end of a title; blank: a title that is only the site's name */
  const SITES = [
    { key: 'vimeo', host: /^(?:www\.)?vimeo\.com$/,
      id(path) {
        const m = /^\/(?:channels\/[\w-]+\/|groups\/[\w-]+\/videos\/)?(\d{5,12})(?:\/([0-9a-f]{6,16}))?\/?$/.exec(path);
        return m ? m[1] + (m[2] ? '/' + m[2] : '') : null;         // the second part is an unlisted video's password
      },
      suffix: /\s+(?:on Vimeo|\| Videos & Movies on Vimeo)$/ },
    { key: 'dailymotion', host: /^(?:www\.)?dailymotion\.com$/, frames: /^geo\.dailymotion\.com$/,
      id: (path) => first(/^\/video\/([A-Za-z0-9]{5,24})(?:[_/]|$)/, path),
      main: 'video#video', ads: '.ad-video', suffix: /\s+-\s+(?:\S+\s+)?Dailymotion$/i },
    { key: 'twitch', host: /^(?:www|m)\.twitch\.tv$/,
      id(path) {
        const recording = first(/^\/videos\/(\d{5,12})\/?$/, path);
        if (recording) return 'videos/' + recording;
        const channel = (first(/^\/([A-Za-z0-9_]{3,25})\/?$/, path) || '').toLowerCase();
        return channel && !TWITCH_PAGES.has(channel) ? channel : null;
      },
      live: (id) => !id.startsWith('videos/'), ownTitle: true, suffix: /\s+-\s+Twitch$/ },
    { key: 'ted', host: /^www\.ted\.com$/,
      id: (path) => first(/^\/talks\/([a-z0-9_]{3,150})(?:\/|$)/, path),
      main: 'video#video', suffix: /\s+\|\s+TED Talk$/ },
    { key: 'archive', host: /^archive\.org$/,
      id: (path) => first(/^\/details\/([A-Za-z0-9][A-Za-z0-9._-]{0,99})(?:\/|$)/, path),
      deep: true, start: '.jw-icon-display', suffix: /\s+:\s+Free .*Internet Archive$/, blank: /^Internet Archive/i },
    { key: 'bbc', host: /^www\.bbc\.co\.uk$/, frames: /^emp\.bbc\.co(?:m|\.uk)$/,
      id: (path) => first(/^\/iplayer\/episode\/([0-9a-z]{8,12})(?:\/|$)/, path),
      deep: true, suffix: /\s+-\s+BBC iPlayer$/, blank: /^BBC iPlayer$/i },
  ];

  /* The address a page is really about. The tests serve stand-ins for these
   * sites from this computer: http://127.0.0.1:PORT/vimeo.com/123 is read as
   * https://vimeo.com/123. Nothing else is ever at such an address. */
  function effective(href) {
    const url = new URL(href);
    if (url.hostname === '127.0.0.1' || url.hostname === 'localhost') {
      const m = /^\/((?:[a-z0-9-]+\.)+[a-z]{2,})(\/.*)?$/.exec(url.pathname);
      if (m) return new URL('https://' + m[1] + (m[2] || '/') + url.search);
    }
    return url;
  }

  function siteOf(url) {
    return SITES.find((s) => s.host.test(url.hostname)) || null;
  }

  /* The key of the video an address is about, or null: not one of these
   * sites, or not a video's page. */
  function keyOf(href) {
    let url;
    try { url = effective(href); } catch (e) { return null; }
    const site = siteOf(url);
    const id = site ? site.id(url.pathname) : null;
    return id ? site.key + ':' + id : null;
  }

  function pageInfo(site) {
    const id = site.id(effective(location.href).pathname);
    if (!id) return null;
    const shared = site.ownTitle ? null : document.querySelector('meta[property="og:title"]');
    let title = ((shared && shared.content) || document.title || '').replace(site.suffix, '').trim();
    // A page that has not put its title up yet shows the site's name. Better none: the TV finds the real one.
    if (title.toLowerCase() === site.key || (site.blank && site.blank.test(title))) title = '';
    return { id: site.key + ':' + id, title, live: !!(site.live && site.live(id)) };
  }

  /* Drives one site's player. `page()` says which video this page is about:
   * { id, title, live }, or null when it is not a video's page. The result
   * answers the same questions as youtube.js. */
  function adapter(site, page) {
    let el = null, all = [], scannedAt = -1e9;
    let tucked = [], tuckedAt = -1e9;       // videos inside shadow trees, which take longer to find
    let userRate = null;                    // the speed the person chose, as far as we know it
    let pressedAt = -1e9;                   // when we last pressed the site's own play button

    function collectTucked(node, out) {
      for (const host of node.querySelectorAll('*')) {
        // Firefox lets an extension see into a closed shadow tree as well as an open one.
        const inner = host.openOrClosedShadowRoot || host.shadowRoot;
        if (!inner) continue;
        for (const v of inner.querySelectorAll('video')) out.push(v);
        collectTucked(inner, out);
      }
    }

    const isAd = (v) => !!site.ads && v.matches(site.ads);

    /* The real video is the one the site says it is; failing that the one
     * that can be seen, and the longest (adverts are short). */
    function score(v) {
      const r = v.getBoundingClientRect(), d = v.duration;
      const length = d === Infinity ? 1 : (d > 0 ? Math.min(d / 36000, 0.99) : 0);
      return (site.main && v.matches(site.main) ? 4 : 0) + (r.width * r.height > 0 ? 2 : 0) + length;
    }

    function scan() {
      scannedAt = performance.now();
      all = Array.from(document.querySelectorAll('video'));
      if (site.deep) {
        if (scannedAt - tuckedAt > 1000) {
          tuckedAt = scannedAt;
          tucked = [];
          collectTucked(document, tucked);
        }
        for (const v of tucked) if (v.isConnected) all.push(v);
      }
      let best = null, bestScore = -1;
      for (const v of all) {
        if (isAd(v)) continue;
        const s = score(v);
        if (s > bestScore) { best = v; bestScore = s; }
      }
      el = best;
    }

    function video() {
      if (!el || !el.isConnected || performance.now() - scannedAt > 200) scan();
      return el;
    }

    /* An advert plays in an element of its own, laid over the video it
     * interrupts. It counts from the moment it is told to play: the site
     * pauses the real video then, before the advert has loaded. */
    function adShowing() {
      scan();                               // an advert's element may be brand new
      const main = el;
      if (!main) return false;
      const m = main.getBoundingClientRect();
      for (const v of all) {
        if (v === main || v.paused || v.ended || !(v.currentSrc || v.src || v.srcObject)) continue;
        if (isAd(v)) return true;
        const r = v.getBoundingClientRect();
        const w = Math.min(m.right, r.right) - Math.max(m.left, r.left);
        const h = Math.min(m.bottom, r.bottom) - Math.max(m.top, r.top);
        if (w > 0 && h > 0 && w * h > 0.5 * m.width * m.height) return true;
      }
      return false;
    }

    function current() {
      const about = page();
      const v = about ? video() : null;
      if (!v) return null;
      const d = v.duration;
      // adAside: an advert here never takes over the video's own element, so the TV need not wait for it.
      return { el: v, id: about.id, title: about.title, live: !!about.live || d === Infinity,
               duration: d > 0 && isFinite(d) ? d : null, onWatchPage: true, ad: adShowing(), adAside: true };
    }

    function videoData() {
      const about = page();
      return about ? { id: about.id, title: about.title, live: !!about.live } : null;
    }

    return {
      video, videoData, current, adShowing,
      // There is no speed menu of the site's to ask, so main.js tells us of every change that was not ours.
      speedSetting: () => userRate,
      noteRate(rate) { if (rate > 0) userRate = rate; },
      seek(seconds) { const v = video(); if (v) v.currentTime = seconds; },
      play() {
        const v = video();
        if (!v) return;
        if (site.start && v.networkState === 0) {
          // Nobody has started this player, so its video has nothing to play yet, and telling
          // the bare element to play would leave both waiting for ever. Press the site's own
          // button instead, once: a second press would be taken for a pause.
          const button = v.getRootNode().querySelector(site.start);
          if (button && performance.now() - pressedAt > 5000) {
            pressedAt = performance.now();
            button.click();
          }
          if (button) return;
        }
        const p = v.play();
        if (p && p.catch) p.catch(() => {});
      },
      pause() { const v = video(); if (v) v.pause(); },
    };
  }

  /* How this page (or, with inFrame, this frame inside a page) takes part:
   *   page     the adapter that drives the player here
   *   framed   the site may keep its player in a frame, so the two must talk (see main.js)
   *   info()   the video this page is about, for telling the player's frame
   *   players  in the page: the windows of the frames that hold the site's player
   *   setPage  in a player's frame: what the page around it said
   *   from(e)  in a player's frame: is this message from the page around it?
   * null where there is nothing for jcast to do: a frame that is nobody's player. */
  function forPage(inFrame) {
    const url = effective(location.href);
    if (!inFrame) {
      const site = siteOf(url);
      if (!site) {
        const youtube = /(?:^|\.)youtube\.com$/.test(url.hostname) || url.hostname === '127.0.0.1';
        return youtube ? { page: root.JCastYT, framed: false, info: () => null } : null;
      }
      const info = () => pageInfo(site);
      const players = () => Array.from(document.querySelectorAll('iframe')).filter((f) => {
        try { return !!site.frames && site.frames.test(effective(f.src).hostname); } catch (e) { return false; }
      }).map((f) => f.contentWindow).filter(Boolean);
      return { page: adapter(site, info), framed: !!site.frames, info, players };
    }
    const site = SITES.find((s) => s.frames && s.frames.test(url.hostname));
    if (!site) return null;
    // The same player on somebody else's page (a news story, say) is not ours to cast.
    let parentOrigin = null;
    try {
      if (document.referrer && siteOf(effective(document.referrer)) !== site) return null;
      if (document.referrer) parentOrigin = new URL(document.referrer).origin;
    } catch (e) { /* an address we cannot read: carry on */ }
    let told = null, toldAt = -1e9;
    // What the page said goes stale: it repeats itself every second while it is there.
    const page = () => (told && performance.now() - toldAt < 4000 ? told : null);
    return { page: adapter(site, page), framed: true, info: () => null,
             setPage(about) { told = about; toldAt = performance.now(); },
             // A page that hides its address from us is not believed: it could be anybody's, choosing what the
             // TV plays. (The site's own page can still reach us through the background script.)
             from: (e) => !!parentOrigin && e.source === window.parent && e.origin === parentOrigin };
  }

  const api = { keyOf, forPage };
  root.JCastSites = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
