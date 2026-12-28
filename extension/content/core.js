/* jcast core: the decisions, with no page or browser dependencies.
 *
 * The TV is the clock. The phone asks the TV to do things (load, pause, seek,
 * change speed) and then keeps its own muted copy of the video in step with
 * where the TV says it is. Everything here is plain logic so it can be tested
 * on its own: what time is it on the TV, what should the phone's copy do
 * next, and what did the person holding the phone just ask for.
 */
(function (root) {
  'use strict';

  const TUNING = {
    DEADBAND: 0.05,        // seconds of error we leave alone
    GAIN: 1.4,             // speed correction per second of error
    MAX_FACTOR: 2.0,       // fastest catch-up (the phone is muted, so nobody hears it)
    FREEZE_BELOW: 0.12,    // below this factor, just hold still until the TV catches up
    JUMP_OVER: 2.5,        // seconds of error beyond which seeking beats nudging
    PAUSED_TOLERANCE: 0.12,
    SEEK_SPACING_MS: 1500, // never correct by seeking more often than this
    SEEK_LEAD: 0.3,        // first guess at how long the phone takes to land a seek (it is then measured)
    SEEK_LEAD_MAX: 8,
    COARSE_JUMP: 1.0,      // if speed nudges do not stick, seek at this error instead
    SEEK_INTENT_MIN: 0.75, // a seek landing this close to the TV's position is not a request
    RESEND_MS: 2500,
    MAX_PROJECTION_MS: 4000,
  };

  /* Maps the TV's clock onto ours without assuming either is set correctly.
   * Every status carries the TV's own timestamp. The smallest difference seen
   * recently between "when it arrived here" and "when it was stamped there"
   * is the clock offset plus the fastest trip the network allows; anything
   * above that on a later message is delay, which we can then account for. */
  class ClockFilter {
    constructor(windowMs = 20000) {
      this.windowMs = windowMs;
      this.samples = [];   // increasing delta from front to back; the front is the minimum
    }
    add(remoteMs, localMs) {
      const delta = localMs - remoteMs;
      while (this.samples.length && this.samples[this.samples.length - 1].delta >= delta) this.samples.pop();
      this.samples.push({ at: localMs, delta });
      while (this.samples.length > 1 && this.samples[0].at < localMs - this.windowMs) this.samples.shift();
    }
    get ready() { return this.samples.length > 0; }
    toLocal(remoteMs) { return remoteMs + (this.samples.length ? this.samples[0].delta : 0); }
    reset() { this.samples = []; }
  }

  /* Where the TV's playback is at local time `nowMs`, from its last status. */
  function tvPosition(status, clock, nowMs) {
    if (!status) return null;
    let pos = status.pos;
    if (status.moving && clock.ready) {
      const age = Math.max(0, Math.min(TUNING.MAX_PROJECTION_MS, nowMs - clock.toLocal(status.now)));
      pos += (age / 1000) * (status.rate || 1);
    }
    if (typeof status.duration === 'number' && status.duration > 0) pos = Math.min(pos, status.duration);
    return Math.max(0, pos);
  }

  /* Keeps the phone's copy in step with the TV.
   * step() looks at both and returns what to do to the phone's video:
   *   { play, pause, seek: seconds, rate: number }  (any subset)
   * Small errors are closed by playing a little faster or slower; while the
   * TV is loading or buffering the phone simply waits at the TV's position. */
  class Follower {
    constructor() { this.reset(); }
    reset() {
      this.lastSeekAt = -Infinity;
      this.seekStartedAt = null;
      this.seekLead = TUNING.SEEK_LEAD;   // seconds the phone needs to land a seek, learned as we go
      this.rateWorks = true;
      this.rateMisses = 0;
      this.asked = null;
    }
    /* Call with the speed the element really has, to learn whether our nudges stick. */
    observeRate(actual) {
      if (this.asked === null) return;
      if (Math.abs(actual - this.asked) > 0.004) {
        if (++this.rateMisses >= 8) this.rateWorks = false;
      } else if (this.rateMisses > 0) {
        this.rateMisses--;
      }
    }
    step(tv, phone, nowMs) {
      const act = {};
      if (this.seekStartedAt !== null && !phone.seeking && nowMs > this.seekStartedAt) {
        // Our last seek has landed: remember how long it took, to aim better next time.
        const took = (nowMs - this.seekStartedAt) / 1000;
        this.seekLead = Math.max(0.15, Math.min(TUNING.SEEK_LEAD_MAX, 0.4 * this.seekLead + 0.6 * took));
        this.seekStartedAt = null;
      }
      if (tv.state === 'idle' || tv.state === 'error') return act;
      if (!phone.ready) {
        // The phone's player has not loaded the video yet (YouTube's mobile page
        // waits for a tap). If the TV is playing, start the phone's copy too.
        if (!tv.paused && tv.state !== 'ended' && phone.paused) act.play = true;
        return act;
      }
      if (tv.state === 'ended') {             // let the phone reach its own end, so YouTube moves on
        act.rate = tv.rate;
        this.asked = act.rate;
        return act;
      }
      const canSeek = !phone.seeking && nowMs - this.lastSeekAt >= TUNING.SEEK_SPACING_MS;
      if (tv.paused) {
        if (!phone.paused) act.pause = true;
        if (canSeek && Math.abs(phone.pos - tv.pos) > TUNING.PAUSED_TOLERANCE) {
          act.seek = tv.pos;
          this.lastSeekAt = nowMs;
        }
        act.rate = tv.rate;
        this.asked = act.rate;
        return act;
      }
      if (phone.paused && !phone.ended) act.play = true;
      if (phone.seeking) return act;          // let the phone's own seek land first
      const err = tv.pos - phone.pos;         // positive: the phone is behind
      const jumpOver = this.rateWorks ? TUNING.JUMP_OVER : TUNING.COARSE_JUMP;
      if (Math.abs(err) > jumpOver) {
        if (canSeek) {
          // Aim ahead of the TV by however long the phone takes to get there.
          act.seek = Math.max(0, tv.pos + (tv.moving ? this.seekLead * tv.rate : 0));
          this.lastSeekAt = nowMs;
          this.seekStartedAt = nowMs;
        }
        act.rate = tv.rate;
        this.asked = act.rate;
        return act;
      }
      if (!this.rateWorks) return act;
      let factor;
      if (!tv.moving) {
        // The TV is loading or buffering: come up to its position, then wait there.
        factor = err > TUNING.DEADBAND ? Math.min(TUNING.MAX_FACTOR, 1 + TUNING.GAIN * err) : 0;
      } else if (Math.abs(err) <= TUNING.DEADBAND) {
        factor = 1;
      } else {
        factor = Math.max(0, Math.min(TUNING.MAX_FACTOR, 1 + TUNING.GAIN * err));
      }
      if (factor < TUNING.FREEZE_BELOW) factor = 0;
      act.rate = offGrid(tv.rate * factor, tv.rate);
      this.asked = act.rate;
      return act;
    }
  }

  /* YouTube's speed menu only offers multiples of 0.05. Keep our nudged speeds
   * off that grid so a speed the person picks is never mistaken for one of ours. */
  function offGrid(rate, base) {
    if (rate === 0 || rate === base) return rate;
    const steps = rate * 20;
    return Math.abs(steps - Math.round(steps)) < 0.04 ? rate + 0.0037 : rate;
  }

  /* Remembers what we have asked of the TV and what it has confirmed.
   * Between sending a command and the TV confirming it, the TV's status is
   * out of date. view() answers "what will the TV be doing once it has caught
   * up", so a quick pause-then-play is read correctly and stale status is
   * never applied to the phone. */
  class Tracker {
    constructor(cid) {
      this.cid = cid;
      this.seq = 0;
      this.acked = 0;
      this.status = null;
      this.pending = [];      // commands the TV has not confirmed yet
      this.predicted = null;
      this.lastSendAt = -Infinity;
    }
    get settled() { return this.acked >= this.seq; }
    onStatus(status) {
      this.status = status;
      const ack = status && status.acks ? status.acks[this.cid] : 0;
      if (typeof ack === 'number' && ack > this.acked) this.acked = ack;
      this.pending = this.pending.filter((m) => m.seq > this.acked);
      if (this.settled) this.predicted = null;
    }
    static fromStatus(s) {
      if (!s) return { videoId: null, state: 'idle', paused: false, rate: 1, pos: 0, fixed: true, moving: false };
      return { videoId: s.video ? s.video.id : null, state: s.state, paused: !!s.paused, rate: s.rate || 1,
               pos: s.pos, fixed: !s.moving, moving: !!s.moving };
    }
    view() { return this.predicted || Tracker.fromStatus(this.status); }
    /* Stamp a command for sending and fold it into the prediction. */
    command(cmd, nowMs) {
      const msg = Object.assign({ t: 'cmd', cid: this.cid, seq: ++this.seq }, cmd);
      const p = Object.assign({}, this.view());
      if (cmd.op === 'load') {
        Object.assign(p, { videoId: cmd.video.id, state: 'loading', paused: !!cmd.paused, rate: cmd.rate || 1,
                           pos: cmd.pos || 0, fixed: true, moving: false });
      } else if (cmd.op === 'set') {
        if (typeof cmd.paused === 'boolean') p.paused = cmd.paused;
        if (typeof cmd.rate === 'number') p.rate = cmd.rate;
        if (typeof cmd.pos === 'number') { p.pos = cmd.pos; p.fixed = true; p.moving = false; }
      } else if (cmd.op === 'stop') {
        Object.assign(p, { videoId: null, state: 'idle', paused: false, fixed: true, moving: false });
      }
      this.predicted = p;
      this.pending.push(msg);
      if (this.pending.length > 24) this.pending.shift();
      this.lastSendAt = nowMs;
      return msg;
    }
    /* Commands to send again because no confirmation came (lost connection, say). */
    resend(nowMs) {
      if (this.settled || !this.pending.length || nowMs - this.lastSendAt < TUNING.RESEND_MS) return [];
      this.lastSendAt = nowMs;
      return this.pending.slice();
    }
    /* The connection is back: whatever is unconfirmed goes again at the next chance, not after the usual wait. */
    hurry() {
      this.lastSendAt = -Infinity;
    }
    /* Forget everything unconfirmed, e.g. when the TV turns out to be unreachable. */
    drop() {
      this.pending = [];
      this.acked = this.seq;
      this.predicted = null;
    }
  }

  /* What did the person just ask for? Each returns the fields of a 'set'
   * command, or null if the change is not a request (it came from us, from
   * the page going to the background, from an advert, or changes nothing). */
  const intent = {
    pause(view, ctx) {
      if (ctx.hidden || ctx.ended || ctx.nearEnd || ctx.ad || ctx.held) return null;
      return view.paused === false ? { paused: true } : null;
    },
    play(view, ctx) {
      if (ctx.hidden || ctx.ad || ctx.held) return null;
      return view.paused === true ? { paused: false } : null;
    },
    seek(view, target, tvPosNow, ctx) {
      if (ctx.hidden || ctx.ad || ctx.held || ctx.live || ctx.ours) return null;
      const tvPos = view.fixed ? view.pos : tvPosNow;
      if (tvPos !== null && Math.abs(target - tvPos) < TUNING.SEEK_INTENT_MIN) return null;
      return { pos: Math.max(0, target) };
    },
    rate(view, value, previous, ctx) {
      if (ctx.ad || ctx.held || !(value > 0) || value === previous) return null;
      return Math.abs(value - view.rate) > 0.001 ? { rate: value } : null;
    },
  };

  const api = { TUNING, ClockFilter, Follower, Tracker, tvPosition, offGrid, intent };
  root.JCastCore = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
