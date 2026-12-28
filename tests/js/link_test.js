// Tests for how the extension gets its connection to the TV, and gets it back.
// Run with: deno test tests/js/
import "../../extension/link.js";

const { TUNING, Link } = globalThis.JCastLink;

function eq(actual, expected, what = "") {
  const a = JSON.stringify(actual), e = JSON.stringify(expected);
  if (a !== e) throw new Error(`${what} expected ${e}, got ${a}`);
}
function ok(cond, what) { if (!cond) throw new Error("expected: " + what); }

class Sock {
  constructor(world) { this.world = world; this.sent = []; this.closed = false; this.bornAt = world.t; }
  send(text) { if (this.closed) throw new Error("closed"); this.sent.push(JSON.parse(text)); }
  close(code, reason) { this.closed = true; this.goodbye = reason; }
  // What the network does to it:
  open() { if (this.onopen) this.onopen(); }
  say(m) { if (this.onmessage) this.onmessage({ data: JSON.stringify(m) }); }
  die(code = 1006, reason = "") { this.closed = true; if (this.onclose) this.onclose({ code, reason }); }
  welcome() { this.open(); this.say({ t: "welcome", v: 1, receiver: "TV" }); }
  types() { return this.sent.map((m) => m.t); }
}

/* A clock, timers and a network that only do what the test says. */
class World {
  constructor({ proven = true } = {}) {
    this.t = 5_000_000;
    this.timers = [];
    this.nextId = 1;
    this.knocks = [];
    this.socks = [];
    this.states = [];
    this.messages = [];
    this.provenCalls = 0;
    this.place = { knock: "http://tv:8750/health", socket: "ws://tv:8750/ws" };
    this.net = "up";              // up: knocks are answered | silent: they vanish | refused: turned away at once
    this.link = new Link({
      where: () => this.place,
      knock: (url, done) => {
        const k = { url, at: this.t, gaveUp: false };
        this.knocks.push(k);
        if (this.net === "up") this.later(5, () => { if (!k.gaveUp) done(true); });
        if (this.net === "refused") this.later(1, () => { if (!k.gaveUp) done(false); });
        return () => { k.gaveUp = true; };
      },
      open: (url) => {
        if (url === "bad") throw new Error("not an address");
        const s = new Sock(this);
        this.socks.push(s);
        return s;
      },
      hello: () => ({ t: "hello", v: 1, token: "tok", name: "Phone" }),
      setTimeout: (fn, ms) => this.later(ms, fn),
      clearTimeout: (id) => { this.timers = this.timers.filter((x) => x.id !== id); },
      now: () => this.t,
      onState: (s) => this.states.push(s),
      onMessage: (m) => this.messages.push(m),
      onProven: () => { this.provenCalls += 1; },
    });
    this.link.proven = proven;
  }
  later(ms, fn) {
    const id = this.nextId++;
    this.timers.push({ id, at: this.t + Math.max(0, ms), fn });
    return id;
  }
  /* Let time pass, running whatever falls due, in order. */
  run(ms) {
    const end = this.t + ms;
    for (;;) {
      const due = this.timers.filter((x) => x.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0];
      if (!due) break;
      this.timers = this.timers.filter((x) => x !== due);
      this.t = Math.max(this.t, due.at);
      due.fn();
    }
    this.t = end;
  }
  /* Let time pass with the TV reporting as it does when idle: every five seconds. */
  idle(ms, sock) {
    for (let left = ms; left > 0; left -= 5000) {
      this.run(Math.min(5000, left));
      if (!sock.closed) sock.say({ t: "status", state: "idle" });
    }
  }
  /* The browser is frozen: the clock moves on and nothing runs. */
  freeze(ms) { this.t += ms; }
  get sock() { return this.socks[this.socks.length - 1]; }
  get knock() { return this.knocks[this.knocks.length - 1]; }
  knockTimes(from) { return this.knocks.map((k) => k.at - from); }
  online() {
    this.link.want(true);
    this.run(5);
    this.sock.welcome();
    eq(this.link.state, "online");
    return this.sock;
  }
}

// ------------------------------------------------------------ connecting

