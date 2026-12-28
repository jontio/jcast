"""Ask yt-dlp where a video's streams are.

yt-dlp does the hard part (finding the stream addresses behind a page on
YouTube or one of the other sites in sites.py); this turns its answer into
the few facts the player needs.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Dict, List, Optional, Sequence

from . import sites, tools
from .streamproxy import CHUNK

TIMEOUT = 75


class ResolveError(Exception):
    """The video cannot be played; the message is fit to show on the TV."""


def ytdl_format(max_height: int) -> str:
    """Best picture up to the screen's height, with stereo sound when there is a choice."""
    video = "bestvideo[height<=?%d]" % max_height
    return "%s+bestaudio[audio_channels<=?2]/%s+bestaudio/best[height<=?%d]/best" % (video, video, max_height)


_ELSEWHERE = re.compile(r"geolocation|geo.?restrict|not available (?:from|in) your (?:location|country|region)", re.I)
_SIGN_IN = re.compile(r"logged.?in|log.?in required|sign in to|registered users|requires authentication|HTTP Error 401", re.I)


def explain(stderr: str, site: str = "The site") -> str:
    """Boil yt-dlp's complaint down to one sentence. `site` is the site's name, to say who refused."""
    for line in reversed(stderr.splitlines()):
        m = re.search(r"ERROR:\s*(.+)$", line)
        if not m:
            continue
        msg = re.sub(r"^\[[^\]]+\]\s*[\w-]+:\s*", "", m.group(1)).strip()
        msg = re.split(r"\s*(?:Use --cookies|See\s+https?://|;\s*please report|\(caused by )", msg)[0].strip()
        if _ELSEWHERE.search(msg):
            return "%s does not play this in the country the TV is in." % site
        if _SIGN_IN.search(msg):
            return "%s wants a sign-in for this video." % site
        if msg:
            return msg[:220]
    low = stderr.lower()
    if "name or service not known" in low or "temporary failure in name resolution" in low or "unable to download" in low:
        return "No internet connection."
    return "The video could not be loaded."


class Stream:
    def __init__(self, fmt: Dict[str, Any]) -> None:
        self.url: str = fmt.get("url") or ""
        self.protocol: str = fmt.get("protocol") or ""
        self.headers: Dict[str, str] = dict(fmt.get("http_headers") or {})
        self.chunk: int = int((fmt.get("downloader_options") or {}).get("http_chunk_size") or CHUNK)
        self.ext: str = fmt.get("ext") or "bin"
        self.cookies: bool = bool(fmt.get("cookies"))
        vcodec, acodec = fmt.get("vcodec") or "none", fmt.get("acodec") or "none"
        parts = []
        if vcodec != "none":
            fps = fmt.get("fps")
            parts.append("%sp%s %s" % (fmt.get("height") or "?", int(fps) if fps and fps > 30 else "", vcodec.split(".")[0]))
        if acodec != "none":
            parts.append(acodec.split(".")[0])
        self.label = " + ".join(parts) or (fmt.get("format_id") or "?")

    @property
    def chunkable(self) -> bool:
        """A plain file over HTTP, which is the kind worth fetching in slices."""
        return self.protocol in ("https", "http") and self.url.startswith(("https://", "http://"))

    @property
    def plain(self) -> bool:
        """Something mpv can open from its address alone: a file, or a stream cut into pieces (HLS)."""
        return (self.protocol in ("https", "http", "m3u8", "m3u8_native") and not self.cookies
                and self.url.startswith(("https://", "http://")))


class Resolved:
    def __init__(self, info: Dict[str, Any]) -> None:
        self.title: str = info.get("title") or ""
        duration = info.get("duration")
        self.duration: Optional[float] = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
        self.live: bool = bool(info.get("is_live"))
        formats = info.get("requested_formats") or [info]
        self.streams: List[Stream] = [Stream(f) for f in formats]
        self.label = " + ".join(s.label for s in self.streams)

    @property
    def direct(self) -> bool:
        """True when jcast can fetch the streams itself (not live, plain files)."""
        return not self.live and 1 <= len(self.streams) <= 2 and all(s.chunkable for s in self.streams)

    @property
    def plain(self) -> bool:
        """True when mpv can be handed the streams as they are, with nothing more to look up."""
        return not self.live and 1 <= len(self.streams) <= 2 and all(s.plain for s in self.streams)


def _capital(name: str) -> str:
    return name[:1].upper() + name[1:]


def command(exe: str, look: sites.Lookup, fmt: str) -> List[str]:
    args = [exe, "--ignore-config", "--no-playlist", "--playlist-items", "1", "--no-warnings", "-J", "-f", fmt]
    for opt in tools.ytdl_raw_options():
        key, _, value = opt.partition("=")
        args.extend(["--" + key, value] if value else ["--" + key])
    return args + look.argv() + ["--", look.url]


async def resolve(key: str, fmt: str, sign_in: Sequence[str] = ()) -> Resolved:
    """Look a video up by its key (see sites.py). `sign_in` is the setting of that name."""
    look = sites.lookup(key, sign_in)
    if look is None:
        raise ResolveError("That is not a video jcast knows how to play.")
    exe = tools.find("yt-dlp")
    if not exe:
        raise ResolveError("yt-dlp is missing on the TV computer. Run: jcast setup")
    args = command(exe, look, fmt)
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                stdin=asyncio.subprocess.DEVNULL, env=tools.env_with_tools())
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
    except asyncio.TimeoutError:
        raise ResolveError("%s took too long to answer." % _capital(look.site.name)) from None
    finally:
        if proc.returncode is None:      # timed out, or a newer request cancelled this one
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    if proc.returncode != 0:
        raise ResolveError(explain(err.decode("utf-8", "replace"), _capital(look.site.name)))
    try:
        info = json.loads(out)
    except ValueError:
        raise ResolveError("yt-dlp gave an answer jcast could not read.") from None
    if not isinstance(info, dict):
        raise ResolveError("yt-dlp gave an answer jcast could not read.")
    if info.get("_type") == "playlist":
        # A page holding several videos (an Internet Archive item may): the first is the one the page opens on.
        entries = [entry for entry in (info.get("entries") or []) if isinstance(entry, dict)]
        if not entries:
            raise ResolveError("There is no video on that page.")
        info = entries[0]
    return Resolved(info)
