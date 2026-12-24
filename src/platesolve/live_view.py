"""The Focus tab's live picture: what the camera sees, and nothing else.

Focusing is done by eye with a Hartmann or Bahtinov mask on the lens, so nothing is measured here. The page has the
picture and one Start/Stop button. Tapping a star zooms in on it, because a mask's pattern is only tens of pixels
wide in a 4056 pixel picture and can't be seen in the whole view; tapping again goes back.

While zoomed in the view stays on the star as it drifts (Pi-lomar doesn't track at its menu).
"""
from __future__ import annotations

import threading
import time

import cv2
import numpy as np

ZOOM_W, ZOOM_H = 240, 180       # The part of the picture shown when zoomed in, in camera pixels.
ZOOM_SCALE = 4                  # ...enlarged this much for the page.
SNAP = 300                      # A tap finds the brightest star within this many pixels: a finger covers ~200.
SCENE_NOISE = 10.0              # More variation than any night sky: daylight or a room, shown as it is.


def green(image: np.ndarray) -> np.ndarray:
    """The green channel as its own 8-bit picture, so the full colour one can be let go (36 MB on a 1 GB Pi)."""
    g = image[:, :, 1] if image.ndim == 3 else image
    if g.dtype != np.uint8:
        g = np.clip(g, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(g)


def sky(gray: np.ndarray) -> tuple[float, float]:
    """Sky level and noise, from a sample of the pixels."""
    sample = gray[::7, ::7]
    level = float(np.median(sample))
    return level, max(float(np.median(np.abs(sample.astype(np.float32) - level))) * 1.4826, 0.5)


def find_star(gray: np.ndarray, x: float, y: float, reach: int) -> tuple[float, float] | None:
    """The middle of the light of the brightest thing within `reach` pixels: all of a mask's dots, not one of them."""
    h, w = gray.shape
    x0, y0, x1, y1 = max(0, int(x) - reach), max(0, int(y) - reach), min(w, int(x) + reach), min(h, int(y) + reach)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    level, noise = sky(gray)
    part = cv2.medianBlur(gray[y0:y1, x0:x1], 3).astype(np.float32) - level        # Hot pixels vanish.
    part[part < 6 * noise] = 0
    blur = cv2.GaussianBlur(part, (0, 0), 12)
    _, peak, _, (px, py) = cv2.minMaxLoc(blur)
    if peak <= 0:
        return None
    r = 70                                                                         # Round that brightest spot only.
    near = part[max(0, py - r):py + r + 1, max(0, px - r):px + r + 1]
    m = cv2.moments(near)
    return x0 + max(0, px - r) + m["m10"] / m["m00"], y0 + max(0, py - r) + m["m01"] / m["m00"]


def _jpeg(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes() if ok else b""


def _stretch(img: np.ndarray, lo: float, hi: float, gamma: float) -> np.ndarray:
    table = np.clip((np.arange(256) - lo) / max(hi - lo, 1.0), 0, 1) ** gamma * 255
    return cv2.LUT(img, table.astype(np.uint8))


def whole(gray: np.ndarray, factor: int = 3) -> bytes:
    """The whole picture, shrunk. The brightest pixel of each block is kept, so a sharp star doesn't fade away."""
    level, noise = sky(gray)
    if noise > SCENE_NOISE:
        small = cv2.resize(gray, None, fx=1 / factor, fy=1 / factor, interpolation=cv2.INTER_AREA)
        return _jpeg(_stretch(small, *np.percentile(small, (1, 99.5)), 1.0))
    clean = cv2.medianBlur(gray, 3)
    small = cv2.dilate(clean, np.ones((factor, factor), np.uint8))[factor // 2::factor, factor // 2::factor]
    lo = level + 2 * noise
    return _jpeg(_stretch(small, lo, max(float(np.percentile(small, 99.95)), lo + 10 * noise), 0.5))


def close_up(gray: np.ndarray, x: float, y: float) -> bytes:
    """The part of the picture around (x, y), enlarged. Its place in the picture is kept inside the edges."""
    h, w = gray.shape
    zw, zh = min(ZOOM_W, w), min(ZOOM_H, h)
    x0, y0 = int(np.clip(round(x) - zw // 2, 0, w - zw)), int(np.clip(round(y) - zh // 2, 0, h - zh))
    part = gray[y0:y0 + zh, x0:x0 + zw]
    level, noise = sky(part)
    if noise > SCENE_NOISE:
        part = _stretch(part, *np.percentile(part, (1, 99.5)), 1.0)
    else:
        part = cv2.medianBlur(part, 3)
        lo = level + noise
        part = _stretch(part, lo, max(float(part.max()), lo + 15 * noise), 0.5)
    return _jpeg(cv2.resize(part, None, fx=ZOOM_SCALE, fy=ZOOM_SCALE, interpolation=cv2.INTER_CUBIC))


class Exposure:
    """Chooses the exposure by itself: long enough to show a star, short enough not to burn out a mask's dots."""

    LADDER = (0.0001, 0.0005, 0.002, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0)
    BURNT = 80      # Full-white pixels in the close-up: a Hartmann mask's dots have become solid blobs.
    FAINT = 80      # The star's brightest part, above the sky: too dim to see the pattern well.

    def __init__(self):
        self.i = self.LADDER.index(0.5)
        self.wait = 0

    @property
    def seconds(self) -> float:
        return self.LADDER[self.i]

    def judge(self, gray: np.ndarray, centre: tuple[float, float] | None) -> float | None:
        """The new exposure if it should change. The next two pictures may still have the old one: not judged."""
        if self.wait:
            self.wait -= 1
            return None
        level, noise = sky(gray)
        # Longer only if the sky then stays below the level that would send it straight back.
        room = self.i + 1 < len(self.LADDER) and level * self.LADDER[self.i + 1] / self.LADDER[self.i] < 140
        want = 0
        if level > 150:
            want = -1                                            # Daylight, or a light on.
        elif centre is not None:
            x, y = (int(v) for v in centre)
            part = cv2.medianBlur(gray[max(0, y - ZOOM_H // 2):y + ZOOM_H // 2,
                                       max(0, x - ZOOM_W // 2):x + ZOOM_W // 2], 3)
            if int((part >= 250).sum()) > self.BURNT:
                want = -1
            elif float(part.max()) - level < self.FAINT and room:
                want = 1
        elif room and noise < SCENE_NOISE:
            stars = int((cv2.medianBlur(gray, 3) > level + 8 * noise).sum())
            want = 1 if stars < 30 else 0
        if want == 0 or not 0 <= self.i + want < len(self.LADDER):
            return None
        self.i += want
        self.wait = 2
        return self.seconds


class LiveView:
    """The latest picture as the page shows it: the whole view, or zoomed in on a star."""

    def __init__(self):
        self.started = round(time.time() * 1000)
        self.n = 0                                   # Goes up with each new picture for the page.
        self.jpeg = b""
        self.centre: tuple[float, float] | None = None
        self.gray: np.ndarray | None = None
        self.lock = threading.Lock()                 # A tap arrives on the web server's thread.

    def show(self, gray: np.ndarray) -> None:
        with self.lock:
            self.gray = gray
            if self.centre is not None:
                self.centre = find_star(gray, *self.centre, reach=120) or self.centre
            self._draw()

    def zoom(self, x: float, y: float) -> None:
        """Zoom in on the star nearest a tap; x and y are fractions of the picture's width and height."""
        with self.lock:
            if self.gray is None:
                raise RuntimeError("press Start first")
            h, w = self.gray.shape
            at = min(max(x, 0.0), 1.0) * (w - 1), min(max(y, 0.0), 1.0) * (h - 1)
            self.centre = find_star(self.gray, *at, reach=SNAP) or at
            self._draw()                             # At once, from the picture already here.

    def zoom_out(self) -> None:
        with self.lock:
            self.centre = None
            if self.gray is not None:
                self._draw()

    def close(self) -> None:
        with self.lock:
            self.gray, self.centre, self.jpeg = None, None, b""

    def _draw(self) -> None:
        self.jpeg = whole(self.gray) if self.centre is None else close_up(self.gray, *self.centre)
        self.n += 1

    def state(self) -> dict:
        return {"started": self.started, "n": self.n, "picture": bool(self.jpeg), "zoomed": self.centre is not None}
