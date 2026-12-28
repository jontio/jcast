"""The cast session: runs mpv and turns phone commands into playback.

One mpv process lives for as long as something is being cast. It opens
full-screen when the first video is requested and goes away when casting
stops, so the desktop is left alone the rest of the time.

The TV is the clock. The phone asks for things (load, pause, seek, speed)
and this module carries them out and reports where playback really is; the
phone then keeps itself in step with that report.
"""
from __future__ import annotations

import asyncio
import collections
import glob
import json
import os
import shlex
import shutil
import time
from typing import Any, Callable, Deque, Dict, List, Optional

from . import controls, osd, paths, sites, tools
from .config import Config
from .mpvipc import MpvError, MpvIPC
from .resolve import Resolved, ResolveError, resolve, ytdl_format
from .streamproxy import CHUNK, StreamProxy

_HEIGHTS = (480, 720, 1080, 1440, 2160)
MAX_RETRIES = 1          # fresh starts allowed per video in ten minutes before the error is shown
_OBSERVED = ("pause", "core-idle", "eof-reached", "speed", "volume", "mute", "duration",
             "media-title", "seeking", "mouse-pos", "fullscreen", "osd-dimensions")
_OVERLAY_ID = 1
_CLICK = "jcast-click"   # the name the left mouse button reports under
# The left button comes to us (see controls.py); the wheel is the volume on every version of mpv.
_KEYS = (("MBTN_LEFT", "script-binding " + _CLICK), ("WHEEL_UP", "add volume 5"), ("WHEEL_DOWN", "add volume -5"))


def now_ms() -> int:
    """Milliseconds on a clock that never jumps; only differences matter."""
    return int(time.monotonic() * 1000)


def display_env(env: Dict[str, str]) -> Dict[str, str]:
    """Make sure mpv can find the screen even if we were started without one.

    A service started at login may run before the desktop exports its display
    variables, so fall back to looking for the display sockets directly.
    """
    out = dict(env)
    runtime = out.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    if os.path.isdir(runtime):
        out["XDG_RUNTIME_DIR"] = runtime
    if not out.get("WAYLAND_DISPLAY"):
        socks = sorted(p for p in glob.glob(os.path.join(runtime, "wayland-*")) if not p.endswith(".lock"))
        if socks:
            out["WAYLAND_DISPLAY"] = os.path.basename(socks[0])
    if not out.get("DISPLAY"):
        xs = sorted(glob.glob("/tmp/.X11-unix/X*"))
        if xs:
            out["DISPLAY"] = ":" + os.path.basename(xs[0])[1:]
    return out


def screen_asleep(drm_dir: str = "/sys/class/drm") -> Optional[bool]:
    """Has the desktop switched a connected screen off to save power? None if that cannot be told."""
    states = []
    for connector in glob.glob(os.path.join(drm_dir, "card*-*")):
        try:
            with open(os.path.join(connector, "status")) as f:
                if f.read().strip() != "connected":
                    continue
            with open(os.path.join(connector, "dpms")) as f:
                states.append(f.read().strip())
        except OSError:
            continue
    if not states:
        return None
    return any(state != "On" for state in states)


def wake_commands(env: Dict[str, str], which: Callable[[str], Optional[str]] = shutil.which,
                  running: Optional[Callable[[str], bool]] = None) -> List[List[str]]:
    """Commands that turn a sleeping screen back on, for whichever desktop this is.

    Opening a window or playing a video does not do it: the desktop only wakes
    the screen for a key press or a mouse move, or when asked like this.
    """
    running = running or _running
    cmds: List[List[str]] = []
    if which("kscreen-doctor"):                               # KDE Plasma
        cmds.append(["kscreen-doctor", "--dpms", "on"])
    if running("gnome-shell") and which("gdbus"):             # GNOME
        cmds.append(["gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver",
                     "--object-path", "/org/gnome/ScreenSaver",
                     "--method", "org.gnome.ScreenSaver.SetActive", "false"])
    if env.get("DISPLAY") and not env.get("WAYLAND_DISPLAY") and which("xset"):     # plain X11
        cmds.append(["xset", "dpms", "force", "on"])
        cmds.append(["xset", "s", "reset"])
    return cmds


def _running(program: str) -> bool:
    """Is a program of this name running as the current user?"""
    uid = os.getuid()
    for comm in glob.glob("/proc/[0-9]*/comm"):
        try:
            if os.stat(os.path.dirname(comm)).st_uid != uid:
                continue
            with open(comm) as f:
                if f.read().strip() == program:
                    return True
        except OSError:
            continue
    return False


def pick_height(screen_height: Optional[float]) -> int:
    """Tallest standard video height worth fetching for this screen."""
    if not screen_height or screen_height <= 0:
        return 1080
    best = _HEIGHTS[0]
    for h in _HEIGHTS:
        if h <= screen_height * 1.12:
            best = h
    return best


def friendly_error(lines: List[str], site: str = "The site") -> str:
    """Boil mpv's log lines down to one sentence worth showing on a TV."""
    from .resolve import explain
    return explain("\n".join(lines), site)


