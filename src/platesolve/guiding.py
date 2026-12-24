"""Plate-solve guiding: keep the target centred during an observation.

Why: Pi-lomar's own drift tracker lets the view creep. On the 135 mm lens the Rosette slid about
0.5 degrees in 24 minutes (16 Dec 2026), and on the 50 mm M42 drifted 0.25 degrees an hour (7 Dec).
A plate solve knows exactly where the camera points, so correcting from solves always pulls the
view back to the same spot, whatever caused the drift (base tilt, timing, a skipped gear tooth).

How (setting pilomar.guiding.enabled, off by default; Plate solve tools -> Settings -> k, or the
Observe tab):

1. When the observation starts, the target's RA/Dec is the reference. Pi-lomar's own drift
   tracker is paused for the run (Parameters.UseTracking), so the two don't fight; it's put back
   when the observation ends.
2. After a light frame is saved (hook in Pi-lomar's camera thread), at most once every interval_s
   seconds a copy of that jpg is plate-solved in a background thread. The camera carries on.
3. The solve is compared with where the target was at mid-exposure. If it is off by more than
   min_px pixels, a correction (gain x error) is kept for the next gap between frames.
4. At the next gap the camera thread makes the Tune and waits until the microcontroller has done
   it, so no frame is taken while the motors jump. Then it carries on.

Moving backwards: during tracking the gears are pressed the way the motors turn. A Tune the other way
first only takes up gear slack: the camera stands still until the motor has come forward again, and
that IS the correction (the sky moves on while the camera waits). So after a backward Tune the camera
thread also waits that long (the smaller of the correction and the slack, at the axis's tracking
speed, at most max_pause_s), and the next frame starts sharp instead of trailed.

Safety: nothing happens above 80 degrees altitude (azimuth goes wild near the zenith); a jump larger
than confirm_deg (a bad solve, or a real skipped gear tooth) is only corrected when the next solve
agrees; nothing larger than max_deg is ever corrected; any failure just skips that solve.

Drift rate (rate_correction, on with guiding): Tunes between frames put the target back, but the
stars still slide during each frame (18-19 Dec: about 1 arcsecond a second in altitude, so 13 s frames
were trailed 1.5:1). So guiding also works out how fast the view drifts: for each solve, the error it
would have had with no corrections = measured error + Tunes made so far + rate offset so far. A straight
line through the last rate_window_s of those gives the drift rate, and that rate is added to the angles
Pi-lomar's trajectory asks for (hook tracking_target, after the pointing model), so the motors themselves
track at the corrected speed and stars stay round in longer frames. The offset is continuous (it never
jumps) and its rate is limited to rate_max_deg_per_h. There's no limit on its size while solves keep
confirming it; with no solve (cloud), it stops growing after rate_max_offset_deg. (It used to stop for good
at 3 deg in total, so at 3.9 deg/h the correction ended after 50 minutes.) Switching guiding off during an
observation stops the solves and Tunes but keeps the learned speed, so the view doesn't jump.

Jumps and short Tunes (19 Dec, Rosette at 30 s): twice in one night the view suddenly jumped (0.09 deg in
azimuth, then 0.36 deg in altitude) between two solves, and some Tunes moved the camera less than asked.
The drift-rate fit assumes every Tune landed in full, so both looked like sky drift and pushed the rate
the wrong way. Now each solve's error-with-no-corrections is compared with where the fitted drift said it
should be. A difference of more than jump_deg on either axis is treated as a step, not drift: it's taken
out of the earlier history (so the fit carries on from the new level), noted in the log, and the light
frames saved since the previous solve are listed in suspect_frames.txt (one of them caught the jump
mid-exposure; stacking can leave them out). When a Tune was made since the previous solve, the share of
it that really happened is logged as landed_az_pct / landed_alt_pct, with a warning when under
short_tune_pct.
A fast steady drift isn't a jump: until a drift rate has been fitted, the limit allows for drift up to
rate_max_deg_per_h, and two similar small steps in a row mean the drift has changed, so the fit starts again.

Moves are planned ahead (21 Dec M39, 23 Dec M31): Pi-lomar sends the microcontroller its tracking moves
TrajectoryWindow (20 minutes) ahead. A new learned speed only went into moves not sent yet, so it reached
the motors 20 minutes late, while guiding counted it at once. It saw no effect, pushed harder, and the speed
ran away to -4 deg/h; then the planned moves with those speeds arrived with a step of 0.5-0.8 deg where they
joined the older ones. So now:
- while guiding runs, moves are planned only plan_ahead_s ahead, in fixed one-minute pieces (both of Pi-lomar's
  settings are put back when the observation ends);
- a new speed starts where the moves already sent end (planned_to), and until then the old speed is counted.
  The planned path never has a step in it, and guiding counts just what the motors were really told.
A big error is also confirmed axis by axis, so that one unsteady axis can't hold up the correction of the other.

Every solve is written to guide_log.csv in the session folder, beside light/ and dark/.
"""

