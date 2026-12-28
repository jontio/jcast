"""A small HTTP + WebSocket server on asyncio, standard library only.

jcast talks to one kind of client (the browser extension) on a home network,
and sends short JSON text messages. That needs only a slice of RFC 6455, so
it is implemented here rather than pulling in a dependency the installer
would have to manage across distributions:

  * text messages, including fragmented ones
  * ping/pong and the closing handshake
  * no extensions (compression is never negotiated), no binary messages
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import struct
import time
from typing import Awaitable, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_HEADER = 16 * 1024
MAX_MESSAGE = 256 * 1024

OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class ConnectionClosed(Exception):
    """The WebSocket is gone; .code is the close code (1006 if it just dropped)."""

    def __init__(self, code: int = 1006, reason: str = "") -> None:
        super().__init__("connection closed (%d %s)" % (code, reason))
        self.code = code
        self.reason = reason


class Request:
    """A parsed HTTP request head."""

    __slots__ = ("method", "target", "path", "query", "headers", "peer")

    def __init__(self, method: str, target: str, headers: Dict[str, str], peer: str) -> None:
        self.method = method
        self.target = target
        parts = urlsplit(target)
        self.path = parts.path or "/"
        self.query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
        self.headers = headers
        self.peer = peer

    @property
    def is_local(self) -> bool:
        return self.peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


async def read_request(reader: asyncio.StreamReader, peer: str, timeout: float = 10.0) -> Optional[Request]:
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError,
            ConnectionError, OSError):
        return None
    if len(raw) > MAX_HEADER:
        return None
    try:
        lines = raw.decode("iso-8859-1").split("\r\n")
        method, target, version = lines[0].split(" ", 2)
        if not version.startswith("HTTP/1."):
            return None
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                continue
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
    except ValueError:
        return None
    return Request(method.upper(), target, headers, peer)


_REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
            405: "Method Not Allowed", 426: "Upgrade Required", 500: "Internal Server Error"}


def http_response(status: int, body: bytes = b"", content_type: str = "text/plain; charset=utf-8",
                  headers: Optional[Dict[str, str]] = None) -> bytes:
    head = ["HTTP/1.1 %d %s" % (status, _REASONS.get(status, "Status")),
            "Content-Type: " + content_type,
            "Content-Length: %d" % len(body),
            "Connection: close",
            "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff"]
    for k, v in (headers or {}).items():
        head.append("%s: %s" % (k, v))
    return ("\r\n".join(head) + "\r\n\r\n").encode("iso-8859-1") + body


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.encode("ascii") + _GUID).digest()).decode("ascii")


def _is_upgrade(req: Request) -> bool:
    tokens = [t.strip().lower() for t in req.headers.get("connection", "").split(",")]
    return req.headers.get("upgrade", "").lower() == "websocket" and "upgrade" in tokens


def _valid_key(key: str) -> bool:
    try:
        return len(base64.b64decode(key, validate=True)) == 16
    except (binascii.Error, ValueError):
        return False


def _mask(data: bytes, key: bytes) -> bytes:
    n = len(data)
    if not n:
        return data
    pad = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(n, "big")


def encode_frame(opcode: int, payload: bytes, mask_key: Optional[bytes] = None) -> bytes:
    """Build one final frame. Servers send unmasked; pass mask_key to act as a client."""
    n = len(payload)
    mask_bit = 0x80 if mask_key else 0
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, mask_bit | n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, mask_bit | 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, mask_bit | 127, n)
    if mask_key:
        return head + mask_key + _mask(payload, mask_key)
    return head + payload


class WebSocket:
    """One accepted WebSocket connection (server side)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: Request) -> None:
        self._r = reader
        self._w = writer
        self.request = request
        self.closed = False
        self.last_rx = time.monotonic()
        # Who said goodbye, with which code and reason: what the other side sent, or what we
        # sent. Neither means the connection simply dropped.
        self.close_received: Optional[Tuple[int, str]] = None
        self.close_sent: Optional[Tuple[int, str]] = None
        self._send_lock = asyncio.Lock()

    async def recv(self) -> str:
        """Return the next text message, answering pings along the way."""
        parts = []
        total = 0
        in_message = False
        while True:
            fin, opcode, payload = await self._read_frame()
            self.last_rx = time.monotonic()
            if opcode == OP_CLOSE:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
                reason = payload[2:].decode("utf-8", "replace")
                self.close_received = (code, reason)
                await self.close(1000)
                raise ConnectionClosed(code, reason)
            if opcode == OP_PING:
                await self._send_frame(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CONT:
                if not in_message:
                    await self._fail(1002, "unexpected continuation")
            elif opcode == OP_TEXT:
                if in_message:
                    await self._fail(1002, "expected continuation")
                in_message = True
            else:
                await self._fail(1003, "text messages only")
            total += len(payload)
            if total > MAX_MESSAGE:
                await self._fail(1009, "message too big")
            parts.append(payload)
            if fin:
                try:
                    return b"".join(parts).decode("utf-8")
                except UnicodeDecodeError:
                    await self._fail(1007, "invalid utf-8")

    async def _read_frame(self):
        try:
            b0, b1 = await self._r.readexactly(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            n = b1 & 0x7F
            if b0 & 0x70:
                await self._fail(1002, "reserved bits set")
            if not b1 & 0x80:
                await self._fail(1002, "client frames must be masked")
            if opcode not in (OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG):
                await self._fail(1002, "unknown opcode")
            if opcode >= 0x8 and (not fin or n > 125):
                await self._fail(1002, "bad control frame")
            if n == 126:
                (n,) = struct.unpack("!H", await self._r.readexactly(2))
            elif n == 127:
                (n,) = struct.unpack("!Q", await self._r.readexactly(8))
            if n > MAX_MESSAGE:
                await self._fail(1009, "frame too big")
            key = await self._r.readexactly(4)
            payload = await self._r.readexactly(n) if n else b""
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self._abort()
            raise ConnectionClosed(1006) from None
        return fin, opcode, _mask(payload, key)

    async def send(self, text: str) -> None:
        await self._send_frame(OP_TEXT, text.encode("utf-8"))

    async def ping(self) -> None:
        await self._send_frame(OP_PING, b"")

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            raise ConnectionClosed(1006)
        try:
            async with self._send_lock:
                self._w.write(encode_frame(opcode, payload))
                await self._w.drain()
        except (ConnectionError, OSError):
            self._abort()
            raise ConnectionClosed(1006) from None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        self.close_sent = (code, reason)
        try:
            body = struct.pack("!H", code) + reason.encode("utf-8")[:120]
            self._w.write(encode_frame(OP_CLOSE, body))
            await asyncio.wait_for(self._w.drain(), 2)
        except (ConnectionError, OSError, asyncio.TimeoutError):
            pass
        self._abort()

    async def _fail(self, code: int, reason: str) -> None:
        await self.close(code, reason)
        raise ConnectionClosed(code, reason)

    def _abort(self) -> None:
        self.closed = True
        try:
            self._w.close()
        except Exception:
            pass


HttpHandler = Callable[[Request], Awaitable[bytes]]
WsHandler = Callable[[WebSocket], Awaitable[None]]
OriginCheck = Callable[[Optional[str]], bool]


class Server:
    """Serves plain HTTP requests and upgrades /ws to a WebSocket."""

    def __init__(self, host: str, port: int, http_handler: HttpHandler, ws_handler: WsHandler,
                 origin_ok: OriginCheck, ws_path: str = "/ws") -> None:
        self.host = host
        self.port = port
        self._http = http_handler
        self._ws = ws_handler
        self._origin_ok = origin_ok
        self._ws_path = ws_path
        self._server: Optional[asyncio.AbstractServer] = None
        self._tasks: set = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, self.host, self.port, limit=MAX_HEADER)
        if self.port == 0:
            self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server:
            server.close()                      # stop accepting
        # Hang up on whoever is still connected. This has to come before waiting
        # for the server to close, which (on newer Pythons) waits for them to go.
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if server:
            try:
                await asyncio.wait_for(server.wait_closed(), 3)
            except asyncio.TimeoutError:
                pass

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except asyncio.CancelledError:
            pass
        finally:
            self._tasks.discard(task)
            try:
                writer.close()
            except Exception:
                pass

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer_info = writer.get_extra_info("peername")
        peer = peer_info[0] if peer_info else "?"
        req = await read_request(reader, peer)
        if req is None:
            return
        if _is_upgrade(req):
            reply = self._check_upgrade(req)
            if reply is not None:
                await self._write(writer, reply)
                return
            head = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    "Sec-WebSocket-Accept: %s\r\n\r\n" % accept_key(req.headers["sec-websocket-key"]))
            await self._write(writer, head.encode("ascii"))
            ws = WebSocket(reader, writer, req)
            try:
                await self._ws(ws)
            except ConnectionClosed:
                pass
            finally:
                await ws.close(1001)
            return
        if req.method not in ("GET", "HEAD"):
            await self._write(writer, http_response(405, b"method not allowed\n"))
            return
        try:
            reply = await self._http(req)
        except Exception:
            reply = http_response(500, b"internal error\n")
        if req.method == "HEAD":
            reply = reply.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
        await self._write(writer, reply)

    def _check_upgrade(self, req: Request) -> Optional[bytes]:
        if req.path != self._ws_path:
            return http_response(404, b"not found\n")
        if req.method != "GET":
            return http_response(405, b"method not allowed\n")
        if not self._origin_ok(req.headers.get("origin")):
            return http_response(403, b"origin not allowed\n")
        if req.headers.get("sec-websocket-version") != "13":
            return http_response(426, b"websocket version 13 required\n", headers={"Sec-WebSocket-Version": "13"})
        if not _valid_key(req.headers.get("sec-websocket-key", "")):
            return http_response(400, b"bad websocket key\n")
        return None

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, data: bytes) -> None:
        try:
            writer.write(data)
            await asyncio.wait_for(writer.drain(), 10)
        except (ConnectionError, OSError, asyncio.TimeoutError):
            pass
