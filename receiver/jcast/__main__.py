"""The `jcast` command: run the receiver, pair a phone, check that things work."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from typing import Any, Dict, Optional

from . import __version__, config, paths, sites, tools
from .player import display_env


def _control(request: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
    """Ask the running receiver something over its private socket."""
    path = paths.control_socket()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(path)
            s.sendall((json.dumps(request) + "\n").encode("utf-8"))
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data or b"{}")
    except (OSError, ValueError):
        raise SystemExit("jcast: the receiver is not running.\n"
                         "  Start it with:  systemctl --user start jcast   (or run it here with: jcast run)")


def video_id(text: str) -> Optional[str]:
    """The key of the video a link points at (see sites.py), or None."""
    return sites.from_link(text)


def _clock(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-:--"
    s = int(seconds)
    return "%d:%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60) if s >= 3600 else "%d:%02d" % (s // 60, s % 60)


def cmd_run(_args: argparse.Namespace) -> int:
    from .server import Receiver
    cfg = config.load()
    asyncio.run(Receiver(cfg).run())
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    r = _control({"op": "status"})
    if args.json:
        print(json.dumps(r, indent=2))
        return 0
    st = r["status"]
    print("jcast %s receiver \"%s\", port %d" % (r["version"], r["name"], r["port"]))
    print("  address:   %s" % (", ".join(r["addresses"]) or "unknown"))
    print("  paired:    %s" % (", ".join(r["paired"]) or "no phones yet (run: jcast pair)"))
    print("  connected: %s" % (", ".join(r["connected"]) or "none right now"))
    if st["state"] == "idle":
        print("  playing:   nothing")
    else:
        video = st.get("video") or {}
        print("  playing:   %s" % (video.get("title") or video.get("id") or "?"))
        print("  state:     %s at %s of %s, speed %gx, volume %d%s" % (
            st["state"], _clock(st["pos"]), _clock(st.get("duration")), st["rate"], st["volume"],
            " (muted)" if st["muted"] else ""))
        if st.get("error"):
            print("  problem:   %s" % st["error"]["message"])
    return 0


def cmd_pair(_args: argparse.Namespace) -> int:
    r = _control({"op": "pair"})
    if not r.get("ok"):
        raise SystemExit("jcast: %s" % r.get("error"))
    code = r["code"]
    addr = (r.get("addresses") or ["<this computer's address>"])[0]
    host = socket.gethostname()
    print("On the phone, open the jcast extension's settings in Firefox and enter:")
    print()
    print("    address:  %s%s" % (addr, "" if r["port"] == config.DEFAULT_PORT else ":%d" % r["port"]))
    print("              (or %s.local)" % host)
    print("    code:     %s %s" % (code[:3], code[3:]))
    print()
    print("The code is valid for %d minutes." % (r["ttl"] // 60))
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    _control({"op": "stop"})
    return 0


def _set(**fields: Any) -> int:
    r = _control(dict(fields, op="set"))
    if not r.get("ok"):
        raise SystemExit("jcast: %s" % r.get("error"))
    return 0


def cmd_pause(_args: argparse.Namespace) -> int:
    return _set(paused=True)


def cmd_resume(_args: argparse.Namespace) -> int:
    return _set(paused=False)


def cmd_seek(args: argparse.Namespace) -> int:
    return _set(pos=args.seconds)


def cmd_volume(args: argparse.Namespace) -> int:
    return _set(volume=args.level)


def cmd_play(args: argparse.Namespace) -> int:
    vid = video_id(args.video)
    if not vid:
        raise SystemExit("jcast: that does not look like a link to a video on %s" % sites.NAMES)
    r = _control({"op": "play", "id": vid, "pos": args.start, "paused": args.paused})
    if not r.get("ok"):
        raise SystemExit("jcast: %s" % r.get("error"))
    if args.paused:
        print("Showing %s on this screen, paused. Start it with: jcast resume" % vid)
    else:
        print("Playing %s on this screen. Stop it with: jcast stop" % vid)
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    r = _control({"op": "forget", "name": None if args.all else args.name})
    print("Forgot %d phone(s)." % r.get("removed", 0))
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    for d in (paths.config_dir(), paths.state_dir(), paths.data_dir()):
        paths.ensure(d)
    if config.write_default_if_missing():
        print("Wrote default settings to %s" % paths.config_file())
    ok = tools.setup(print, force=args.force)
    return 0 if ok else 1


def cmd_update(_args: argparse.Namespace) -> int:
    return 0 if tools.update_ytdlp(print) else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    problems = 0

    def good(text: str) -> None:
        print("  ok    " + text)

    def bad(text: str, fix: str = "") -> None:
        nonlocal problems
        problems += 1
        print("  FAIL  " + text + ("\n          fix: " + fix if fix else ""))

    print("jcast %s on Python %s" % (__version__, sys.version.split()[0]))
    mpv = shutil.which("mpv")
    ver = tools.mpv_version()
    if not mpv:
        bad("mpv is not installed", "sudo apt install mpv")
    elif ver and ver < (0, 33):
        bad("mpv %d.%d is too old (0.33 or newer is needed)" % ver)
    else:
        good("mpv %d.%d at %s" % (ver[0], ver[1], mpv) if ver else "mpv at %s" % mpv)

    ytdlp = tools.find("yt-dlp")
    if not ytdlp:
        bad("yt-dlp is missing", "jcast setup")
    else:
        note = "" if tools.is_managed(ytdlp) else "  (the system copy; run 'jcast setup' for one jcast keeps current)"
        good("yt-dlp %s at %s%s" % (tools.version_of(ytdlp), ytdlp, note))

    rt = tools.js_runtime()
    if rt:
        good("JavaScript runtime: %s at %s" % rt)
    else:
        bad("no JavaScript runtime for yt-dlp (Deno, or Node.js 20+)", "jcast setup")

    env = display_env(dict(os.environ))
    if env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"):
        good("screen: %s" % (("Wayland " + env["WAYLAND_DISPLAY"]) if env.get("WAYLAND_DISPLAY") else "X11 " + env["DISPLAY"]))
    else:
        bad("no desktop session found to show video on", "log in to the desktop on the TV computer")

    try:
        r = _control({"op": "status"}, timeout=5)
        good("receiver \"%s\" is running on port %d, reachable at %s" % (
            r["name"], r["port"], ", ".join(r["addresses"]) or "unknown address"))
        good("paired phones: %s" % (", ".join(r["paired"]) or "none yet (run: jcast pair)"))
    except SystemExit:
        bad("the receiver is not running", "systemctl --user start jcast")

    ufw = shutil.which("ufw")
    if ufw:
        try:
            with open("/etc/ufw/ufw.conf", "r") as f:
                if re.search(r"^ENABLED=yes", f.read(), re.M):
                    print("  note  the ufw firewall is on; the phone needs port %d open:" % config.load().port)
                    print("          sudo ufw allow %d/tcp" % config.load().port)
        except OSError:
            pass

    if args.online and ytdlp:
        print("  ...   asking YouTube for a test video (a few seconds)")
        try:
            out = subprocess.run([ytdlp, "--no-playlist", "--skip-download", "--print", "%(title)s [%(height)sp]",
                                  "-f", "bestvideo[height<=?720]+bestaudio/best",
                                  "https://www.youtube.com/watch?v=aqz-KE-bpKQ"],
                                 capture_output=True, text=True, timeout=90, env=tools.env_with_tools())
            if out.returncode == 0 and out.stdout.strip():
                good("YouTube lookup works: %s" % out.stdout.strip().splitlines()[-1])
            else:
                err = (out.stderr.strip().splitlines() or ["no output"])[-1]
                bad("YouTube lookup failed: %s" % err[:200], "jcast update")
        except (OSError, subprocess.SubprocessError) as e:
            bad("YouTube lookup failed: %s" % e, "jcast update")

    print("All good." if not problems else "%d problem(s) found." % problems)
    return 0 if not problems else 1


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="jcast", description="Play what your phone is watching on this screen.")
    parser.add_argument("--version", action="version", version="jcast " + __version__)
    sub = parser.add_subparsers(dest="command", metavar="command")

    sub.add_parser("run", help="run the receiver (normally started for you at login)").set_defaults(fn=cmd_run)
    p = sub.add_parser("status", help="show what is playing and which phones are connected")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(fn=cmd_status)
    sub.add_parser("pair", help="show a code for connecting a phone").set_defaults(fn=cmd_pair)
    p = sub.add_parser("play", help="play a link on this screen (a quick test without a phone)")
    p.add_argument("video", help="a link to a video on %s" % sites.NAMES)
    p.add_argument("--start", type=float, default=0.0, metavar="SECONDS", help="start this far in")
    p.add_argument("--paused", action="store_true", help="load it paused instead of playing")
    p.set_defaults(fn=cmd_play)
    sub.add_parser("pause", help="pause what is playing").set_defaults(fn=cmd_pause)
    sub.add_parser("resume", help="carry on playing").set_defaults(fn=cmd_resume)
    p = sub.add_parser("seek", help="jump to a position")
    p.add_argument("seconds", type=float, help="position in seconds from the start")
    p.set_defaults(fn=cmd_seek)
    p = sub.add_parser("volume", help="set the player's volume")
    p.add_argument("level", type=float, help="0 to 100")
    p.set_defaults(fn=cmd_volume)
    sub.add_parser("stop", help="stop playback and close the player").set_defaults(fn=cmd_stop)
    p = sub.add_parser("forget", help="unpair a phone")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("name", nargs="?", help="name of the phone, as shown by 'jcast status'")
    g.add_argument("--all", action="store_true", help="unpair every phone")
    p.set_defaults(fn=cmd_forget)
    p = sub.add_parser("setup", help="download yt-dlp and its JavaScript runtime")
    p.add_argument("--force", action="store_true", help="download again even if present")
    p.set_defaults(fn=cmd_setup)
    sub.add_parser("update", help="update yt-dlp now").set_defaults(fn=cmd_update)
    p = sub.add_parser("doctor", help="check that everything needed is in place")
    p.add_argument("--online", action="store_true", help="also check that YouTube lookups work")
    p.set_defaults(fn=cmd_doctor)

    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        parser.print_help()
        return 2
    try:
        return int(args.fn(args) or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