from __future__ import annotations

import csv
import math
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .engine import astro
from .engine.centering import backlash_settings, expected_fov_width, pointing_error
from .engine.solvers import SolveError, SolveHint

MAX_ALT_DEG = 80.0

DEFAULTS = {
    "enabled": False,
    "interval_s": 60.0,      # At most one solve this often (a solve takes about 5 s on a Pi 5).
    "gain": 0.8,             # Share of the measured error corrected each time (less overshoot).
    "min_px": 3.0,           # Errors smaller than this many pixels (on the sky, per axis) are left alone.
    "confirm_deg": 0.25,     # A bigger error is only corrected when the next solve agrees (within 0.1 deg).
    "max_deg": 1.0,          # Never correct more than this; something is wrong (wrong target? clouds?).
    "max_pause_s": 20.0,     # Longest wait after a backward Tune.
    "pause_pilomar_tracker": True,  # Pause Pi-lomar's drift tracker while guiding.
    "solve_cpulimit_s": 20,  # Give up on a solve after this long (clouds).
    "rate_correction": True, # Also correct the tracking speed from the measured drift (see the notes above).
    "rate_window_s": 900,    # Fit the drift over the last this many seconds of solves...
    "rate_min_points": 4,    # ...once there are at least this many...
    "rate_min_span_s": 240,  # ...spread over at least this long.
    "rate_smooth": 0.7,      # Share of the newly fitted rate taken each time.
    "rate_max_deg_per_h": 4.0,
    "rate_max_offset_deg": 3.0,  # The most the rate may add with no new solve to confirm it.
    "plan_ahead_s": 150,     # While guiding, plan the motors' moves only this far ahead (Pi-lomar's own: 1200).
    "jump_deg": 0.06,        # A step this big between solves (either axis) is a jump, not drift.
    "short_tune_pct": 50.0,  # Warn when a Tune of at least 0.05 deg moved the camera less than this share.
}


@dataclass
class Correction:
    d_az_deg: float
    d_alt_deg: float
    when: datetime
    sep_deg: float


def guide_settings(cfg: dict) -> dict:
    out = dict(DEFAULTS)
    out.update(cfg.get("pilomar", {}).get("guiding", {}) or {})
    return out


class _OldRun(Exception):
    """This solve belongs to a run that has ended."""


def decide(err_az: float, err_alt: float, sep: float, alt: float, scale_arcsec: float, g: dict,
           previous_big: tuple[float, float] | None) -> tuple[tuple[float, float] | None, str,
                                                            tuple[float, float] | None]:
    """What to do about one solve.

    err_az, err_alt: motor correction needed in degrees (target minus actual), sep: total miss on the sky.
    Returns (correction or None, note, big error remembered for the next solve).
    """
    if alt > MAX_ALT_DEG:
        return None, f"target above {MAX_ALT_DEG:g} deg: not guiding", None
    if sep > float(g["max_deg"]):
        return None, f"off by {sep:.3f} deg, more than max_deg {g['max_deg']}: not corrected", None
    errs = (err_az * math.cos(math.radians(alt)), err_alt)   # On the sky.
    use, big = (True, True), None
    if sep > float(g["confirm_deg"]):
        # Each axis on its own: one that keeps moving mustn't hold up the correction of the other.
        agree = [previous_big is not None and abs(e - p) <= 0.1 for e, p in zip(errs, previous_big or (0.0, 0.0))]
        large = [abs(e) > float(g["confirm_deg"]) / math.sqrt(2) for e in errs]
        if not any(a and b for a, b in zip(agree, large)):
            return None, f"off by {sep:.3f} deg: waiting for the next solve to confirm", errs
        use = tuple(a or not b for a, b in zip(agree, large))
        if not all(use):
            big = errs
    floor = float(g["min_px"]) * scale_arcsec / 3600.0
    gain = float(g["gain"])
    c_az = err_az * gain if use[0] and abs(errs[0]) >= floor else 0.0
    c_alt = err_alt * gain if use[1] and abs(errs[1]) >= floor else 0.0
    if c_az == 0.0 and c_alt == 0.0:
        return None, "within min_px: no correction", big
    if big is not None:
        return (c_az, c_alt), f"correct {'azimuth' if use[0] else 'altitude'}; the other axis waits to be confirmed", big
    return (c_az, c_alt), "correct", None


