"""The mouse on the TV: where the on-screen controls sit, and what the pointer does to them.

Move the pointer over the picture and the controls come up: play/pause, a
timeline that can be dragged, volume and full screen. They go again a few
seconds after the pointer stops.

Plain logic, like osd.py: the player feeds in what mpv reports (the pointer
moved, the button went down or came up) and gets back what to do about it;
osd.py asks the same layout where to draw. Positions are in osd's canvas
units, 720 to the height of the picture.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

H = 720                 # canvas height, the same as osd.H
SHOW_FOR = 3.0          # the controls stay this long after the pointer last moved
NUDGE = 5.0             # less movement than this does not bring them up (a mouse on a shaky table)
CLICK_SLOP = 14.0       # a press and release further apart than this was a drag, not a click
LIFT = 40               # how far the timeline moves up to make room for the buttons under it

Action = Tuple          # ("pause",) | ("seek", 0..1 along the video) | ("volume", 0..100) | ("mute",) | ("fullscreen",)


def _unit(value: float) -> float:
    return max(0.0, min(1.0, value))


@dataclass(frozen=True)
class Layout:
    """Where everything is, for a canvas this wide. `lift` runs from 0 (the bare
    progress bar that shows on a pause or a seek) to 1 (the full controls)."""

    width: int
    lift: float = 1.0

    @property
    def bar_x(self) -> float:
        return 56.0

    @property
    def bar_w(self) -> float:
        return self.width - 112.0

    @property
    def bar_y(self) -> float:           # top edge of the timeline, which is 5 thick
        return H - 58.0 - LIFT * self.lift

    @property
    def row_y(self) -> float:           # centre line of the buttons
        return H - 46.0

    @property
    def play_x(self) -> float:
        return 74.0

    @property
    def mute_x(self) -> float:
        return 134.0

    @property
    def vol_x(self) -> float:
        return 168.0

    @property
    def vol_w(self) -> float:
        return 96.0

    @property
    def full_x(self) -> float:
        return self.width - 74.0

    def frac_at(self, x: float) -> float:
        return _unit((x - self.bar_x) / self.bar_w)

    def volume_at(self, x: float) -> int:
        return int(round(100 * _unit((x - self.vol_x) / self.vol_w)))

    def hit(self, x: float, y: float, seekable: bool = True) -> str:
        """What is at this point: bar | play | mute | volume | full | strip | video.

        "strip" is the empty space among the controls. A click there does
        nothing, so that a near miss does not pause the video.
        """
        if abs(y - (self.bar_y + 2.5)) <= 16 and self.bar_x - 12 <= x <= self.bar_x + self.bar_w + 12:
            return "bar" if seekable else "strip"
        if abs(y - self.row_y) <= 24:
            if abs(x - self.play_x) <= 26:
                return "play"
            if abs(x - self.mute_x) <= 22:
                return "mute"
            if self.vol_x - 8 <= x <= self.vol_x + self.vol_w + 10:
                return "volume"
            if abs(x - self.full_x) <= 26:
                return "full"
        return "strip" if y >= self.bar_y - 16 else "video"


class Pointer:
    """Follows the mouse. Every method takes the clock, so it can be tested without waiting."""

    def __init__(self) -> None:
        self.x: Optional[float] = None      # None until mpv has told us where it is
        self.y: Optional[float] = None
        self.hover = False                  # mpv says it is over our window
        self.moved_at: Optional[float] = None
        self.shown_at: Optional[float] = None
        self.rest: Tuple[float, float] = (0.0, 0.0)   # where it was when the controls were last out of sight
        self.pressed = ""                   # what the button went down on
        self.pressed_xy: Tuple[float, float] = (0.0, 0.0)
        self.drag = ""                      # "seek" | "volume" while one is being dragged
        self.drag_frac: Optional[float] = None        # how far along the timeline a seek drag has got

    def visible(self, now: float) -> bool:
        """Are the controls up, so that a click lands on them?"""
        return bool(self.drag) or (self.moved_at is not None and now - self.moved_at < SHOW_FOR)

    def hot(self, now: float, lay: Layout, seekable: bool = True) -> str:
        """The control under the pointer, for highlighting ("" if none)."""
        if self.drag:
            return "bar" if self.drag == "seek" else "volume"
        if self.x is None or self.y is None or not self.visible(now):
            return ""
        hit = lay.hit(self.x, self.y, seekable)
        return hit if hit in ("bar", "play", "mute", "volume", "full") else ""

    def _show(self, now: float) -> None:
        if not self.visible(now):
            self.shown_at = now
        self.moved_at = now

    def forget(self) -> None:
        """Nothing is playing any more: put the controls away and drop any drag."""
        self.moved_at = self.shown_at = None
        self.pressed = self.drag = ""
        self.drag_frac = None

    def move(self, x: float, y: float, hover: bool, now: float, lay: Layout) -> List[Action]:
        first = self.x is None
        left = self.hover and not hover
        self.hover = hover
        if first:
            self.x, self.y, self.rest = x, y, (x, y)
            return []
        still = (x, y) == (self.x, self.y)
        self.x, self.y = x, y
        if left and not self.drag:
            if self.visible(now):
                self.moved_at = now - SHOW_FOR      # the pointer has gone elsewhere: fade out now
            self.rest = (x, y)
            return []
        if still:
            return []
        if not self.visible(now) and abs(x - self.rest[0]) < NUDGE and abs(y - self.rest[1]) < NUDGE:
            return []
        self.rest = (x, y)
        self._show(now)
        if self.drag == "seek":
            self.drag_frac = lay.frac_at(x)
        elif self.drag == "volume":
            return [("volume", lay.volume_at(x))]
        return []

    def press(self, now: float, lay: Layout, seekable: bool = True) -> List[Action]:
        # With the controls out of sight there is nothing to aim at: the click is on the picture.
        aimed = self.visible(now) and self.x is not None and self.y is not None
        hit = lay.hit(self.x, self.y, seekable) if aimed else "video"       # type: ignore[arg-type]
        self._show(now)
        self.pressed = hit
        self.pressed_xy = (self.x or 0.0, self.y or 0.0)
        if hit == "bar":
            self.drag = "seek"
            self.drag_frac = lay.frac_at(self.x or 0.0)
        elif hit == "volume":
            self.drag = "volume"
            return [("volume", lay.volume_at(self.x or 0.0))]
        return []

    def release(self, now: float, lay: Layout, seekable: bool = True, cancelled: bool = False) -> List[Action]:
        pressed, drag, frac = self.pressed, self.drag, self.drag_frac
        self.pressed = self.drag = ""
        self.drag_frac = None
        if not pressed:
            return []
        self._show(now)
        if cancelled:
            return []
        if drag == "seek":
            return [("seek", frac)] if frac is not None else []
        if drag == "volume":
            return []
        x, y = self.x or 0.0, self.y or 0.0
        if abs(x - self.pressed_xy[0]) > CLICK_SLOP or abs(y - self.pressed_xy[1]) > CLICK_SLOP:
            return []                               # dragged away: not a click
        if pressed == "video":
            return [("pause",)]
        if lay.hit(x, y, seekable) != pressed:
            return []
        return {"play": [("pause",)], "mute": [("mute",)], "full": [("fullscreen",)]}.get(pressed, [])
