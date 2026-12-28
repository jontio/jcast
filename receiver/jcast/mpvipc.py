"""Talk to mpv over its JSON IPC socket.

mpv is the video player; this is the remote control. Commands get a reply
matched by request id, and mpv also pushes events (including changes to any
property we asked it to watch), which are handed to listeners as they arrive.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable, Dict, List, Optional


class MpvError(Exception):
    """mpv rejected a command, or the connection to it is gone."""


class MpvIPC:
    def __init__(self) -> None:
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._pending: Dict[int, asyncio.Future] = {}
        self._next_id = 0
        self._next_observe = 0
        self._listeners: List[Callable[[dict], None]] = []
        self._read_task: Optional[asyncio.Task] = None
        self.closed = asyncio.Event()

    async def connect(self, path: str, timeout: float = 8.0) -> None:
        """Connect to the socket, waiting for mpv to create it."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last: Optional[Exception] = None
        while loop.time() < deadline:
            if os.path.exists(path):
                try:
                    self._reader, self._writer = await asyncio.open_unix_connection(path, limit=4 * 1024 * 1024)
                    break
                except (ConnectionError, OSError) as e:
                    last = e
            await asyncio.sleep(0.03)
        else:
            raise MpvError("could not connect to mpv at %s: %s" % (path, last or "socket never appeared"))
        self._read_task = asyncio.ensure_future(self._read_loop())

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        self._listeners.append(fn)

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                rid = msg.get("request_id")
                if rid is not None and rid in self._pending:
                    fut = self._pending.pop(rid)
                    if not fut.done():
                        fut.set_result(msg)
                elif "event" in msg:
                    for fn in list(self._listeners):
                        try:
                            fn(msg)
                        except Exception:  # a listener bug must not kill the reader
                            import traceback
                            traceback.print_exc()
        except (ConnectionError, OSError, asyncio.CancelledError, ValueError):
            pass
        finally:
            self.closed.set()
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(MpvError("mpv connection closed"))
            self._pending.clear()

    async def _request(self, command: Any, timeout: float) -> Any:
        if self._writer is None or self.closed.is_set():
            raise MpvError("mpv connection closed")
        self._next_id += 1
        rid = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            self._writer.write((json.dumps({"command": command, "request_id": rid}) + "\n").encode("utf-8"))
            await self._writer.drain()
            reply = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            raise MpvError("mpv did not answer %r" % (command,)) from None
        except (ConnectionError, OSError):
            self._pending.pop(rid, None)
            raise MpvError("mpv connection closed") from None
        if reply.get("error") != "success":
            raise MpvError("%s: %r" % (reply.get("error"), command))
        return reply.get("data")

    async def command(self, *args: Any, timeout: float = 5.0) -> Any:
        return await self._request(list(args), timeout)

    async def command_named(self, name: str, timeout: float = 5.0, **kwargs: Any) -> Any:
        body = {"name": name}
        body.update(kwargs)
        return await self._request(body, timeout)

    async def get(self, prop: str, default: Any = None) -> Any:
        """Read a property; unavailable ones (nothing playing yet) give default."""
        try:
            return await self.command("get_property", prop)
        except MpvError:
            return default

    async def set(self, prop: str, value: Any) -> None:
        await self.command("set_property", prop, value)

    async def observe(self, prop: str) -> None:
        self._next_observe += 1
        await self.command("observe_property", self._next_observe, prop)

    async def close(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:
                pass
        if self._read_task is not None:
            self._read_task.cancel()
            try:
                await self._read_task
            except (asyncio.CancelledError, Exception):
                pass
        self.closed.set()
