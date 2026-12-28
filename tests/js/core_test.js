// Tests for the extension's decision logic. Run with: deno test tests/js/
import "../../extension/content/core.js";

const { TUNING, ClockFilter, Follower, Tracker, tvPosition, offGrid, intent } = globalThis.JCastCore;

function eq(actual, expected, what = "") {
  const a = JSON.stringify(actual), e = JSON.stringify(expected);
  if (a !== e) throw new Error(`${what} expected ${e}, got ${a}`);
}
function ok(cond, what) { if (!cond) throw new Error("expected: " + what); }
function near(actual, expected, tol, what = "") {
  if (!(Math.abs(actual - expected) <= tol)) throw new Error(`${what} expected ${expected} ±${tol}, got ${actual}`);
}

// ---------------------------------------------------------------- clock

Deno.test("clock: finds the offset through network jitter", () => {
  const c = new ClockFilter();
  const offset = 123456.0;                 // our clock minus the TV's
  let seed = 7;
  const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  for (let i = 0; i < 80; i++) {
    const sent = i * 250;
    const delay = 4 + (rnd() < 0.2 ? rnd() * 180 : rnd() * 12);   // mostly quick, sometimes very late
    c.add(sent, sent + offset + delay);
  }
  near(c.toLocal(1000), 1000 + offset, 6, "mapped time");
});

Deno.test("clock: forgets old samples so drift cannot build up", () => {
  const c = new ClockFilter(1000);
  c.add(0, 100);                           // offset looks like 100
  for (let t = 200; t <= 3000; t += 200) c.add(t, t + 140);   // later it is really 140
  eq(c.toLocal(0), 140);
});

Deno.test("clock: TV position is projected forward only while it is moving", () => {
  const c = new ClockFilter();
  c.add(5000, 5000 + 1000);
  const status = { pos: 10, now: 5000, moving: true, rate: 1.5, duration: 600 };
  near(tvPosition(status, c, 6000 + 400), 10.6, 1e-9);
  near(tvPosition({ ...status, moving: false }, c, 6400), 10, 1e-9);
  near(tvPosition({ ...status, duration: 10.2 }, c, 6400), 10.2, 1e-9, "never past the end");
  near(tvPosition(status, c, 6000 + 60000), 10 + 1.5 * TUNING.MAX_PROJECTION_MS / 1000, 1e-9, "stale status is not trusted far");
  eq(tvPosition(null, c, 0), null);
});

// ------------------------------------------------------------- follower

/* A small world: a TV that plays, and a phone video that obeys the follower.
 * Seeks on the phone take a while to land, as they do in a real browser. */
function world(opts = {}) {
  const tv = Object.assign({ state: "playing", paused: false, moving: true, pos: 0, rate: 1 }, opts.tv);
  const phone = Object.assign({ pos: 0, paused: false, ended: false, rate: 1, ready: true, seekEndsAt: -1, seekTo: 0,
                                stalledUntil: -1 }, opts.phone);
  const f = opts.follower || new Follower();
  const log = { seeks: 0, plays: 0, pauses: 0, maxRate: 0, rates: new Set() };
  const seekLatency = opts.seekLatency ?? 400;
  const dt = 50;
  let now = 0;
  function run(ms, onTick) {
    for (const end = now + ms; now < end; now += dt) {
      if (onTick) onTick(now);
      if (phone.seekEndsAt >= 0 && now >= phone.seekEndsAt) { phone.pos = phone.seekTo; phone.seekEndsAt = -1; }
      const seeking = phone.seekEndsAt >= 0;
      if (now % 250 === 0) {
        f.observeRate(opts.rateStuck ? 1 : phone.rate);
        const act = f.step({ ...tv }, { pos: phone.pos, paused: phone.paused, ended: phone.ended, seeking,
                                         ready: phone.ready }, now);
        if (act.pause) { phone.paused = true; log.pauses++; }
        if (act.play) { phone.paused = false; log.plays++; }
        if (act.seek !== undefined) { phone.seekTo = act.seek; phone.seekEndsAt = now + seekLatency; log.seeks++; }
        if (act.rate !== undefined && !opts.rateStuck) { phone.rate = act.rate; log.rates.add(act.rate); log.maxRate = Math.max(log.maxRate, act.rate); }
      }
      if (tv.moving) tv.pos += (dt / 1000) * tv.rate;
      if (!phone.paused && phone.seekEndsAt < 0 && now >= phone.stalledUntil) phone.pos += (dt / 1000) * (opts.rateStuck ? 1 : phone.rate);
    }
  }
  return { tv, phone, f, log, run, get error() { return tv.pos - phone.pos; } };
}

