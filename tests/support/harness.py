"""Shared pieces for the jcast tests: a stand-in phone, a media server, and a
receiver started in a throwaway home so nothing touches a real installation.

Everything runs with no window and no sound (mpv is given --vo=null --ao=null).
"""
from __future__ import annotations

import asyncio
import base64
import http.server
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RECEIVER_SRC = os.path.join(ROOT, "receiver")
CACHE = os.path.join(ROOT, "tests", ".cache")
if RECEIVER_SRC not in sys.path:
    sys.path.insert(0, RECEIVER_SRC)

from jcast import wsserver  # noqa: E402

TEST_VIDEO_ID = "jcastTEST01"       # 11 characters, like a real YouTube id
TEST_VIDEO_2 = "jcastTEST02"
MISSING_VIDEO = "jcastGONE01"
MEDIA_SECONDS = 180


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def have(*programs: str) -> bool:
    return all(shutil.which(p) for p in programs)


def make_media() -> str:
    """A three-minute test clip with a running clock in the picture and a tone."""
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "clip-%ds.mp4" % MEDIA_SECONDS)
    if os.path.exists(path) and os.path.getsize(path) > 100000:
        return path
    tmp = path + ".part.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=44100",
        "-t", str(MEDIA_SECONDS), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34", "-g", "30",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", tmp], check=True)
    os.replace(tmp, path)
    return path


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    """Static files with byte-range support (browsers need it to seek in a video)."""

    protocol_version = "HTTP/1.1"
    routes: Dict[str, str] = {}
    pages: Dict[str, bytes] = {}
    refusals: Dict[str, int] = {}      # path -> how many more requests to answer with 403
    hits: Dict[str, int] = {}          # path -> requests seen
    asked: Dict[str, Dict[str, str]] = {}      # path -> the headers of the last request for it
    waits: Dict[str, float] = {}       # path -> seconds to sit on each request before answering

    def log_message(self, *_args: Any) -> None:
        pass

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def _serve(self, head: bool) -> None:
        path = self.path.split("?", 1)[0]
        if path in self.pages:
            body = self.pages[path]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head:
                self.wfile.write(body)
            return
        self.hits[path] = self.hits.get(path, 0) + 1
        self.asked[path] = {name.lower(): value for name, value in self.headers.items()}
        if self.refusals.get(path, 0) > 0:
            self.refusals[path] -= 1
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.waits.get(path):
            time.sleep(self.waits[path])
        file_path = self.routes.get(path)
        if not file_path or not os.path.exists(file_path):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        size = os.path.getsize(file_path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        partial = False
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            try:
                if a:
                    start = int(a)
                    end = int(b) if b else size - 1
                else:
                    start = max(0, size - int(b))
                partial = True
            except ValueError:
                pass
        end = min(end, size - 1)
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % size)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if partial else 200)
        ctype = "video/mp4" if file_path.endswith(".mp4") else "application/octet-stream"
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if head:
            return
        try:
            with open(file_path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


class MediaServer:
    """Serves the test clip (and any test pages) on localhost."""

    def __init__(self) -> None:
        handler = type("Handler", (_RangeHandler,), {"routes": {}, "pages": {}, "refusals": {}, "hits": {}, "asked": {}, "waits": {}})
        self.handler = handler
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.httpd.handle_error = lambda *_a: None      # readers hanging up early is expected
        self.port = self.httpd.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def add_file(self, url_path: str, file_path: str) -> str:
        self.handler.routes[url_path] = file_path
        return self.base + url_path

    def add_page(self, url_path: str, body: str) -> str:
        self.handler.pages[url_path] = body.encode("utf-8")
        return self.base + url_path

    def refuse(self, url_path: str, times: int) -> None:
        """Answer the next `times` requests for this path with 403, as YouTube does for a dead link."""
        self.handler.refusals[url_path] = times

    def slow(self, url_path: str, seconds: float) -> None:
        """Answer every request for this path only after a wait, like a site in no hurry."""
        self.handler.waits[url_path] = seconds

    def hits(self, url_path: str) -> int:
        return self.handler.hits.get(url_path, 0)

    def asked(self, url_path: str) -> Dict[str, str]:
        """The headers (names in small letters) that came with the last request for this path."""
        return dict(self.handler.asked.get(url_path, {}))

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class Gate:
    """A doorway in front of the receiver that can be made to misbehave the way a
    phone's network does after the phone has been asleep.

    Left alone it passes everything through. `swallow(True)` makes new
    connections vanish: they are accepted and never answered, which to the
    extension looks like packets going nowhere. `deaden()` leaves the open
    connections open but carries nothing more through them, in either
    direction: the phone still believes it is connected. `hole(True)` is the
    harshest: new connections get no reply of any kind, not even to their
    first packet, as when the phone's Wi-Fi is still waking up.
    """

    def __init__(self, target_port: int) -> None:
        self.target = target_port
        self.accepted = 0                      # connections that came in, swallowed ones included
        self._swallow = False
        self._closing = False
        self._lock = threading.Lock()
        self._pairs: List[Dict[str, Any]] = []
        self._swallowed: List[socket.socket] = []
        self._hole = False
        self._own: Dict[int, socket.socket] = {}       # our own connections that make the hole, by their port
        self._parked = threading.Event()               # the accepting thread is standing aside for a hole
        self._resume = threading.Event()
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def swallow(self, on: bool) -> None:
        self._swallow = on

    def hole(self, on: bool) -> None:
        """Make new connections go unanswered at the lowest level, or stop doing so.

        Linux silently drops the opening packet of a connection to a socket
        whose queue of not-yet-accepted connections is full. So: stop
        accepting, shrink that queue to one place, and take the place ourselves.
        """
        if on == self._hole:
            return
        if on:
            self._hole = True
            self._parked.clear()
            self._resume.clear()
            self._srv.listen(0)
            self._knock_own()                           # wakes the thread waiting in accept(), which then stands aside
            if not self._parked.wait(5):
                raise RuntimeError("the gate did not stop accepting")
            self._knock_own()                           # this one takes the only place in the queue
            probe = socket.socket()
            probe.settimeout(0.3)
            try:
                probe.connect(("127.0.0.1", self.port))
            except socket.timeout:
                pass
            else:
                raise RuntimeError("the gate still answers: this system does not drop connections to a full queue")
            finally:
                probe.close()
        else:
            with self._lock:
                own = list(self._own.values())
            for s in own:
                s.close()
            self._srv.listen(128)
            self._hole = False
            self._resume.set()

    def _knock_own(self) -> None:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        with self._lock:                                # known before it arrives, so it is never taken for a caller
            self._own[s.getsockname()[1]] = s
        s.settimeout(5)
        s.connect(("127.0.0.1", self.port))

    def deaden(self) -> None:
        with self._lock:
            for pair in self._pairs:
                pair["dead"] = True

    def cut(self) -> None:
        """Hang up every open connection, as the receiver does on a phone it has not heard from."""
        with self._lock:
            pairs, self._pairs = self._pairs, []
        for pair in pairs:
            self._hang_up(pair)

    @staticmethod
    def _hang_up(pair: Dict[str, Any]) -> None:
        for s in pair["socks"]:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

    def _accept(self) -> None:
        while True:
            try:
                client, peer = self._srv.accept()
            except OSError:
                return
            with self._lock:
                ours = self._own.pop(peer[1], None)
            if ours is not None:                        # one of the hole's own: not a caller
                client.close()
                ours.close()
                if self._hole:
                    self._parked.set()
                    self._resume.wait()
                continue
            with self._lock:
                self.accepted += 1
                if self._closing:
                    client.close()
                    return
                if self._swallow:
                    self._swallowed.append(client)      # held open, never read, never answered
                    continue
            try:
                upstream = socket.create_connection(("127.0.0.1", self.target), timeout=2)
                upstream.settimeout(None)
            except OSError:
                client.close()                          # the receiver is not there: hang up, as it would
                continue
            pair = {"dead": False, "socks": (client, upstream)}
            with self._lock:
                self._pairs.append(pair)
            for src, dst in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(pair, src, dst), daemon=True).start()

    def _pump(self, pair: Dict[str, Any], src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                if not pair["dead"]:
                    dst.sendall(data)
        except OSError:
            pass
        if not pair["dead"]:                            # one side hung up: pass that on
            self._hang_up(pair)

    def close(self) -> None:
        with self._lock:
            self._closing = True
            socks = [s for pair in self._pairs for s in pair["socks"]] + self._swallowed + list(self._own.values())
        self._resume.set()
        try:
            self._srv.shutdown(socket.SHUT_RDWR)        # wakes the thread waiting in accept()
        except OSError:
            pass
        self._srv.close()
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()


class ReceiverProc:
    """A real receiver process in a temporary home, playing silently and invisibly."""

    def __init__(self, sources: Dict[str, str], config: Optional[Dict[str, Any]] = None,
                 mpv_args: str = "--vo=null --ao=null", notice_window: bool = False,
                 extra_env: Optional[Dict[str, str]] = None) -> None:
        self.home = tempfile.mkdtemp(prefix="jcast-test-")
        self.port = free_port()
        # wake_command: tests must never switch the real screen on, so a harmless stand-in.
        cfg = {"name": "Test TV", "port": self.port, "bind": "127.0.0.1", "auto_update": False,
               "ended_timeout": 2.0, "max_height": 720, "wake_command": "true"}
        cfg.update(config or {})
        os.makedirs(os.path.join(self.home, "config"))
        with open(os.path.join(self.home, "config", "config.json"), "w") as f:
            json.dump(cfg, f)
        env = dict(os.environ)
        env.update({
            "JCAST_HOME": self.home,
            "JCAST_TOOLS": os.path.expanduser("~/.local/share/jcast/bin"),
            "JCAST_DEV_SOURCES": json.dumps(sources),
            "JCAST_MPV_ARGS": mpv_args,
            "JCAST_PROXY_CHUNK": str(512 * 1024),     # small, so the test clip takes many chunk requests
            "JCAST_NO_NOTICE_WINDOW": "" if notice_window else "1",
            "PYTHONPATH": RECEIVER_SRC,
            "PYTHONUNBUFFERED": "1",
        })
        env.update(extra_env or {})
        self.env = env
        self.log_path = os.path.join(self.home, "receiver.log")
        self._log = open(self.log_path, "ab")
        self.restart()

    def restart(self) -> None:
        """Start the receiver (again), keeping its home so paired phones are remembered."""
        self.proc = subprocess.Popen([sys.executable, "-m", "jcast", "run"], env=self.env, stdout=self._log,
                                     stderr=subprocess.STDOUT)
        self._wait_up()

    def _wait_up(self) -> None:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("receiver exited early:\n" + self.log())
            try:
                with urllib.request.urlopen("http://127.0.0.1:%d/health" % self.port, timeout=1) as r:
                    if r.read().strip() == b"ok":
                        return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("receiver did not start:\n" + self.log())

    def log(self) -> str:
        self._log.flush()
        with open(self.log_path, "r", errors="replace") as f:
            return f.read()

    def status(self) -> Dict[str, Any]:
        with urllib.request.urlopen("http://127.0.0.1:%d/status.json" % self.port, timeout=5) as r:
            return json.load(r)

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "jcast"] + list(args), env=self.env, capture_output=True,
                              text=True, timeout=60)

    def pair_code(self) -> str:
        out = self.cli("pair")
        for line in out.stdout.splitlines():
            if "code:" in line:
                return "".join(ch for ch in line.split("code:", 1)[1] if ch.isdigit())
        raise RuntimeError("no pairing code in: %r %r" % (out.stdout, out.stderr))

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self._log.close()
        shutil.rmtree(self.home, ignore_errors=True)


