"""The home-made WebSocket server, checked frame by frame and against a real client library."""
import asyncio
import base64
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
import harness  # noqa: E402,F401  (puts the receiver on sys.path)
from jcast import wsserver  # noqa: E402


async def _http(_req):
    return wsserver.http_response(200, b"hello\n")


class Echo:
    def __init__(self, origin_ok=lambda o: True):
        async def ws(sock):
            while True:
                await sock.send("echo:" + await sock.recv())
        self.server = wsserver.Server("127.0.0.1", 0, _http, ws, origin_ok)


class RawClient:
    """Speaks raw frames so the tests can send things a well-behaved client never would."""

    opened = []

    async def open(self, port, origin=None, version="13", path="/ws"):
        self.r, self.w = await asyncio.open_connection("127.0.0.1", port)
        RawClient.opened.append(self.w)
        key = base64.b64encode(os.urandom(16)).decode()
        head = ["GET %s HTTP/1.1" % path, "Host: x", "Upgrade: websocket", "Connection: keep-alive, Upgrade",
                "Sec-WebSocket-Key: " + key, "Sec-WebSocket-Version: " + version]
        if origin:
            head.append("Origin: " + origin)
        self.w.write(("\r\n".join(head) + "\r\n\r\n").encode())
        reply = (await self.r.readuntil(b"\r\n\r\n")).decode()
        self.status = int(reply.split(" ", 2)[1])
        self.accept_ok = ("sec-websocket-accept: " + wsserver.accept_key(key)).lower() in reply.lower()
        return self

    def raw(self, first_byte, payload, masked=True):
        n = len(payload)
        key = os.urandom(4) if masked else b""
        bit = 0x80 if masked else 0
        if n < 126:
            head = struct.pack("!BB", first_byte, bit | n)
        elif n < 65536:
            head = struct.pack("!BBH", first_byte, bit | 126, n)
        else:
            head = struct.pack("!BBQ", first_byte, bit | 127, n)
        body = wsserver._mask(payload, key) if masked else payload
        self.w.write(head + key + body)

    async def frame(self):
        b0, b1 = await asyncio.wait_for(self.r.readexactly(2), 5)
        n = b1 & 0x7F
        if n == 126:
            (n,) = struct.unpack("!H", await self.r.readexactly(2))
        elif n == 127:
            (n,) = struct.unpack("!Q", await self.r.readexactly(8))
        return b0, (await self.r.readexactly(n) if n else b"")

    async def close_code(self):
        b0, payload = await self.frame()
        assert b0 & 0x0F == wsserver.OP_CLOSE, hex(b0)
        return struct.unpack("!H", payload[:2])[0]


class WebSocketServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.echo = Echo(lambda o: not o or o.startswith("moz-extension://"))
        await self.echo.server.start()
        self.port = self.echo.server.port

    async def asyncTearDown(self):
        for w in RawClient.opened:
            w.close()
        RawClient.opened.clear()
        await self.echo.server.stop()

    async def test_handshake_and_echo(self):
        c = await RawClient().open(self.port, origin="moz-extension://abc")
        self.assertEqual(c.status, 101)
        self.assertTrue(c.accept_ok)
        c.raw(0x81, "héllo ✓".encode())
        b0, payload = await c.frame()
        self.assertEqual((b0, payload.decode()), (0x81, "echo:héllo ✓"))

    async def test_message_sizes_cross_the_length_encodings(self):
        c = await RawClient().open(self.port)
        for n in (0, 125, 126, 65535, 65536, 200000):
            c.raw(0x81, b"x" * n)
            _b0, payload = await c.frame()
            self.assertEqual(len(payload), n + 5)

    async def test_fragmented_message_with_ping_in_the_middle(self):
        c = await RawClient().open(self.port)
        c.raw(0x01, b"one ")            # text, not final
        c.raw(0x89, b"are you there")   # ping between fragments
        c.raw(0x00, b"two ")            # continuation
        c.raw(0x80, b"three")           # final continuation
        b0, payload = await c.frame()
        self.assertEqual((b0 & 0x0F, payload), (wsserver.OP_PONG, b"are you there"))
        _b0, payload = await c.frame()
        self.assertEqual(payload, b"echo:one two three")

    async def test_close_handshake(self):
        c = await RawClient().open(self.port)
        c.raw(0x88, struct.pack("!H", 1000))
        self.assertEqual(await c.close_code(), 1000)

    async def test_protocol_violations_close_the_connection(self):
        cases = {
            "unmasked frame": (lambda c: c.raw(0x81, b"hi", masked=False), 1002),
            "reserved bit": (lambda c: c.raw(0xC1, b"hi"), 1002),
            "binary message": (lambda c: c.raw(0x82, b"\x00\x01"), 1003),
            "stray continuation": (lambda c: c.raw(0x80, b"hi"), 1002),
            "invalid utf-8": (lambda c: c.raw(0x81, b"\xff\xfe"), 1007),
            "too large": (lambda c: c.raw(0x81, b"x" * (wsserver.MAX_MESSAGE + 1)), 1009),
            "fragmented ping": (lambda c: c.raw(0x09, b""), 1002),
        }
        for name, (send, code) in cases.items():
            with self.subTest(name):
                c = await RawClient().open(self.port)
                send(c)
                self.assertEqual(await c.close_code(), code)

    async def test_refuses_web_pages_wrong_paths_and_old_versions(self):
        self.assertEqual((await RawClient().open(self.port, origin="https://evil.example")).status, 403)
        self.assertEqual((await RawClient().open(self.port, path="/other")).status, 404)
        self.assertEqual((await RawClient().open(self.port, version="8")).status, 426)

    async def test_plain_http(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        RawClient.opened.append(w)
        w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        data = await asyncio.wait_for(r.read(), 5)
        self.assertTrue(data.startswith(b"HTTP/1.1 200 OK"))
        self.assertTrue(data.endswith(b"hello\n"))
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        RawClient.opened.append(w)
        w.write(b"POST / HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue((await asyncio.wait_for(r.read(), 5)).startswith(b"HTTP/1.1 405"))

    async def test_works_with_an_independent_client_library(self):
        try:
            from websockets.asyncio.client import connect
        except ImportError:
            self.skipTest("the 'websockets' library is not installed")
        async with connect("ws://127.0.0.1:%d/ws" % self.port, compression="deflate") as ws:
            for text in ("a", "ü" * 1000, "z" * 70000):
                await ws.send(text)
                self.assertEqual(await ws.recv(), "echo:" + text)
            pong = await ws.ping()
            await asyncio.wait_for(pong, 5)


if __name__ == "__main__":
    unittest.main()
