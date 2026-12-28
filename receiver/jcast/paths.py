"""Where jcast keeps its files.

Follows the XDG layout by default. Setting JCAST_HOME puts everything under
one directory instead, which is what the tests use so they never touch a
real installation.
"""
from __future__ import annotations

import os


def _xdg(var: str, default: str) -> str:
    return os.environ.get(var) or os.path.expanduser(default)


def _home() -> str:
    return os.environ.get("JCAST_HOME", "")


def config_dir() -> str:
    h = _home()
    return os.path.join(h, "config") if h else os.path.join(_xdg("XDG_CONFIG_HOME", "~/.config"), "jcast")


def state_dir() -> str:
    h = _home()
    return os.path.join(h, "state") if h else os.path.join(_xdg("XDG_STATE_HOME", "~/.local/state"), "jcast")


def data_dir() -> str:
    h = _home()
    return os.path.join(h, "data") if h else os.path.join(_xdg("XDG_DATA_HOME", "~/.local/share"), "jcast")


def tools_dir() -> str:
    """yt-dlp and Deno live here; JCAST_TOOLS overrides (tests reuse the real ones)."""
    return os.environ.get("JCAST_TOOLS") or os.path.join(data_dir(), "bin")


def runtime_dir() -> str:
    h = _home()
    if h:
        return os.path.join(h, "run")
    base = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    if not os.path.isdir(base):
        base = state_dir()
    return os.path.join(base, "jcast")


def config_file() -> str:
    return os.path.join(config_dir(), "config.json")


def clients_file() -> str:
    return os.path.join(state_dir(), "clients.json")


def control_socket() -> str:
    return os.path.join(runtime_dir(), "control.sock")


def mpv_socket() -> str:
    return os.path.join(runtime_dir(), "mpv.sock")


def ensure(path: str, mode: int = 0o700) -> str:
    os.makedirs(path, mode=mode, exist_ok=True)
    return path
