"""Apply the pointing model while Pi-lomar tracks (setting pilomar.tracking.apply_model, off by default).

Why: Pi-lomar builds each trajectory segment from the target's ideal azimuth/altitude. Our startup
alignment found the base tilted 0.77 degrees toward azimuth 347. A tilt moves the error around as the
target moves, so a camera centred at the start of an observation drifts off (M42 drifted about
0.25 degrees an hour on 7 Dec with the 50 mm; at 135 mm that's 6 pixels a minute).

How: while tracking, each angle Pi-lomar asks for is moved by the CHANGE in the model's correction
since tracking started:

    angle(t) = ideal(t) + [correction(t) - correction(start)]
    correction = model.mount_for_actual(ideal) - ideal

Only the change, because the Tune learnt when centring already holds the correction at the start;
adding all of it would count it twice. Constant terms (home offsets IA/IE) cancel out; the base tilt
(AN/AW) and, if fitted, CA/NPAE are what change as the target moves.

Safety: the correction is worked out at no more than 80 degrees up (the azimuth term grows with
tan(altitude) near the zenith) and each axis is held within +-max_deg of where it started. Anything
that goes wrong falls back to Pi-lomar's own angles.
"""

from __future__ import annotations

import time
from typing import Callable

MAX_ALT_DEG = 80.0


def _wrap180(x: float) -> float:
    return ((x + 180.0) % 360.0) - 180.0


class ModelTracking:
    def __init__(self, enabled: Callable[[], bool], load_model: Callable[[], object],
                 log: Callable[..., None], max_deg: float = 1.0, log_every_s: float = 300.0):
        self.enabled = enabled          # Reads the setting each time tracking starts.
        self.load_model = load_model    # Returns a PointingModel or None.
        self.log = log
        self.max_deg = float(max_deg)
        self.log_every_s = float(log_every_s)
        self.model = None               # The model for this tracking run (None = Pi-lomar's angles unchanged).
        self.anchor = None              # Correction (d_az, d_alt) when tracking started.
        self.last = (0.0, 0.0)          # Latest change applied, for the status page and the log.
        self._next_log = 0.0
        self._clamped = False

    # ------------------------------------------------------------ called from Pi-lomar's hooks

    def start(self) -> None:
        """An observation has switched Pi-lomar to trajectory mode: begin a new run."""
        self.model, self.anchor, self.last, self._clamped = None, None, (0.0, 0.0), False
        try:
            if not self.enabled():
                return
            model = self.load_model()
        except Exception as e:
            self.log("platesolve: model tracking not started:", e, level="warning")
            return
        if model is None or not getattr(model, "params", None):
            self.log("platesolve: model tracking is on, but there is no pointing model yet (run Startup alignment).",
                     level="warning")
            return
        self.model = model
        self._next_log = 0.0
        self.log("platesolve: model tracking on:", {k: round(v, 3) for k, v in model.params.items()})

    def target(self, targetobj):
        """What ExtendTrajectory should ask for angles: Pi-lomar's target, wrapped when the model is in use."""
        if self.model is None or targetobj is None:
            return targetobj
        try:
            if targetobj.IsFixedPoint():
                return targetobj
        except Exception:
            return targetobj
        return _ModelTracked(targetobj, self)

    # ------------------------------------------------------------ the maths

    def correction(self, az: float, alt: float) -> tuple[float, float]:
        """Model correction (mount minus ideal) at this ideal position, worked out no higher than 80 degrees."""
        a = min(alt, MAX_ALT_DEG)
        need_az, need_alt = self.model.mount_for_actual(az, a)
        return _wrap180(need_az - az), need_alt - a

    def change(self, az: float, alt: float) -> tuple[float, float]:
        """How far to move Pi-lomar's angles now: correction(now) - correction(start), held within max_deg."""
        c = self.correction(az, alt)
        if self.anchor is None:
            self.anchor = c
            self.log(f"platesolve: model tracking anchored at az {az:.3f} alt {alt:.3f}: "
                     f"correction {c[0]:+.3f}/{c[1]:+.3f} deg (already in the Tune)")
        d_az, d_alt = c[0] - self.anchor[0], c[1] - self.anchor[1]
        m = self.max_deg
        if abs(d_az) > m or abs(d_alt) > m:
            if not self._clamped:
                self.log(f"platesolve: model tracking change {d_az:+.3f}/{d_alt:+.3f} deg held at {m} deg",
                         level="warning")
                self._clamped = True
            d_az, d_alt = max(-m, min(m, d_az)), max(-m, min(m, d_alt))
        self.last = (d_az, d_alt)
        now = time.monotonic()
        if now >= self._next_log:
            self._next_log = now + self.log_every_s
            self.log(f"platesolve: model tracking at az {az:.3f} alt {alt:.3f}: "
                     f"change {d_az:+.4f}/{d_alt:+.4f} deg")
        return d_az, d_alt

    def status(self) -> dict:
        return {"active": self.model is not None,
                "change_az_deg": round(self.last[0], 4), "change_alt_deg": round(self.last[1], 4)}


class _ModelTracked:
    """Pi-lomar's target object with AzAltDegrees() moved by the model; everything else passes through."""

    def __init__(self, obj, tracking: ModelTracking):
        self._obj = obj
        self._tracking = tracking

    def __getattr__(self, name):
        return getattr(self._obj, name)

    def AzAltDegrees(self, time=None, updatespeed=False):  # noqa: N802 (Pi-lomar's name)
        az, alt = self._obj.AzAltDegrees(time=time, updatespeed=updatespeed)
        try:
            d_az, d_alt = self._tracking.change(az, alt)
        except Exception as e:  # Never break tracking: fall back to Pi-lomar's own angles.
            self._tracking.log("platesolve: model tracking error, using Pi-lomar's angles:", e, level="warning")
            return az, alt
        return (az + d_az) % 360.0, alt + d_alt