Deno.test("follower: holds steady when already in step", () => {
  const w = world();
  w.run(10000);
  near(w.error, 0, 0.01);
  eq([w.log.seeks, [...w.log.rates]], [0, [1]]);
});

Deno.test("follower: closes a small gap by playing faster, without seeking", () => {
  const w = world({ tv: { pos: 100.8 }, phone: { pos: 100 } });
  w.run(4000);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
  eq(w.log.seeks, 0);
  ok(w.log.maxRate > 1.5 && w.log.maxRate <= TUNING.MAX_FACTOR + 0.01, "it sped up, within limits");
  w.run(3000);
  eq(w.phone.rate, 1, "back to normal speed once caught up");
});

Deno.test("follower: when the phone is ahead it slows or waits for the TV", () => {
  const w = world({ tv: { pos: 50 }, phone: { pos: 51.5 } });
  w.run(600);
  eq(w.phone.rate, 0, "waiting");
  w.run(5000);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
  eq(w.log.seeks, 0);
});

Deno.test("follower: a big gap is closed with one seek", () => {
  const w = world({ tv: { pos: 300 }, phone: { pos: 20 } });
  w.run(6000);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
  eq(w.log.seeks, 1);
});

Deno.test("follower: waits at the start while the TV loads, then runs with it", () => {
  const w = world({ tv: { state: "loading", moving: false, pos: 0 }, phone: { pos: 0 } });
  w.run(4000);
  ok(w.phone.pos < 0.1, "phone stayed at the start, got " + w.phone.pos);
  eq(w.phone.paused, false, "it is waiting, not paused");
  Object.assign(w.tv, { state: "playing", moving: true });
  w.run(5000);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
  eq(w.log.seeks, 0);
});

Deno.test("follower: after a seek the phone lands first and waits for the TV", () => {
  // The person seeks to 200: the phone is there at once, the TV takes 1.5 s to resume.
  const w = world({ tv: { state: "buffering", moving: false, pos: 200 }, phone: { pos: 200 } });
  w.run(1500);
  ok(w.phone.pos - 200 < 0.1, "phone waited at the target");
  Object.assign(w.tv, { state: "playing", moving: true });
  w.run(4000);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
  eq(w.log.seeks, 0);
});

Deno.test("follower: a hiccup on the phone never disturbs the TV and is caught up quietly", () => {
  const w = world({ tv: { pos: 40 }, phone: { pos: 40 } });
  w.run(2000);
  w.phone.stalledUntil = 2000 + 1200;       // the phone stalls for 1.2 s
  w.run(8000);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
  eq(w.log.seeks, 0);
  near(w.tv.pos, 50, 0.01, "the TV just kept playing");
});

Deno.test("follower: mirrors pause and lines the frame up with the TV's", () => {
  const w = world({ tv: { pos: 75 }, phone: { pos: 75 } });
  w.run(1000);
  Object.assign(w.tv, { state: "paused", paused: true, moving: false });
  w.phone.pos += 0.3;                        // the phone ran on a little before hearing about it
  w.run(3000);
  eq(w.phone.paused, true);
  near(w.phone.pos, w.tv.pos, 0.001);
  Object.assign(w.tv, { state: "playing", paused: false, moving: true });
  w.run(3000);
  eq(w.phone.paused, false);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
});

Deno.test("follower: follows a different playback speed", () => {
  const w = world({ tv: { pos: 10, rate: 1.75 }, phone: { pos: 10 } });
  w.run(8000);
  near(w.error, 0, TUNING.DEADBAND * 1.75 + 0.03);
  near(w.phone.rate, 1.75, 0.15);
});

Deno.test("follower: leaves the phone alone at the end so YouTube can move on", () => {
  const w = world({ tv: { state: "ended", paused: false, moving: false, pos: 600 }, phone: { pos: 599.5 } });
  w.run(2000);
  eq([w.log.seeks, w.log.pauses, w.phone.rate], [0, 0, 1]);
  ok(w.phone.pos > 600, "phone played through its own end");
});

