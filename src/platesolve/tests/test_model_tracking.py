"""Model while tracking (tracking.py): the base tilt no longer turns into drift during an observation."""

import math
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve.engine import astro  # noqa: E402
from platesolve.engine.model import PointingModel  # noqa: E402
from platesolve.tracking import ModelTracking  # noqa: E402

# The 4-term model from the 29 Nov alignment: base tilt 0.77 deg toward azimuth 347.
MODEL = PointingModel(params={"IA": -0.173, "IE": 0.161, "AN": 0.747, "AW": -0.169})
SITE = astro.Site(lat_deg=40.0, lon_east_deg=-90.0, elevation_m=200.0)  # A mid-US site; the maths doesn't depend on it.
M42 = (83.82, -5.39)
START = datetime(2026, 12, 8, 4, 0, tzinfo=timezone.utc)  # M42 rising in the south-east, about 30 deg up.


class Target:
    """Pi-lomar's target object, as far as ExtendTrajectory uses it."""

    def __init__(self, radec, fixed=False):
        self.radec, self.fixed = radec, fixed

    def IsFixedPoint(self):
        return self.fixed

    def AzAltDegrees(self, time=None, updatespeed=False):
        alt, az = astro.j2000_to_altaz(*self.radec, SITE, time)
        return az, alt


def make(model=MODEL, enabled=True, logs=None):
    logs = [] if logs is None else logs
    t = ModelTracking(enabled=lambda: enabled, load_model=lambda: model,
                      log=lambda *a, **k: logs.append(" ".join(str(x) for x in a)))
    t.start()
    return t, logs


def pointing_error(tracker, hours=1.5):
    """Largest distance (deg, on the sky) between the camera and M42 while tracking.

    The camera is centred at the start, so the Tune holds the model's correction there. The mount
    then follows whatever angles ExtendTrajectory is given, and the sky sees model.actual_for_mount().
    """
    target = Target(M42)
    az0, alt0 = target.AzAltDegrees(time=START)
    need_az, need_alt = MODEL.mount_for_actual(az0, alt0)
    tune = (need_az - az0, need_alt - alt0)
    tracked = tracker.target(target) if tracker else target
    worst = 0.0
    for minute in range(0, int(hours * 60) + 1, 5):
        t = START + timedelta(minutes=minute)
        ideal_az, ideal_alt = target.AzAltDegrees(time=t)
        cmd_az, cmd_alt = tracked.AzAltDegrees(time=t)
        real_az, real_alt = MODEL.actual_for_mount(cmd_az + tune[0], cmd_alt + tune[1])
        d_az = ((real_az - ideal_az + 180) % 360 - 180) * math.cos(math.radians(ideal_alt))
        worst = max(worst, (d_az ** 2 + (real_alt - ideal_alt) ** 2) ** 0.5)
    return worst


class ModelTrackingTest(unittest.TestCase):
    def test_drift_removed(self):
        without = pointing_error(None)
        with_model = pointing_error(make()[0])
        print(f"\n  M42, 1.5 h: drift {without:.3f} deg without, {with_model:.4f} deg with the model")
        self.assertGreater(without, 0.1)       # The tilt does drift the target off (0.25 deg/h seen on 7 Dec).
        self.assertLess(with_model, 0.003)     # About 4 px at 135 mm over 1.5 h, from the model's own rounding.

    def test_first_angle_unchanged(self):
        # The Tune already holds the correction at the start, so the first segment starts where Pi-lomar would.
        tr, logs = make()
        target = Target(M42)
        self.assertEqual(tr.target(target).AzAltDegrees(time=START), target.AzAltDegrees(time=START))
        self.assertTrue(any("anchored" in line for line in logs))

    def test_off_or_no_model_passes_target_through(self):
        target = Target(M42)
        self.assertIs(make(enabled=False)[0].target(target), target)
        tr, logs = make(model=None)
        self.assertIs(tr.target(target), target)
        self.assertTrue(any("no pointing model" in line for line in logs))
        self.assertIs(make()[0].target(Target(M42, fixed=True)).__class__, Target)

    def test_new_run_re_anchors(self):
        tr, _ = make()
        target = Target(M42)
        tr.target(target).AzAltDegrees(time=START)
        later = START + timedelta(hours=1)
        self.assertNotEqual(tr.target(target).AzAltDegrees(time=later), target.AzAltDegrees(time=later))
        tr.start()  # Next observation: starts from Pi-lomar's own angle again.
        self.assertEqual(tr.target(target).AzAltDegrees(time=later), target.AzAltDegrees(time=later))

    def test_change_is_held_within_limit(self):
        big = PointingModel(params={"AN": 20.0})
        tr, logs = make(model=big)
        target = Target(M42)
        tr.target(target).AzAltDegrees(time=START)
        az, alt = tr.target(target).AzAltDegrees(time=START + timedelta(hours=3))
        i_az, i_alt = target.AzAltDegrees(time=START + timedelta(hours=3))
        self.assertLessEqual(abs(alt - i_alt), 1.0 + 1e-9)
        self.assertLessEqual(abs(((az - i_az + 180) % 360) - 180), 1.0 + 1e-9)
        self.assertTrue(any("held at" in line for line in logs))

    def test_near_zenith_stays_finite(self):
        tr, _ = make()
        tr.correction(10.0, 89.9)  # Worked out at 80 deg: no tan(alt) blow-up.
        az, alt = tr.change(10.0, 89.9)
        self.assertLess(abs(az), 1.0)

    def test_model_error_falls_back(self):
        class Broken:
            params = {"AN": 1.0}

            def mount_for_actual(self, az, alt):
                raise ValueError("bad")
        tr, logs = make(model=Broken())
        target = Target(M42)
        self.assertEqual(tr.target(target).AzAltDegrees(time=START), target.AzAltDegrees(time=START))
        self.assertTrue(any("using Pi-lomar's angles" in line for line in logs))


if __name__ == "__main__":
    unittest.main()


class DriftLogTest(unittest.TestCase):
    def test_drift_rate_from_pictures(self):
        import os
        import tempfile
        from types import SimpleNamespace
        from platesolve import drift_log

        with tempfile.TemporaryDirectory() as d:
            base = 1_700_000_000
            for i in range(13):  # One picture every 5 minutes for an hour.
                f = Path(d) / f"light_{i:03d}.jpg"
                f.write_bytes(b"x")
                os.utime(f, (base + i * 300, base + i * 300))

            class Solver:  # Drifts 0.2 deg/h north, as M42 did on 7 Dec.
                def solve(self, image, hint):
                    i = int(Path(image).stem.split("_")[1])
                    return SimpleNamespace(ra_deg=83.82, dec_deg=-5.39 + 0.2 * i / 12, rotation_deg=0.0)
            real = drift_log.make_solver
            drift_log.make_solver = lambda cfg, work: Solver()
            try:
                self.assertEqual(drift_log.main([d, "--fov", "6.98"]), 0)
            finally:
                drift_log.make_solver = real
            rows = (Path(d) / "drift_log.csv").read_text().splitlines()
            self.assertEqual(len(rows), 14)
            t = [i / 12 for i in range(13)]
            north = [float(r.split(",")[6]) for r in rows[1:]]
            self.assertAlmostEqual(drift_log.line_fit(t, north)[0], 0.2, places=3)
