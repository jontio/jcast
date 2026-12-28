"""The receiver service: accepts phones, pairs them, relays commands to the player.

Message format (JSON text over a WebSocket at /ws), phone to receiver:

  {"t":"pair_request","name":"My phone"}            ask for a code to be shown on the TV
  {"t":"pair","code":"123456","client":"<id>","name":"My phone"}
  {"t":"hello","v":1,"token":"...","name":"My phone","ext":"0.2.1","via":"page","tries":1,"took":120,
   "stats":{...},"last":"...","k":"x1"}             ext: the extension's version; via: "page" (a video page) or
                                                    "menu" (the extension's own pages); tries, took (ms) and
                                                    stats: how hard it was to get through; last: why its last
                                                    connection ended; k: the mark on its knocks (GET
                                                    /health?k=x1), so they can be counted. All of these are
                                                    only logged.

A video page connects with Origin "null" (Firefox gives that to an extension's
page scripts). Such a connection may only greet with a token: pairing is for
the extension's settings page.
  {"t":"cmd","cid":"<tab id>","seq":7,"op":"load","video":{"id","title","duration","live"},
        "pos":12.3,"paused":false,"rate":1}      video.id is the video's key: a bare YouTube id, or
                                                    "site:id" for the other sites (see sites.py)
  {"t":"cmd","cid":"<tab id>","seq":8,"op":"set","paused":true,"pos":40.0,"rate":1.5,
        "volume":80,"muted":false}                  every field optional
  {"t":"cmd","cid":"<tab id>","seq":9,"op":"stop"}
  {"t":"ping","id":3}

Receiver to phone:

  {"t":"pair_pending","ttl":180}   {"t":"paired","token":"...","receiver":"name"}
  {"t":"welcome","v":1,"receiver":"name","version":"0.1.1","now":<ms>}
  {"t":"status", ...}              see Player.snapshot, plus "ctl", "acks" and "boot"
  {"t":"pong","id":3,"now":<ms>}   {"t":"error","code":"auth"|...,"message":"..."}

Commands say what the state should become, not how to change it, so sending
one twice is harmless. "acks" maps each tab id to the last command number the
receiver has acted on; a tab ignores status older than its own last command.
"""
from __future__ import annotations

import asyncio
import collections
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import signal
import socket
import time
import zipfile
from typing import Any, Dict, List, Optional, Tuple

from . import PROTOCOL, __version__, paths, sites, tools, wsserver
from .config import Config
from .player import Player, now_ms

PAIR_TTL = 180          # seconds a pairing code stays valid
PAIR_TRIES = 5
AUTH_GRACE = 600        # seconds an unpaired connection may stay open
SILENCE_LIMIT = 40      # drop a connection that has said nothing for this long
MAX_PENDING = 24        # unpaired connections allowed at once


def lan_addresses() -> List[str]:
    """This machine's address(es) on the local network, most likely first."""
    found: List[str] = []
    try:
        # Connecting a UDP socket sends nothing; it just asks the kernel which
        # local address it would use to reach the outside.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr not in found and not addr.startswith("127."):
                found.append(addr)
    except OSError:
        pass
    return found


class Clients:
    """Phones that have been paired. Only a hash of each token is kept on disk."""

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []
        try:
            with open(paths.clients_file(), "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                self.items = [c for c in data if isinstance(c, dict) and c.get("token_sha256")]
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        paths.ensure(paths.state_dir())
        tmp = paths.clients_file() + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.items, f, indent=2)
        os.replace(tmp, paths.clients_file())

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def add(self, client_id: str, name: str) -> str:
        token = secrets.token_urlsafe(32)
        self.items = [c for c in self.items if c.get("id") != client_id]
        self.items.append({"id": client_id, "name": name, "token_sha256": self._hash(token),
                           "paired": time.strftime("%Y-%m-%d %H:%M")})
        self._save()
        return token

    def find(self, token: str) -> Optional[Dict[str, Any]]:
        digest = self._hash(token)
        match = None
        for c in self.items:
            if hmac.compare_digest(str(c.get("token_sha256")), digest):
                match = c
        return match

    def forget(self, name: Optional[str]) -> int:
        before = len(self.items)
        self.items = [] if name is None else [c for c in self.items if c.get("name") != name]
        self._save()
        return before - len(self.items)