Deno.test("follower: starts a phone player that has not loaded yet, and leaves it alone otherwise", () => {
  const f = new Follower();
  const unloaded = { pos: 0, paused: true, ready: false };
  eq(f.step({ state: "playing", paused: false, moving: true, pos: 9, rate: 1 }, unloaded, 0), { play: true });
  eq(f.step({ state: "loading", paused: false, moving: false, pos: 0, rate: 1 }, unloaded, 0), { play: true });
  eq(f.step({ state: "paused", paused: true, moving: false, pos: 9, rate: 1 }, unloaded, 0), {}, "TV paused");
  eq(f.step({ state: "ended", paused: false, moving: false, pos: 9, rate: 1 }, unloaded, 0), {}, "TV finished");
  eq(f.step({ state: "playing", paused: false, moving: true, pos: 9, rate: 1 }, { pos: 0, paused: false, ready: false }, 0), {},
     "already starting");
  eq(f.step({ state: "idle", paused: false, moving: false, pos: 0, rate: 1 }, { pos: 5, paused: false, ready: true }, 0), {});
});

Deno.test("follower: a phone that is slow to seek gets aimed further ahead, not seeked again and again", () => {
  const w = world({ tv: { pos: 500 }, phone: { pos: 0 }, seekLatency: 3000 });
  w.run(2900);
  eq(w.log.seeks, 1, "one seek while the first is still landing");
  w.run(9000);
  ok(w.log.seeks <= 2, "at most one follow-up, got " + w.log.seeks);
  ok(w.f.seekLead > 1.5, "it learned the phone is slow, lead " + w.f.seekLead);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
});

Deno.test("follower: a phone that seeks quickly is not over-aimed", () => {
  const w = world({ tv: { pos: 500 }, phone: { pos: 0 }, seekLatency: 100 });
  w.run(5000);
  eq(w.log.seeks, 1);
  ok(w.f.seekLead <= 0.3, "lead stays small, got " + w.f.seekLead);
  near(w.error, 0, TUNING.DEADBAND + 0.02);
});

Deno.test("follower: if speed nudges do not stick it falls back to coarse seeking", () => {
  const w = world({ tv: { pos: 100.6 }, phone: { pos: 100 }, rateStuck: true });
  w.run(4000);
  eq(w.f.rateWorks, false);
  near(w.error, 0.6, 0.05, "small gaps are simply tolerated");
  w.tv.pos += 1.5;                          // now it is too far out
  w.run(4000);
  ok(Math.abs(w.error) < TUNING.COARSE_JUMP, "seeked back into range, error " + w.error);
  ok(w.log.seeks >= 1, "used a seek");
});

Deno.test("nudged speeds avoid the values YouTube's own menu uses", () => {
  for (const base of [0.25, 0.5, 0.75, 1, 1.25, 1.5, 1.75, 2]) {
    for (let f = 0.12; f <= 2.0; f += 0.01) {
      const r = offGrid(base * f, base);
      if (r === base) continue;
      const steps = r * 20;
      ok(Math.abs(steps - Math.round(steps)) > 0.03, `speed ${r} (base ${base}) is off the 0.05 grid`);
    }
  }
  eq([offGrid(0, 1), offGrid(1, 1), offGrid(1.5, 1.5)], [0, 1, 1.5], "waiting and normal speed are left exact");
});

// -------------------------------------------------------------- tracker

const playing = (over = {}) => ({ state: "playing", video: { id: "AAAAAAAAAAA" }, pos: 30, now: 1000, moving: true,
                                  paused: false, rate: 1, acks: {}, ...over });

Deno.test("tracker: predicts the TV until it confirms, so a quick pause-then-play reads correctly", () => {
  const t = new Tracker("tab-1");
  t.onStatus(playing());
  eq(t.settled, true);
  const pause = t.command({ op: "set", paused: true }, 0);
  eq([pause.cid, pause.seq, pause.t], ["tab-1", 1, "cmd"]);
  eq([t.settled, t.view().paused], [false, true]);
  t.onStatus(playing());                    // an older status arrives: still says playing
  eq(t.view().paused, true, "stale status does not override what we asked for");
  eq(intent.play(t.view(), {}), { paused: false }, "so pressing play again is understood");
  t.command({ op: "set", paused: false }, 10);
  t.onStatus(playing({ paused: true, moving: false, state: "paused", acks: { "tab-1": 1 } }));
  eq([t.settled, t.view().paused], [false, false], "only the first command is confirmed so far");
  t.onStatus(playing({ acks: { "tab-1": 2 } }));
  eq([t.settled, t.view().paused, t.pending.length], [true, false, 0]);
});