Deno.test("link: knocks first, and opens the connection only once the TV has answered", () => {
  const w = new World({ proven: false });
  eq(w.link.state, "offline");
  w.link.want(true);
  eq(w.states, ["connecting"]);
  eq(w.knocks.map((k) => k.url), ["http://tv:8750/health"]);
  eq(w.socks.length, 0, "no WebSocket before the answer:");
  w.run(5);
  eq(w.socks.length, 1);
  eq(w.provenCalls, 1, "knocking is now known to work here:");
  w.sock.open();
  eq(w.sock.sent, [{ t: "hello", v: 1, token: "tok", name: "Phone", tries: 1, took: 5 }]);
  w.sock.say({ t: "welcome", v: 1, receiver: "TV" });
  eq(w.states, ["connecting", "online"]);
  eq(w.messages.map((m) => m.t), ["welcome"]);
  w.sock.say({ t: "status", state: "idle" });
  eq(w.messages.map((m) => m.t), ["welcome", "status"]);
  for (let i = 0; i < 12; i++) { w.run(5000); w.sock.say({ t: "status", state: "idle" }); }
  eq([w.knocks.length, w.socks.length], [1, 1], "nothing more is tried once online:");
  eq(w.sock.types(), ["hello"], "and nothing more said to a TV that keeps reporting:");
  eq(w.provenCalls, 1);
});

Deno.test("link: a knock that nothing answers is dropped after a few seconds and repeated, without ever opening a WebSocket", () => {
  const w = new World(), t0 = w.t;
  w.net = "silent";
  w.link.want(true);
  w.run(TUNING.KNOCK_MS - 1);
  eq(w.knocks.length, 1);
  ok(!w.knocks[0].gaveUp, "first knock still waiting");
  w.run(1);
  ok(w.knocks[0].gaveUp, "the unanswered knock was given up, which frees its connection");
  eq(w.knocks.length, 2, "and followed by another without a pause:");
  w.run(70000);
  eq(w.knockTimes(t0).slice(0, 7), [0, 2500, 5000, 7500, 10500, 13500, 16500], "steady while someone may be waiting:");
  eq(w.knockTimes(t0).slice(13, 17), [37500, 47500, 57500, 67500], "and unhurried after half a minute:");
  // Failed WebSockets are what Firefox punishes with a growing delay, so there must be none.
  eq(w.socks.length, 0);
});

Deno.test("link: a TV computer that turns the knock away is tried again soon, steadily for half a minute, then less often", () => {
  const w = new World(), t0 = w.t;
  w.net = "refused";
  w.link.want(true);
  w.run(60000);
  eq(w.knockTimes(t0).slice(0, 7), [0, 250, 1250, 3250, 6250, 9250, 12250]);
  eq(w.knockTimes(t0).slice(13, 16), [33250, 43250, 53250]);
  eq(w.socks.length, 0);
});

Deno.test("link: when the network comes back the next knock is answered and the connection follows at once", () => {
  const w = new World(), t0 = w.t;
  w.net = "silent";
  w.link.want(true);
  w.run(6000);                           // knocks at 0, 2.5 and 5 s went nowhere
  w.net = "up";
  w.run(1500);                           // the one at 5 s is given up at 7.5 s; the next is answered
  eq(w.knocks.length, 4);
  w.run(5);
  eq(w.socks.length, 1);
  w.sock.open();
  eq([w.sock.sent[0].tries, w.sock.sent[0].took], [4, 7505]);
  eq(w.sock.bornAt - t0, 7505);
});

Deno.test("link: says connecting while there is fresh hope, then not reachable, and keeps trying quietly", () => {
  const w = new World();
  w.net = "silent";
  w.link.want(true);
  w.run(TUNING.HOPEFUL_MS - 1);
  eq(w.states, ["connecting"], "no flicker between attempts:");
  w.run(1);
  eq(w.states, ["connecting", "offline"]);
  const before = w.knocks.length;
  w.run(30000);
  ok(w.knocks.length > before, "still trying");
  eq(w.states, ["connecting", "offline"], "without flickering back to connecting:");
  w.net = "up";
  for (let i = 0; i < 200 && !w.socks.length; i++) w.run(100);    // until the next knock, which is answered
  w.sock.welcome();
  eq(w.states, ["connecting", "offline", "online"]);
});