def backward_pause(c_az: float, c_alt: float, rate_az: float, rate_alt: float,
                   slack_az: float, slack_alt: float, max_pause_s: float) -> float:
    """Seconds to wait after a Tune that goes against the tracking direction (see the module notes)."""
    waits = [0.0]
    for c, rate, slack in ((c_az, rate_az, slack_az), (c_alt, rate_alt, slack_alt)):
        if c == 0.0 or abs(rate) < 1e-6 or (c > 0) == (rate > 0):
            continue
        waits.append(min(abs(c), max(slack, 0.0)) / abs(rate) + 0.5)
    return min(max(waits), float(max_pause_s))


class Guider:
    """One per Pi-lomar run, made by the service. All methods are safe to call from any thread."""

    def __init__(self, adapter, get_cfg: Callable[[], dict], make_solver, workdir: Path,
                 log: Callable[..., None]):
        self.adapter = adapter
        self.get_cfg = get_cfg
        self.make_solver = make_solver
        self.workdir = Path(workdir)
        self.log = log
        self._lock = threading.Lock()
        self.active = False
        self.run = 0                  # Goes up at each start: a solve left over from an earlier run is dropped.
        self._reset()

    def _reset(self, keep_rate: bool = False):
        self.target = None            # (name, ra, dec) held for this run.
        self.pending: Correction | None = None
        self.busy = False
        self.next_solve = 0.0         # time.monotonic() when the next solve may start.
        self.previous_big = None
        self.saved_use_tracking = None
        self.saved_plan = None        # Pi-lomar's own planning settings while ours are in use.
        self.solves = self.failed = self.corrections = 0
        self.total_az = self.total_alt = 0.0
        self.last: dict | None = None
        self.started_at: datetime | None = None
        self.csv_path: Path | None = None
        self.history: list[tuple[float, float, float]] = []   # (epoch s, raw az, raw alt): error with no corrections.
        if not keep_rate:
            self.rate = (0.0, 0.0)        # Drift rate fed into the trajectory, deg/s (az, alt).
            self.rate_t0 = None           # Epoch seconds when that rate began...
            self.rate_base = (0.0, 0.0)   # ...and the offset reached by then.
            self.earlier = []             # Speeds before that, still in moves already sent: (began, base, rate).
            self.planned_to = 0.0         # Epoch seconds: the motors' moves have been worked out up to here.
            self.coasting = False         # Switched off mid-observation: no solves, but keep the learned speed.
        self.frame_totals = (0.0, 0.0)  # Tunes made before the frame being solved.
        self.prev_totals = (0.0, 0.0)   # ...and before the frame of the last solve that worked.
        self.fit = (0.0, 0.0)           # Latest straight-line drift fitted to the history, deg/s.
        self.fitted = False             # True once there is such a fit.
        self.last_step = None           # The step seen at the previous solve, if it counted as a jump.
        self.frames: list[str] = []     # Light frames saved since the last solve started.
        self.frames_for_solve: list[str] = []   # ...and those saved since the last solve that worked.
        self.jumps = 0
        self.landed = (None, None)      # Share of the last Tune that happened, per axis (percent).

    # ------------------------------------------------------------ start and finish

    def enabled(self) -> bool:
        return bool(guide_settings(self.get_cfg())["enabled"])

    def start(self, new_run: bool = True) -> None:
        """An observation is starting (new_run), or guiding was switched on during one."""
        with self._lock:
            if self.active:
                return
            self.run += 1
            self._reset(keep_rate=self.coasting and not new_run)
            if not self.enabled():
                return
            t = self.adapter.current_target()
            if not t or t.get("ra_deg") is None:
                self.log("platesolve: guiding not started: no RA/Dec target", level="warning")
                return
            self.target = (t.get("name", "?"), float(t["ra_deg"]), float(t["dec_deg"]))
            self.started_at = datetime.now(timezone.utc)
            try:
                folder = self.adapter.session_folder()
                self.csv_path = Path(folder) / "guide_log.csv" if folder else None
            except Exception:
                self.csv_path = None
            if guide_settings(self.get_cfg())["pause_pilomar_tracker"]:
                try:
                    self.saved_use_tracking = self.adapter.set_pilomar_drift_tracking(False)
                except Exception as e:
                    self.log("platesolve: guiding couldn't pause Pi-lomar's drift tracker:", e, level="warning")
            try:
                self.saved_plan = self.adapter.set_plan_ahead(float(guide_settings(self.get_cfg())["plan_ahead_s"]), False)
            except Exception as e:
                self.log("platesolve: guiding couldn't shorten Pi-lomar's move planning:", e, level="warning")
            if not new_run and not self.coasting:   # Moves were sent before guiding came on: they can't be changed.
                try:
                    self.planned_to = max(self.planned_to, self.adapter.planned_until() or 0.0)
                except Exception:
                    pass
            self.active = True
            self.coasting = False
        self.log(f"platesolve: guiding on for {self.target[0]} (RA {self.target[1]:.4f}, Dec {self.target[2]:.4f});"
                 f" Pi-lomar's drift tracker {'paused' if self.saved_use_tracking is not None else 'unchanged'}")

    def finish(self, coast: bool = False) -> None:
        """The observation has ended, or (coast) guiding was switched off during one. Safe to call more than once."""
        with self._lock:
            if not self.active:
                self.coasting = self.coasting and coast
                return
            self.active = False
            self.coasting = coast and self.rate_t0 is not None
            self.pending = None
            saved, self.saved_use_tracking = self.saved_use_tracking, None
            plan, self.saved_plan = self.saved_plan, None
        if plan is not None:
            try:
                self.adapter.set_plan_ahead(*plan)
            except Exception as e:
                self.log("platesolve: guiding couldn't restore Pi-lomar's move planning:", e, level="warning")
        if saved is not None:
            try:
                self.adapter.set_pilomar_drift_tracking(saved)
            except Exception as e:
                self.log("platesolve: guiding couldn't restore Pi-lomar's drift tracker:", e, level="warning")
        self.log(f"platesolve: guiding off: {self.solves} solves, {self.failed} failed, {self.corrections} "
                 f"corrections, total azimuth {self.total_az:+.3f} deg, altitude {self.total_alt:+.3f} deg")

    # ------------------------------------------------------------ the camera thread's hook

    def frame_done(self) -> None:
        """A light frame has just been saved. Runs in Pi-lomar's camera thread: the next frame waits for this."""
        if not self.active:
            return
        try:
            jpg_name = self.adapter.last_light()[0]
        except Exception:
            jpg_name = None
        with self._lock:
            if jpg_name:
                self.frames.append(Path(jpg_name).name)
                del self.frames[:-200]
            corr, self.pending = self.pending, None
        if corr is not None:
            self._apply(corr)
            with self._lock:  # The next solve must measure a frame taken after the move, and not before the interval.
                self.next_solve = max(self.next_solve, time.monotonic() + 0.1)
            return
        if self.busy or time.monotonic() < self.next_solve:
            return
        try:
            jpg, when = self.adapter.last_light()
        except Exception as e:
            self.log("platesolve: guiding: no light frame to solve:", e, level="warning")
            return
        if jpg is None or not Path(jpg).exists():
            return
        self.workdir.mkdir(parents=True, exist_ok=True)
        copy = self.workdir / ("guide_" + Path(jpg).name)
        try:
            shutil.copyfile(jpg, copy)  # Pi-lomar may tidy the original away; the solver gets its own copy.
        except OSError as e:
            self.log("platesolve: guiding: copy failed:", e, level="warning")
            return
        interval = float(guide_settings(self.get_cfg())["interval_s"])
        with self._lock:
            self.busy = True
            self.next_solve = time.monotonic() + interval
            self.frame_totals = (self.total_az, self.total_alt)
            # Added to, not replaced: after a failed solve (cloud) the earlier frames are still unchecked.
            self.frames_for_solve = (self.frames_for_solve + self.frames)[-400:]
            self.frames = []
            run = self.run
        threading.Thread(target=self._solve, args=(copy, Path(jpg).name, when, run),
                         name="platesolve-guide", daemon=True).start()

    # ------------------------------------------------------------ solving (background thread)

    def _solve(self, image: Path, name: str, when: datetime, run: int) -> None:
        row = {"utc": when.isoformat(timespec="seconds"), "file": name}
        try:
            row.update(self._measure(image, when, run))
        except _OldRun:
            row = None
        except SolveError as e:
            with self._lock:
                self.failed += 1
            row["note"] = f"not solved: {e}"
        except Exception as e:  # Never let guiding break the observation.
            with self._lock:
                self.failed += 1
            row["note"] = f"error: {e}"
            self.log("platesolve: guiding error:", e, level="warning")
        finally:
            try:
                image.unlink()
            except OSError:
                pass
            if row is not None and run == self.run:
                self._write(row)
            with self._lock:
                if run == self.run:
                    self.busy = False

    def _measure(self, image: Path, when: datetime, run: int) -> dict:
        cfg = self.get_cfg()
        g = guide_settings(cfg)
        name, ra, dec = self.target
        site = self.adapter.site()
        solver_cfg = dict(cfg)
        solver_cfg["solver"] = dict(cfg["solver"])
        a = dict(cfg["solver"].get("astrometry", {}))
        a["cpulimit_s"] = int(g["solve_cpulimit_s"])
        solver_cfg["solver"]["astrometry"] = a
        solver = self.make_solver(solver_cfg, self.workdir)
        fov = expected_fov_width(cfg)
        sol = solver.solve(image, SolveHint(ra, dec, max(2.0, fov), fov))

        class _T:  # pointing_error only needs these two.
            ra_deg, dec_deg = ra, dec
        err = pointing_error(_T, sol, site, when)
        with self._lock:
            if run != self.run or not self.active:
                raise _OldRun()       # Guiding stopped, or a new observation began, while this was solving.
            self.solves += 1
            prev = self.previous_big
        rate_note = self._update_rate(when, err.d_az_deg, err.d_alt_deg, err.sky_target_alt, g)
        corr, note, big = decide(err.d_az_deg, err.d_alt_deg, err.separation_deg, err.sky_target_alt,
                                 sol.scale_arcsec, g, prev)
        if rate_note:
            note = f"{note}; {rate_note}"
        with self._lock:
            self.previous_big = big
            if corr is not None and self.active:
                self.pending = Correction(corr[0], corr[1], when, err.separation_deg)
            self.last = {"time": when.isoformat(timespec="seconds"), "sep_deg": round(err.separation_deg, 4),
                         "east_deg": round(err.east_deg, 4), "north_deg": round(err.north_deg, 4),
                         "sep_px": round(err.separation_deg * 3600 / sol.scale_arcsec, 1), "note": note}
        return {"ra_deg": round(sol.ra_deg, 5), "dec_deg": round(sol.dec_deg, 5),
                "east_deg": round(err.east_deg, 5), "north_deg": round(err.north_deg, 5),
                "sep_deg": round(err.separation_deg, 5), "need_az_deg": round(err.d_az_deg, 5),
                "need_alt_deg": round(err.d_alt_deg, 5), "target_alt_deg": round(err.sky_target_alt, 3),
                "planned_az_deg": round(corr[0], 5) if corr else 0.0,
                "planned_alt_deg": round(corr[1], 5) if corr else 0.0,
                "rate_az_deg_h": round(self.rate[0] * 3600, 4), "rate_alt_deg_h": round(self.rate[1] * 3600, 4),
                "landed_az_pct": "" if self.landed[0] is None else round(self.landed[0]),
                "landed_alt_pct": "" if self.landed[1] is None else round(self.landed[1]),
                "note": note}

    # ------------------------------------------------------------ drift rate (feeds the trajectory)

    def offset_at(self, t: float) -> tuple[float, float]:
        """Rate offset (deg az, deg alt) to add to Pi-lomar's angles at epoch time t."""
        with self._lock:
            if self.rate_t0 is None:
                return 0.0, 0.0
            return self._offset(t)

    def planned_offset(self, t: float) -> tuple[float, float]:
        """offset_at() for a move being worked out now: remember how far ahead the motors have been told."""
        with self._lock:
            self.planned_to = max(self.planned_to, t)
            return (0.0, 0.0) if self.rate_t0 is None else self._offset(t)

    def _offset(self, t: float) -> tuple[float, float]:
        """offset_at() with the lock already held. Since the last solve, at most rate_max_offset_deg is added."""
        lim = float(guide_settings(self.get_cfg())["rate_max_offset_deg"])
        began, base, rate = self.rate_t0, self.rate_base, self.rate
        for e in reversed(self.earlier):      # Before the newest speed began, the one before it counts.
            if t >= began:
                break
            began, base, rate = e
        dt = max(0.0, t - began)
        return tuple(b + max(-lim, min(lim, r * dt)) for b, r in zip(base, rate))

    def _update_rate(self, when: datetime, need_az: float, need_alt: float, alt: float, g: dict) -> str:
        if not g.get("rate_correction", True) or alt > MAX_ALT_DEG:
            return ""
        t = when.timestamp()
        o_az, o_alt = self.offset_at(t)
        c_az, c_alt = self.frame_totals
        raw = (need_az + c_az + o_az, need_alt + c_alt + o_alt)
        notes = []
        cap = float(g["rate_max_deg_per_h"]) / 3600.0
        with self._lock:
            self.landed = (None, None)
            jumped = None
            if self.history:
                # Where the drift fitted so far says this solve should be. A Tune that didn't fully happen,
                # or a sudden jump, shows up as the difference.
                t1, a1, b1 = self.history[-1]
                step = (raw[0] - (a1 + self.fit[0] * (t - t1)), raw[1] - (b1 + self.fit[1] * (t - t1)))
                # How much of that difference could be drift the fit doesn't know about.
                unsure = (0.5 / 3600.0 if self.fitted else cap) * max(0.0, t - t1)
                tuned = (c_az - self.prev_totals[0], c_alt - self.prev_totals[1])
                landed = []
                for d, st in zip(tuned, step):
                    # Tune +d moves the camera +d, so the error falls by d; raw = error + Tunes stays put.
                    # If only part of it happened, raw rises by the missing part.
                    landed.append(100.0 * (1.0 - st / d) if abs(d) >= 0.05 + 2 * unsure else None)   # Smaller: noise.
                self.landed = (landed[0], landed[1])
                short = [ax for ax, pct in zip(("azimuth", "altitude"), landed)
                         if pct is not None and pct < float(g["short_tune_pct"])]
                if short:
                    notes.append(" and ".join(short) + " Tune came up short ("
                                 + ", ".join(f"{pct:.0f}%" for pct in landed if pct is not None) + " landed)")
                jump = float(g["jump_deg"]) + unsure
                if (abs(step[0]) > jump or abs(step[1]) > jump) and self._drift_changed(step, 2 * cap * (t - t1)):
                    # The same small step twice running: the drift has changed speed. Fit it afresh.
                    self.history = self.history[-1:]
                    self.fit, self.fitted = (0.0, 0.0), False
                    notes.append("drift has changed: measuring it again")
                elif abs(step[0]) > jump or abs(step[1]) > jump:
                    jumped = step
                    # A step, not drift: shift the earlier history so the fit carries on from the new level.
                    self.history = [(ht, ha + step[0], hb + step[1]) for ht, ha, hb in self.history]
                    self.jumps += 1
                    suspects = list(self.frames_for_solve)
                    notes.append(f"jump az {step[0]:+.3f} alt {step[1]:+.3f} deg: {len(suspects)} frame(s) suspect")
                    self._suspect(suspects, step)
            self.last_step = jumped
            self.prev_totals = self.frame_totals
            self.frames_for_solve = []
            self.history.append((t, raw[0], raw[1]))
            win = float(g["rate_window_s"])
            self.history = [h for h in self.history if h[0] >= t - win]
            hist = list(self.history)
        if len(hist) < int(g["rate_min_points"]) or hist[-1][0] - hist[0][0] < float(g["rate_min_span_s"]):
            return "; ".join(notes)
        ts = [h[0] - hist[0][0] for h in hist]
        fit = []
        for k in (1, 2):
            ys = [h[k] for h in hist]
            n = len(ts); mt = sum(ts) / n; my = sum(ys) / n
            sxx = sum((x - mt) ** 2 for x in ts)
            fit.append(sum((x - mt) * (y - my) for x, y in zip(ts, ys)) / sxx if sxx > 0 else 0.0)
        k = float(g["rate_smooth"])
        with self._lock:
            new = tuple(max(-cap, min(cap, r + k * (f - r))) for r, f in zip(self.rate, fit))
            now = time.time()
            # The new speed starts where the moves already sent end, so the path has no step in it.
            begins = max(now, self.planned_to)
            base = (0.0, 0.0) if self.rate_t0 is None else self._offset(begins)
            if self.rate_t0 is not None:
                if begins > self.rate_t0:
                    self.earlier.append((self.rate_t0, self.rate_base, self.rate))
                self.earlier = [e for i, e in enumerate(self.earlier)      # Keep those that a recent frame may need.
                                if i + 1 >= len(self.earlier) or self.earlier[i + 1][0] > t - 600]
            self.rate_base, self.rate_t0, self.rate = base, begins, new
            self.fit, self.fitted = (fit[0], fit[1]), True
        notes.append(f"drift rate az {new[0] * 3600:+.3f} alt {new[1] * 3600:+.3f} deg/h")
        return "; ".join(notes)

    def _drift_changed(self, step: tuple[float, float], biggest: float) -> bool:
        """Is this step a repeat of the previous solve's, and small enough to be drift? (Lock held.)"""
        last = self.last_step
        if last is None or max(abs(step[0]), abs(step[1])) > biggest:
            return False
        k = 0 if abs(step[0]) >= abs(step[1]) else 1
        return step[k] * last[k] > 0 and abs(step[k] - last[k]) <= 0.5 * max(abs(step[k]), abs(last[k]))

    def _suspect(self, names: list[str], step: tuple[float, float]) -> None:
        """List frames that may hold a jump in suspect_frames.txt beside guide_log.csv (called with the lock held)."""
        p = self.csv_path
        if p is None or not names:
            return
        try:
            with (p.parent / "suspect_frames.txt").open("a") as fh:
                for n in names:
                    fh.write(f"{n}\tjump az {step[0]:+.3f} alt {step[1]:+.3f} deg\n")
        except OSError:
            pass

    def rate_target(self, targetobj):
        """What ExtendTrajectory should ask for angles: the target moved by the drift-rate offset while guiding."""
        if not (self.active or self.coasting) or targetobj is None:
            return targetobj
        try:
            if targetobj.IsFixedPoint():
                return targetobj
        except Exception:
            return targetobj
        return _RateTracked(targetobj, self)

    # ------------------------------------------------------------ correcting (camera thread)

    def _rates(self) -> tuple[float, float]:
        """Tracking speed of each axis now, degrees a second (sign = direction)."""
        _, ra, dec = self.target
        site = self.adapter.site()
        now = astro.utcnow()
        alt1, az1 = astro.j2000_to_altaz(ra, dec, site, now)
        alt2, az2 = astro.j2000_to_altaz(ra, dec, site, now + timedelta(seconds=60))
        return (((az2 - az1 + 180) % 360) - 180) / 60.0, (alt2 - alt1) / 60.0

    def _apply(self, c: Correction) -> None:
        cfg = self.get_cfg()
        g = guide_settings(cfg)
        try:
            # Same steps-per-degree and signs as centring (engine/mount.py to_steps), so a guide Tune moves the
            # same way a centring Tune does.
            m = cfg["mount"]
            k_az = float(m["steps_per_degree_az"]) * int(m.get("az_sign", 1))
            k_alt = float(m["steps_per_degree_alt"]) * int(m.get("alt_sign", 1))
            s_az, s_alt = int(round(c.d_az_deg * k_az)), int(round(c.d_alt_deg * k_alt))
            if s_az == 0 and s_alt == 0:
                return
            d_az, d_alt = s_az / k_az, s_alt / k_alt  # What was really asked for, after rounding to steps.
            ok = self.adapter.tune_steps(s_az, s_alt, timeout_s=30.0)
            rate_az, rate_alt = self._rates()
            slack_az, slack_alt = backlash_settings(cfg)
            wait = backward_pause(d_az, d_alt, rate_az, rate_alt, slack_az, slack_alt, float(g["max_pause_s"]))
        except Exception as e:
            self.log("platesolve: guiding Tune failed:", e, level="warning")
            return
        with self._lock:
            self.corrections += 1
            self.total_az += d_az
            self.total_alt += d_alt
        self.log(f"platesolve: guiding Tune azimuth {s_az:+d}, altitude {s_alt:+d} steps "
                 f"(off {c.sep_deg:.4f} deg){'' if ok else ' (not acknowledged)'}"
                 f"{f'; waiting {wait:.1f} s for the gear slack' if wait > 0 else ''}")
        self._write({"utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "file": "",
                     "applied_az_steps": s_az, "applied_alt_steps": s_alt, "pause_s": round(wait, 1),
                     "note": "Tune made" if ok else "Tune not acknowledged"})
        if wait > 0:
            time.sleep(wait)

    # ------------------------------------------------------------ records

    FIELDS = ["utc", "file", "ra_deg", "dec_deg", "east_deg", "north_deg", "sep_deg", "need_az_deg",
              "need_alt_deg", "target_alt_deg", "planned_az_deg", "planned_alt_deg", "applied_az_steps",
              "applied_alt_steps", "pause_s", "rate_az_deg_h", "rate_alt_deg_h", "landed_az_pct",
              "landed_alt_pct", "note"]

    def _write(self, row: dict) -> None:
        p = self.csv_path
        if p is None:
            return
        try:
            new = not p.exists()
            with p.open("a", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=self.FIELDS, extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerow(row)
        except OSError:
            pass

    def status(self) -> dict:
        with self._lock:
            minutes = ((datetime.now(timezone.utc) - self.started_at).total_seconds() / 60
                       if self.started_at else 0.0)
            return {"enabled": self.enabled(), "active": self.active, "solves": self.solves,
                    "failed": self.failed, "corrections": self.corrections,
                    "total_az_deg": round(self.total_az, 4), "total_alt_deg": round(self.total_alt, 4),
                    "minutes": round(minutes, 1), "last": self.last,
                    "rate_az_deg_h": round(self.rate[0] * 3600, 3), "rate_alt_deg_h": round(self.rate[1] * 3600, 3),
                    "jumps": self.jumps,
                    "log": str(self.csv_path) if self.csv_path else None}


class _RateTracked:
    """Pi-lomar's target object with AzAltDegrees() moved by the guiding drift rate; everything else passes through."""

    def __init__(self, obj, guider: Guider):
        self._obj = obj
        self._guider = guider

    def __getattr__(self, name):
        return getattr(self._obj, name)

    def AzAltDegrees(self, time=None, updatespeed=False):  # noqa: N802 (Pi-lomar's name)
        az, alt = self._obj.AzAltDegrees(time=time, updatespeed=updatespeed)
        try:
            t = time.utc_datetime().timestamp() if time is not None else datetime.now(timezone.utc).timestamp()
            d_az, d_alt = self._guider.planned_offset(t)
        except Exception as e:  # Never break tracking.
            self._guider.log("platesolve: guiding rate error, using Pi-lomar's angles:", e, level="warning")
            return az, alt
        return (az + d_az) % 360.0, alt + d_alt
