"""The chunked fetcher must hand mpv exactly the bytes it asked for."""
import hashlib
import http.client
import http.server
import os
import socket
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "support"))
from harness import CACHE, MediaServer  # noqa: E402
from jcast.streamproxy import StreamProxy  # noqa: E402

SIZE = 3 * 1024 * 1024 + 12345


class _Flaky(http.server.BaseHTTPRequestHandler):
    """An upstream that redirects once, fails now and then, and cuts some responses short."""

    protocol_version = "HTTP/1.1"
    data = b""
    hits = 0

    def log_message(self, *_a):
        pass

    def do_GET(self):
        cls = type(self)
        cls.hits += 1
        if self.path == "/start":
            self.send_response(302)
            self.send_header("Location", "/real")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/gone":
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if cls.hits % 4 == 0:
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        a, b = self.headers["Range"][6:].split("-")
        a, b = int(a), min(int(b), len(cls.data) - 1)
        body = cls.data[a:b + 1]
        self.send_response(206)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Range", "bytes %d-%d/%d" % (a, b, len(cls.data)))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if cls.hits % 5 == 0:
            self.wfile.write(body[: len(body) // 2])   # promise more than is sent, then hang up
            self.wfile.flush()
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        self.wfile.write(body)


class StreamProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.makedirs(CACHE, exist_ok=True)
        cls.path = os.path.join(CACHE, "random.bin")
        if not os.path.exists(cls.path) or os.path.getsize(cls.path) != SIZE:
            with open(cls.path, "wb") as f:
                f.write(os.urandom(SIZE))
        with open(cls.path, "rb") as f:
            cls.data = f.read()
        cls.media = MediaServer()
        cls.upstream = cls.media.add_file("/random.bin", cls.path)
        cls.problems = []
        cls.proxy = StreamProxy(cls.problems.append)

    @classmethod
    def tearDownClass(cls):
        cls.proxy.close()
        cls.media.close()

    def fetch(self, url, rng=None, method="GET"):
        host, path = url[7:].split("/", 1)
        conn = http.client.HTTPConnection(host, timeout=20)
        conn.request(method, "/" + path, headers={"Range": rng} if rng else {})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp, body

    def test_whole_file_arrives_intact_across_many_chunks(self):
        local = self.proxy.add(self.upstream, chunk=300 * 1024, ext="mp4")
        resp, body = self.fetch(local)
        self.assertEqual((resp.status, len(body)), (200, SIZE))
        self.assertEqual(hashlib.sha256(body).digest(), hashlib.sha256(self.data).digest())
        self.assertEqual(resp.getheader("Accept-Ranges"), "bytes")

    def test_ranges(self):
        local = self.proxy.add(self.upstream, chunk=256 * 1024)
        for first, last in ((0, 0), (0, 999), (5, 300 * 1024), (1000000, None), (SIZE - 10, None), (SIZE - 1, SIZE + 99)):
            with self.subTest(first=first, last=last):
                resp, body = self.fetch(local, "bytes=%d-%s" % (first, "" if last is None else last))
                end = SIZE - 1 if last is None else min(last, SIZE - 1)
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.getheader("Content-Range"), "bytes %d-%d/%d" % (first, end, SIZE))
                self.assertEqual(body, self.data[first:end + 1])

    def test_head_and_errors(self):
        local = self.proxy.add(self.upstream)
        resp, body = self.fetch(local, method="HEAD")
        self.assertEqual((resp.status, resp.getheader("Content-Length"), body), (200, str(SIZE), b""))
        self.assertEqual(self.fetch(local, "bytes=%d-" % SIZE)[0].status, 416)
        self.assertEqual(self.fetch(local.replace("/stream", "x/stream"))[0].status, 404)
        missing = self.proxy.add(self.media.base + "/missing.bin")
        self.assertEqual(self.fetch(missing)[0].status, 502)

    def test_a_reader_that_leaves_early_does_not_wedge_the_fetcher(self):
        local = self.proxy.add(self.upstream, chunk=256 * 1024)
        host, path = local[7:].split("/", 1)
        for _ in range(5):
            conn = http.client.HTTPConnection(host, timeout=20)
            conn.request("GET", "/" + path)
            conn.getresponse().read(1000)
            conn.close()                      # as mpv does when it seeks
        self.assertEqual(self.fetch(local, "bytes=10-19")[1], self.data[10:20])

    def test_redirects_failures_and_short_responses_are_ridden_out(self):
        _Flaky.data, _Flaky.hits = self.data, 0
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Flaky)
        httpd.handle_error = lambda *_a: None
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            base = "http://127.0.0.1:%d" % httpd.server_address[1]
            resp, body = self.fetch(self.proxy.add(base + "/start", chunk=200 * 1024))
            self.assertEqual(resp.status, 200)
            self.assertEqual(hashlib.sha256(body).digest(), hashlib.sha256(self.data).digest())
            self.assertGreater(_Flaky.hits, SIZE // (200 * 1024))
            self.assertEqual(self.fetch(self.proxy.add(base + "/gone"))[0].status, 502)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