Deno.test("link: a connection that opens after the knock but is never welcomed is closed and tried again", () => {
  const w = new World();
  w.link.want(true);
  w.run(5);
  w.sock.open();                         // something answered, but it is not the TV talking
  w.run(TUNING.SOCKET_MS - 1);
  ok(!w.socks[0].closed, "still waiting");
  w.run(1);
  ok(w.socks[0].closed, "closed");
  w.run(10);
  eq(w.knocks.length, 2);
});

Deno.test("link: until knocking has worked once in this browser, a failed knock is followed by the WebSocket anyway", () => {
  const w = new World({ proven: false });
  w.net = "refused";                     // perhaps the browser will not let us knock at all
  w.link.want(true);
  w.run(1);
  eq(w.socks.length, 1, "the old way: straight to the WebSocket:");
  w.run(15000);
  ok(!w.sock.closed, "and that attempt is left to the browser's own limit, never given up on");
  eq(w.knocks.length, 1);
  w.sock.welcome();
  eq(w.link.state, "online");
  eq(w.provenCalls, 0, "connecting that way proves nothing about knocking:");
  w.sock.die();
  w.net = "up";
  w.run(TUNING.SPACING_MS[0] + 5);
  eq(w.provenCalls, 1);
  w.sock.welcome();
  w.sock.die();
  w.net = "refused";
  const opened = w.socks.length;
  w.run(5000);
  ok(w.knocks.length > 3, "it keeps knocking");
  eq(w.socks.length, opened, "but from then on a failed knock opens nothing:");
});

Deno.test("link: with no TV set up, or an address that is not one, it gives up at once", () => {
  const none = new World();
  none.place = null;
  none.link.want(true);
  none.run(60000);
  eq([none.knocks.length, none.socks.length, none.link.state], [0, 0, "offline"]);
  const bad = new World({ proven: false });
  bad.place = { knock: "http://bad/health", socket: "bad" };
  bad.net = "refused";
  bad.link.want(true);
  bad.run(60000);
  eq([bad.knocks.length, bad.socks.length, bad.link.state], [1, 0, "offline"]);
});

// ----------------------------------------------------------- coming back

Deno.test("link: coming back to the page knocks at once instead of waiting out the pause", () => {
  const w = new World();
  w.net = "refused";
  w.link.want(true);
  w.run(40000);                          // by now it tries only every fifteen seconds, and says offline
  eq(w.link.state, "offline");
  const before = w.knocks.length;
  w.run(3000);
  eq(w.knocks.length, before, "in the middle of a pause:");
  w.net = "up";
  w.link.nudge();
  eq(w.knocks.length, before + 1, "the nudge knocked:");
  eq(w.link.state, "connecting");
  w.run(5);
  w.sock.welcome();
  eq(w.link.state, "online");
});

Deno.test("link: coming back replaces a knock that has been waiting, but not one just made", () => {
  const w = new World();
  w.net = "silent";
  w.link.want(true);
  w.run(TUNING.STALE_KNOCK_MS - 100);
  w.link.nudge();
  eq(w.knocks.length, 1, "a young knock is left alone:");
  w.run(200);
  w.net = "up";
  w.link.nudge();
  eq(w.knocks.length, 2, "an older one is replaced:");
  ok(w.knocks[0].gaveUp, "and given up");
  w.run(5);
  w.sock.welcome();
  eq(w.link.state, "online");
});

Deno.test("link: a WebSocket on its way in is never given up for a nudge", () => {
  const w = new World();
  w.link.want(true);
  w.run(5);
  w.run(2000);                           // the WebSocket is taking its time
  w.link.nudge();
  eq([w.knocks.length, w.socks.length], [1, 1]);
  ok(!w.sock.closed, "left alone");
});

Deno.test("link: after the browser was frozen, the TV is told how long the person waited, not how long the phone slept", () => {
  const w = new World();
  w.net = "silent";
  w.link.want(true);
  w.run(6000);                           // two knocks went nowhere, a third is waiting
  eq(w.knocks.length, 3);
  w.freeze(20 * 60000);                  // twenty minutes in a pocket
  w.net = "up";
  w.run(0);                              // thawed: the overdue timers fire
  w.link.nudge();                        // and the page says someone is back
  w.run(500);
  w.sock.open();
  const hello = w.sock.sent[0];
  eq([hello.t, hello.tries], ["hello", 1]);
  ok(hello.took <= 1000, "took counts from waking, got " + hello.took);
});

