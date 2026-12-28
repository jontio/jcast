"""What jcast draws on the TV: loading card, title, progress bar, mouse controls, errors.

mpv renders ASS subtitle markup as an overlay, so everything here is built
as ASS drawing commands and text on a virtual canvas 720 units tall (the
width follows the screen's aspect ratio). `render` is a pure function of the
scene state and the clock, which keeps it easy to test and to animate: the
player simply calls it again a few times a second while something is moving.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from . import controls
from .controls import Layout

H = controls.H  # canvas height (720); mpv scales it to the real screen

# Colours are RRGGBB here and converted to ASS's BBGGRR when emitted.
WHITE = "FFFFFF"
BLACK = "000000"
ACCENT = "3DDBB4"
DANGER = "FF6B5E"


def _bgr(rgb: str) -> str:
    return rgb[4:6] + rgb[2:4] + rgb[0:2]


def _alpha(opacity: float) -> str:
    """ASS alpha is inverted: 00 is opaque, FF is invisible."""
    return "%02X" % int(round(255 * (1.0 - max(0.0, min(1.0, opacity)))))


def escape(text: str) -> str:
    """Make arbitrary text safe to show (same approach as mpv's own console)."""
    text = text.replace("\\", "\\﻿").replace("{", "\\{").replace("}", "\\}")
    return " ".join(text.split())


def clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: max(1, limit - 1)].rstrip() + "…"


def clock(seconds: Optional[float]) -> str:
    if seconds is None or seconds != seconds or seconds < 0:
        return "-:--"
    s = int(seconds)
    h, m, s = s // 3600, (s % 3600) // 60, s % 60
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def shape(path: str, color: str, opacity: float = 1.0) -> str:
    return "{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H%s&\\1a&H%s&\\p1}%s{\\p0}" % (_bgr(color), _alpha(opacity), path)


def text(s: str, x: float, y: float, size: int, color: str = WHITE, opacity: float = 1.0,
         anchor: int = 7, bold: bool = False, spacing: float = 0, glow: bool = True) -> str:
    """One line of text. `glow` adds a soft dark edge so it reads over any video."""
    edge = "\\bord1.6\\blur3\\3c&H000000&\\3a&H%s&" % _alpha(0.55 * opacity) if glow else "\\bord0"
    return "{\\an%d\\pos(%d,%d)\\fs%d\\b%d\\fsp%g\\shad0%s\\1c&H%s&\\1a&H%s&}%s" % (
        anchor, round(x), round(y), size, 1 if bold else 0, spacing, edge, _bgr(color), _alpha(opacity), escape(s))


def rect(x: float, y: float, w: float, h: float) -> str:
    x, y, w, h = round(x), round(y), round(w), round(h)
    return "m %d %d l %d %d %d %d %d %d" % (x, y, x + w, y, x + w, y + h, x, y + h)


def rounded(x: float, y: float, w: float, h: float, r: float) -> str:
    r = min(r, w / 2, h / 2)
    k = r * 0.5523
    x0, y0, x1, y1 = x, y, x + w, y + h
    pts = (x0 + r, y0, x1 - r, y0,
           x1 - r + k, y0, x1, y0 + r - k, x1, y0 + r,
           x1, y1 - r,
           x1, y1 - r + k, x1 - r + k, y1, x1 - r, y1,
           x0 + r, y1,
           x0 + r - k, y1, x0, y1 - r + k, x0, y1 - r,
           x0, y0 + r,
           x0, y0 + r - k, x0 + r - k, y0, x0 + r, y0)
    p = [round(v) for v in pts]
    return ("m %d %d l %d %d b %d %d %d %d %d %d l %d %d b %d %d %d %d %d %d "
            "l %d %d b %d %d %d %d %d %d l %d %d b %d %d %d %d %d %d" % tuple(p))


