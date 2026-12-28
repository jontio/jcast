"""The helper programs jcast needs besides mpv: yt-dlp and a JavaScript runtime.

yt-dlp finds the actual video stream behind a YouTube page; it needs a
JavaScript runtime (Deno) to solve the puzzles YouTube sets. Both are single
files that jcast keeps in its own folder and keeps current, because YouTube
changes often and distribution packages fall behind.
"""
from __future__ import annotations

import io
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from typing import Callable, Dict, List, Optional, Tuple

from . import paths

YTDLP_RELEASES = "https://github.com/yt-dlp/yt-dlp-nightly-builds/releases/latest/download/"
DENO_RELEASES = "https://github.com/denoland/deno/releases/latest/download/"
_DENO_ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}
UPDATE_INTERVAL = 24 * 3600

Log = Callable[[str], None]


def machine() -> str:
    return platform.machine().lower()


def env_with_tools(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """A copy of the environment with jcast's tools first on PATH."""
    out = dict(os.environ if env is None else env)
    out["PATH"] = paths.tools_dir() + os.pathsep + out.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    return out


def find(name: str) -> Optional[str]:
    """Locate a tool, preferring jcast's own copy over the system's."""
    own = os.path.join(paths.tools_dir(), name)
    if os.path.isfile(own) and os.access(own, os.X_OK):
        return own
    return shutil.which(name)


def is_managed(path: Optional[str]) -> bool:
    return bool(path) and os.path.dirname(os.path.abspath(path)) == os.path.abspath(paths.tools_dir())


def version_of(path: str, *args: str) -> str:
    try:
        out = subprocess.run([path] + list(args or ("--version",)), capture_output=True, text=True,
                             timeout=30, env=env_with_tools())
        lines = (out.stdout or out.stderr).strip().splitlines()
        return lines[0].strip() if lines else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def mpv_version() -> Optional[Tuple[int, int]]:
    exe = shutil.which("mpv")
    if not exe:
        return None
    m = re.search(r"mpv v?(\d+)\.(\d+)", version_of(exe))
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _download(url: str, timeout: float = 300) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "jcast-setup"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _install_file(data: bytes, dest: str) -> None:
    paths.ensure(os.path.dirname(dest), 0o755)
    tmp = dest + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, os.stat(tmp).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.replace(tmp, dest)


def ytdlp_asset() -> str:
    """Which yt-dlp build suits this machine.

    The small zip build runs on the system Python but needs a recent one;
    otherwise use the self-contained build for the CPU type.
    """
    if sys.version_info >= (3, 11):
        return "yt-dlp"
    return "yt-dlp_linux_aarch64" if _DENO_ARCH.get(machine()) == "aarch64" else "yt-dlp_linux"


def install_ytdlp(log: Log = print, force: bool = False) -> str:
    dest = os.path.join(paths.tools_dir(), "yt-dlp")
    if os.path.exists(dest) and not force:
        return dest
    asset = ytdlp_asset()
    log("Downloading yt-dlp (%s)..." % asset)
    _install_file(_download(YTDLP_RELEASES + asset), dest)
    log("  yt-dlp %s" % version_of(dest))
    return dest


def install_deno(log: Log = print, force: bool = False) -> Optional[str]:
    dest = os.path.join(paths.tools_dir(), "deno")
    if os.path.exists(dest) and not force:
        return dest
    arch = _DENO_ARCH.get(machine())
    if not arch:
        log("Deno has no build for this CPU type (%s)." % machine())
        return None
    log("Downloading Deno (JavaScript runtime for yt-dlp, about 40 MB)...")
    data = _download(DENO_RELEASES + "deno-%s-unknown-linux-gnu.zip" % arch)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        _install_file(z.read("deno"), dest)
    log("  %s" % version_of(dest))
    return dest


def js_runtime() -> Optional[Tuple[str, str]]:
    """(name, path) of the JavaScript runtime yt-dlp should use, if any."""
    deno = find("deno")
    if deno:
        return ("deno", deno)
    node = shutil.which("node") or shutil.which("nodejs")
    if node:
        m = re.search(r"v(\d+)\.", version_of(node))
        if m and int(m.group(1)) >= 20:
            return ("node", node)
    return None


def ytdl_raw_options() -> List[str]:
    """Extra yt-dlp options mpv must pass along (only needed for non-default runtimes)."""
    rt = js_runtime()
    if rt and rt[0] == "node":
        return ["js-runtimes=node"]
    return []


def setup(log: Log = print, force: bool = False) -> bool:
    """Fetch whatever is missing. Returns True when YouTube playback should work."""
    ok = True
    try:
        install_ytdlp(log, force)
    except (OSError, urllib.error.URLError, zipfile.BadZipFile) as e:
        log("Could not download yt-dlp: %s" % e)
        ok = False
    try:
        if install_deno(log, force) is None and js_runtime() is None:
            log("No JavaScript runtime available: install Node.js 20 or newer, or use a 64-bit system.")
            ok = False
    except (OSError, urllib.error.URLError, zipfile.BadZipFile, KeyError) as e:
        log("Could not download Deno: %s" % e)
        ok = js_runtime() is not None and ok
    return ok


def _stamp() -> str:
    return os.path.join(paths.state_dir(), "ytdlp-updated")


def update_due() -> bool:
    try:
        return time.time() - os.path.getmtime(_stamp()) > UPDATE_INTERVAL
    except OSError:
        return True


def update_ytdlp(log: Log = print) -> bool:
    """Bring yt-dlp up to date. Only touches jcast's own copy, never the system's."""
    exe = find("yt-dlp")
    if not exe:
        try:
            install_ytdlp(log)
        except (OSError, urllib.error.URLError) as e:
            log("yt-dlp download failed: %s" % e)
            return False
        exe = find("yt-dlp")
    if not is_managed(exe):
        log("yt-dlp at %s is not managed by jcast; leaving it alone." % exe)
        return False
    before = version_of(exe)
    try:
        subprocess.run([exe, "--update-to", "nightly"], capture_output=True, text=True, timeout=300,
                       env=env_with_tools())
    except (OSError, subprocess.SubprocessError) as e:
        log("yt-dlp update failed: %s" % e)
        return False
    mark_updated(log, before)
    return True


def mark_updated(log: Log, before: str = "") -> None:
    """Record that an update check just ran, and say what version we have now."""
    exe = find("yt-dlp")
    after = version_of(exe) if exe else "missing"
    paths.ensure(paths.state_dir())
    with open(_stamp(), "w") as f:
        f.write(after + "\n")
    log("yt-dlp %s" % (after if not before or after == before else "%s -> %s" % (before, after)))
