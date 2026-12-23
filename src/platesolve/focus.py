"""Live focus meter: star width from a stream of short pictures, as one number to watch while turning the ring.

How it measures
    Each picture is searched for stars (bright spots well above the sky's noise). Up to 8 of the brightest that
    aren't saturated, from the middle of the picture when it has at least 3 (lenses are sharpest there), are
    measured across the part of each star brighter than half its peak (its core, enlarged 4x
    for sub-pixel precision): the shape of that patch gives a FWHM in pixels. Measuring only the core keeps
    faint haloes out of the score: on the 135mm with the IR filter removed, infrared light forms a soft disc
    around each sharp star, and measuring all the light read 19-21 px when the stars looked good (19 Dec).
    A star far out of focus is a ring; its bright part is the ring itself, so the width still grows with
    defocus. A star elongated by the sky turning (Pi-lomar doesn't track at its menu: up to 0.75 px a second
    on the 16mm lens, 2+ px on a 50mm) is long in one direction only, so the *narrow* direction is used.
    Smaller is sharper. The median over the stars is shown.

Where the pictures come from
    1. Picamera2, keeping the camera open and streaming (one or two readings a second). Pi-lomar takes its own
       pictures with rpicam-still and only holds the camera while it shoots, so at Pi-lomar's menu the camera
       is free. It's closed again as soon as the meter stops.
    2. If Picamera2 isn't installed or can't open the camera: Pi-lomar's own capture, one picture at a time
       (slower, a reading every few seconds). With Pi-lomar's camera disabled these are simulated star fields,
       which is enough to try the meter indoors.

Used by the terminal's Live focus meter. The web page's Focus tab only shows the picture (live_view.py).
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field

import cv2
import numpy as np


# ---------------------------------------------------------------------- measuring

@dataclass
class StarWidth:
    x: float
    y: float
    width_px: float      # FWHM-like width across the narrow direction.
    length_px: float     # The same along the long direction (trailing shows up here).
    flux: float
    peak: float


@dataclass
class Reading:
    width_px: float | None           # Median star width; None when no usable stars were found.
    stars: list[StarWidth] = field(default_factory=list)
    background: float = 0.0
    noise: float = 0.0
    saturated_skipped: int = 0
    note: str = ""


def _gray(image: np.ndarray) -> np.ndarray:
    """Green channel of a colour picture (the sharpest, and half the sensor's pixels); grey as is."""
    if image.ndim == 3:
        return image[:, :, 1].astype(np.float32)
    return image.astype(np.float32)


def _sky(gray: np.ndarray) -> tuple[float, float]:
    """Sky level and noise (median and MAD of a sample of pixels: stars barely move either)."""
    sample = gray[::7, ::7].ravel()
    bg = float(np.median(sample))
    mad = float(np.median(np.abs(sample - bg)))
    return bg, max(mad * 1.4826, 0.5)


def star_width(patch: np.ndarray, noise: float, up: int = 4) -> StarWidth | None:
    """Width of the one star in `patch`, measured across its core: the area brighter than half its peak.

    The patch is enlarged `up` times (bilinear) so a sharp star's core, only a few pixels across, is
    measured to a fraction of a pixel. For a round star the half-peak area is a disc of diameter FWHM, and a
    filled disc of radius r has a spread (standard deviation) of r/2 along any line through it, so
    FWHM = 4 x spread. The same holds along each axis of an elongated (trailed) star.
    """
    edge = np.concatenate([patch[0, :], patch[-1, :], patch[:, 0], patch[:, -1]])
    f = patch - float(np.median(edge))
    mask = f > 3.0 * noise
    if mask.sum() < 3:
        return None
    # Keep only the blob joined to the brightest pixel (not a neighbour's light at the edge of the patch).
    n, labels = cv2.connectedComponents(mask.astype(np.uint8), connectivity=8)
    peak_at = np.unravel_index(np.argmax(np.where(mask, f, -np.inf)), f.shape)
    keep = labels == labels[peak_at]
    w = np.where(keep, f, 0.0)
    total = float(w.sum())
    if total <= 0:
        return None
    ys, xs = np.indices(w.shape, dtype=np.float32)
    cx, cy = float((w * xs).sum() / total), float((w * ys).sum() / total)

    big = cv2.resize(np.where(keep, f, 0.0).astype(np.float32), None, fx=up, fy=up,
                     interpolation=cv2.INTER_LINEAR)
    peak = float(big.max())
    if peak <= 3.0 * noise:
        return None
    core = (big >= 0.5 * peak).astype(np.uint8)
    nc, clabels = cv2.connectedComponents(core, connectivity=8)
    top = np.unravel_index(np.argmax(big), big.shape)
    core = clabels == clabels[top]
    cyy_, cxx_ = np.nonzero(core)
    if cxx_.size < 3:
        return None
    # Pixel centres of the enlarged picture, in original pixels (bilinear enlargement keeps the centres).
    px = (cxx_.astype(np.float64) + 0.5) / up
    py = (cyy_.astype(np.float64) + 0.5) / up
    mx, my = px.mean(), py.mean()
    dx, dy = px - mx, py - my
    # Each enlarged pixel is 1/up wide: add its own spread (1/12 of its width squared) so tiny cores aren't
    # read narrower than they are.
    cell = (1.0 / up) ** 2 / 12.0
    cxx, cyy, cxy = float((dx * dx).mean()) + cell, float((dy * dy).mean()) + cell, float((dx * dy).mean())
    half_trace, root = (cxx + cyy) / 2, math.sqrt(max(((cxx - cyy) / 2) ** 2 + cxy ** 2, 0.0))
    small, large = max(half_trace - root, 1e-6), max(half_trace + root, 1e-6)
    return StarWidth(cx, cy, 4.0 * math.sqrt(small), 4.0 * math.sqrt(large), total,
                     float(patch[peak_at]))


def measure(image: np.ndarray, max_stars: int = 8, saturation: float | None = None) -> Reading:
    """Median width of the brightest unsaturated stars in a picture."""
    gray = _gray(image)
    if saturation is None:
        saturation = 255.0 if image.dtype == np.uint8 else float(np.iinfo(image.dtype).max
                                                                  if np.issubdtype(image.dtype, np.integer)
                                                                  else gray.max())
    bg, noise = _sky(gray)
    # Find stars on a 3x3 median-filtered copy: a hot pixel or a single noise spike is one pixel wide and
    # vanishes there, while a real star (several pixels) survives. Without this, short exposures with few
    # real stars measured hot pixels as tiny 'sharp stars' that didn't change with focus (30 Nov, 50mm).
    smooth = cv2.medianBlur(gray, 3)
    mask = (smooth > bg + 8.0 * noise).astype(np.uint8)
    n, _labels, stats, _cent = cv2.connectedComponentsWithStats(mask, connectivity=8)
    h, w = gray.shape
    cands = []
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if area < 4 or area > 20000:
            continue  # Noise or a huge blob (the Moon, a light).
        if x <= 2 or y <= 2 or x + bw >= w - 2 or y + bh >= h - 2:
            continue  # Cut off by the edge of the picture.
        cands.append((area, x, y, bw, bh))
    cands.sort(reverse=True)
    # Prefer stars in the middle of the picture (the central half across and down): lenses are sharpest
    # there, and an old 135mm's corner stars never get as small (or focus at quite the same point). Only if
    # the middle has too few stars (a sparse field, a Bahtinov mask on one bright star) is the whole picture
    # used. Within each group the brightest come first.
    def central(c):
        _area, x, y, bw, bh = c
        return abs(x + bw / 2 - w / 2) < w / 4 and abs(y + bh / 2 - h / 2) < h / 4
    mid = [c for c in cands if central(c)]
    if len(mid) >= 3:
        cands = mid + [c for c in cands if not central(c)]
    stars, skipped = [], 0
    for area, x, y, bw, bh in cands[:max_stars * 6]:
        pad = max(bw, bh) + 6
        x0, y0 = max(0, x - pad), max(0, y - pad)
        x1, y1 = min(w, x + bw + pad), min(h, y + bh + pad)
        if gray[y0:y1, x0:x1].max() >= 0.95 * saturation:
            skipped += 1      # A clipped core makes a star look wider than it is.
            continue
        # Measured on the raw picture (the 3x3 median blurs a sharp star's core by ~20%), but with any pixel
        # far brighter than its neighbours' median clipped, so a hot pixel in or beside a star can't take
        # the place of its peak.
        raw = gray[y0:y1, x0:x1]
        med = smooth[y0:y1, x0:x1]
        s = star_width(np.minimum(raw, med + 0.5 * np.abs(med - bg) + 3.0 * noise), noise)
        if s is None:
            continue
        s.x += x0
        s.y += y0
        stars.append(s)
        if len(stars) >= max_stars * 3:
            break
    # Judge by the bright stars. Faint specks (dim stars, a blink of noise) measure tiny whatever the focus,
    # because only their very top clears the noise: on 20 Dec (M39, out of focus) the meter followed three
    # specks at 2.5 px while the real stars were rings. So only stars at least 10% as bright as a typical
    # star count. Then drop patches far wider than those bright stars: a patch of nebula is much wider and its
    # 'width' changes from picture to picture (7 Dec, M42: 2-3 px with jumps to 23 px). Rings far out of focus
    # are the bright stars themselves, so they stay and read wide, as they should.
    if len(stars) >= 3:
        stars.sort(key=lambda st: st.flux, reverse=True)
        # The typical star: the median of all measured (a few huge nebula patches don't move it).
        ref_flux = float(np.median([st.flux for st in stars]))
        bright = [st for st in stars if st.flux >= 0.10 * ref_flux]
        if len(bright) >= 3:
            stars = bright
        ref_w = float(np.median([st.width_px for st in stars]))
        compact = [st for st in stars if st.width_px <= 2.5 * ref_w + 0.5]
        if len(compact) >= 3:
            stars = compact
    in_mid = [st for st in stars if abs(st.x - w / 2) < w / 4 and abs(st.y - h / 2) < h / 4]
    if len(in_mid) >= 3:
        stars = in_mid
    stars = stars[:max_stars]
    # One or two stars are enough when they stand far above the sky: the bright star used for focusing can be
    # alone in a short exposure. (Hot pixels never get here: the 3x3 median removed them.)
    strong = [st for st in stars if st.peak - bg >= 40.0 * noise]
    if len(stars) < 3 and strong:
        stars = strong
    elif len(stars) < 3:
        if skipped and not stars:
            note = "no unsaturated stars: lower the gain or exposure"
        elif stars:
            note = f"only {len(stars)} star(s): too few to trust; longer exposure or far out of focus?"
        else:
            note = "no stars found: check the lens cap, clouds, or that the camera points at the sky"
        return Reading(None, stars, bg, noise, skipped, note)
    width = float(np.median([s.width_px for s in stars]))
    return Reading(width, stars, bg, noise, skipped)


# ---------------------------------------------------------------------- the meter's state

def bar(width_px: float | None, cells: int = 20) -> str:
    """A text bar: full at 1.5 px (very sharp for this camera), empty at 15 px (badly out of focus)."""
    if width_px is None:
        return "·" * cells
    lo, hi = math.log(1.5), math.log(15.0)
    fill = (hi - math.log(max(width_px, 0.01))) / (hi - lo)
    k = int(round(min(1.0, max(0.0, fill)) * cells))
    return "█" * k + "░" * (cells - k)


class FocusMeter:
    """Keeps the readings: latest, best so far, and whether the last turn made it better or worse."""

    STEADY = 0.06  # Within 6% counts as no change: readings vary that much picture to picture (seeing, noise).

    def __init__(self, source_name: str = ""):
        self.source = source_name
        self.readings: list[float | None] = []
        self.best: float | None = None
        self.best_n: int = 0
        self.latest: Reading | None = None
        self.started = time.time()
        self.locked: list[tuple[float, float]] = []   # The stars being followed, where last seen.
        self.status = "ok"         # 'ok', 'moving' (stars smeared or jumped) or 'lost' (followed stars gone).
        self.misses = 0            # Pictures in a row the followed stars weren't found.
        self.passed_at: int = 0    # Reading number when 'passed best focus' was last shown.
        self.elongs: list[float] = []   # Star length/width of recent counted pictures: the usual smear.
        self.exposure_s = 0.0
        self.shifts: list[np.ndarray] = []   # How far the view moved between recent counted pictures.

    AGREE = 0.4      # A reading counts towards 'best' only within 40% of the reading before it.
    MATCH_PX = 15.0  # A followed star is found again within this distance of where it was (after the shift).
    SMEAR = 1.4      # Streaks this much longer than usual (and 4+ px longer): the camera moved in the picture.
    BUMP_PX = 8.0    # The view moving this much more than it has been: the telescope was knocked.
    PASSED = 0.15    # Width up 15% from its lowest after falling 15% to it: best focus was passed.

    def _follow(self, r: Reading) -> tuple[str, float | None]:
        """Find the followed stars in this picture: ('ok', their median width), or ('moving'/'lost', None).

        Following the same stars picture after picture means the rating always compares like with like: a
        different set of stars (brighter, dimmer, nearer the edge) would change the number with the ring
        untouched. Readings with fewer than 3 stars are taken as they are.
        """
        if r.width_px is None:     # No stars at all: recorded as a gap (the page says so).
            return "ok", None
        if len(r.stars) < 3:      # Too few to follow (a single bright star with a mask): take it as it is.
            return "ok", r.width_px
        # Pi-lomar doesn't track while the meter runs, so at 135mm every star drifts about 4 px a second: each
        # picture is a little smeared and the view creeps steadily (20 Dec: every picture was refused as
        # 'camera moving'). So smear and movement are judged against what recent pictures showed, and only
        # a sudden change on top of the steady drift counts as a hand on the lens or a knock.
        # Smear is the streak's extra length (length minus width), not length/width: as focus improves the
        # star gets narrower while the drift streak stays the same, so the ratio would rise on its own.
        elong = float(np.median([st.length_px - st.width_px for st in r.stars]))
        usual = float(np.median(self.elongs[-5:])) if self.elongs else None
        if usual is not None and elong > max(usual * self.SMEAR, usual + 4.0):
            return "moving", None
        if not self.locked:
            self.locked = [(st.x, st.y) for st in r.stars]
            self.elongs.append(elong)
            return "ok", r.width_px
        # The whole view may creep a little (tracking, a slight nudge): estimate that shift from each followed
        # star's nearest neighbour, then match within MATCH_PX of the shifted positions.
        pts = np.array([(st.x, st.y) for st in r.stars])
        near = [pts[np.argmin(np.hypot(*(pts - np.array(p)).T))] - np.array(p) for p in self.locked]
        shift = np.median(np.array(near), axis=0)
        found, moved = [], []
        for p in self.locked:
            q = np.array(p) + shift
            d = np.hypot(*(pts - q).T)
            i = int(np.argmin(d))
            if d[i] <= self.MATCH_PX:
                found.append(r.stars[i])
                moved.append((r.stars[i].x, r.stars[i].y))
        if len(found) < max(3, len(self.locked) // 2):
            self.misses += 1
            if self.misses >= 2:         # Gone for good (drifted off, clouds): follow whatever is there now.
                self.locked, self.misses = [(st.x, st.y) for st in r.stars], 0
            return "lost", None
        self.misses = 0
        expect = np.median(np.array(self.shifts[-3:]), axis=0) if self.shifts else np.zeros(2)
        # Pictures don't come at exactly even times, so the drift between them varies: allow 60% of it.
        allow = max(self.BUMP_PX, 0.6 * float(np.hypot(*expect))) if self.shifts else 3 * self.BUMP_PX
        self.locked = moved
        if float(np.hypot(*(shift - expect))) > allow:
            return "moving", None
        self.shifts = (self.shifts + [shift])[-5:]
        self.elongs = (self.elongs + [elong])[-5:]
        return "ok", float(np.median([st.width_px for st in found]))

    def add(self, r: Reading) -> dict:
        self.latest = r
        self.status, width = self._follow(r)
        if self.status != "ok":
            # Not counted: a smeared or bumped picture reads wide, and other stars aren't comparable.
            return self.state()
        prev = self.readings[-1] if self.readings else None
        self.readings.append(width)
        r = Reading(width, r.stars, r.background, r.noise, r.saturated_skipped, r.note)
        self.latest = r
        # One odd picture (a hot pixel, a blink of noise, a passing plane) once set 'best so far' to 1.81 px
        # while every other reading was about 8 px (19 Dec), and it stayed there all session. A real best
        # is close to the reading before it: the ring only moves so far between pictures.
        if (r.width_px is not None and prev is not None
                and abs(r.width_px - prev) <= self.AGREE * prev
                and (self.best is None or r.width_px < self.best)):
            self.best, self.best_n = r.width_px, len(self.readings)
        return self.state()

    def trend(self) -> str:
        """'better', 'worse' or 'steady': the last 3 readings against the 3 before them.

        Comparing single readings flipped between better and worse with the ring untouched (30 Nov):
        averaging 3 against 3 follows a real turn of the ring but not picture-to-picture noise.
        """
        if self.readings and self.readings[-1] is None:
            return "steady"
        vals = [v for v in self.readings[-6:] if v is not None]
        if len(vals) < 2:
            return "steady"
        k = min(3, len(vals) // 2) or 1
        prev = sum(vals[-2 * k:-k]) / k
        now = sum(vals[-k:]) / k
        if now < prev * (1 - self.STEADY):
            return "better"
        if now > prev * (1 + self.STEADY):
            return "worse"
        return "steady"

    def smooth(self) -> float | None:
        """Median of the last 3 readings: steadier to read than single pictures (seeing and noise vary)."""
        vals = [v for v in self.readings[-3:] if v is not None]
        if not vals or self.readings[-1] is None:
            return None
        return float(np.median(vals))

    def _lows(self) -> tuple[list[float], int] | None:
        """Medians of 3 readings, and where they were lowest."""
        vals = [v for v in self.readings if v is not None]
        if len(vals) < 6:
            return None
        med = [float(np.median(vals[i - 2:i + 1])) for i in range(2, len(vals))]
        return med, int(np.argmin(med))

    def at_proven_best(self) -> bool:
        """As sharp as it has been, after being clearly softer both before and after its sharpest."""
        got = self._lows()
        if got is None:
            return False
        med, low = got
        limit = med[low] * (1 + self.PASSED)
        return bool(low >= 1 and max(med[:low]) >= limit and max(med[low:]) >= limit and med[-1] <= med[low] * 1.10)

    def passed_best(self) -> bool:
        """True when the width fell to a low point and has since risen clearly: the ring went past best focus.

        The camera can't see how far the ring turned, only how the width changes from picture to picture.
        Turning through focus, the width falls, levels off, then rises: that turn from falling to rising is
        best focus. Medians of 3 readings are compared, so one noisy picture can't trigger it.
        """
        got = self._lows()
        if got is None:
            return False
        med, low = got
        if low == len(med) - 1 or low < 1:
            return False
        before = max(med[:low])
        return (med[-1] >= med[low] * (1 + self.PASSED) and before >= med[low] * (1 + self.PASSED)
                and len(med) - 1 - low >= 2)

    def guide(self) -> tuple[str, str]:
        """What to do next, in words, and a kind for colouring: ('...', 'better'|'worse'|'steady'|'passed'|'wait')."""
        if self.status == "moving":
            return "Camera moving: let go of the lens and wait.", "wait"
        if self.status == "lost":
            return "Looking for stars to follow: hold still.", "wait"
        r = self.latest
        if r is None or r.width_px is None:
            return (r.note if r is not None and r.note else "Waiting for stars…"), "wait"
        if len(self.readings) < 3:
            return "Measuring… turn the focus ring slowly.", "steady"
        if self.passed_best():
            best = min(v for v in self.readings if v is not None)
            return f"You passed best focus ({best:.1f} px). Turn back a little.", "passed"
        t = self.trend()
        sm = self.smooth()
        if self.at_proven_best() and t != "worse":
            return "In focus: it was softer on both sides. Leave it here.", "good"
        if t == "steady" and self.best is not None and sm is not None and sm <= self.best * 1.08:
            return "Sharpest so far. Turn a little past it to be sure.", "steady"
        return {"better": ("▼ Getting sharper. Keep going.", "better"),
                "worse": ("▲ Getting softer. Turn back.", "worse"),
                "steady": ("Holding steady.", "steady")}[t]

    def state(self) -> dict:
        r = self.latest
        guide, kind = self.guide()
        return {
            "status": self.status,
            "guide": guide,
            "guide_kind": kind,
            "n": len(self.readings),
            "width_px": None if r is None else r.width_px,
            "smooth_px": self.smooth(),
            "stars": 0 if r is None else len(r.stars),
            "best_px": self.best,
            "best_n": self.best_n,
            "trend": self.trend(),
            "bar": bar(None if r is None else r.width_px),
            "history": [None if v is None else round(v, 2) for v in self.readings[-60:]],
            "note": "" if r is None else r.note,
            "source": self.source,
            "exposure_s": self.exposure_s,
            "started": round(self.started * 1000),
            "elapsed_s": round(time.time() - self.started),
        }

    def line(self) -> str:
        """One line for Pi-lomar's terminal."""
        s = self.state()
        if s["guide_kind"] == "wait":
            return f"  [{s['n']:3d}] {s['guide']}"
        if s["width_px"] is None:
            return f"  [{s['n']:3d}] {s['bar']}  {s['note']}"
        arrow = {"better": "▼ better", "worse": "▲ worse ", "steady": "= steady"}[s["trend"]]
        if s["guide_kind"] == "passed":
            arrow = "◆ passed best focus: turn back a little"
        best = "best –" if s["best_px"] is None else f"best {s['best_px']:.2f} px (#{s['best_n']})"
        return (f"  [{s['n']:3d}] star width {s['width_px']:5.2f} px  {s['bar']}  {arrow}   "
                f"{best}  {s['stars']} stars")


class AutoExposure:
    """Picks the shortest exposure that shows enough stars, so the page answers quickly.

    A 2 s exposure on the 135 mm put the page 6-10 s behind the ring (20 Dec). Short pictures also smear less,
    as Pi-lomar doesn't track while the meter runs. Changes only after 3 pictures in a row ask for the same.
    """

    LADDER = (0.1, 0.25, 0.5, 1.0, 2.0)

    def __init__(self, start_s: float = 0.5):
        self.i = self.LADDER.index(start_s)
        self.votes = 0
        self.since = 0          # Pictures since the last change.

    @property
    def exposure_s(self) -> float:
        return self.LADDER[self.i]

    def vote(self, r: Reading) -> float | None:
        """The new exposure when it should change, else None."""
        want = 0
        self.since += 1
        if len(r.stars) >= 8 and self.i > self.LADDER.index(0.5) and self.since > 20:
            want = -1                        # Plenty of stars again (nearer focus, cloud gone): shorten.
        if len(r.stars) < 3 or r.width_px is None:
            want = -1 if r.saturated_skipped > 3 * max(1, len(r.stars)) else 1
            if r.width_px is not None and want > 0:
                want = 0                     # One strong star is being measured happily.
        if want == 0 or not 0 <= self.i + want < len(self.LADDER):
            self.votes = 0
            return None
        self.votes = self.votes + want if self.votes * want > 0 else want
        if abs(self.votes) < 3:
            return None
        self.i, self.votes, self.since = self.i + want, 0, 0
        return self.exposure_s


# ---------------------------------------------------------------------- picture sources

class StreamCamera:
    """Picamera2 kept open: one full-resolution picture per exposure, no start-up delay between them."""

    name = "camera stream"

    def __init__(self, exposure_s: float, gain: float):
        # libcamera prints INFO lines to the terminal when a camera opens; inside Pi-lomar they land in the
        # middle of its menu. Errors only (3). Must be set before libcamera loads, i.e. before the import.
        os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "*:3")
        from picamera2 import Picamera2  # Only on the Pi; the import error sends us to the fallback.
        try:
            import logging
            Picamera2.set_logging(logging.ERROR)   # Picamera2.ERROR is deprecated and prints a warning.
        except Exception:
            pass
        self.cam = Picamera2()
        try:
            want = {"main": {"size": self.cam.sensor_resolution, "format": "RGB888"}, "buffer_count": 2}
            try:
                # queue=False: never hand over a picture that was already waiting, only the next new one.
                cfg = self.cam.create_still_configuration(queue=False, **want)
            except TypeError:               # An older Picamera2 without that setting.
                cfg = self.cam.create_still_configuration(**want)
            self.cam.configure(cfg)
            self.gain = float(gain)
            self.set_exposure(exposure_s)
            self.cam.start()
            self.cam.capture_array("main")  # The first frame can still have the old exposure.
        except Exception:
            self.close()
            raise

    def set_exposure(self, exposure_s: float) -> None:
        us = int(exposure_s * 1_000_000)
        self.cam.set_controls({"AeEnable": False, "AwbEnable": False, "ExposureTime": us,
                               "AnalogueGain": self.gain, "FrameDurationLimits": (us, us + 100_000)})

    def grab(self) -> np.ndarray:
        return self.cam.capture_array("main")

    def close(self) -> None:
        try:
            self.cam.stop()
        except Exception:
            pass
        try:
            self.cam.close()
        except Exception:
            pass


class StillsCamera:
    """One picture at a time through Pi-lomar's own capture (rpicam-still, or simulated when disabled)."""

    def __init__(self, adapter, exposure_s: float, gain: float):
        self.adapter, self.exposure_s, self.gain = adapter, exposure_s, gain
        self.name = "Pi-lomar's camera, one picture at a time" if adapter.camera_enabled() \
            else "simulated pictures (Pi-lomar's camera is disabled)"

    def set_exposure(self, exposure_s: float) -> None:
        self.exposure_s = exposure_s

    def grab(self) -> np.ndarray:
        path, _when = self.adapter.capture(self.exposure_s, self.gain)
        image = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if image is None:
            raise RuntimeError(f"couldn't read {path}")
        return image[:, :, ::-1]  # OpenCV reads BGR; keep the channels in RGB order like Picamera2.

    def close(self) -> None:
        pass


def open_camera(adapter, exposure_s: float, gain: float, prefer_stream: bool = True):
    """The fastest picture source that works here, and why the others weren't used."""
    why = ""
    if prefer_stream and adapter.camera_enabled():
        try:
            return StreamCamera(exposure_s, gain), why
        except ImportError:
            why = "Picamera2 isn't installed, so pictures are taken one at a time (slower)."
        except Exception as e:  # Camera busy, or another problem: Pi-lomar's capture still works.
            why = f"Couldn't stream from the camera ({e}); taking pictures one at a time instead."
    return StillsCamera(adapter, exposure_s, gain), why