class Conn:
    def __init__(self, ws: wsserver.WebSocket) -> None:
        self.ws = ws
        self.client: Optional[Dict[str, Any]] = None
        self.name = ""
        self.opened = time.monotonic()
        self.origin = ws.request.headers.get("origin") or ""


KNOCK_MEMORY = 600      # seconds a knock is remembered, to tell a phone how many of its knocks arrived


def _how(req: wsserver.Request, msg: Dict[str, Any], arrived: Optional[int] = None) -> str:
    """Where a phone came in from, which of this computer's addresses it used, how hard it
    found it, and which version of the extension it runs. This is what there is to go on
    when someone says reconnecting was slow."""
    parts = ["from %s" % req.peer]
    asked = "".join(ch for ch in (req.headers.get("host") or "") if ch.isprintable() and ch != " ")[:80]
    if asked:
        parts.append("to %s" % asked)
    tries, took = _num(msg.get("tries")), _num(msg.get("took"))
    if tries is not None and took is not None and (tries > 1 or took >= 2000):
        waited = "%.1f s" % (took / 1000) if took < 120000 else "%d min" % round(took / 60000)
        parts.append("attempt %d, after %s" % (tries, waited))
    ext = msg.get("ext")
    if not isinstance(ext, str):
        # Extensions before 0.1.2 did not say. 0.1.1 was the first to count its attempts.
        ext = "0.1.1" if "tries" in msg else "0.1.0"
    parts.append("extension %s" % _clean(ext, 20, ".-"))
    via = {"page": "from a video page", "menu": "from jcast's own pages"}.get(str(msg.get("via")))
    if via:
        parts.append(via)
    lines = [" (" + "; ".join(parts) + ")"]
    struggle = _struggle(msg.get("stats"), arrived) if tries is not None and tries > 1 else ""
    if struggle:
        lines.append("  getting through: " + struggle)
    last = msg.get("last")
    if isinstance(last, str) and last.strip():
        lines.append("  its last connection ended: " + _clean(last, 100, " .,:;'\"()?-"))
    return "\n".join(lines)


def _clean(text: str, limit: int, allowed: str) -> str:
    return "".join(ch for ch in text if ch.isalnum() or ch in allowed)[:limit] or "?"


def _struggle(stats: Any, arrived: Optional[int]) -> str:
    """What the phone's attempts came to, and how many of its knocks reached this computer."""
    said = []
    if isinstance(stats, dict):
        def count(key: str) -> int:
            value = _num(stats.get(key), 0) or 0
            return max(0, min(10000, int(value)))
        for key, words in (("unanswered", "%d knock%s got no answer in time"),
                           ("refused", "%d knock%s failed at once"),
                           ("slow", "%d connection%s too slow to open"),
                           ("shut", "%d connection%s shut before the welcome")):
            n = count(key)
            if n:
                said.append(words % (n, "" if n == 1 else "s"))
    if arrived is not None:
        said.append("%d knock%s reached this computer" % (arrived, "" if arrived == 1 else "s"))
    return "; ".join(said)


def _goodbye(conn: Conn, now: float) -> str:
    """How long a phone's connection lasted, and who ended it."""
    lasted = now - conn.opened
    took = "%d s" % round(lasted) if lasted < 120 else "%d min" % round(lasted / 60)
    ws = conn.ws
    if ws.close_received is not None:
        code, reason = ws.close_received
        if reason:
            who = "the phone let go: " + _clean(reason, 100, " .,:;'\"()?-")
        elif code == 1001:
            who = "the page was closed or left"
        elif code in (1000, 1005):
            who = "the phone let go"
        else:
            who = "the phone let go (code %d)" % code
    elif ws.close_sent is not None and ws.close_sent[1]:
        who = "this computer closed it: " + {"timeout": "nothing heard for %d s" % SILENCE_LIMIT,
                                              "unpaired": "the phone was unpaired"}.get(ws.close_sent[1], ws.close_sent[1])
    else:
        who = "the connection dropped without a goodbye"
    return " after %s (%s)" % (took, who)


