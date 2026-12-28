/* jcast link: keeps one connection to the TV open, and gets it back quickly.
 *
 * Getting it back is the hard part, because of how Firefox treats WebSockets
 * (measured, Firefox 140s; tests/test_e2e.py keeps an eye on it):
 *
 *   - Every failed attempt makes Firefox hold the next one back for longer:
 *     a third of a second, then half as long again each time, up to a minute.
 *     The page only ever sees "connecting". An extension that keeps trying
 *     while the phone is in a pocket comes back to a minute's wait.
 *   - An attempt cannot be given up on. Closing a WebSocket that is still
 *     connecting leaves Firefox's own connection open, and after six of those
 *     it will not talk to that address at all.
 *
 * An ordinary web request has neither problem. So:
 *
 *   - Before opening the WebSocket we knock: a plain request to the receiver,
 *     dropped if nothing answers within a few seconds. Only when the TV
 *     answers is the WebSocket opened, so that it practically never fails.
 *   - Nothing is tried while nobody is looking at a page of ours, and a
 *     connection nobody is using is let go after half a minute.
 *   - Coming back to the page knocks at once, and a connection that looks
 *     open is asked "are you there?" before it is believed.
 *
 * It runs in the video page itself (content/main.js), so that casting does
 * not depend on the extension's background script, which Android stops
 * whenever it likes; and in the background for the extension's own pages.
 *
 * When getting through took more than one attempt, the greeting tells the
 * receiver how each attempt went, and why the last connection ended, so the
 * receiver's log can say what happened on the phone.
 *
 * Plain logic: sockets, requests, timers and the clock are handed in, so it
 * can be tested on its own (tests/js/link_test.js).
 */