class Mouse:
    """A hand on the TV computer's mouse: tells the receiver's mpv where the
    pointer is and what the left button and the wheel do, as the desktop would.

    The tests' mpv has no window, so positions are in the overlay's own units:
    1280 across and 720 down.
    """

    def __init__(self, receiver: ReceiverProc) -> None:
        self.path = os.path.join(receiver.home, "run", "mpv.sock")

    async def _tell(self, *command: Any) -> None:
        reader, writer = await asyncio.open_unix_connection(self.path)
        try:
            writer.write((json.dumps({"command": list(command), "request_id": 1}) + "\n").encode("utf-8"))
            await writer.drain()
            while True:
                line = await asyncio.wait_for(reader.readline(), 5)
                if not line:
                    raise RuntimeError("mpv hung up")
                reply = json.loads(line)
                if reply.get("request_id") == 1:
                    if reply.get("error") != "success":
                        raise RuntimeError("mpv would not %r: %r" % (command, reply))
                    return
        finally:
            writer.close()

    async def move(self, x: float, y: float) -> None:
        await self._tell("mouse", int(round(x)), int(round(y)))

    async def down(self) -> None:
        await self._tell("keydown", "MBTN_LEFT")

    async def up(self) -> None:
        await self._tell("keyup", "MBTN_LEFT")

    async def click(self, x: float, y: float) -> None:
        await self.move(x, y)
        await self.down()
        await self.up()

    async def drag(self, x0: float, y0: float, x1: float, y1: float) -> None:
        await self.move(x0, y0)
        await self.down()
        for i in range(1, 6):
            await self.move(x0 + (x1 - x0) * i / 5, y0 + (y1 - y0) * i / 5)
        await self.up()

    async def wheel(self, up: bool) -> None:
        await self._tell("keypress", "WHEEL_UP" if up else "WHEEL_DOWN")