def _num(value: Any, default: Optional[float] = None) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if value != value or value in (float("inf"), float("-inf")):
        return default
    return float(value)


def _clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return "%d:%02d" % (seconds // 60, seconds % 60)


def _who(name: str, cid: str) -> str:
    """A phone and which of its tabs, for the log: 'My phone/4kq9'."""
    tab = "".join(ch for ch in cid[4:] if ch.isalnum())[:4] if cid.startswith("tab-") else cid[:8]
    return "%s/%s" % (name, tab) if tab else name


def _name(value: Any, fallback: str) -> str:
    text = " ".join(str(value or "").split())[:40]
    return text or fallback


class Receiver:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.clients = Clients()
        self.conns: set = set()
        self.acks: "collections.OrderedDict[str, int]" = collections.OrderedDict()
        self.ctl: Optional[str] = None
        self.pairing: Optional[Dict[str, Any]] = None
        self._knocks: Dict[str, Any] = {}       # knocker -> when its last knocks (/health) came, newest last
        self._greeted: Dict[str, float] = {}    # knocker -> when it last greeted us on a connection
        # Changes every time the receiver starts, so a phone can tell "the TV was
        # stopped" from "the receiver restarted and has forgotten what it was playing".
        self.boot = secrets.token_hex(4)
        self._dirty = asyncio.Event()
        self._stop = asyncio.Event()
        self.player = Player(cfg, self._dirty.set, self.log)
        self.server = wsserver.Server(cfg.bind, cfg.port, self._http, self._ws, self._origin_ok)
        self._control: Optional[asyncio.AbstractServer] = None

    @staticmethod
    def log(message: str) -> None:
        print(message, flush=True)

    # ------------------------------------------------------------------- run

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            await self.server.start()
        except OSError as e:
            raise SystemExit("jcast: cannot listen on port %d: %s" % (self.cfg.port, e))
        await self._start_control()
        addrs = lan_addresses()
        self.log("jcast %s receiver \"%s\" listening on port %d%s" % (
            __version__, self.cfg.name, self.server.port,
            " (this computer is %s)" % ", ".join(addrs) if addrs else ""))
        if not self.clients.items:
            self.log("No phone is paired yet. On the phone, open the jcast extension's settings and connect.")
        tasks = [asyncio.ensure_future(self._broadcast_loop()), asyncio.ensure_future(self._update_loop())]
        try:
            await self._stop.wait()
        finally:
            self.log("jcast receiver stopping")
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.player.close()
            await self.server.stop()
            if self._control is not None:
                self._control.close()
                try:
                    os.unlink(paths.control_socket())
                except OSError:
                    pass

    # ------------------------------------------------------------------ http

    @staticmethod
    def _origin_ok(origin: Optional[str]) -> bool:
        """Browser pages must not be able to drive the TV; only extensions (and tools) may connect."""
        if not origin or origin == "null":     # tools; an extension's page script (see the top of this file)
            return True
        return origin.startswith("moz-extension://") or origin.startswith("chrome-extension://")

    @staticmethod
    def _knocker(peer: str, mark: Any) -> str:
        """Whose knock: the address, and the mark the phone puts on its knocks if any."""
        mark = mark if isinstance(mark, str) and 0 < len(mark) <= 16 and mark.isalnum() else ""
        return peer + "/" + mark

    def _knocked(self, peer: str) -> None:
        now = time.monotonic()
        times = self._knocks.get(peer)
        if times is None:
            if len(self._knocks) >= 64:          # a home network has a handful of phones
                oldest = min(self._knocks, key=lambda p: self._knocks[p][-1] if self._knocks[p] else 0)
                del self._knocks[oldest]
            times = self._knocks[peer] = collections.deque(maxlen=400)
        times.append(now)

    def _knocks_since(self, knocker: str, seconds: float) -> Optional[int]:
        """How many of this knocker's knocks came in the last so many seconds, and since it last
        connected (None if that is too far back to say)."""
        now = time.monotonic()
        last = self._greeted.get(knocker, -1e18)
        self._greeted[knocker] = now
        if len(self._greeted) > 256:
            self._greeted.pop(next(iter(self._greeted)))
        if seconds > KNOCK_MEMORY:
            return None
        since = max(now - seconds - 1.0, last)
        return sum(1 for t in self._knocks.get(knocker, ()) if t > since)

    async def _http(self, req: wsserver.Request) -> bytes:
        if req.path == "/":
            return wsserver.http_response(200, self._page(req).encode("utf-8"), "text/html; charset=utf-8")
        if req.path == "/health":
            self._knocked(self._knocker(req.peer, req.query.get("k")))
            return wsserver.http_response(200, b"ok\n")
        if req.path == "/status.json":
            if not req.is_local:
                return wsserver.http_response(403, b"local access only\n")
            body = dict(await self.player.snapshot(), receiver=self.cfg.name, ctl=self.ctl, acks=dict(self.acks),
                        boot=self.boot, connected=[c.name for c in self.conns if c.client])
            return wsserver.http_response(200, json.dumps(body).encode("utf-8"), "application/json")
        package = self._package()
        if package is not None and req.path == "/jcast-%s.zip" % package[0]:
            with open(package[1], "rb") as f:
                data = f.read()
            return wsserver.http_response(200, data, "application/zip", {
                "Content-Disposition": "attachment; filename=\"jcast-%s.zip\"" % package[0]})
        if req.path == "/jcast.xpi":
            xpi = os.path.join(paths.data_dir(), "jcast.xpi")
            try:
                with open(xpi, "rb") as f:
                    data = f.read()
            except OSError:
                return wsserver.http_response(404, b"No extension file has been placed on this receiver.\n")
            return wsserver.http_response(200, data, "application/x-xpinstall",
                                          {"Content-Disposition": "attachment; filename=\"jcast.xpi\""})
        return wsserver.http_response(404, b"not found\n")

    @staticmethod
    def _package() -> Optional[Tuple[str, str]]:
        """The unsigned extension package the installer left here, as (version, path), if any.
        A phone fetches it from the page below to upload it to Mozilla for signing."""
        path = os.path.join(paths.data_dir(), "jcast-extension.zip")
        try:
            with zipfile.ZipFile(path) as z:
                version = str(json.loads(z.read("manifest.json")).get("version") or "")
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            return None
        return (version, path) if re.fullmatch(r"\d+(\.\d+){0,3}", version) else None

    def _page(self, req: wsserver.Request) -> str:
        host = (req.headers.get("host") or "").rsplit(":", 1)[0] or (lan_addresses() or ["this computer"])[0]
        has_xpi = os.path.exists(os.path.join(paths.data_dir(), "jcast.xpi"))
        xpi = ('<li><a href="/jcast.xpi">Download the jcast extension</a>, then in Firefox open '
               'Settings, and choose <b>Install extension from file</b>.</li>' if has_xpi else
               '<li>Install the jcast extension in Firefox on your phone.</li>')
        return """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>jcast on %(name)s</title>
<style>body{font:17px/1.55 system-ui,sans-serif;background:#0f1416;color:#e9eef0;margin:0;padding:40px 22px}
main{max-width:34em;margin:auto}h1{font-size:1.5em;margin:0 0 .2em}b,code{color:#3ddbb4}
code{font-size:1.1em;background:#1b2327;padding:.15em .45em;border-radius:6px}a{color:#3ddbb4}
p.sub{color:#9aa7ac;margin-top:0}li{margin:.5em 0}</style>
<main><h1>jcast is running on %(name)s</h1><p class="sub">Version %(version)s. This screen is ready to be cast to.</p>
<ol>%(xpi)s<li>Open the extension's settings and enter this address: <code>%(host)s</code></li>
<li>A six-digit code appears on the TV. Type it into the phone.</li>
<li>Open a video in Firefox and tap the jcast button. It works on %(sites)s.</li></ol>%(package)s</main></html>""" % {
            "name": html.escape(self.cfg.name), "version": __version__, "host": html.escape(host), "xpi": xpi,
            "sites": html.escape(sites.NAMES), "package": self._package_note()}

    def _package_note(self) -> str:
        package = self._package()
        if package is None:
            return ""
        return ('<p class="sub">A new version of the extension: download <a href="/jcast-%(v)s.zip">jcast-%(v)s.zip</a> '
                'and upload it at <a href="https://addons.mozilla.org/developers/">addons.mozilla.org</a> as a new '
                'version of your add-on. Mozilla signs it; install the signed file it gives you.</p>' % {"v": package[0]})

    # ------------------------------------------------------------- websocket

    async def _ws(self, ws: wsserver.WebSocket) -> None:
        pending = sum(1 for c in self.conns if not c.client)
        if pending >= MAX_PENDING:
            await ws.close(1013, "busy")
            return
        conn = Conn(ws)
        self.conns.add(conn)
        keepalive = asyncio.ensure_future(self._keepalive(conn))
        try:
            while True:
                raw = await ws.recv()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await self._send(conn, {"t": "error", "code": "bad_json", "message": "not valid JSON"})
                    continue
                if isinstance(msg, dict):
                    await self._dispatch(conn, msg)
        finally:
            keepalive.cancel()
            self.conns.discard(conn)
            if conn.client:
                self.log("%s disconnected%s" % (conn.name, _goodbye(conn, time.monotonic())))

    async def _keepalive(self, conn: Conn) -> None:
        """Ping regularly and drop phones that have silently left the network."""
        try:
            while not conn.ws.closed:
                await asyncio.sleep(10)
                idle = time.monotonic() - conn.ws.last_rx
                if idle > SILENCE_LIMIT or (not conn.client and time.monotonic() - conn.opened > AUTH_GRACE):
                    await conn.ws.close(1001, "timeout")
                    return
                await conn.ws.ping()
        except (wsserver.ConnectionClosed, asyncio.CancelledError):
            pass

    async def _send(self, conn: Conn, msg: Dict[str, Any]) -> None:
        try:
            await conn.ws.send(json.dumps(msg, separators=(",", ":")))
        except wsserver.ConnectionClosed:
            pass

    async def _dispatch(self, conn: Conn, msg: Dict[str, Any]) -> None:
        kind = msg.get("t")
        if kind == "ping":
            await self._send(conn, {"t": "pong", "id": msg.get("id"), "now": now_ms()})
        elif kind == "hello":
            await self._hello(conn, msg)
        elif kind in ("pair_request", "pair") and conn.origin == "null":
            await self._send(conn, {"t": "error", "code": "pair_origin",
                                    "message": "Pair from the jcast extension's settings page."})
        elif kind == "pair_request":
            await self._pair_request(conn, msg)
        elif kind == "pair":
            await self._pair(conn, msg)
        elif kind == "cmd":
            if not conn.client:
                await self._send(conn, {"t": "error", "code": "auth", "message": "not paired"})
            else:
                await self._cmd(conn, msg)
        elif kind == "bye":
            pass
        else:
            await self._send(conn, {"t": "error", "code": "unknown", "message": "unknown message type"})

    async def _welcome(self, conn: Conn) -> None:
        await self._send(conn, {"t": "welcome", "v": PROTOCOL, "receiver": self.cfg.name,
                                "version": __version__, "now": now_ms()})
        self._dirty.set()

    async def _hello(self, conn: Conn, msg: Dict[str, Any]) -> None:
        if msg.get("v") != PROTOCOL:
            await self._send(conn, {"t": "error", "code": "version", "v": PROTOCOL,
                                    "message": "The extension and the receiver are different versions."})
            return
        client = self.clients.find(str(msg.get("token") or ""))
        if client is None:
            await self._send(conn, {"t": "error", "code": "auth", "message": "This phone is not paired with this receiver."})
            return
        conn.client = client
        conn.name = _name(msg.get("name"), client.get("name") or "phone")
        took = _num(msg.get("took"))
        knocker = self._knocker(conn.ws.request.peer, msg.get("k"))
        arrived = self._knocks_since(knocker, took / 1000) if took is not None and took >= 0 else None
        self.log("%s connected%s" % (conn.name, _how(conn.ws.request, msg, arrived)))
        conn.opened = time.monotonic()
        await self._welcome(conn)

    # --------------------------------------------------------------- pairing

    def new_pair_code(self, who: str, announce: bool = True) -> str:
        code = "%06d" % secrets.randbelow(1000000)
        self.pairing = {"code": code, "expires": time.monotonic() + PAIR_TTL, "tries": 0, "who": who}
        pretty = code[:3] + " " + code[3:]
        self.log("pairing code for %s: %s (valid for %d minutes)" % (who, pretty, PAIR_TTL // 60))
        if announce:
            asyncio.ensure_future(self.player.notice(pretty, "Pairing code for " + who, PAIR_TTL))
        return code

    async def _pair_request(self, conn: Conn, msg: Dict[str, Any]) -> None:
        now = time.monotonic()
        current = self.pairing
        if current and now < current["expires"] - (PAIR_TTL - 3):
            # Asked again within three seconds: keep the code that is already on screen.
            await self._send(conn, {"t": "pair_pending", "ttl": PAIR_TTL})
            return
        # Each request puts a code on the TV, so do not let anyone on the network do that endlessly.
        self._pair_requests = [t for t in getattr(self, "_pair_requests", []) if now - t < 600] + [now]
        if len(self._pair_requests) > 8:
            await self._send(conn, {"t": "error", "code": "pair_busy",
                                    "message": "Too many pairing attempts. Wait a few minutes and try again."})
            return
        self.new_pair_code(_name(msg.get("name"), "a phone"))
        await self._send(conn, {"t": "pair_pending", "ttl": PAIR_TTL})

    async def _pair(self, conn: Conn, msg: Dict[str, Any]) -> None:
        p = self.pairing
        code = "".join(ch for ch in str(msg.get("code") or "") if ch.isdigit())
        if not p or time.monotonic() > p["expires"]:
            self.pairing = None
            await self._send(conn, {"t": "error", "code": "pair_expired", "message": "That code has expired. Ask for a new one."})
            return
        p["tries"] += 1
        if not hmac.compare_digest(code, p["code"]):
            left = PAIR_TRIES - p["tries"]
            if left <= 0:
                self.pairing = None
                self.player.clear_notice()
            await self._send(conn, {"t": "error", "code": "pair_wrong" if left > 0 else "pair_expired",
                                    "message": "That code is not right." if left > 0 else
                                    "Too many wrong codes. Ask for a new one."})
            return
        self.pairing = None
        self.player.clear_notice()
        name = _name(msg.get("name"), "phone")
        client_id = str(msg.get("client") or secrets.token_hex(8))[:64]
        token = self.clients.add(client_id, name)
        conn.client = self.clients.find(token)
        conn.name = name
        self.log("paired with %s" % name)
        await self._send(conn, {"t": "paired", "token": token, "receiver": self.cfg.name})
        await self._welcome(conn)

    # -------------------------------------------------------------- commands

    @staticmethod
    def _clean_video(raw: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict) or not sites.valid(raw.get("id")):
            return None
        video: Dict[str, Any] = {"id": raw["id"], "title": " ".join(str(raw.get("title") or "").split())[:200],
                                 "live": bool(raw.get("live"))}
        duration = _num(raw.get("duration"))
        if duration and duration > 0:
            video["duration"] = round(duration, 3)
        return video

    async def _cmd(self, conn: Conn, msg: Dict[str, Any]) -> None:
        cid = str(msg.get("cid") or "")[:64]
        seq = int(_num(msg.get("seq"), 0) or 0)
        if cid and seq and seq <= self.acks.get(cid, 0):
            self._dirty.set()                   # a resend of something already done
            return
        op = msg.get("op")
        try:
            if op == "load":
                video = self._clean_video(msg.get("video"))
                if video is None:
                    await self._send(conn, {"t": "error", "code": "bad_video", "message": "not a video this receiver can play"})
                else:
                    self.ctl = cid or None
                    pos = max(0.0, _num(msg.get("pos"), 0.0) or 0.0)
                    self.log("%s: play \"%s\" (%s)%s%s" % (
                        _who(conn.name, cid), video["title"] or "untitled", video["id"],
                        " from " + _clock(pos) if pos >= 1 else "", ", paused" if msg.get("paused") else ""))
                    await self.player.load(video, pos=pos, paused=bool(msg.get("paused")),
                                           rate=_num(msg.get("rate"), 1.0) or 1.0, source=conn.name)
            elif op == "set":
                paused = msg.get("paused") if isinstance(msg.get("paused"), bool) else None
                muted = msg.get("muted") if isinstance(msg.get("muted"), bool) else None
                pos, rate = _num(msg.get("pos")), _num(msg.get("rate"))
                if paused is not None or pos is not None or rate is not None:
                    self.ctl = cid or self.ctl
                await self.player.set(paused=paused, pos=pos, rate=rate, volume=_num(msg.get("volume")), muted=muted)
                await self._log_set(_who(conn.name, cid), paused, pos, rate)
            elif op == "stop":
                self.log("%s: stop" % _who(conn.name, cid))
                await self.player.stop()
            else:
                await self._send(conn, {"t": "error", "code": "unknown", "message": "unknown command"})
        finally:
            if cid and seq:
                self.acks[cid] = seq
                self.acks.move_to_end(cid)
                while len(self.acks) > 16:
                    self.acks.popitem(last=False)
            self._dirty.set()

    async def _log_set(self, who: str, paused: Optional[bool], pos: Optional[float], rate: Optional[float]) -> None:
        """Note what a phone asked for, so that 'the TV did something odd' can be traced afterwards."""
        if not self.player.busy:
            return
        parts = []
        if paused is not None:
            at = pos if pos is not None else (await self.player.snapshot())["pos"]
            parts.append("%s at %s" % ("pause" if paused else "play", _clock(at)))
        elif pos is not None:
            # Dragging the timeline sends a stream of these; one line a second is plenty.
            now = time.monotonic()
            last = getattr(self, "_seek_logged", ("", 0.0))
            if rate is None and last[0] == who and now - last[1] < 1.0:
                return
            self._seek_logged = (who, now)
            parts.append("seek to %s" % _clock(pos))
        if rate is not None:
            parts.append("speed %gx" % rate)
        if parts:
            self.log("%s: %s" % (who, ", ".join(parts)))

    async def _broadcast_loop(self) -> None:
        """Tell every paired phone where playback is: at once on any change, and steadily while playing."""
        while True:
            state = self.player.state()
            period = 0.25 if state in ("playing", "buffering", "loading") else (1.0 if self.player.busy else 5.0)
            try:
                await asyncio.wait_for(self._dirty.wait(), period)
            except asyncio.TimeoutError:
                pass
            self._dirty.clear()
            authed = [c for c in self.conns if c.client and not c.ws.closed]
            if authed:
                snap = await self.player.snapshot()
                text = json.dumps(dict(snap, t="status", v=PROTOCOL, receiver=self.cfg.name, ctl=self.ctl,
                                       acks=dict(self.acks), boot=self.boot), separators=(",", ":"))
                for conn in authed:
                    try:
                        await conn.ws.send(text)
                    except wsserver.ConnectionClosed:
                        pass
            await asyncio.sleep(0.02)           # gather bursts of changes into one message

    async def _update_loop(self) -> None:
        """Keep yt-dlp current, but never in the middle of someone's video."""
        if not self.cfg.auto_update:
            return
        await asyncio.sleep(45)
        while True:
            if tools.update_due() and not self.player.busy:
                await self._update_ytdlp()
            await asyncio.sleep(900)

    async def _update_ytdlp(self) -> None:
        exe = tools.find("yt-dlp")
        if not exe or not tools.is_managed(exe):
            return                               # only ever touch jcast's own copy
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                exe, "--update-to", "nightly", env=tools.env_with_tools(), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(proc.wait(), 300)
            tools.mark_updated(self.log)
        except (OSError, asyncio.TimeoutError) as e:
            self.log("yt-dlp update failed: %s" % (e or "timed out"))
        finally:
            if proc is not None and proc.returncode is None:   # timed out, or we are shutting down
                proc.kill()

    # ---------------------------------------------------------- local control

    async def _start_control(self) -> None:
        """A socket only this user can reach, for the `jcast` command."""
        path = paths.control_socket()
        paths.ensure(os.path.dirname(path))
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self._control = await asyncio.start_unix_server(self._control_client, path)
        os.chmod(path, 0o600)

    async def _control_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            req = json.loads(line or b"{}")
            reply = await self._control_op(req if isinstance(req, dict) else {})
        except (ValueError, asyncio.TimeoutError, OSError) as e:
            reply = {"ok": False, "error": str(e)}
        try:
            writer.write((json.dumps(reply) + "\n").encode("utf-8"))
            await writer.drain()
        except OSError:
            pass
        writer.close()

    async def _control_op(self, req: Dict[str, Any]) -> Dict[str, Any]:
        op = req.get("op")
        if op == "status":
            return {"ok": True, "name": self.cfg.name, "port": self.server.port, "version": __version__,
                    "addresses": lan_addresses(), "status": await self.player.snapshot(),
                    "paired": [c.get("name") for c in self.clients.items],
                    "connected": sorted({c.name for c in self.conns if c.client})}
        if op == "pair":
            code = self.new_pair_code("a phone", announce=bool(req.get("announce")))
            return {"ok": True, "code": code, "ttl": PAIR_TTL, "port": self.server.port, "addresses": lan_addresses()}
        if op == "stop":
            await self.player.stop()
            return {"ok": True}
        if op == "set":
            if not self.player.busy:
                return {"ok": False, "error": "nothing is playing"}
            paused = req.get("paused") if isinstance(req.get("paused"), bool) else None
            muted = req.get("muted") if isinstance(req.get("muted"), bool) else None
            await self.player.set(paused=paused, pos=_num(req.get("pos")), rate=_num(req.get("rate")),
                                  volume=_num(req.get("volume")), muted=muted)
            return {"ok": True}
        if op == "play":
            video = self._clean_video({"id": req.get("id"), "title": req.get("title") or ""})
            if video is None:
                return {"ok": False, "error": "not a video jcast knows how to play"}
            self.ctl = None
            await self.player.load(video, pos=_num(req.get("pos"), 0.0) or 0.0, paused=bool(req.get("paused")),
                                   source="this computer")
            self._dirty.set()
            return {"ok": True}
        if op == "forget":
            removed = self.clients.forget(req.get("name"))
            for conn in list(self.conns):
                if conn.client and (req.get("name") is None or conn.client.get("name") == req.get("name")):
                    await conn.ws.close(1000, "unpaired")
            return {"ok": True, "removed": removed}
        return {"ok": False, "error": "unknown request"}