def circle(cx: float, cy: float, r: float) -> str:
    k = r * 0.5523
    p = [round(v) for v in (
        cx, cy - r,
        cx + k, cy - r, cx + r, cy - k, cx + r, cy,
        cx + r, cy + k, cx + k, cy + r, cx, cy + r,
        cx - k, cy + r, cx - r, cy + k, cx - r, cy,
        cx - r, cy - k, cx - k, cy - r, cx, cy - r)]
    return "m %d %d b %d %d %d %d %d %d b %d %d %d %d %d %d b %d %d %d %d %d %d b %d %d %d %d %d %d" % tuple(p)


def line(x0: float, y0: float, x1: float, y1: float, thick: float) -> str:
    """A straight stroke, as an outline that can be filled."""
    length = math.hypot(x1 - x0, y1 - y0) or 1.0
    nx, ny = -(y1 - y0) / length * thick / 2, (x1 - x0) / length * thick / 2
    return "m %.1f %.1f l %.1f %.1f %.1f %.1f %.1f %.1f" % (
        x0 + nx, y0 + ny, x1 + nx, y1 + ny, x1 - nx, y1 - ny, x0 - nx, y0 - ny)


def arc(cx: float, cy: float, r: float, thick: float, a0: float, a1: float, steps: int = 7) -> str:
    """Part of a ring, between two angles in degrees (0 is to the right, positive is down)."""
    outer, inner = [], []
    for i in range(steps + 1):
        a = math.radians(a0 + (a1 - a0) * i / steps)
        outer.append((cx + (r + thick / 2) * math.cos(a), cy + (r + thick / 2) * math.sin(a)))
        inner.append((cx + (r - thick / 2) * math.cos(a), cy + (r - thick / 2) * math.sin(a)))
    pts = outer + inner[::-1]
    return "m %.1f %.1f l %s" % (pts[0][0], pts[0][1], " ".join("%.1f %.1f" % p for p in pts[1:]))