def header_fields(headers: Dict[str, str]) -> List[str]:
    """Request headers in the form mpv's http-header-fields option takes."""
    return ["%s: %s" % (name, value) for name, value in headers.items()
            if name and value and "\n" not in name + value and "\r" not in name + value]


def edl_for(urls: List[str]) -> str:
    """One mpv source that plays several streams together (picture and sound are separate files)."""
    if len(urls) == 1:
        return urls[0]
    return "edl://" + "".join("!new_stream;!no_clip;!no_chapters;%%%d%%%s;" % (len(u.encode("utf-8")), u)
                              for u in urls)


class Player:
    def __init__(self, cfg: Config, on_change: Callable[[], None], log: Callable[[str], None]) -> None:
        self.cfg = cfg
        self._on_change = on_change
        self.log = log
        self._lock = asyncio.Lock()
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._mpv: Optional[MpvIPC] = None
        self._tasks: Dict[str, asyncio.Task] = {}
        self._osd_kick = asyncio.Event()
        self._osd_last = ""
        self._logs: Deque[str] = collections.deque(maxlen=40)
        self._mpv_version = tools.mpv_version() or (0, 0)
        self._screen_height: Optional[float] = self._load_screen_height()
        try:
            self._dev_sources = json.loads(os.environ.get("JCAST_DEV_SOURCES") or "{}")
        except ValueError:
            self._dev_sources = {}
        self._proxy: Optional[StreamProxy] = None
        self._resolved: Dict[str, Any] = {}      # video id -> (when, format, Resolved)
        self._woke_at = -1e9
        self.pointer = controls.Pointer()
        self._window_px = (0.0, 0.0)             # the window's size in pixels, once mpv has one
        self._fullscreen = True
        self._clicks: Deque[Any] = collections.deque()
        self._clicked = asyncio.Event()
        self.gen = 0
        self.volume = 100
        self.muted = False
        self.scene = osd.Scene()
        self._reset()

    # ------------------------------------------------------------------ state

    def _reset(self) -> None:
        self.video: Optional[Dict[str, Any]] = None
        self.phase = "idle"                  # idle | loading | active | error
        self.error: Optional[Dict[str, str]] = None
        self.paused = False
        self.rate = 1.0
        self.duration: Optional[float] = None
        self.target_pos = 0.0                # where playback will be once a load/seek lands
        self.source = ""
        self._seeking = False                # a seek we issued has not landed yet
        self._core_idle = True               # mpv is not advancing (buffering, seeking, paused)
        self._eof = False
        self._entry_id: Optional[int] = None
        self._buffering_since: Optional[float] = None
        self._last_pos: Optional[float] = None   # where playback was when we last looked
        self._retries: List[float] = []          # when we last started over with fresh streams
        self._resuming = False                   # the next start continues a video already being watched

    def state(self) -> str:
        if self.phase != "active":
            return self.phase
        if self._eof:
            return "ended"
        if self.paused:
            return "paused"
        if self._seeking or self._core_idle:
            return "buffering"
        return "playing"

    @property
    def busy(self) -> bool:
        return self.phase != "idle"

    async def snapshot(self) -> Dict[str, Any]:
        """Where playback is right now. `pos` is valid at the instant `now`."""
        pos = self.target_pos
        stamp = now_ms()
        mpv = self._mpv
        if self.phase == "active" and not self._seeking and mpv is not None:
            value = await mpv.get("time-pos")
            stamp = now_ms()
            if self._seeking or self.phase != "active":
                pos = self.target_pos          # a seek or load slipped in while we asked
            elif isinstance(value, (int, float)):
                pos = float(value)
                self._last_pos = pos
        state = self.state()
        return {
            "state": state,
            "moving": state == "playing",
            "video": self.video,
            "gen": self.gen,
            "pos": round(max(0.0, pos), 3),
            "now": stamp,
            "paused": self.paused,
            "rate": self.rate,
            "duration": self.duration,
            "volume": self.volume,
            "muted": self.muted,
            "error": self.error,
        }

    def _changed(self) -> None:
        self._osd_kick.set()
        self._on_change()

    # --------------------------------------------------------------- commands

    async def load(self, video: Dict[str, Any], pos: float = 0.0, paused: bool = False,
                   rate: float = 1.0, source: str = "") -> None:
        self._wake()
        async with self._lock:
            self.gen += 1
            self._cancel("ended", "error", "resolve")
            self._reset()
            # Keep what was asked for in local variables: a freshly started mpv
            # reports its own defaults, which would otherwise overwrite these
            # before they have been applied.
            want_paused = bool(paused)
            want_rate = min(4.0, max(0.25, float(rate)))
            self.video = dict(video)
            self.phase = "loading"
            self.paused = want_paused
            self.rate = want_rate
            self.duration = video.get("duration")
            self.target_pos = 0.0 if video.get("live") else max(0.0, float(pos))
            self.source = source
            self._logs.clear()
            self.scene = osd.Scene(aspect=self.scene.aspect, mode="loading", title=video.get("title") or "",
                                   source=source, duration=self.duration, live=bool(video.get("live")),
                                   paused=self.paused, volume=self.volume, muted=self.muted,
                                   notice=self.scene.notice, notice_caption=self.scene.notice_caption,
                                   notice_at=self.scene.notice_at, notice_hold=self.scene.notice_hold)
            self._changed()
            try:
                await self._ensure_mpv()
                m = self._mpv
                assert m is not None
                await m.command("stop")       # silence whatever was playing; the loading card takes over
                await m.set("pause", want_paused)
                await m.set("speed", want_rate)
                self.paused, self.rate = want_paused, want_rate
                self.scene.paused = want_paused
            except MpvError as e:
                self.log("could not start the player: %s" % e)
                self._fail("player", self._startup_failure(str(e)))
                return
            self._task("resolve", self._open(self.gen))

    async def _open(self, gen: int) -> None:
        """Find the video's streams (the slow part), then hand them to mpv."""
        video = self.video
        if video is None:
            return
        use_ytdl = False
        headers: Dict[str, str] = {}
        look = sites.lookup(video["id"], self.cfg.sign_in)
        try:
            if look is None:
                raise ResolveError("That is not a video jcast knows how to play.")
            dev = self._dev_sources.get(video["id"])
            if dev is not None:
                # Test media. A "proxy:" prefix sends it through the chunked fetcher too.
                url = self._proxied([(dev[6:], {}, int(os.environ.get("JCAST_PROXY_CHUNK") or CHUNK), "mp4")]) \
                    if dev.startswith("proxy:") else dev
            else:
                found = await self._resolve(video["id"])
                if gen != self.gen:
                    return
                self._adopt(found)
                if found.direct and look.site.sliced:
                    url = self._proxied([(st.url, st.headers, st.chunk, st.ext) for st in found.streams])
                    self.log("  streams: %s" % found.label)
                elif found.plain:
                    # The other sites do not slow a download down, so mpv fetches these itself.
                    url, headers = edl_for([st.url for st in found.streams]), found.streams[0].headers
                    self.log("  streams from %s: %s" % (look.site.name, found.label))
                else:
                    # Live streams and unusual formats: let mpv's own support for these sites handle them.
                    url, use_ytdl = look.url, True
                    self.log("  %s: handing over to mpv's own support for %s" % (
                        "live stream" if found.live else found.label, look.site.name))
        except ResolveError as e:
            if gen == self.gen and self.phase == "active":
                # Fresh streams were wanted for a video that is still playing from
                # its buffer. Leave it be; it ends when the buffer runs out.
                self.log("  could not look the video up again: %s" % e)
            elif gen == self.gen:
                self._fail("unavailable", str(e))
            return
        async with self._lock:
            m = self._mpv
            if gen != self.gen or self.phase not in ("loading", "active") or m is None or self.video is None:
                return
            try:
                if self.phase == "active":
                    # Fresh streams for a video that is still playing (see _try_again):
                    # carry on from where it is now.
                    pos = None if self._seeking else await m.get("time-pos")
                    if isinstance(pos, (int, float)):
                        self.target_pos = float(pos)
                    self._back_to_loading()
                await m.set("ytdl", use_ytdl)
                if use_ytdl:
                    await m.set("ytdl-format", self._format())
                    raw = dict(opt.partition("=")[::2] for opt in tools.ytdl_raw_options())
                    raw["playlist-items"] = "1"      # a page holding several videos: its first, as in resolve.py
                    raw.update(look.options)
                    await m.set("ytdl-raw-options", raw)
                await m.set("http-header-fields", header_fields(headers))
                starts_later = self.target_pos >= 1.0 and not self.video.get("live")
                await m.set("start", "%.3f" % self.target_pos if starts_later else "none")
                reply = await m.command("loadfile", url, "replace", timeout=10)
                self._entry_id = reply.get("playlist_entry_id") if isinstance(reply, dict) else None
            except MpvError as e:
                self.log("could not start playback: %s" % e)
                self._fail("player", self._startup_failure(str(e)))
            self._changed()

    async def _resolve(self, key: str) -> Resolved:
        fmt = self._format()
        cached = self._resolved.get(key)
        if cached and cached[1] == fmt and time.monotonic() - cached[0] < 1800:
            return cached[2]
        found = await resolve(key, fmt, self.cfg.sign_in)
        self._resolved[key] = (time.monotonic(), fmt, found)
        while len(self._resolved) > 8:
            self._resolved.pop(next(iter(self._resolved)))
        return found

    def _back_to_loading(self) -> None:
        if self.phase == "active":
            self._resuming = True        # no need to show the title card again
        self.phase = "loading"
        self.scene.mode = "loading"
        self._entry_id = None            # whatever the old attempt still reports is no longer ours
        self._seeking = False
        self._buffering_since = None
        self._set_eof(False)

    def _try_again(self, why: str, stopped: bool) -> bool:
        """Start over with freshly looked-up streams, from where playback had got to.

        A video's links stop working after some hours, and now and then one is
        refused from the start. `stopped` says mpv has already given up on the
        old streams; otherwise it plays on from its buffer until the new ones
        are ready. Returns False when this has been tried enough already.
        """
        video = self.video
        if video is None or self.phase not in ("loading", "active"):
            return False
        pending = self._tasks.get("resolve")
        under_way = pending is not None and not pending.done()
        if not under_way:
            now = time.monotonic()
            self._retries = [t for t in self._retries if now - t < 600]
            if len(self._retries) >= MAX_RETRIES:
                return False
            self._retries.append(now)
            self._resolved.pop(video["id"], None)
            self.log("  %s; looking the video up again" % why)
        if stopped:
            if self.phase == "active" and not self._seeking and self._last_pos is not None \
                    and not video.get("live"):
                self.target_pos = self._last_pos
            self._back_to_loading()
        if not under_way:
            self._task("resolve", self._open(self.gen))
        self._changed()
        return True

    def _streams_gone(self, epoch: int) -> None:
        """The stream fetcher was refused for good (called on the event loop)."""
        if self._proxy is None or epoch != self._proxy.epoch:
            return                       # about streams we have already moved on from
        self._try_again("the video's links stopped working", stopped=False)

    def _adopt(self, found: Resolved) -> None:
        """Fill in what the phone did not tell us with what the site says."""
        video = self.video
        if video is None:
            return
        if found.title and not video.get("title"):
            video["title"] = found.title
            self.scene.title = found.title
        if found.duration and not video.get("duration"):
            video["duration"] = found.duration
            self.duration = found.duration
            self.scene.duration = found.duration
        if found.live and not video.get("live"):
            video["live"] = True
            self.scene.live = True
            self.target_pos = 0.0
        self._changed()

    def _proxied(self, streams: List[Any]) -> str:
        if self._proxy is None:
            loop = asyncio.get_running_loop()

            def gone(epoch: int) -> None:        # runs on a fetcher thread
                try:
                    loop.call_soon_threadsafe(self._streams_gone, epoch)
                except RuntimeError:
                    pass                         # the receiver is shutting down

            self._proxy = StreamProxy(self.log, gone)
        self._proxy.clear()
        return edl_for([self._proxy.add(url, headers, chunk, ext) for url, headers, chunk, ext in streams])

    async def set(self, paused: Optional[bool] = None, pos: Optional[float] = None,
                  rate: Optional[float] = None, volume: Optional[float] = None,
                  muted: Optional[bool] = None) -> None:
        if self.busy:
            self._wake()
        async with self._lock:
            m = self._mpv
            try:
                if volume is not None:
                    self.volume = int(round(min(100.0, max(0.0, float(volume)))))
                    if m is not None:
                        await m.set("volume", self.volume)
                if muted is not None:
                    self.muted = bool(muted)
                    if m is not None:
                        await m.set("mute", self.muted)
                if m is None or self.phase not in ("loading", "active") or self.video is None:
                    return
                if rate is not None:
                    self.rate = min(4.0, max(0.25, float(rate)))
                    await m.set("speed", self.rate)
                if pos is not None and not self.video.get("live"):
                    self.target_pos = max(0.0, float(pos))
                    self._last_pos = self.target_pos
                    if self.phase == "active":
                        self._seeking = True
                        self._eof = False
                        self._cancel("ended")
                        self.scene.seek_at = time.monotonic()
                        self.scene.pos = self.target_pos
                        await m.command("seek", self.target_pos, "absolute")
                    # While still loading, _settle_start() applies target_pos once playback begins.
                if paused is not None:
                    self.paused = bool(paused)
                    await m.set("pause", self.paused)
            except MpvError as e:
                self.log("command failed: %s" % e)
            finally:
                self._changed()

    async def stop(self) -> None:
        async with self._lock:
            await self._end_session()

    async def notice(self, big: str, caption: str, hold: float) -> None:
        """Show a large centred message on the TV: the pairing code.

        If something is playing it appears over the video. Otherwise the player
        window is opened just for this, so the code can be read from the sofa.
        """
        self._wake()
        async with self._lock:
            self.scene.notice = big
            self.scene.notice_caption = caption
            self.scene.notice_at = time.monotonic()
            self.scene.notice_hold = hold
            if self.phase == "idle" and not os.environ.get("JCAST_NO_NOTICE_WINDOW"):
                try:
                    await self._ensure_mpv()
                except MpvError as e:
                    self.log("could not show the pairing code on screen: %s" % e)
            self._task("notice", self._after_notice(hold))
            self._osd_kick.set()

    def clear_notice(self) -> None:
        self.scene.notice = ""
        self._osd_kick.set()
        self._cancel("notice")
        if self.phase == "idle" and self._mpv is not None:
            self._task("notice", self._after_notice(0.3))    # the window was only up for the code

    async def _after_notice(self, hold: float) -> None:
        await asyncio.sleep(hold + 0.6)
        self.scene.notice = ""
        self._osd_kick.set()
        if self.phase == "idle":
            self._tasks.pop("notice", None)
            async with self._lock:
                if self.phase == "idle":
                    await self._kill_mpv()

    async def close(self) -> None:
        async with self._lock:
            await self._end_session()
        if self._proxy is not None:
            self._proxy.close()
            self._proxy = None

    # ----------------------------------------------------------------- screen

    def _wake(self) -> None:
        """Somebody is using the TV: if the desktop has put the screen to sleep, turn it back on."""
        now = time.monotonic()
        if now - self._woke_at < 5.0:
            return
        self._woke_at = now
        if screen_asleep(os.environ.get("JCAST_DRM_DIR") or "/sys/class/drm") is False:
            return
        self._task("wake", self._run_wake())

    async def _run_wake(self) -> None:
        env = display_env(dict(os.environ))
        own = shlex.split(self.cfg.wake_command)
        cmds = [own] if own else wake_commands(env)
        if cmds:
            self.log("waking the screen")
        for argv in cmds:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv, env=env, stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            except OSError as e:
                self.log("could not run %s: %s" % (argv[0], e))
                continue
            try:
                await asyncio.wait_for(proc.wait(), 6.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    # -------------------------------------------------------------------- mpv

    def _format(self) -> str:
        if self.cfg.format:
            return self.cfg.format
        if isinstance(self.cfg.max_height, int):
            return ytdl_format(self.cfg.max_height)
        return ytdl_format(pick_height(self._screen_height))

    def _mpv_args(self, exe: str, sock: str) -> List[str]:
        ytdlp = tools.find("yt-dlp")
        script_opts = ["ytdl_hook-try_ytdl_first=yes"]
        if ytdlp and "," not in ytdlp:
            script_opts.append("ytdl_hook-ytdl_path=" + ytdlp)
        args = [
            exe, "--no-config", "--idle=yes", "--force-window=immediate", "--input-terminal=no",
            "--msg-level=all=warn", "--input-ipc-server=" + sock,
            "--keep-open=yes", "--keep-open-pause=no",
            "--fullscreen=yes", "--osc=no", "--osd-bar=no", "--osd-on-seek=no",
            # Over a full-screen video the pointer shows while the mouse moves and goes when our controls
            # do; in a window (Esc) it stays, so the window can be handled. Dragging is ours (the
            # timeline), so mpv must not take it for moving the window: the title bar does that.
            "--title=jcast", "--x11-name=jcast", "--cursor-autohide-fs-only=yes",
            "--cursor-autohide=%d" % int(controls.SHOW_FOR * 1000), "--window-dragging=no",
            "--stop-screensaver=yes",
            "--hwdec=auto-safe", "--ytdl=yes", "--script-opts=" + ",".join(script_opts),
            "--cache=yes", "--cache-secs=300", "--demuxer-max-bytes=256MiB", "--demuxer-max-back-bytes=96MiB",
            "--volume-max=100", "--volume=%d" % self.volume, "--mute=%s" % ("yes" if self.muted else "no"),
            "--audio-display=no", "--sub-auto=no", "--sid=no",
        ]
        if self._mpv_version >= (0, 34):
            args.append("--wayland-app-id=jcast")
        if self.cfg.audio_device:
            args.append("--audio-device=" + self.cfg.audio_device)
        raw = tools.ytdl_raw_options()
        if raw:
            args.append("--ytdl-raw-options=" + ",".join(raw))
        args.extend(shlex.split(os.environ.get("JCAST_MPV_ARGS", "")))
        args.extend(self.cfg.mpv_args)
        return args

    async def _ensure_mpv(self) -> None:
        if (self._proc is not None and self._proc.returncode is None
                and self._mpv is not None and not self._mpv.closed.is_set()):
            return
        await self._kill_mpv()
        exe = shutil.which("mpv")
        if not exe:
            raise MpvError("mpv is not installed")
        sock = paths.mpv_socket()
        paths.ensure(os.path.dirname(sock))
        try:
            os.unlink(sock)
        except FileNotFoundError:
            pass
        paths.ensure(paths.state_dir())
        log = open(os.path.join(paths.state_dir(), "mpv.log"), "wb")
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._mpv_args(exe, sock), env=display_env(tools.env_with_tools()),
                stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=asyncio.subprocess.STDOUT)
        finally:
            log.close()
        ipc = MpvIPC()
        try:
            await ipc.connect(sock)
            ipc.add_listener(self._on_event)
            for prop in _OBSERVED:
                await ipc.observe(prop)
            await ipc.command("request_log_messages", "warn")
        except MpvError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        try:
            for key, command in _KEYS:
                await ipc.command("keybind", key, command)
        except MpvError as e:                    # a very old mpv: everything but the mouse still works
            self.log("the mouse will not work on the TV: %s" % e)
        self._proc, self._mpv = proc, ipc
        self._osd_last = ""
        self.pointer = controls.Pointer()
        self._clicks.clear()
        self._task("watch", self._watch(proc))
        self._task("osd", self._osd_loop(ipc))
        self._task("mouse", self._mouse_loop())
        self._task("screen", self._learn_screen(ipc))

    def _startup_failure(self, reason: str) -> str:
        tail = ""
        try:
            with open(os.path.join(paths.state_dir(), "mpv.log"), "r", errors="replace") as f:
                lines = [ln.strip() for ln in f.read().splitlines() if ln.strip()]
            tail = lines[-1] if lines else ""
        except OSError:
            pass
        if "not installed" in reason:
            return "mpv is not installed on the TV computer."
        return osd.clip("The video player could not start. %s" % tail, 220)

    async def _kill_mpv(self) -> None:
        proc, ipc = self._proc, self._mpv
        self._proc, self._mpv = None, None       # so _watch treats the exit as ours
        self._cancel("watch", "osd", "screen", "mouse")
        if ipc is not None:
            try:
                await ipc.command("quit", timeout=1.0)
            except MpvError:
                pass
            await ipc.close()
        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 3.0)
            except asyncio.TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 2.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()

    async def _end_session(self) -> None:
        self._cancel("ended", "error", "resolve", "notice")
        self.scene.notice = ""
        await self._kill_mpv()
        if self._proxy is not None:
            self._proxy.clear()
        self._reset()
        self.scene = osd.Scene(aspect=self.scene.aspect)
        self._changed()

    async def _watch(self, proc: asyncio.subprocess.Process) -> None:
        """If mpv goes away by itself (window closed, 'q' pressed), casting has stopped."""
        await proc.wait()
        if self._proc is not proc:
            return
        self.log("mpv exited (code %s); casting stopped" % proc.returncode)
        ipc = self._mpv
        self._proc, self._mpv = None, None
        self._cancel("osd", "screen", "mouse", "ended", "error")
        if ipc is not None:
            await ipc.close()
        video, was_loading = self.video, self.phase == "loading"
        self._reset()
        self.scene = osd.Scene(aspect=self.scene.aspect)
        if was_loading and video is not None:
            self.video = video
            self._fail("player", self._startup_failure("exited"))
        self._changed()

    # ----------------------------------------------------------------- events

    def _on_event(self, ev: Dict[str, Any]) -> None:
        name = ev.get("event")
        if name == "property-change":
            self._on_prop(ev.get("name"), ev.get("data"))
        elif name == "log-message":
            self._logs.append("[%s] %s" % (ev.get("prefix"), (ev.get("text") or "").strip()))
        elif name == "file-loaded":
            self._task("after-load", self._after_loaded(self.gen))
        elif name == "playback-restart":
            self._seeking = False
            if self.phase == "loading":
                self.phase = "active"
                self.scene.mode = "playing"
                if not self._resuming:
                    self.scene.title_at = time.monotonic()
                self._resuming = False
                self._task("settle", self._settle_start(self.gen))
            self._changed()
        elif name == "seek":
            self.scene.seek_at = time.monotonic()
            self._osd_kick.set()
        elif name == "client-message":
            args = ev.get("args") or []
            if len(args) >= 3 and args[0] == "key-binding" and args[1] == _CLICK:
                self._on_button(str(args[2]))
        elif name == "end-file":
            if ev.get("reason") in ("error", "eof"):
                asyncio.ensure_future(self._on_end_file(ev, list(self._logs)))

    async def _on_end_file(self, ev: Dict[str, Any], logs: List[str]) -> None:
        # Taking the lock lets a load that is in flight finish first, so a late
        # failure of the previous video is not blamed on the new one.
        async with self._lock:
            if ev.get("playlist_entry_id") != self._entry_id:
                return
            if ev.get("reason") == "error" and self.phase in ("loading", "active"):
                if not self._try_again("the player could not read the video", stopped=True):
                    name = sites.name_of(self.video.get("id")) if self.video else "the site"
                    self._fail("playback", friendly_error(logs, name[:1].upper() + name[1:]))
            elif ev.get("reason") == "eof" and self.phase == "active":
                self._set_eof(True)
                self._changed()

    def _on_prop(self, name: Optional[str], data: Any) -> None:
        if name == "mouse-pos":
            self._on_pointer(data)
            return
        if name == "osd-dimensions":
            self._on_window_size(data)
            return
        if name == "fullscreen":
            self._fullscreen = bool(data)
            self._osd_kick.set()
            return
        if name == "pause":
            paused = bool(data)
            if paused != self.paused or paused != self.scene.paused:
                self.paused = paused
                self.scene.paused = paused
                self.scene.paused_at = time.monotonic() if paused else None
        elif name == "core-idle":
            self._core_idle = bool(data) if data is not None else True
        elif name == "eof-reached":
            self._set_eof(bool(data))
        elif name == "speed" and isinstance(data, (int, float)):
            self.rate = float(data)
        elif name == "volume" and isinstance(data, (int, float)):
            vol = int(round(data))
            if vol != self.volume:
                self.volume = vol
            if self.scene.volume != vol:
                self.scene.volume = vol
                if self.phase == "active":
                    self.scene.volume_at = time.monotonic()
        elif name == "mute" and data is not None:
            self.muted = bool(data)
            if self.scene.muted != self.muted:
                self.scene.muted = self.muted
                if self.phase == "active":
                    self.scene.volume_at = time.monotonic()
        elif name == "duration" and isinstance(data, (int, float)) and data > 0:
            self.duration = float(data)
            self.scene.duration = self.duration
            if self.video is not None:
                self.video["duration"] = round(self.duration, 3)
        elif name == "media-title" and isinstance(data, str) and self.video is not None:
            if not self.video.get("title") and not data.startswith(("watch?v=", "edl://", "http", "stream.")):
                self.video["title"] = data
                self.scene.title = data
        else:
            return
        self._track_buffering()
        self._changed()

    def _track_buffering(self) -> None:
        stalled = self.phase == "active" and not self.paused and not self._eof and (self._core_idle or self._seeking)
        if stalled and self._buffering_since is None:
            self._buffering_since = time.monotonic()
        elif not stalled:
            self._buffering_since = None
        self.scene.buffering_since = self._buffering_since

    def _set_eof(self, eof: bool) -> None:
        if eof == self._eof:
            return
        self._eof = eof
        if eof and self.phase == "active":
            self._task("ended", self._after_ended(self.gen))
        else:
            self._cancel("ended")

    def _fail(self, code: str, message: str) -> None:
        self.log("playback failed: %s" % message)
        if self.video is not None:
            self._resolved.pop(self.video.get("id"), None)    # so that trying again looks it up afresh
        self.phase = "error"
        self.error = {"code": code, "message": message}
        self.scene.mode = "error"
        self.scene.error = message
        self._task("error", self._after_error(self.gen))
        self._changed()

    async def _after_loaded(self, gen: int) -> None:
        # The start position applies to this file only; clear it so nothing else inherits it.
        m = self._mpv
        if m is not None and gen == self.gen:
            try:
                await m.set("start", "none")
            except MpvError:
                pass

    async def _settle_start(self, gen: int) -> None:
        """If a seek was asked for while the video was still loading, apply it now."""
        m = self._mpv
        if m is None or gen != self.gen or self.video is None or self.video.get("live"):
            return
        pos = await m.get("time-pos")
        if gen != self.gen or self.phase != "active" or not isinstance(pos, (int, float)):
            return
        if abs(pos - self.target_pos) > 1.5:
            self._seeking = True
            try:
                await m.command("seek", self.target_pos, "absolute")
            except MpvError:
                self._seeking = False
            self._changed()

    async def _after_ended(self, gen: int) -> None:
        """Stay on the last frame for a while in case another video follows, then leave."""
        await asyncio.sleep(max(1.0, float(self.cfg.ended_timeout)))
        if gen == self.gen and self._eof and self.phase == "active":
            self._tasks.pop("ended", None)     # we are that task; don't cancel ourselves
            await self.stop()

    async def _after_error(self, gen: int) -> None:
        await asyncio.sleep(12.0)
        if gen == self.gen and self.phase == "error":
            self._tasks.pop("error", None)
            await self.stop()

    # ------------------------------------------------------------------ mouse

    def _layout(self) -> controls.Layout:
        return controls.Layout(int(round(osd.H * self.scene.aspect)))

    def _seekable(self) -> bool:
        return bool(self.duration and self.duration > 0 and self.video and not self.video.get("live"))

    def _on_window_size(self, dims: Any) -> None:
        if isinstance(dims, dict) and dims.get("w") and dims.get("h"):
            self._window_px = (float(dims["w"]), float(dims["h"]))
            self.scene.aspect = dims["w"] / dims["h"]
            self._osd_kick.set()

    def _on_pointer(self, data: Any) -> None:
        """mpv says where the pointer is, in the window's pixels."""
        if not isinstance(data, dict):
            return
        x, y = float(data.get("x") or 0), float(data.get("y") or 0)
        w, h = self._window_px
        if w > 0 and h > 0:                      # to the overlay's own units, 720 to the height
            x, y = x * osd.H * self.scene.aspect / w, y * osd.H / h
        self._mouse(self.pointer.move(x, y, bool(data.get("hover")), time.monotonic(), self._layout()))

    def _on_button(self, state: str) -> None:
        """The left button: "d.." as it goes down, "u.." as it comes up ("u.c" if mpv called it off)."""
        if self.phase == "active":
            self._clicks.append(("button", state))
            self._clicked.set()

    async def _button(self, state: str) -> List[Any]:
        m = self._mpv
        if m is None or self.phase != "active":
            return []
        # mpv can tell us of a click before it tells us of the move that led to it: ask where the pointer is.
        self._on_pointer(await m.get("mouse-pos"))
        now, lay, seekable = time.monotonic(), self._layout(), self._seekable()
        acts: List[Any] = []
        if state[:1] in ("d", "p"):
            acts += self.pointer.press(now, lay, seekable)
        if state[:1] in ("u", "p"):
            acts += self.pointer.release(now, lay, seekable, cancelled=state[2:3] == "c")
        self._osd_kick.set()
        return acts

    def _mouse(self, acts: List[Any]) -> None:
        if self.phase != "active":
            self.pointer.forget()
            return
        for act in acts:
            if act[0] == "volume" and self._clicks and self._clicks[-1][0] == "volume":
                self._clicks.pop()               # only where the drag has got to matters
            self._clicks.append(act)
        if acts:
            self._clicked.set()
        self._osd_kick.set()

    async def _mouse_loop(self) -> None:
        """Carry out what the mouse asked for, one thing at a time and in order."""
        while True:
            await self._clicked.wait()
            self._clicked.clear()
            while self._clicks:
                act = self._clicks.popleft()
                for step in (await self._button(act[1])) if act[0] == "button" else [act]:
                    await self._act(step)

    async def _act(self, act: Any) -> None:
        if self.phase != "active":
            return
        if act[0] == "pause":
            self.log("mouse: %s" % ("play" if self.paused else "pause"))
            await self.set(paused=not self.paused)
        elif act[0] == "seek" and self._seekable():
            pos = max(0.0, min(float(self.duration or 0) - 0.5, act[1] * float(self.duration or 0)))
            self.log("mouse: seek to %s" % osd.clock(pos))
            await self.set(pos=pos)
        elif act[0] == "volume":
            await self.set(volume=act[1], muted=False if self.muted and act[1] > 0 else None)
        elif act[0] == "mute":
            await self.set(muted=not self.muted)
        elif act[0] == "fullscreen" and self._mpv is not None:
            try:
                await self._mpv.command("cycle", "fullscreen")
            except MpvError:
                pass

    def _show_pointer(self, scene: osd.Scene) -> None:
        """Copy what the overlay needs to know about the mouse into the scene about to be drawn."""
        p, now = self.pointer, time.monotonic()
        if self.phase != "active":
            p.forget()
        scene.pointer_at, scene.shown_at, scene.pointer_x = p.moved_at, p.shown_at, p.x
        scene.hot = p.hot(now, self._layout(), self._seekable())
        scene.drag, scene.drag_frac = p.drag, p.drag_frac
        scene.fullscreen = self._fullscreen

    # -------------------------------------------------------------------- osd

    async def _osd_loop(self, ipc: MpvIPC) -> None:
        """Redraw the overlay whenever something changes, and steadily while it animates."""
        animating = False
        dims_at = 0.0
        drawn_at = 0.0
        try:
            while not ipc.closed.is_set():
                try:
                    await asyncio.wait_for(self._osd_kick.wait(), 0.07 if animating else 1.0)
                except asyncio.TimeoutError:
                    pass
                # A moving mouse reports hundreds of times a second: draw no faster than a screen shows.
                wait = 0.016 - (time.monotonic() - drawn_at)
                if wait > 0:
                    await asyncio.sleep(wait)
                drawn_at = time.monotonic()
                self._osd_kick.clear()
                scene = self.scene
                self._track_buffering()
                self._show_pointer(scene)
                if time.monotonic() - dims_at > 1.0:
                    dims_at = time.monotonic()
                    self._on_window_size(await ipc.get("osd-dimensions"))
                    if self.phase == "active" and not self._seeking:
                        pos = await ipc.get("time-pos")
                        if isinstance(pos, (int, float)) and self.phase == "active" and not self._seeking:
                            self._last_pos = float(pos)
                if scene.mode == "playing" and (scene.paused or scene.seek_at is not None
                                                or osd.controls_opacity(scene, time.monotonic()) > 0):
                    if self._seeking:
                        scene.pos = self.target_pos
                    else:
                        pos = await ipc.get("time-pos")
                        if isinstance(pos, (int, float)):
                            scene.pos = float(pos)
                markup, animating = osd.render(scene, time.monotonic())
                if markup == self._osd_last:
                    continue
                self._osd_last = markup
                width = int(round(osd.H * scene.aspect))
                if markup:
                    await ipc.command_named("osd-overlay", id=_OVERLAY_ID, format="ass-events", data=markup,
                                            res_x=width, res_y=osd.H)
                else:
                    await ipc.command_named("osd-overlay", id=_OVERLAY_ID, format="none", data="")
        except (MpvError, asyncio.CancelledError):
            pass

    # ----------------------------------------------------------------- screen

    def _screen_file(self) -> str:
        return os.path.join(paths.state_dir(), "screen.json")

    def _load_screen_height(self) -> Optional[float]:
        try:
            with open(self._screen_file(), "r") as f:
                return float(json.load(f)["height"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    async def _learn_screen(self, ipc: MpvIPC) -> None:
        """Find out how tall the screen is once the window has settled.

        The height picks the video quality. It is remembered for next time so
        the first video of a session does not have to wait for the window.
        """
        try:
            for _ in range(40):
                await asyncio.sleep(0.25)
                height = await ipc.get("display-height")
                if not isinstance(height, (int, float)) or height <= 0:
                    dims = await ipc.get("osd-dimensions")
                    if not (isinstance(dims, dict) and dims.get("h") and await ipc.get("fullscreen")):
                        continue
                    height = dims["h"]
                if isinstance(height, (int, float)) and height > 0:
                    if height != self._screen_height:
                        self._screen_height = float(height)
                        paths.ensure(paths.state_dir())
                        with open(self._screen_file(), "w") as f:
                            json.dump({"height": height}, f)
                    return
        except (MpvError, asyncio.CancelledError, OSError):
            pass

    # ------------------------------------------------------------------ tasks

    def _task(self, name: str, coro: Any) -> None:
        self._cancel(name)
        task = asyncio.ensure_future(coro)
        self._tasks[name] = task

        def done(t: asyncio.Task, name: str = name) -> None:
            if self._tasks.get(name) is t:
                self._tasks.pop(name, None)
            if not t.cancelled() and t.exception() is not None:
                self.log("task %s failed: %r" % (name, t.exception()))

        task.add_done_callback(done)

    def _cancel(self, *names: str) -> None:
        for name in names:
            task = self._tasks.pop(name, None)
            if task is not None and task is not asyncio.current_task():
                task.cancel()
