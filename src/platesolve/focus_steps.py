"""Step-by-step focusing: turn the ring a little, let go, measure; the measurements draw a V.

Star width against ring position is a V with a rounded bottom, and the bottom is best focus. Watching a live
number can't show where the bottom is: the number wobbles from picture to picture, and the ring is past the
spot before the screen shows it. So here each measurement is made with hands off the lens, from several
pictures, and the page asks only which way the ring was turned.

The ring has no scale the Pi can read, so positions are counted in turns: each 'turned left' is -1 and each
'turned right' is +1. The turns needn't be equal: "in focus" is decided by the measured widths (as sharp as the
sharpest, and clearly softer on both sides of it), and the fitted curve only says about how far to turn back.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

import numpy as np

WORSE = 1.15    # This much wider than the sharpest counts as clearly softer.
CLOSE = 1.10    # Within this much of the sharpest counts as just as sharp (pictures vary by a few percent).
NAMES = {-1: "left", 1: "right"}


@dataclass
class Step:
    x: float            # Ring position, in turns from the first measurement (left negative).
    width: float        # Median star width of the pictures (pixels).
    err: float          # How sure: standard error of that median.
    pictures: int


def _sides(points: list[Step]) -> tuple[bool, bool]:
    if not points:
        return False, False
    b = min(points, key=lambda p: p.width)
    soft = [p.x for p in points if p.width >= b.width * WORSE and p.width - b.width > 2 * (p.err + b.err)]
    return any(x < b.x for x in soft), any(x > b.x for x in soft)


class Steps:
    """The measurements so far, and the one being made."""

    PICTURES = 5        # Good pictures wanted for one measurement...
    ENOUGH = 3          # ...or at least this many when time runs out.
    SETTLE_S = 1.0      # After the tap, let the telescope stop shaking...
    TIMEOUT_S = 25.0

    def __init__(self, now=time.monotonic):
        self._now = now
        self.points: list[Step] = []
        self.note = ""
        self._dir = 0
        self._ask = None        # (when counting may start, when to give up) while a measurement is being made.
        self._widths: list[float] = []

    # ------------------------------------------------------------ measuring

    def start(self, direction: int, exposure_s: float) -> None:
        """Begin a measurement after a turn left (-1), right (+1), or no turn (0)."""
        t = self._now()
        # Two exposures as well: a picture already being taken shows the ring as it was before.
        ready = t + self.SETTLE_S + 2 * float(exposure_s)
        self._dir, self._widths, self.note = max(-1, min(1, int(direction))), [], ""
        self._ask = (ready, ready + max(self.TIMEOUT_S, 8 * float(exposure_s)))

    def clear(self) -> None:
        self.points, self._widths, self._ask, self.note = [], [], None, ""

    @property
    def busy(self) -> bool:
        return self._ask is not None

    def feed(self, width: float | None) -> Step | None:
        """One picture's star width (None: unusable, or the camera moved). Returns the step when it completes."""
        if self._ask is None:
            return None
        ready, give_up = self._ask
        t = self._now()
        if t >= ready and width is not None:
            self._widths.append(float(width))
        n = len(self._widths)
        if n < self.PICTURES and t < give_up:
            return None
        self._ask = None
        if n < self.ENOUGH:
            self.note = "That one couldn't be measured: too few clear stars, or the camera was moving. Tap again."
            return None
        w = np.array(self._widths)
        mid = float(np.median(w))
        err = max(1.4826 * float(np.median(np.abs(w - mid))) * 1.25 / math.sqrt(n), 0.02)
        # Asked for 'a touch', the turn is smaller than the others.
        size = 0.4 if self.points and "a touch" in self._advice()[0] else 1
        x = round(self.points[-1].x + self._dir * size, 1) if self.points else 0
        step = Step(x, mid, err, n)
        self.points.append(step)
        return step

    # ------------------------------------------------------------ what it means

    def best(self) -> Step | None:
        return min(self.points, key=lambda p: p.width) if self.points else None

    def sides(self) -> tuple[bool, bool]:
        """Has it been clearly softer to the left, and to the right, of the sharpest point?"""
        return _sides(self.points)

    def fit(self) -> dict | None:
        """The curve width^2 = w0^2 + a (x - x0)^2 through the points, when they support one."""
        xs = np.array([p.x for p in self.points], float)
        if len(set(xs)) < 4 or not all(self.sides()):
            return None
        y = np.array([p.width for p in self.points]) ** 2
        # np.polyfit's weights multiply the residuals; the error of w^2 grows with w.
        a, b, c = np.polyfit(xs, y, 2, w=1.0 / np.sqrt(y))
        if a <= 0:
            return None
        x0, low = -b / (2 * a), c - b * b / (4 * a)
        if not xs.min() <= x0 <= xs.max():
            return None
        return {"a": float(a), "x0": float(x0), "low": float(max(low, 0.25))}

    def verdict(self) -> tuple[str, str]:
        """What to do next, and a kind for colouring: 'good', 'better', 'passed', 'steady' or 'wait'."""
        if self._ask is not None:
            if self._now() < self._ask[0]:
                return "Hands off. Letting it settle…", "wait"
            return f"Measuring: {len(self._widths)} of {self.PICTURES}. Hands off.", "wait"
        if self.note:
            return self.note, "wait"
        return self._advice()

    def _advice(self) -> tuple[str, str]:
        if not self.points:
            return "Let go of the lens and tap Measure here.", "steady"
        if len(self.points) == 1:
            return "Turn the ring a little either way, let go, then tap the way you turned.", "steady"
        b, last = self.best(), self.points[-1]
        left, right = self.sides()
        sharp = last.width <= b.width * CLOSE or last.width - b.width <= 2 * last.err
        if left and right:
            if sharp:
                return f"In focus ({last.width:.1f} px). Leave the ring here.", "good"
            # Just gone past: the counted turns say how far back. After that, uneven turns and slack in the ring
            # make the count unreliable, so go by whether the last turn helped.
            if len(self.points) - 1 == self._both_since() and last.x != b.x:
                f = self.fit()
                away = (f["x0"] if f else b.x) - last.x
                if abs(away) >= 0.75:
                    n = max(1, round(abs(away)))
                    return (f"You passed it. Turn {NAMES[1 if away > 0 else -1]}. Best is about {n} "
                            f"turn{'s' if n > 1 else ''} back; measure after each one."), "passed"
                return f"Very close. Turn a touch {NAMES[1 if away > 0 else -1]}.", "passed"
            worse = last.width > self.points[-2].width * 1.04
            way = -self._last_way() if worse else self._last_way()
            if last.width > b.width * 1.5:
                return f"Turn {NAMES[way]}.", "passed"
            return f"Very close. Turn a touch {NAMES[way]}.", "passed"
        if not sharp and last.x != b.x:
            back = 1 if b.x > last.x else -1
            seen_other = left if back < 0 else right
            if not seen_other:
                return f"Softer. Turn {NAMES[back]}, and keep going past the sharpest point.", "passed"
        onward = 1 if left and not right else -1 if right and not left else self._last_way()
        if self.points[-2].width > last.width * 1.05:
            return f"Sharper. Keep turning {NAMES[onward]}.", "better"
        return (f"Close to the sharpest so far. Turn {NAMES[onward]} until it's clearly softer, to be sure.", "steady")

    def _both_since(self) -> int:
        """Which measurement first showed that both sides are softer."""
        for n in range(3, len(self.points) + 1):
            if all(_sides(self.points[:n])):
                return n - 1
        return len(self.points)

    def _last_way(self) -> int:
        for p, q in zip(self.points[::-1], self.points[-2::-1]):
            if p.x != q.x:
                return 1 if p.x > q.x else -1
        return 1

    def state(self) -> dict:
        text, kind = self.verdict()
        b = self.best()
        return {"points": [{"x": p.x, "w": round(p.width, 2), "err": round(p.err, 2)} for p in self.points],
                "best": None if b is None else self.points.index(b), "fit": self.fit(),
                "busy": self.busy, "verdict": text, "kind": kind}
