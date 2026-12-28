/* jcast page adapter: everything that knows what a YouTube page looks like.
 *
 * YouTube's player element (#movie_player) carries methods the page itself
 * uses: which video is loaded, play, pause, seek. Firefox lets an extension
 * call those through `wrappedJSObject`. Using the player's own controls keeps
 * YouTube's idea of what is happening in line with ours; the plain <video>
 * element is the fallback if a method is missing.
 */
(function (root) {
  'use strict';

  const VIDEO_ID = /^[A-Za-z0-9_-]{11}$/;
  const MISSING = Symbol('no such player method');

  function player() {
    return document.getElementById('movie_player') || document.querySelector('.html5-video-player');
  }

  function video() {
    const p = player();
    if (!p) return null;
    return p.querySelector('video.html5-main-video') || p.querySelector('video');
  }

  /* Call one of the player's own methods. Returns MISSING if it is not there
   * (many of them legitimately return nothing, so undefined cannot mean that). */
  function call(name, ...args) {
    const p = player();
    try {
      const page = p && p.wrappedJSObject;
      if (page && typeof page[name] === 'function') return page[name](...args);
    } catch (e) { /* the page is mid-navigation, or YouTube changed something */ }
    return MISSING;
  }

  function ask(name, ...args) {
    const value = call(name, ...args);
    return value === MISSING ? undefined : value;
  }

  function videoData() {
    const d = ask('getVideoData');
    if (!d) return null;
    try {
      const id = String(d.video_id || '');
      return VIDEO_ID.test(id) ? { id, title: String(d.title || ''), live: !!d.isLive } : null;
    } catch (e) {
      return null;
    }
  }

  /* The video this page's address is about, if it is a watch page. */
  function urlVideoId() {
    const path = location.pathname;
    let id = null;
    if (path === '/watch') id = new URLSearchParams(location.search).get('v');
    else if (path.startsWith('/live/')) id = path.split('/')[2];
    return id && VIDEO_ID.test(id) ? id : null;
  }

  function adShowing() {
    const p = player();
    return !!p && (p.classList.contains('ad-showing') || p.classList.contains('ad-interrupting'));
  }

  /* The video the person is watching here, or null. `onWatchPage` is false for
   * inline previews and while a navigation is half-way, when the page and the
   * player briefly disagree about which video this is. */
  function current() {
    const el = video();
    if (!el) return null;
    const d = videoData();
    if (!d) return null;
    let duration = el.duration;
    if (!(duration > 0) || !isFinite(duration)) duration = ask('getDuration');
    return {
      el,
      id: d.id,
      title: d.title || document.title.replace(/\s+-\s+YouTube$/, ''),
      live: d.live,
      duration: duration > 0 && isFinite(duration) ? duration : null,
      onWatchPage: urlVideoId() === d.id,
      ad: adShowing(),
    };
  }

  /* YouTube's own speed setting. Our small corrections to the element's speed
   * do not change this, which is how the two are told apart. */
  function speedSetting() {
    const r = ask('getPlaybackRate');
    return typeof r === 'number' && r > 0 ? r : null;
  }

  function seek(seconds) {
    if (call('seekTo', seconds, true) === MISSING) {
      const el = video();
      if (el) el.currentTime = seconds;
    }
  }

  function play() {
    const el = video();
    if (call('playVideo') === MISSING && el) {
      const p = el.play();
      if (p && p.catch) p.catch(() => {});
    }
  }

  function pause() {
    const el = video();
    if (call('pauseVideo') === MISSING && el) el.pause();
  }

  root.JCastYT = { player, video, videoData, urlVideoId, adShowing, current, speedSetting, seek, play, pause };
})(globalThis);