(function (root) {
  'use strict';

  const TUNING = {
    KNOCK_MS: 2500,                            // the TV answers a knock in milliseconds; nothing by then means not now
    SOCKET_MS: 6000,                           // once it has answered, the connection itself should take no longer
    // Least time from one attempt's start to the next, as failures mount: quick at
    // first, steady for the half minute someone is likely to sit waiting, then
    // unhurried. A knock that is given up on leaves nothing behind (the black-hole
    // test in tests/test_e2e.py checks), so steady knocking costs next to nothing.
    SPACING_MS: [250, 1000, 2000].concat(Array(10).fill(3000), [10000]),
    STALE_KNOCK_MS: 1000,                      // on a nudge, a knock older than this is replaced
    ANSWER_MS: 2500,                           // how long the TV has to answer "are you there?"
    QUIET_MS: 12000,                           // the TV reports at least every 5 s; silent for this long, ask
    ASK_IF_QUIET_MS: 1000,                     // a command sent after this much silence carries the question
    HOPEFUL_MS: 10000,                         // say "connecting" for this long before "not reachable"
    LINGER_MS: 30000,                          // with nobody looking, a working connection is kept this long
    ASLEEP_MS: 20000,                          // nothing tried for this long: we were asleep, start counting afresh
  };

  const PROTOCOL = 1;
  const DEFAULT_PORT = 8750;

  /* Where a paired TV is knocked on and connected to. `knockId` marks our knocks,
   * so the TV can count how many of them reached it (it is in the greeting too). */
  function addresses(tv, knockId) {
    if (!tv || !tv.host) return null;
    const host = tv.host.includes(':') && !tv.host.startsWith('[') ? '[' + tv.host + ']' : tv.host;   // bare IPv6
    const at = host + ':' + (tv.port || DEFAULT_PORT);
    return { knock: 'http://' + at + '/health' + (knockId ? '?k=' + encodeURIComponent(knockId) : ''), socket: 'ws://' + at + '/ws' };
  }

  /* How the attempts since we began trying went, for the TV's log. */
  const freshStats = () => ({ answered: 0, unanswered: 0, refused: 0, slow: 0, shut: 0 });

  class Link {
    /* env: { where() -> { knock: url, socket: url } or null,
     *        knock(url, done(answered)) -> a function that gives up on it,
     *        open(url) -> a WebSocket,
     *        hello() -> the greeting to send,
     *        setTimeout, clearTimeout, now() -> ms,
     *        onState(state), onMessage(message), onProven() } */
    constructor(env) {
      this.env = env;
      this.state = 'offline';       // offline | connecting | online | rejected | version
      this.wanted = false;          // there is a TV and a page of ours is open
      this.looking = true;          // someone can see one of those pages
      this.proven = false;          // knocking has worked in this browser at least once
      this.phase = 'idle';          // idle | knock | socket
      this.sock = null;
      this.welcomed = false;
      this.giveUpKnock = null;
      this.attempt = 0;             // numbers the attempts, so late answers to old ones are ignored
      this.startedAt = 0;           // when the attempt in hand began
      this.heardAt = 0;             // when the TV last said anything
      this.failures = 0;            // in a row: sets the spacing of attempts
      this.tries = 0;               // attempts since we began trying, for the TV's log
      this.since = 0;               // when we began trying
      this.stats = freshStats();    // how those attempts went: knocks answered, unanswered or refused at
                                    // once; connections too slow to open, or shut before the welcome
      this.lastEnd = '';            // why the last working connection ended, as far as we could tell
      this.activeAt = -Infinity;    // when we last did anything about it
      this.hopeUntil = 0;
      this.askId = 0;
      this.attemptTimer = 0;
      this.retryTimer = 0;
      this.answerTimer = 0;
      this.quietTimer = 0;
      this.hopeTimer = 0;
      this.lingerTimer = 0;
    }

    get online() { return !!this.sock && this.welcomed; }

    /* There is a TV and a page of ours is open, or not any more. */
    want(on) {
      on = !!on;
      if (on === this.wanted) return;
      this.wanted = on;
      if (on) this.nudge();
      else this._rest('no page of jcast\'s open');
    }

    /* Someone can see one of our pages, or nobody can any more. */
    look(on) {
      on = !!on;
      if (on === this.looking) return;
      this.looking = on;
      this.env.clearTimeout(this.lingerTimer);
      this.lingerTimer = 0;
      if (on) {
        this.nudge();
      } else if (this.online) {     // they may be straight back: do not hang up for a glance elsewhere
        this.lingerTimer = this.env.setTimeout(() => {
          this.lingerTimer = 0;
          if (!this.looking) this._rest('nobody looking for half a minute');
        }, TUNING.LINGER_MS);
      } else {
        this._rest('nobody looking');
      }
    }

    /* Now is a good moment to try: someone has come back to the page, or the
     * network has. Online, it checks that the TV really is still there. */
    nudge() {
      if (!this.wanted || !this.looking || this.state === 'rejected' || this.state === 'version') return;
      const now = this.env.now();
      this._woke(now);
      if (this.online) {
        this._ask();
        return;
      }
      this.failures = 0;
      this.hopeUntil = now + TUNING.HOPEFUL_MS;
      // A WebSocket on its way in cannot be hurried (see the top of this file).
      const leave = this.phase === 'socket' || (this.phase === 'knock' && now - this.startedAt < TUNING.STALE_KNOCK_MS);
      if (leave) this._show();
      else this._attempt();
    }

    /* "Try again", pressed by a person: also clears a refusal by the TV. */
    retry() {
      if (this.state === 'rejected' || this.state === 'version') this._set('offline');
      this.nudge();
    }

    /* Forget the connection and what we thought of it, e.g. after pairing with another TV. */
    reset() {
      this._drop('starting afresh');
      this.failures = 0;
      this.activeAt = -Infinity;
      this._set('offline');
      this.nudge();
    }

    /* Returns false if there is no TV to send to right now. Commands are sent
     * again by the page until the TV confirms them, so nothing is queued here. */
    send(message) {
      if (!this.online) return false;
      this._write(this.sock, message);
      if (this.env.now() - this.heardAt > TUNING.ASK_IF_QUIET_MS) this._ask();
      return true;
    }

    // ---------------------------------------------------------- internals

    _set(state) {
      if (this.state === state) return;
      this.state = state;
      this.env.onState(state);
    }

    /* Not online: say "connecting" while there is fresh hope, then "offline". */
    _show() {
      const env = this.env, now = env.now();
      env.clearTimeout(this.hopeTimer);
      this.hopeTimer = 0;
      if (this.online) return;
      if (now < this.hopeUntil) {
        this._set('connecting');
        this.hopeTimer = env.setTimeout(() => { this.hopeTimer = 0; this._show(); }, this.hopeUntil - now);
      } else {
        this._set('offline');
      }
    }

    /* If nothing has been tried for a long while, the browser was asleep (or
     * nobody was looking): what the TV's log should count is the wait since. */
    _woke(now) {
      if (now - this.activeAt > TUNING.ASLEEP_MS) {
        this.since = now;
        this.tries = 0;
        this.stats = freshStats();
      }
      this.activeAt = now;
    }

    _write(sock, message) {
      try { sock.send(JSON.stringify(message)); } catch (e) { /* closing: onclose follows */ }
    }

    /* Let go of whatever is in hand, connection or attempt. `why` goes to the TV
     * with the goodbye, so its log can say why the phone let go. */
    _drop(why) {
      const env = this.env;
      env.clearTimeout(this.attemptTimer);
      env.clearTimeout(this.retryTimer);
      env.clearTimeout(this.answerTimer);
      env.clearTimeout(this.quietTimer);
      this.attemptTimer = this.retryTimer = this.answerTimer = this.quietTimer = 0;
      this.attempt += 1;
      this.phase = 'idle';
      const giveUp = this.giveUpKnock;
      this.giveUpKnock = null;
      if (giveUp) { try { giveUp(); } catch (e) { /* already over */ } }
      const sock = this.sock;
      this.sock = null;
      this.welcomed = false;
      if (sock) {
        sock.onopen = sock.onmessage = sock.onclose = sock.onerror = null;
        try { sock.close(1000, String(why || 'letting go').slice(0, 100)); } catch (e) {
          try { sock.close(); } catch (e2) { /* already gone */ }
        }
      }
    }

    /* Stop: nobody wants the TV, or nobody is looking. */
    _rest(why) {
      if (this.online) this.lastEnd = why || 'let go';
      this._drop(why);
      this.env.clearTimeout(this.lingerTimer);
      this.lingerTimer = 0;
      this.hopeUntil = 0;
      this._show();
    }

    _attempt() {
      const env = this.env;
      this._drop();
      const now = env.now();
      this._woke(now);
      const where = env.where();
      if (!where) {
        this.hopeUntil = 0;
        this._show();
        return;
      }
      const id = this.attempt;
      this.phase = 'knock';
      this.startedAt = now;
      this.tries += 1;
      this._show();
      let decided = false;
      // how: "answered", "unanswered" (nothing by the time limit) or "refused" (failed at once)
      const decide = (answered, how) => {
        if (decided || this.attempt !== id || this.phase !== 'knock') return;
        decided = true;
        this.stats[how] += 1;
        env.clearTimeout(this.attemptTimer);
        this.attemptTimer = 0;
        const giveUp = this.giveUpKnock;
        this.giveUpKnock = null;
        if (answered) {
          if (!this.proven) {
            this.proven = true;
            env.onProven();
          }
          this._connect(where.socket, true);
        } else {
          if (giveUp) { try { giveUp(); } catch (e) { /* already over */ } }
          // Until a knock has worked once here, we cannot tell "the TV is away"
          // from "this browser does not let us knock": try the door itself.
          if (this.proven) this._failed(null);
          else this._connect(where.socket, false);
        }
      };
      let giveUp = null;
      const done = (answered) => decide(!!answered, answered ? 'answered' : 'refused');
      try { giveUp = env.knock(where.knock, done); } catch (e) { decide(false, 'refused'); }
      if (decided) return;
      this.giveUpKnock = giveUp;
      this.attemptTimer = env.setTimeout(() => { this.attemptTimer = 0; decide(false, 'unanswered'); }, TUNING.KNOCK_MS);
    }

    _connect(url, knocked) {
      const env = this.env;
      let sock = null;
      try { sock = env.open(url); } catch (e) { sock = null; }        // not an address at all
      if (!sock) {
        this.phase = 'idle';
        this.hopeUntil = 0;
        this._show();
        return;
      }
      this.phase = 'socket';
      this.sock = sock;
      // The TV answered a moment ago, so this should take no time. Without
      // that, the browser's own limit (twenty seconds) is left to decide.
      if (knocked) {
        this.attemptTimer = env.setTimeout(() => {
          this.attemptTimer = 0;
          if (this.sock === sock && !this.welcomed) {
            this.stats.slow += 1;
            this._failed(sock, 'took too long to open');
          }
        }, TUNING.SOCKET_MS);
      }
      sock.onopen = () => {
        if (this.sock !== sock) return;
        const took = Math.max(0, Math.round(env.now() - this.since));
        const extra = { tries: this.tries, took };
        if (this.tries > 1) extra.stats = Object.assign({}, this.stats);
        if (this.lastEnd) extra.last = this.lastEnd;
        this._write(sock, Object.assign({}, env.hello(), extra));
      };
      sock.onmessage = (ev) => {
        if (this.sock !== sock) return;
        let m;
        try { m = JSON.parse(ev.data); } catch (e) { return; }
        if (m && typeof m === 'object') this._heard(m);
      };
      sock.onclose = (ev) => {
        if (this.sock !== sock) return;
        if (!this.welcomed) this.stats.shut += 1;
        const code = ev && ev.code, reason = ev && ev.reason;
        this._failed(sock, code === 1006 || !code ? 'the connection dropped'
          : 'the TV closed it (' + code + (reason ? ' ' + reason : '') + ')');
      };
      sock.onerror = () => {};                   // onclose follows and does the work
    }

    _heard(m) {
      const env = this.env;
      this.heardAt = env.now();
      env.clearTimeout(this.answerTimer);
      this.answerTimer = 0;
      if (m.t === 'welcome') {
        this.welcomed = true;
        this.phase = 'idle';
        env.clearTimeout(this.attemptTimer);
        this.attemptTimer = 0;
        this.failures = 0;
        this.tries = 0;
        this.stats = freshStats();
        this.lastEnd = '';                       // told the TV in the greeting
        env.onMessage(m);
        this._show();
        this._set('online');
      } else if (m.t === 'error' && (m.code === 'auth' || m.code === 'version')) {
        this._drop('refused by the TV');                            // the TV will not have us: trying again changes nothing
        env.clearTimeout(this.hopeTimer);
        this.hopeTimer = 0;
        this._set(m.code === 'auth' ? 'rejected' : 'version');
        return;
      } else if (m.t !== 'pong') {
        env.onMessage(m);
      }
      if (this.online) {
        env.clearTimeout(this.quietTimer);
        this.quietTimer = env.setTimeout(() => { this.quietTimer = 0; this._ask(); }, TUNING.QUIET_MS);
      }
    }

    /* Ask the TV to answer. Anything it says counts; silence means the connection is dead. */
    _ask() {
      if (!this.online || this.answerTimer) return;
      const env = this.env, sock = this.sock;
      this.askId += 1;
      this._write(sock, { t: 'ping', id: this.askId });
      this.answerTimer = env.setTimeout(() => {
        this.answerTimer = 0;
        if (this.sock === sock) this._failed(sock, 'no answer to "are you there?" in time');
      }, TUNING.ANSWER_MS);
    }

    /* The attempt in hand, or the connection (sock), has come to nothing. `why`: what we saw. */
    _failed(sock, why) {
      const env = this.env, now = env.now();
      const wasOnline = !!sock && this.sock === sock && this.welcomed;
      const began = this.startedAt;
      if (wasOnline) this.lastEnd = why || 'lost';
      this._drop(why);
      if (!this.wanted || !this.looking) {
        this._rest(why);
        return;
      }
      this._woke(now);
      let wait;
      if (wasOnline) {                           // lost a working connection: start counting from here
        this.since = now;
        this.tries = 0;
        this.failures = 0;
        this.hopeUntil = now + TUNING.HOPEFUL_MS;
        wait = TUNING.SPACING_MS[0];
      } else {
        // Attempts are spaced from start to start, so a knock that used up its
        // time waiting is followed at once and one refused on the spot is not
        // repeated in a frenzy.
        const spacing = TUNING.SPACING_MS[Math.min(this.failures, TUNING.SPACING_MS.length - 1)];
        wait = Math.max(0, spacing - Math.max(0, now - began));
      }
      this.failures += 1;
      this._show();
      this.retryTimer = env.setTimeout(() => { this.retryTimer = 0; this._attempt(); }, wait);
    }
  }

  root.JCastLink = { TUNING, Link, PROTOCOL, DEFAULT_PORT, addresses };
})(typeof globalThis !== 'undefined' ? globalThis : this);