Deno.test("link: after a working connection is lost, counting starts again from the loss", () => {
  const w = new World(), s = w.online();
  s.die();
  eq(w.link.state, "connecting");
  eq(w.knocks.length, 1);
  w.run(TUNING.SPACING_MS[0]);
  eq(w.knocks.length, 2, "a quarter of a second later it knocks:");
  w.run(5);
  w.sock.open();
  eq([w.sock.sent[0].tries, w.sock.sent[0].took], [1, 255]);
});

// ------------------------------------------------- is it really still there

Deno.test("link: online, coming back asks the TV if it is still there; an answer keeps the connection", () => {
  const w = new World(), s = w.online();
  w.link.nudge();
  eq(s.types(), ["hello", "ping"]);
  w.link.nudge();
  eq(s.types(), ["hello", "ping"], "one question at a time:");
  w.run(TUNING.ANSWER_MS - 1);
  s.say({ t: "pong", id: 1 });
  w.run(5000);
  eq(w.link.state, "online");
  eq(w.socks.length, 1);
  eq(w.messages.map((m) => m.t), ["welcome"], "the answer itself is not passed on:");
});

Deno.test("link: online, coming back to a dead connection replaces it within seconds", () => {
  const w = new World(), s = w.online();
  w.freeze(30 * 60000);                  // the phone slept; the TV hung up long ago and we never heard
  w.link.nudge();
  w.run(TUNING.ANSWER_MS);
  ok(s.closed, "the dead connection was closed");
  eq(w.link.state, "connecting");
  w.run(TUNING.SPACING_MS[0] + 5);
  eq(w.socks.length, 2);
  w.sock.welcome();
  eq(w.link.state, "online");
  eq(w.states, ["connecting", "online", "connecting", "online"]);
});

Deno.test("link: any report from the TV answers the question", () => {
  const w = new World(), s = w.online();
  w.link.nudge();
  w.run(1000);
  s.say({ t: "status", state: "playing" });
  w.run(TUNING.ANSWER_MS);
  eq(w.link.state, "online");
});

Deno.test("link: a TV that goes silent is asked, and dropped if it does not answer", () => {
  const w = new World(), s = w.online();
  for (let i = 0; i < 6; i++) { w.run(5000); s.say({ t: "status", state: "idle" }); }   // its normal idle rhythm
  eq(s.types(), ["hello"], "no questions while it keeps reporting:");
  w.run(TUNING.QUIET_MS - 1);
  eq(s.types(), ["hello"]);
  w.run(1);
  eq(s.types(), ["hello", "ping"]);
  w.run(TUNING.ANSWER_MS);
  ok(s.closed, "closed");
  eq(w.link.state, "connecting");
});

Deno.test("link: a command sent into silence carries the question, one sent among reports does not", () => {
  const w = new World(), s = w.online();
  w.run(200);
  ok(w.link.send({ t: "cmd", seq: 1 }), "sent");
  eq(s.types(), ["hello", "cmd"]);
  w.run(TUNING.ASK_IF_QUIET_MS + 1);
  w.link.send({ t: "cmd", seq: 2 });
  eq(s.types(), ["hello", "cmd", "cmd", "ping"]);
  w.run(TUNING.ANSWER_MS);
  eq(w.link.state, "connecting", "nothing came back, so the connection is replaced:");
});

Deno.test("link: nothing is sent, and nothing breaks, while there is no TV", () => {
  const w = new World();
  eq(w.link.send({ t: "cmd" }), false);
  w.link.want(true);
  eq(w.link.send({ t: "cmd" }), false);
  w.run(5);
  eq(w.link.send({ t: "cmd" }), false, "not before the TV has welcomed us:");
  eq(w.sock.sent, []);
});

// ------------------------------------------------------- nobody looking

