"""Fetch a video stream in bounded chunks so it arrives at full speed.

YouTube serves one long download at barely above playback speed, but hands
out 10 MB slices of the same file as fast as the line allows (yt-dlp does
the same when downloading). mpv asks for "everything from byte N onwards",
so this tiny local server sits in between: mpv reads from it, and it turns
each open-ended request into a run of bounded range requests upstream.

It listens on 127.0.0.1 only, and only serves streams the player registered,
each under an unguessable path, so it cannot be used as a general proxy.
"""
from __future__ import annotations

import collections
import http.client
import http.server
import re
import secrets
import socket
import threading
import time
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urljoin, urlsplit

CHUNK = 10 * 1024 * 1024
PIECE = 64 * 1024
_CONTENT_RANGE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)")
_CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
_FETCH_ERRORS = (http.client.HTTPException, OSError, socket.timeout)
_SKIP_HEADERS = {"host", "range", "connection", "content-length", "accept-encoding", "transfer-encoding"}


class UpstreamError(Exception):
    def __init__(self, message: str, permanent: bool = False, gone: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent
        self.gone = gone             # the link itself was refused; only a fresh one will do


class _Source:
    def __init__(self, url: str, headers: Dict[str, str], chunk: int, epoch: int = 0) -> None:
        self.url = url
        self.epoch = epoch           # which set of streams this belongs to (see StreamProxy.clear)
        self.headers = {k: v for k, v in headers.items() if k.lower() not in _SKIP_HEADERS}
        self.chunk = max(256 * 1024, int(chunk or CHUNK))


class _Upstream:
    """Sequential range requests against one source, reusing the connection between them."""

    def __init__(self, source: _Source) -> None:
        self.source = source
        self.url = source.url
        self.conn: Optional[http.client.HTTPConnection] = None
        self.total: Optional[int] = None
        self.content_type = "application/octet-stream"

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def _connect(self) -> http.client.HTTPConnection:
        if self.conn is None:
            parts = urlsplit(self.url)
            cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            self.conn = cls(parts.netloc, timeout=12)
        return self.conn

    def request(self, first: int, last: int) -> http.client.HTTPResponse:
        """Ask for bytes first..last. Retries passing trouble; raises UpstreamError when it will not work."""
        problem = "no attempt made"
        redirects = 0
        refusals = 0
        attempt = 0
        while attempt < 4:
            parts = urlsplit(self.url)
            path = parts.path + ("?" + parts.query if parts.query else "")
            headers = dict(self.source.headers)
            headers["Range"] = "bytes=%d-%d" % (first, last)
            headers["Accept-Encoding"] = "identity"
            try:
                conn = self._connect()
                conn.request("GET", path or "/", headers=headers)
                resp = conn.getresponse()
            except _FETCH_ERRORS as e:
                problem = "%s: %s" % (type(e).__name__, e)
                self.close()
                attempt += 1
                time.sleep(0.3 * attempt)
                continue
            if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                resp.read()
                self.close()
                redirects += 1
                if redirects > 5:
                    raise UpstreamError("too many redirects")
                self.url = urljoin(self.url, resp.getheader("Location"))
                continue
            if resp.status == 206:
                m = _CONTENT_RANGE.match(resp.getheader("Content-Range") or "")
                if m and m.group(3) != "*":
                    self.total = int(m.group(3))
                self.content_type = resp.getheader("Content-Type") or self.content_type
                return resp
            if resp.status == 200 and first == 0:
                # The server ignored the range and is sending the whole file.
                length = resp.getheader("Content-Length")
                self.total = int(length) if length and length.isdigit() else self.total
                self.content_type = resp.getheader("Content-Type") or self.content_type
                return resp
            resp.read()
            self.close()
            if resp.status == 416:
                raise UpstreamError("range not available", permanent=True)
            if resp.status in (401, 403, 404, 410):
                if resp.status == 403 and refusals < 2:
                    # YouTube now and then refuses a brand new link once and accepts it a moment later.
                    refusals += 1
                    time.sleep(0.5 * refusals)
                    continue
                raise UpstreamError("upstream said %d (the link has probably expired)" % resp.status,
                                    permanent=True, gone=True)
            problem = "HTTP %d" % resp.status
            attempt += 1
            time.sleep(0.4 * attempt)
        raise UpstreamError("upstream failed: %s" % problem)


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    proxy: "StreamProxy"

    def log_message(self, *_args: object) -> None:
        pass

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def _plain(self, status: int, text: str) -> None:
        body = (text + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _client_range(self) -> Tuple[int, Optional[int], bool]:
        value = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d+)-(\d*)$", value.strip())
        if not m:
            return 0, None, False
        return int(m.group(1)), (int(m.group(2)) if m.group(2) else None), True

    def _serve(self, head: bool) -> None:
        self.close_connection = True
        parts = self.path.split("/")
        source = self.proxy.source(parts[1] if len(parts) > 1 else "")
        if source is None:
            self._plain(404, "unknown stream")
            return
        start, end, ranged = self._client_range()
        up = _Upstream(source)
        try:
            try:
                want_last = start + source.chunk - 1 if end is None else min(end, start + source.chunk - 1)
                resp = up.request(start, start if head else want_last)
            except UpstreamError as e:
                self.proxy.log("stream fetch failed: %s" % e)
                if e.gone:
                    self.proxy.gone(source)
                self._plain(416 if "range not available" in str(e) else 502, str(e))
                return
            total = up.total
            if total is None:
                resp.close()
                self._plain(502, "upstream did not say how long the stream is")
                return
            last = total - 1 if end is None else min(end, total - 1)
            self.send_response(206 if ranged else 200)
            self.send_header("Content-Type", up.content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(max(0, last - start + 1)))
            if ranged:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, last, total))
            self.send_header("Connection", "close")
            self.end_headers()
            if head:
                return
            self._pump(up, resp, start, last)
        except _CLIENT_GONE:
            pass                     # mpv closed the connection: it seeked, or playback stopped
        finally:
            up.close()

    def _pump(self, up: _Upstream, resp: Optional[http.client.HTTPResponse], pos: int, last: int) -> None:
        """Copy bytes pos..last to mpv, one bounded upstream request after another."""
        stalls = 0
        while pos <= last:
            before = pos
            try:
                if resp is None:
                    resp = up.request(pos, min(pos + up.source.chunk - 1, last))
                while pos <= last:
                    data = resp.read(min(PIECE, last - pos + 1))
                    if not data:
                        break
                    try:
                        self.wfile.write(data)
                    except OSError as e:
                        # Writing failed, so it is mpv that went away, not the upstream.
                        raise BrokenPipeError(str(e)) from None
                    pos += len(data)
            except BrokenPipeError:
                raise
            except UpstreamError as e:
                self.proxy.log("stream fetch failed at byte %d: %s" % (pos, e))
                if e.gone:
                    self.proxy.gone(up.source)
                return               # mpv sees a short read and reconnects, or gives up
            except _FETCH_ERRORS:
                # The upstream connection died part-way (it also happens after mpv
                # has stopped reading for a while). Carry on from where we were.
                up.close()
            resp = None
            stalls = 0 if pos > before else stalls + 1
            if stalls > 3:
                self.proxy.log("stream fetch stalled at byte %d" % pos)
                return
            if stalls:
                time.sleep(0.3 * stalls)


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        # mpv drops connections whenever it seeks; that is not worth a traceback.
        import sys
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError, OSError)):
            super().handle_error(request, client_address)