def _scrim(width: int, top: bool, height: int, strength: float) -> List[str]:
    """A soft dark gradient along the top or bottom edge, built from thin strips."""
    out = []
    strip = 4                                   # thin enough that the steps cannot be seen
    steps = max(1, int(height // strip))
    for i in range(steps):
        fade = (1 - i / steps) ** 1.7
        y = i * strip if top else H - (i + 1) * strip
        out.append(shape(rect(0, y, width, strip), BLACK, strength * fade))
    return out


def _spinner(cx: float, cy: float, t: float, opacity: float = 1.0, radius: float = 26, dot: float = 4.2) -> List[str]:
    out = []
    n = 10
    head = (t * 1.25) % 1.0 * n
    for i in range(n):
        ang = 2 * math.pi * i / n - math.pi / 2
        behind = (head - i) % n
        level = 0.16 + 0.84 * max(0.0, 1 - behind / (n * 0.75))
        out.append(shape(circle(cx + radius * math.cos(ang), cy + radius * math.sin(ang), dot), WHITE, level * opacity))
    return out


def _ease(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


def _window(now: float, start: Optional[float], hold: float, fade_in: float = 0.18, fade_out: float = 0.45) -> float:
    """Opacity of something shown at `start` for `hold` seconds, with fades."""
    if start is None:
        return 0.0
    age = now - start
    if age < 0 or age > hold + fade_out:
        return 0.0
    if age < fade_in:
        return _ease(age / fade_in)
    if age > hold:
        return 1 - _ease((age - hold) / fade_out)
    return 1.0


@dataclass
class Scene:
    """Everything the overlay needs to know. The player updates it; render reads it."""

    aspect: float = 16 / 9
    mode: str = "none"            # none | loading | playing | error | notice
    title: str = ""
    source: str = ""              # name of the phone that started it
    error: str = ""
    pos: float = 0.0
    duration: Optional[float] = None
    live: bool = False
    paused: bool = False
    buffering_since: Optional[float] = None
    title_at: Optional[float] = None      # when playback started (title card)
    seek_at: Optional[float] = None       # last seek (progress bar flash)
    paused_at: Optional[float] = None
    volume: int = 100
    muted: bool = False
    volume_at: Optional[float] = None
    notice: str = ""                      # big centred message, e.g. a pairing code
    notice_caption: str = ""
    notice_at: Optional[float] = None
    notice_hold: float = 0.0
    lines: List[str] = field(default_factory=list)
    # The mouse (see controls.py). The player copies these in from its Pointer.
    pointer_at: Optional[float] = None    # when the pointer last moved over the picture
    shown_at: Optional[float] = None      # when that last brought the controls up
    pointer_x: Optional[float] = None
    hot: str = ""                         # the control under the pointer
    drag: str = ""                        # "seek" | "volume" while one is being dragged
    drag_frac: Optional[float] = None     # how far along the timeline a seek drag has got
    fullscreen: bool = True


def controls_opacity(scene: Scene, now: float) -> float:
    """How visible the mouse controls are: up while the pointer moves, gone a few seconds after."""
    if scene.mode != "playing" or scene.pointer_at is None:
        return 0.0
    age = now - scene.pointer_at
    out = 1.0 if scene.drag or age <= controls.SHOW_FOR else 1 - _ease((age - controls.SHOW_FOR) / 0.45)
    arriving = _ease((now - scene.shown_at) / 0.18) if scene.shown_at is not None else 1.0
    return max(0.0, min(out, arriving))


def _progress(out: List[str], scene: Scene, lay: Layout, opacity: float) -> None:
    if opacity <= 0.01:
        return
    width = lay.width
    out.extend(_scrim(width, False, 150 + int(controls.LIFT * lay.lift), 0.62 * opacity))
    x0, bar_w, y = lay.bar_x, lay.bar_w, lay.bar_y
    seekable = bool(scene.duration and scene.duration > 0) and not scene.live
    grabbed = scene.drag == "seek" and scene.drag_frac is not None and seekable
    pos = scene.drag_frac * scene.duration if grabbed else scene.pos        # type: ignore[operator]
    out.append(text(clock(pos), x0, y - 14, 22, opacity=opacity, anchor=1))
    if scene.live:
        out.append(text("LIVE", x0 + bar_w, y - 14, 20, color=DANGER, opacity=opacity, anchor=3, bold=True, spacing=2))
        out.append(shape(rounded(x0, y, bar_w, 5, 2.5), WHITE, 0.30 * opacity))
        return
    # Under the pointer the bar thickens, as a hint that it can be grabbed.
    bold = lay.lift > 0.5 and scene.hot == "bar"
    top, thick, knob = (y - 1.5, 8, 11) if bold else (y, 5, 8)
    out.append(text(clock(scene.duration), x0 + bar_w, y - 14, 22, opacity=0.78 * opacity, anchor=3))
    out.append(shape(rounded(x0, top, bar_w, thick, thick / 2), WHITE, 0.26 * opacity))
    if seekable:
        frac = max(0.0, min(1.0, pos / scene.duration))                     # type: ignore[operator]
        if frac * bar_w >= thick:
            out.append(shape(rounded(x0, top, frac * bar_w, thick, thick / 2), ACCENT, opacity))
        out.append(shape(circle(x0 + frac * bar_w, y + 2.5, knob), ACCENT, opacity))
        if bold and scene.pointer_x is not None:
            # The time under the pointer: where a click would go, or where the drag has got to.
            at = lay.frac_at(scene.pointer_x)
            label = clock(at * scene.duration)                              # type: ignore[operator]
            box_w = 13 * len(label) + 22
            bx = max(8.0, min(width - 8.0 - box_w, x0 + at * bar_w - box_w / 2))
            out.append(shape(rounded(bx, y - 62, box_w, 30, 9), BLACK, 0.78 * opacity))
            out.append(text(label, bx + box_w / 2, y - 47, 21, opacity=opacity, anchor=5, bold=True, glow=False))


def _halo(out: List[str], scene: Scene, name: str, cx: float, cy: float, opacity: float) -> None:
    if scene.hot == name:
        out.append(shape(circle(cx, cy, 25), WHITE, 0.17 * opacity))


def _buttons(out: List[str], scene: Scene, lay: Layout, opacity: float) -> None:
    """The row under the timeline: play or pause, sound, and full screen at the far end."""
    if opacity <= 0.01:
        return
    y = lay.row_y

    x = lay.play_x
    _halo(out, scene, "play", x, y, opacity)
    if scene.paused:
        out.append(shape("m %d %d l %d %d %d %d" % (x - 8, y - 13, x + 13, y, x - 8, y + 13), WHITE, opacity))
    else:
        out.append(shape(rounded(x - 11, y - 12, 8, 24, 2) + " " + rounded(x + 3, y - 12, 8, 24, 2), WHITE, opacity))

    x = lay.mute_x
    _halo(out, scene, "mute", x, y, opacity)
    out.append(shape("m %d %d l %d %d %d %d %d %d %d %d %d %d" % (
        x - 13, y - 5, x - 7, y - 5, x + 1, y - 12, x + 1, y + 12, x - 7, y + 5, x - 13, y + 5), WHITE, opacity))
    silent = scene.muted or scene.volume <= 0
    if silent:
        out.append(shape(line(x + 6, y - 6, x + 17, y + 6, 2.6) + " " + line(x + 17, y - 6, x + 6, y + 6, 2.6), WHITE, opacity))
    else:
        out.append(shape(arc(x + 1, y, 8, 2.6, -48, 48), WHITE, opacity))
        if scene.volume >= 50:
            out.append(shape(arc(x + 1, y, 14, 2.6, -48, 48), WHITE, opacity))
    level = 0.0 if silent else max(0, min(100, scene.volume)) / 100
    out.append(shape(rounded(lay.vol_x, y - 2, lay.vol_w, 4, 2), WHITE, 0.28 * opacity))
    if level * lay.vol_w >= 4:
        out.append(shape(rounded(lay.vol_x, y - 2, level * lay.vol_w, 4, 2), WHITE, opacity))
    out.append(shape(circle(lay.vol_x + level * lay.vol_w, y, 8 if scene.hot == "volume" else 6), WHITE, opacity))

    x = lay.full_x
    _halo(out, scene, "full", x, y, opacity)
    corners = []
    for sx in (-1, 1):
        for sy in (-1, 1):
            # Four corners: pointing outwards to go full screen, inwards to come back out of it.
            cx, cy = (x + sx * 5, y + sy * 4) if scene.fullscreen else (x + sx * 13, y + sy * 10)
            ax, ay = (cx + sx * 8, cy + sy * 7) if scene.fullscreen else (cx - sx * 8, cy - sy * 7)
            corners.append(line(cx, cy - sy * 1.3, cx, ay, 2.6))
            corners.append(line(cx - sx * 1.3, cy, ax, cy, 2.6))
    out.append(shape(" ".join(corners), WHITE, opacity))


def render(scene: Scene, now: float) -> Tuple[str, bool]:
    """Return (ASS markup, still_animating). Empty markup means draw nothing."""
    width = int(round(H * (scene.aspect if scene.aspect and scene.aspect > 0.2 else 16 / 9)))
    cx, cy = width / 2, H / 2
    out: List[str] = []
    animating = False

    if scene.mode == "loading":
        animating = True
        out.extend(_spinner(cx, cy - 46, now))
        out.append(text("LOADING", cx, cy + 6, 17, color=ACCENT, anchor=8, bold=True, spacing=4, glow=False))
        if scene.title:
            out.append(text(clip(scene.title, 58), cx, cy + 38, 34, anchor=8, bold=True, glow=False))
        if scene.source:
            out.append(text("from " + clip(scene.source, 40), cx, cy + 88, 21, opacity=0.55, anchor=8, glow=False))

    elif scene.mode == "error":
        out.append(shape(circle(cx, cy - 78, 30), DANGER, 0.95))
        out.append(text("!", cx, cy - 78, 40, anchor=5, bold=True, glow=False))
        out.append(text("Can't play this video", cx, cy - 26, 34, anchor=8, bold=True, glow=False))
        y = cy + 30
        for line in _wrap(scene.error, 74)[:3]:
            out.append(text(line, cx, y, 22, opacity=0.72, anchor=8, glow=False))
            y += 32
        if scene.title:
            out.append(text(clip(scene.title, 70), cx, y + 14, 19, opacity=0.42, anchor=8, glow=False))

    elif scene.mode == "playing":
        # Title card for a few seconds when a video starts.
        t_op = _window(now, scene.title_at, 4.5)
        if t_op > 0.01:
            animating = True
            out.extend(_scrim(width, True, 170, 0.66 * t_op))
            out.append(text("NOW PLAYING", 56, 44, 16, color=ACCENT, opacity=t_op, bold=True, spacing=3.5))
            out.append(text(clip(scene.title, 60), 56, 68, 32, opacity=t_op, bold=True))
            if scene.source:
                out.append(text("from " + clip(scene.source, 40), 56, 112, 20, opacity=0.7 * t_op))

        # Progress bar: while paused, briefly after a seek, and while the mouse is in use.
        # With the mouse it rises a little and the buttons appear under it.
        seek_op = _window(now, scene.seek_at, 1.9)
        pause_op = _window(now, scene.paused_at, 1e9) if scene.paused else 0.0
        c_op = controls_opacity(scene, now)
        p_op = max(seek_op, pause_op, c_op)
        if 0.01 < p_op < 1.0 or c_op > 0.01 or (seek_op > 0.01 and not scene.paused):
            animating = True
        lay = Layout(width, c_op)
        _progress(out, scene, lay, p_op)
        _buttons(out, scene, lay, c_op)

        if scene.paused and pause_op > 0.01:
            out.append(shape(circle(cx, cy, 46), BLACK, 0.46 * pause_op))
            out.append(shape(rounded(cx - 17, cy - 19, 11, 38, 3), WHITE, pause_op))
            out.append(shape(rounded(cx + 6, cy - 19, 11, 38, 3), WHITE, pause_op))
        top_op = max(pause_op, c_op)
        if top_op > 0.01 and t_op <= 0.01:
            out.extend(_scrim(width, True, 150, 0.6 * top_op))
            out.append(text(clip(scene.title, 60), 56, 50, 28, opacity=top_op, bold=True))

        # A spinner only if buffering lasts long enough to be worth showing.
        if scene.buffering_since is not None and not scene.paused:
            animating = True
            b_op = _ease((now - scene.buffering_since - 0.7) / 0.3)
            if b_op > 0.01:
                out.append(shape(circle(cx, cy, 50), BLACK, 0.42 * b_op))
                out.extend(_spinner(cx, cy, now, b_op))

        v_op = _window(now, scene.volume_at, 1.6)
        if v_op > 0.01:
            animating = True
            label = "Muted" if scene.muted else "Volume %d%%" % scene.volume
            bw = 150
            out.append(text(label, width - 56, 52, 20, opacity=v_op, anchor=3))
            out.append(shape(rounded(width - 56 - bw, 62, bw, 4, 2), WHITE, 0.28 * v_op))
            level = 0 if scene.muted else max(0, min(100, scene.volume)) / 100
            if level * bw >= 4:
                out.append(shape(rounded(width - 56 - bw, 62, level * bw, 4, 2), ACCENT, v_op))

    # A notice (pairing code) sits on top of whatever else is showing.
    n_op = _window(now, scene.notice_at, scene.notice_hold) if scene.notice else 0.0
    if n_op > 0.01:
        animating = True
        box_w, box_h = 520, 210
        out.append(shape(rounded(cx - box_w / 2, cy - box_h / 2, box_w, box_h, 22), BLACK, 0.80 * n_op))
        out.append(text(clip(scene.notice_caption, 44), cx, cy - 74, 22, opacity=0.72 * n_op, anchor=8, glow=False))
        out.append(text(scene.notice, cx, cy + 20, 78, color=ACCENT, opacity=n_op, anchor=5, bold=True, spacing=6, glow=False))

    return "\n".join(out), animating


def _wrap(message: str, width: int) -> List[str]:
    lines: List[str] = []
    line = ""
    for word in " ".join(message.split()).split(" "):
        if not word:
            continue
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = word
        else:
            line = (line + " " + word).strip()
    if line:
        lines.append(line)
    return lines