Deno.test("link: while nobody is looking nothing is tried, and someone coming back knocks at once", () => {
  const w = new World();
  w.net = "silent";
  w.link.want(true);
  w.run(4000);
  eq(w.knocks.length, 2);
  w.link.look(false);                    // the phone goes into a pocket
  ok(w.knocks.every((k) => k.gaveUp), "the knock in hand is given up");
  eq(w.link.state, "offline");
  w.run(10 * 60000);
  eq(w.knocks.length, 2, "ten minutes, not one attempt:");
  eq(w.timers.length, 0, "and nothing left ticking:");
  w.link.nudge();                        // say the network came back by itself: still nobody to try for
  eq(w.knocks.length, 2);
  w.net = "up";
  w.link.look(true);
  eq(w.knocks.length, 3);
  eq(w.link.state, "connecting");
  w.run(5);
  w.sock.open();
  eq([w.sock.sent[0].tries, w.sock.sent[0].took], [1, 5], "the wait is counted from coming back:");
});

Deno.test("link: a glance elsewhere keeps the connection; half a minute away lets it go", () => {
  const w = new World(), s = w.online();
  w.link.look(false);
  w.idle(TUNING.LINGER_MS - 1, s);
  ok(!s.closed, "kept for now");
  w.link.look(true);                     // back in time
  eq(s.types(), ["hello", "ping"], "kept, and checked:");
  s.say({ t: "pong", id: 1 });
  w.idle(TUNING.LINGER_MS + 1000, s);
  ok(!s.closed, "looking again, so no hanging up");
  w.link.look(false);
  w.idle(TUNING.LINGER_MS, s);
  ok(s.closed, "let go after half a minute with nobody looking");
  eq(w.link.state, "offline");
  eq(w.timers.length, 0);
  w.link.look(true);
  w.run(5);
  eq(w.socks.length, 2);
});

Deno.test("link: a connection lost while nobody is looking is not chased until someone looks", () => {
  const w = new World(), s = w.online();
  w.link.look(false);
  w.run(5000);
  s.die();                               // the TV hung up, or the network went
  eq(w.link.state, "offline");
  w.run(10 * 60000);
  eq(w.knocks.length, 1, "no attempts in the meantime:");
  eq(w.timers.length, 0);
  w.link.look(true);
  eq(w.knocks.length, 2);
});

// ------------------------------------------------------------ letting go

Deno.test("link: a TV that no longer knows this phone is not asked again until someone says so", () => {
  const w = new World();
  w.link.want(true);
  w.run(5);
  w.sock.open();
  w.sock.say({ t: "error", code: "auth", message: "not paired" });
  eq(w.link.state, "rejected");
  w.run(60000);
  w.link.nudge();
  eq([w.knocks.length, w.socks.length], [1, 1], "no more attempts:");
  eq(w.messages, [], "handled here, not passed on:");
  w.link.retry();
  eq(w.knocks.length, 2);
  eq(w.link.state, "connecting");
});

Deno.test("link: a different version of the receiver is reported, not retried", () => {
  const w = new World();
  w.link.want(true);
  w.run(5);
  w.sock.open();
  w.sock.say({ t: "error", code: "version" });
  eq(w.link.state, "version");
  w.run(60000);
  eq([w.knocks.length, w.socks.length], [1, 1]);
});

Deno.test("link: other errors from the TV are passed on and the connection stays", () => {
  const w = new World(), s = w.online();
  s.say({ t: "error", code: "bad_video", message: "no" });
  eq(w.link.state, "online");
  eq(w.messages.map((m) => m.code || m.t), ["welcome", "bad_video"]);
});

Deno.test("link: with no page open it lets go, and stays quiet", () => {
  const w = new World(), s = w.online();
  w.link.want(false);
  ok(s.closed, "closed");
  eq(w.link.state, "offline");
  s.die();                               // late news from the old connection
  w.run(60000);
  eq([w.knocks.length, w.socks.length], [1, 1], "no attempts while nobody wants the TV:");
  eq(w.timers.length, 0, "and nothing left ticking:");
  w.link.nudge();
  eq(w.knocks.length, 1);
  w.link.want(true);
  eq(w.knocks.length, 2);
});

Deno.test("link: pairing with another TV drops the old connection and starts on the new one", () => {
  const w = new World(), s = w.online();
  w.place = { knock: "http://other:8750/health", socket: "ws://other:8750/ws" };
  w.link.reset();
  ok(s.closed, "old one closed");
  eq(w.knock.url, "http://other:8750/health");
  w.run(5);
  w.sock.open();
  eq(w.sock.sent[0].tries, 1);
});