class StreamProxy:
    def __init__(self, log: Callable[[str], None] = lambda _m: None,
                 on_gone: Optional[Callable[[int], None]] = None) -> None:
        self.log = log
        self.on_gone = on_gone       # called from a fetcher thread when a link is refused for good
        self.epoch = 0               # goes up each time the streams are replaced
        self._told = -1
        self._sources: "collections.OrderedDict[str, _Source]" = collections.OrderedDict()
        self._lock = threading.Lock()
        handler = type("Handler", (_Handler,), {"proxy": self})
        self._httpd = _Server(("127.0.0.1", 0), handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="jcast-streams", daemon=True)
        self._thread.start()

    def add(self, url: str, headers: Optional[Dict[str, str]] = None, chunk: int = CHUNK, ext: str = "bin") -> str:
        """Register an upstream URL and return the local URL mpv should open instead."""
        token = secrets.token_urlsafe(18)
        with self._lock:
            self._sources[token] = _Source(url, headers or {}, chunk, self.epoch)
            while len(self._sources) > 12:
                self._sources.popitem(last=False)
        return "http://127.0.0.1:%d/%s/stream.%s" % (self.port, token, re.sub(r"[^a-z0-9]", "", ext.lower()) or "bin")

    def source(self, token: str) -> Optional[_Source]:
        with self._lock:
            return self._sources.get(token)

    def clear(self) -> None:
        with self._lock:
            self._sources.clear()
            self.epoch += 1

    def gone(self, source: _Source) -> None:
        """A link was refused for good. Say so once per set of streams, and never about an old set."""
        with self._lock:
            if source.epoch != self.epoch or self._told == self.epoch:
                return
            self._told = self.epoch
        if self.on_gone is not None:
            self.on_gone(source.epoch)

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