class Phone:
    """A minimal WebSocket client that speaks the jcast protocol like the extension does."""

    _made = 0

    def __init__(self, port: int, origin: Optional[str] = "moz-extension://test", cid: Optional[str] = None) -> None:
        # Like a real browser tab, every stand-in gets an id nobody has used before.
        Phone._made += 1
        self.port = port
        self.origin = origin
        self.cid = "%s-%d-%s" % (cid or "tab", Phone._made, os.urandom(3).hex())
        self.seq = 0
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self.inbox: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        self.last_status: Optional[Dict[str, Any]] = None
        self.http_status: Optional[int] = None
        self._task: Optional[asyncio.Task] = None
        self.closed = False

    async def connect(self) -> "Phone":
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = ["GET /ws HTTP/1.1", "Host: 127.0.0.1:%d" % self.port, "Upgrade: websocket",
                 "Connection: Upgrade", "Sec-WebSocket-Key: " + key, "Sec-WebSocket-Version: 13"]
        if self.origin:
            lines.append("Origin: " + self.origin)
        self.writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = (await self.reader.readuntil(b"\r\n\r\n")).decode()
        self.http_status = int(head.split(" ", 2)[1])
        if self.http_status != 101:
            self.closed = True
            return self
        assert ("sec-websocket-accept: " + wsserver.accept_key(key)).lower() in head.lower(), head
        self._task = asyncio.ensure_future(self._read())
        return self

    async def _read(self) -> None:
        assert self.reader is not None
        try:
            while True:
                b0, b1 = await self.reader.readexactly(2)
                n = b1 & 0x7F
                if n == 126:
                    (n,) = struct.unpack("!H", await self.reader.readexactly(2))
                elif n == 127:
                    (n,) = struct.unpack("!Q", await self.reader.readexactly(8))
                payload = await self.reader.readexactly(n) if n else b""
                opcode = b0 & 0x0F
                if opcode == wsserver.OP_PING:
                    await self._frame(wsserver.OP_PONG, payload)
                elif opcode == wsserver.OP_CLOSE:
                    break
                elif opcode == wsserver.OP_TEXT:
                    msg = json.loads(payload.decode())
                    if msg.get("t") == "status":
                        self.last_status = msg
                    await self.inbox.put(msg)
        except (asyncio.IncompleteReadError, ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            self.closed = True

    async def _frame(self, opcode: int, payload: bytes) -> None:
        assert self.writer is not None
        self.writer.write(wsserver.encode_frame(opcode, payload, mask_key=os.urandom(4)))
        await self.writer.drain()

    async def send(self, obj: Dict[str, Any]) -> None:
        await self._frame(wsserver.OP_TEXT, json.dumps(obj).encode())

    async def cmd(self, op: str, **fields: Any) -> int:
        self.seq += 1
        await self.send(dict(fields, t="cmd", cid=self.cid, seq=self.seq, op=op))
        return self.seq

    async def recv(self, timeout: float = 5.0) -> Dict[str, Any]:
        return await asyncio.wait_for(self.inbox.get(), timeout)

    async def expect(self, kind: str, timeout: float = 5.0) -> Dict[str, Any]:
        """Next message of the given type, skipping status updates in between."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                raise AssertionError("no %r message arrived" % kind)
            msg = await self.recv(left)
            if msg.get("t") == kind:
                return msg
            if msg.get("t") == "error" and kind != "error":
                raise AssertionError("receiver said: %r" % msg)

    async def status(self, pred: Callable[[Dict[str, Any]], bool], timeout: float = 15.0,
                     what: str = "status") -> Dict[str, Any]:
        """Wait for a status update that satisfies pred."""
        deadline = asyncio.get_running_loop().time() + timeout
        seen: List[str] = []
        while True:
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                raise AssertionError("timed out waiting for %s; states seen: %s; last: %r" % (
                    what, seen[-12:], self.last_status))
            try:
                msg = await self.recv(left)
            except asyncio.TimeoutError:
                continue
            if msg.get("t") != "status":
                continue
            seen.append("%s@%.1f" % (msg["state"], msg["pos"]))
            if pred(msg):
                return msg

    async def fresh(self, pred: Callable[[Dict[str, Any]], bool] = lambda s: True, timeout: float = 15.0,
                    what: str = "status") -> Dict[str, Any]:
        """Like status(), but ignores anything that arrived before this call."""
        while not self.inbox.empty():
            self.inbox.get_nowait()
        return await self.status(pred, timeout, what)

    async def settled(self, seq: int, pred: Callable[[Dict[str, Any]], bool], timeout: float = 15.0,
                      what: str = "status") -> Dict[str, Any]:
        """Wait for a status that reflects command `seq` and satisfies pred."""
        return await self.status(lambda s: s["acks"].get(self.cid, 0) >= seq and pred(s), timeout, what)

    async def pair(self, receiver: ReceiverProc, name: str = "Test phone") -> str:
        code = await asyncio.to_thread(receiver.pair_code)
        await self.send({"t": "pair", "code": code, "client": "client-" + self.cid, "name": name})
        token = (await self.expect("paired"))["token"]
        await self.expect("welcome")
        return token

    async def close(self) -> None:
        if self.writer is not None and not self.closed:
            try:
                await self._frame(wsserver.OP_CLOSE, struct.pack("!H", 1000))
            except (ConnectionError, OSError):
                pass
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, 2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        if self.writer is not None:
            self.writer.close()