// ------------------------------------------------------ telling the TV how it went

Deno.test("link: a greeting after a struggle says how each attempt went", () => {
  const w = new World();
  w.net = "silent";
  w.link.want(true);
  w.run(9000);                                // unanswered knocks
  w.net = "refused";
  w.run(4000);                                // refused at once
  w.net = "up";
  w.run(3500);
  const s = w.sock;
  s.open();
  const hello = s.sent[0];
  ok(hello.tries > 3, "several attempts, got " + hello.tries);
  eq(hello.stats.answered, 1);
  ok(hello.stats.unanswered >= 2 && hello.stats.refused >= 1, "both kinds of failure counted: " + JSON.stringify(hello.stats));
  eq(hello.stats.answered + hello.stats.unanswered + hello.stats.refused, hello.tries, "one knock per attempt:");
  eq(hello.last, undefined, "no connection had been lost yet:");
  s.say({ t: "welcome", v: 1, receiver: "TV" });
  // When the first attempt works, the greeting says no more than why the last connection ended.
  s.die();
  w.run(TUNING.SPACING_MS[0] + 10);
  w.sock.open();
  eq(Object.keys(w.sock.sent[0]).sort(), ["last", "name", "t", "token", "took", "tries", "v"]);
});

Deno.test("link: the next greeting says why the last connection ended", () => {
  const cases = [
    [(w, s) => s.die(), "the connection dropped"],
    [(w, s) => s.die(1001, "timeout"), "the TV closed it (1001 timeout)"],
    [(w, s) => { w.link.nudge(); w.run(TUNING.ANSWER_MS + 1); }, 'no answer to "are you there?" in time'],
  ];
  for (const [end, why] of cases) {
    const w = new World();
    const s = w.online();
    end(w, s);
    w.run(TUNING.SPACING_MS[0] + 10);
    w.sock.open();
    eq(w.sock.sent[0].last, why);
    w.sock.say({ t: "welcome", v: 1, receiver: "TV" });
    w.sock.die();
    w.run(TUNING.SPACING_MS[0] + 10);
    w.sock.open();
    eq(w.sock.sent[0].last, "the connection dropped", "told once, then the next reason:");
  }
});

Deno.test("link: the phone says why it is letting go", () => {
  const w = new World();
  let s = w.online();
  w.link.look(false);
  w.idle(TUNING.LINGER_MS + 1, s);            // the TV keeps reporting meanwhile
  eq(s.goodbye, "nobody looking for half a minute");
  w.link.look(true);
  w.run(5);
  w.sock.open();
  eq(w.sock.sent[0].last, "nobody looking for half a minute");
  w.sock.say({ t: "welcome", v: 1, receiver: "TV" });
  s = w.sock;
  w.link.nudge();
  w.run(TUNING.ANSWER_MS + 1);
  eq(s.goodbye, 'no answer to "are you there?" in time', "a connection given up on says so, in case it can still be heard:");
  w.run(TUNING.SPACING_MS[0] + 10);
  w.sock.open();
  w.sock.say({ t: "welcome", v: 1, receiver: "TV" });
  s = w.sock;
  w.link.want(false);
  eq(s.goodbye, "no page of jcast's open");
});

Deno.test("link: a connection too slow to open is counted as such", () => {
  const w = new World();
  w.link.want(true);
  w.run(5);
  w.run(TUNING.SOCKET_MS + 1);                 // knock answered, connection never opened
  ok(w.socks[0].closed);
  w.run(TUNING.SPACING_MS[1]);
  w.sock.open();
  eq(w.sock.sent[0].stats, { answered: 2, unanswered: 0, refused: 0, slow: 1, shut: 0 });
});

Deno.test("link: where a paired TV is", () => {
  const { addresses } = globalThis.JCastLink;
  eq(addresses({ host: "192.168.1.5", port: 8750 }), { knock: "http://192.168.1.5:8750/health", socket: "ws://192.168.1.5:8750/ws" });
  eq(addresses({ host: "fe80::1" }).socket, "ws://[fe80::1]:8750/ws");
  eq(addresses(null), null);
  eq(addresses({ host: "tv" }, "ab12").knock, "http://tv:8750/health?k=ab12");
});
