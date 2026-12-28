"""Receiver settings, stored as a small JSON file the user can edit."""
from __future__ import annotations

import json
import os
import socket
from dataclasses import asdict, dataclass, field, fields
from typing import Any, List, Union

from . import paths

DEFAULT_PORT = 8750


@dataclass
class Config:
    # Name shown on the phone.
    name: str = ""
    port: int = DEFAULT_PORT
    bind: str = "0.0.0.0"
    # Tallest video to fetch: "auto" matches the screen, or a number such as 1080.
    max_height: Union[str, int] = "auto"
    # Seconds to stay on the last frame after a video ends, waiting for the next one.
    ended_timeout: float = 30.0
    # mpv --audio-device value; empty means the system default output.
    audio_device: str = ""
    # Advanced: a yt-dlp format expression to use instead of the automatic choice.
    format: str = ""
    # Extra mpv options, appended last so they win.
    mpv_args: List[str] = field(default_factory=list)
    # Keep yt-dlp current; YouTube changes often and old copies stop working.
    auto_update: bool = True
    # Advanced: a command that turns a sleeping screen back on, used instead of
    # the automatic choice when casting starts. Example: "kscreen-doctor --dpms on".
    wake_command: str = ""
    # Sites to play with a sign-in borrowed from this computer, for videos that
    # need one. Each entry is "site=browser" (the browser on this computer that
    # is signed in, e.g. "bbc=firefox") or "site=/path/to/cookies.txt".
    sign_in: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.name:
            self.name = socket.gethostname() or "jcast"


def load() -> Config:
    """Read the config file, ignoring unknown keys and falling back to defaults."""
    cfg = Config()
    try:
        with open(paths.config_file(), "r", encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError) as e:
        raise SystemExit("jcast: cannot read %s: %s" % (paths.config_file(), e))
    if not isinstance(raw, dict):
        raise SystemExit("jcast: %s must contain a JSON object" % paths.config_file())
    known = {f.name: f for f in fields(Config)}
    for key, value in raw.items():
        if key in known:
            setattr(cfg, key, _coerce(key, value, getattr(cfg, key)))
    cfg.__post_init__()
    return cfg


def _coerce(key: str, value: Any, default: Any) -> Any:
    try:
        if key == "max_height":
            return "auto" if str(value).lower() == "auto" else int(value)
        if isinstance(default, bool):
            return bool(value)
        if isinstance(default, int):
            return int(value)
        if isinstance(default, float):
            return float(value)
        if isinstance(default, list):
            if isinstance(value, str):          # one entry, written without the brackets
                return [value] if value else []
            return [str(v) for v in value]
        return str(value)
    except (TypeError, ValueError):
        raise SystemExit("jcast: bad value for %r in %s" % (key, paths.config_file()))


def save(cfg: Config) -> None:
    paths.ensure(paths.config_dir())
    tmp = paths.config_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(asdict(cfg), f, indent=2)
        f.write("\n")
    os.replace(tmp, paths.config_file())


def write_default_if_missing() -> bool:
    if os.path.exists(paths.config_file()):
        return False
    save(Config())
    return True