Deno.test("tracker: load, seek and stop are folded into the prediction", () => {
  const t = new Tracker("tab-1");
  eq(t.view().videoId, null);
  t.command({ op: "load", video: { id: "BBBBBBBBBBB" }, pos: 12, paused: false, rate: 1.5 }, 0);
  eq(t.view(), { videoId: "BBBBBBBBBBB", state: "loading", paused: false, rate: 1.5, pos: 12, fixed: true, moving: false });
  t.command({ op: "set", pos: 90 }, 0);
  eq([t.view().pos, t.view().fixed], [90, true]);
  t.command({ op: "stop" }, 0);
  eq([t.view().videoId, t.view().state], [null, "idle"]);
});

Deno.test("tracker: resends unconfirmed commands, but not too eagerly", () => {
  const t = new Tracker("tab-1");
  t.command({ op: "set", paused: true }, 1000);
  t.command({ op: "set", pos: 5 }, 1100);
  eq(t.resend(2000).length, 0);
  eq(t.resend(1100 + TUNING.RESEND_MS).map((m) => m.seq), [1, 2]);
  eq(t.resend(1100 + TUNING.RESEND_MS + 100).length, 0, "not again straight away");
  t.onStatus(playing({ acks: { "tab-1": 2 } }));
  eq(t.resend(99999).length, 0);
  t.command({ op: "set", paused: true }, 0);
  t.drop();
  eq([t.settled, t.pending.length], [true, 0]);
});

Deno.test("tracker: when the connection comes back, what is unconfirmed goes again at once", () => {
  const t = new Tracker("tab-a");
  t.command({ op: "set", paused: true }, 1000);
  eq(t.resend(1200).length, 0, "normally it waits:");
  t.hurry();
  eq(t.resend(1200).map((m) => m.seq), [1]);
  eq(t.resend(1300).length, 0, "and then waits as usual:");
});

// -------------------------------------------------------------- intents

Deno.test("intent: a pause is only a request when it is really the person's doing", () => {
  const view = { paused: false };
  eq(intent.pause(view, {}), { paused: true });
  for (const why of ["hidden", "ended", "nearEnd", "ad", "held"]) eq(intent.pause(view, { [why]: true }), null, why);
  eq(intent.pause({ paused: true }, {}), null, "the TV is already paused: that was us mirroring it");
  eq(intent.play({ paused: true }, {}), { paused: false });
  eq(intent.play({ paused: false }, {}), null);
  eq(intent.play({ paused: true }, { hidden: true }), null);
});

Deno.test("intent: a seek counts only if it goes somewhere the TV is not", () => {
  const moving = { fixed: false, pos: 0 };
  eq(intent.seek(moving, 200, 30, {}), { pos: 200 });
  eq(intent.seek(moving, 30.3, 30, {}), null, "our own correction lands where the TV is");
  eq(intent.seek({ fixed: true, pos: 200 }, 200.2, 30, {}), null, "the TV is already heading there");
  eq(intent.seek({ fixed: true, pos: 200 }, 100, 30, {}), { pos: 100 });
  for (const why of ["hidden", "ad", "held", "live", "ours"]) eq(intent.seek(moving, 200, 30, { [why]: true }), null, why);
  eq(intent.seek(moving, -3, 30, {}), { pos: 0 });
});

Deno.test("intent: a speed change counts when YouTube's own speed setting changed", () => {
  eq(intent.rate({ rate: 1 }, 1.5, 1, {}), { rate: 1.5 });
  eq(intent.rate({ rate: 1.5 }, 1.5, 1, {}), null, "the TV already runs at that speed");
  eq(intent.rate({ rate: 1.25 }, 1, 1, {}), null, "YouTube repeating its setting is not a request");
  eq(intent.rate({ rate: 1 }, 1.5, 1, { ad: true }), null);
  eq(intent.rate({ rate: 1 }, 0, 1, {}), null);
});
