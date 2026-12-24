"""Plate-solve guiding (guiding.py): solve light frames during an observation and Tune the target back."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve import pilomar_adapter as hooks  # noqa: E402
from platesolve.guiding import DEFAULTS, backward_pause, decide  # noqa: E402
from platesolve.pilomar_adapter import PilomarAdapter  # noqa: E402
from platesolve.service import PlateSolveService  # noqa: E402
from platesolve.tests.fake_pilomar_globals import SPD, FakeSolver, Target, make_globals  # noqa: E402

SCALE = 2.37  # arcsec per pixel, the 135 mm lens.


class DecideTest(unittest.TestCase):
    def test_small_error_is_left_alone(self):
        corr, note, _ = decide(0.0005, -0.0005, 0.0007, 40.0, SCALE, DEFAULTS, None)
        self.assertIsNone(corr)
        self.assertIn("min_px", note)

    def test_correction_uses_the_gain(self):
        corr, note, _ = decide(0.05, -0.02, 0.045, 40.0, SCALE, DEFAULTS, None)
        self.assertEqual(note, "correct")
        self.assertAlmostEqual(corr[0], 0.04)
        self.assertAlmostEqual(corr[1], -0.016)

    def test_only_the_axis_that_is_off_is_corrected(self):
        corr, _, _ = decide(0.0002, 0.03, 0.03, 40.0, SCALE, DEFAULTS, None)
        self.assertEqual(corr[0], 0.0)
        self.assertNotEqual(corr[1], 0.0)

    def test_big_jump_waits_for_a_second_solve_that_agrees(self):
        corr, note, big = decide(0.4, 0.0, 0.3, 40.0, SCALE, DEFAULTS, None)
        self.assertIsNone(corr)
        self.assertIn("confirm", note)
        corr, note, big2 = decide(0.41, 0.0, 0.31, 40.0, SCALE, DEFAULTS, big)
        self.assertIsNotNone(corr)
        self.assertIsNone(big2)

    def test_big_jump_that_doesnt_repeat_is_ignored(self):
        _, _, big = decide(0.4, 0.0, 0.3, 40.0, SCALE, DEFAULTS, None)
        corr, _, _ = decide(-0.4, 0.2, 0.35, 40.0, SCALE, DEFAULTS, big)
        self.assertIsNone(corr)

    def test_an_unsteady_axis_doesnt_hold_up_the_other(self):
        # 23 Dec, M31: azimuth 0.44 deg off on the sky at every solve while altitude kept changing.
        _, _, big = decide(0.79, 0.16, 0.46, 56.9, SCALE, DEFAULTS, None)
        corr, note, big = decide(0.81, 0.02, 0.45, 56.6, SCALE, DEFAULTS, big)
        self.assertAlmostEqual(corr[0], 0.81 * 0.8)
        _, _, big = decide(0.0, 0.4, 0.4, 40.0, SCALE, DEFAULTS, None)
        corr, note, big = decide(0.5, 0.4, 0.55, 40.0, SCALE, DEFAULTS, big)
        self.assertEqual(corr[0], 0.0)              # Azimuth is new: wait for the next solve...
        self.assertAlmostEqual(corr[1], 0.32)       # ...altitude is confirmed.
        self.assertIsNotNone(big)

    def test_never_more_than_max_deg(self):
        corr, note, _ = decide(2.0, 0.0, 1.5, 40.0, SCALE, DEFAULTS, None)
        self.assertIsNone(corr)
        self.assertIn("max_deg", note)

    def test_not_near_the_zenith(self):
        corr, note, _ = decide(0.05, 0.05, 0.05, 82.0, SCALE, DEFAULTS, None)
        self.assertIsNone(corr)


class PauseTest(unittest.TestCase):
    def test_forward_correction_needs_no_wait(self):
        self.assertEqual(backward_pause(0.02, 0.0, 0.004, 0.0, 0.86, 0.29, 20), 0.0)

    def test_backward_correction_waits_while_the_motor_comes_back(self):
        # 0.02 deg back at 0.004 deg/s: the camera stands still 5 s.
        self.assertAlmostEqual(backward_pause(-0.02, 0.0, 0.004, 0.0, 0.86, 0.29, 20), 5.5)

    def test_wait_is_limited_by_the_slack_and_max_pause(self):
        # More than the slack (0.29): only the slack is waited for; and never longer than max_pause_s.
        self.assertAlmostEqual(backward_pause(0.0, -0.5, 0.0, 0.1, 0.86, 0.29, 20), 3.4)
        self.assertEqual(backward_pause(-0.3, 0.0, 0.001, 0.0, 0.86, 0.29, 20), 20)


class _GuideSolver(FakeSolver):
    """FakeSolver for the guider's renamed copies (guide_<name>.jpg)."""

    def solve(self, image, hint=None):
        p = Path(image)
        return super().solve(p.with_name(p.name.removeprefix("guide_")), hint)


class GuiderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.g = make_globals(root)
        cfgdir = root / "data" / "platesolve"
        cfgdir.mkdir(parents=True)
        (cfgdir / "config.json").write_text(json.dumps({"pilomar": {"guiding": {"enabled": True, "interval_s": 0, "max_pause_s": 0.2}}}))
        self.g["Parameters"].UseTracking = True
        self.adapter = PilomarAdapter(self.g)
        self.service = PlateSolveService(self.adapter)
        cam = self.g["CameraInUse"]
        self.service.make_solver = lambda cfg, workdir: _GuideSolver(cam)
        sky = self.g["_sky"]
        sky.err_az, sky.err_alt = 0.15, -0.1  # Where the camera really points: a little off.
        t = Target("polaris", 37.95, 89.264, sky)
        self.g["ObsSession"].Target = t
        self.g["GoToTarget"](t)
        Path(self.g["ObservationRunningFile"]).write_text("running")
        self._old = hooks._service
        hooks._service = self.service

    def tearDown(self):
        hooks._service = self._old
        self.tmp.cleanup()

    def light(self):
        """One light frame, as CameraHandler takes it, then the hook."""
        cam = self.g["CameraInUse"]
        cam.CaptureSet(self.g["FolderHandler"].PrepFile("light", "light_"), 1, "rpicam-still")
        hooks.light_frame_done()

    def wait_solved(self, n):
        for _ in range(100):
            if self.service.guider.solves >= n and not self.service.guider.busy:
                return
            time.sleep(0.02)
        self.fail("guide solve didn't finish")

    def test_guiding_tunes_the_target_back_between_frames(self):
        hooks.tracking_started()
        self.assertFalse(self.g["Parameters"].UseTracking)  # Pi-lomar's drift tracker paused.
        self.light()
        self.wait_solved(1)
        az, alt = self.g["MotorControls"]
        self.assertEqual(az.tunes, [])        # Nothing moves while the next frame may be exposing...
        self.light()                          # ...only in the gap after it.
        self.assertEqual(len(az.tunes), 1)
        self.assertAlmostEqual(az.tunes[0] / SPD, -0.15 * 0.8, places=3)
        self.assertAlmostEqual(alt.tunes[0] / SPD, 0.1 * 0.8, places=3)
        time.sleep(0.15)
        self.light()                          # Solves again: now only 20% left.
        self.wait_solved(2)
        st = self.service.status()["guiding"]
        self.assertTrue(st["active"])
        self.assertEqual(st["corrections"], 1)
        self.assertLess(st["last"]["sep_deg"], 0.04)
        hooks.tracking_stopped()
        self.assertTrue(self.g["Parameters"].UseTracking)  # Put back.
        log = Path(self.g["FolderHandler"].GetPath("session")) / "guide_log.csv"
        self.assertTrue(log.exists())
        self.assertIn("Tune made", log.read_text())

    def test_moves_are_planned_a_short_way_ahead_while_guiding(self):
        p = self.g["Parameters"]
        hooks.tracking_started()
        self.assertEqual((p.TrajectoryWindow, p.UseDynamicTrajectoryPeriods), (DEFAULTS["plan_ahead_s"], False))
        hooks.tracking_stopped()
        self.assertEqual((p.TrajectoryWindow, p.UseDynamicTrajectoryPeriods), (1200, True))

    def test_off_means_nothing_happens(self):
        self.service.set_guiding(False)
        hooks.tracking_started()
        self.assertTrue(self.g["Parameters"].UseTracking)
        self.light()
        time.sleep(0.1)
        self.assertEqual(self.service.guider.solves, 0)

    def test_switched_on_during_an_observation(self):
        self.service.set_guiding(False)
        hooks.tracking_started()
        self.service.set_guiding(True)
        self.assertTrue(self.service.guider.active)
        self.service.set_guiding(False)
        self.assertFalse(self.service.guider.active)
        self.assertTrue(self.g["Parameters"].UseTracking)


class RateTest(unittest.TestCase):
    """Drift-rate correction: fit the drift from the solves and add it to the trajectory's angles."""

    def make(self):
        from datetime import datetime, timezone
        from platesolve.guiding import Guider

        class A:
            pass
        g = Guider(A(), get_cfg=lambda: {}, make_solver=None, workdir=Path(tempfile.gettempdir()), log=lambda *a, **k: None)
        g.active = True
        return g, datetime, timezone

    def test_steady_drift_is_measured(self):
        g, datetime, timezone = self.make()
        cfg = dict(DEFAULTS)
        t0 = datetime(2026, 12, 19, 3, 0, tzinfo=timezone.utc).timestamp()
        # The camera falls behind 0.8 deg/h in altitude; Tunes put back what was measured each time.
        for i in range(8):
            t = t0 + 60 * i
            raw_alt = 0.8 / 3600 * (t - t0)
            need = raw_alt - g.frame_totals[1] - g.offset_at(t)[1]
            g._update_rate(datetime.fromtimestamp(t, timezone.utc), 0.0, need, 40.0, cfg)
            g.frame_totals = (0.0, g.frame_totals[1] + need)  # As if the whole error was Tuned out.
        self.assertAlmostEqual(g.rate[1] * 3600, 0.8, delta=0.08)
        self.assertAlmostEqual(g.rate[0], 0.0, places=6)

    def test_offset_is_continuous_and_capped(self):
        g, datetime, timezone = self.make()
        import time as _t
        g.rate, g.rate_t0, g.rate_base = (0.0, 1e-4), _t.time() - 100, (0.0, 0.0)
        before = g.offset_at(_t.time())[1]
        cfg = dict(DEFAULTS)
        g.history = [(_t.time() - 600 + 60 * i, 0.0, 3e-4 * 60 * i) for i in range(8)]
        g._update_rate(datetime.now(timezone.utc), 0.0, 0.0, 40.0, cfg)
        after = g.offset_at(_t.time())[1]
        self.assertAlmostEqual(before, after, places=3)        # No jump when the rate changes.
        self.assertLessEqual(abs(g.rate[1]) * 3600, cfg["rate_max_deg_per_h"] + 1e-9)

    def test_target_wrapper_adds_the_offset(self):
        g, datetime, timezone = self.make()
        import time as _t
        g.rate, g.rate_t0, g.rate_base = (0.0, 0.0), _t.time(), (0.02, -0.03)

        class T:
            def IsFixedPoint(self):
                return False

            def AzAltDegrees(self, time=None, updatespeed=False):
                return 120.0, 40.0
        az, alt = g.rate_target(T()).AzAltDegrees()
        self.assertAlmostEqual(az, 120.02, places=6)
        self.assertAlmostEqual(alt, 39.97, places=6)
        g.active = False
        self.assertEqual(g.rate_target(T()).AzAltDegrees(), (120.0, 40.0))


    def test_new_speed_starts_after_the_moves_already_sent(self):
        """21 and 23 Dec: a new speed was counted at once but reached the motors 20 minutes later, with a jump."""
        g, datetime, timezone = self.make()
        now = time.time()
        g.rate, g.rate_t0, g.rate_base = (1e-4, 0.0), now - 600, (0.0, 0.0)
        ends = now + 150
        sent = [g.planned_offset(now + s)[0] for s in (0, 60, 120, 150)]     # Moves sent to the motors.
        g.history = [(now - 600 + 60 * i, -3e-4 * 60 * i, 0.0) for i in range(8)]
        g._update_rate(datetime.fromtimestamp(now, timezone.utc), 0.0, 0.0, 40.0, dict(DEFAULTS))
        self.assertNotAlmostEqual(g.rate[0], 1e-4)
        self.assertEqual(g.rate_t0, ends)
        for s, was in zip((0, 60, 120, 150), sent):
            self.assertAlmostEqual(g.offset_at(now + s)[0], was, places=9)   # Still what the motors were told...
        self.assertAlmostEqual(g.offset_at(ends + 0.01)[0], sent[-1], places=4)     # ...no step where they join...
        self.assertAlmostEqual(g.offset_at(ends + 100)[0], sent[-1] + 100 * g.rate[0], places=6)   # ...then the new one.

    def test_guiding_switched_on_late_waits_for_the_moves_already_sent(self):
        g, datetime, timezone = self.make()
        g.active = False
        g.get_cfg = lambda: {"pilomar": {"guiding": {"enabled": True}}}
        ends = time.time() + 1100
        a = g.adapter
        a.current_target = lambda: {"name": "x", "ra_deg": 10.0, "dec_deg": 40.0}
        a.session_folder = lambda: None
        a.set_pilomar_drift_tracking = lambda on: True
        a.set_plan_ahead = lambda s, d: (1200, True)
        a.planned_until = lambda: ends
        g.start(new_run=False)
        self.assertEqual(g.planned_to, ends)


class JumpTest(RateTest):
    """19 Dec: a sudden 0.36 deg altitude jump, and Tunes that came up short, must not be read as drift."""

    def run_night(self, g, cfg, jump_at=None, jump=0.0, short_at=None, landed=1.0, n=14, frames=()):
        from datetime import datetime, timezone
        t0 = datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc).timestamp()
        actual = 0.0      # How far the camera has really been moved by Tunes (altitude).
        for i in range(n):
            t = t0 + 60 * i
            sky = 0.8 / 3600 * (t - t0)            # Real drift: 0.8 deg/h.
            if jump_at is not None and i >= jump_at:
                sky += jump                        # The drive slipped once.
            if i == jump_at:
                g.frames_for_solve = list(frames)   # Saved since the solve before the jump.
            need = sky - actual - g.offset_at(t)[1]
            g._update_rate(datetime.fromtimestamp(t, timezone.utc), 0.0, need, 40.0, cfg)
            g.prev_totals = g.frame_totals
            d = need * 0.8 if abs(need) > 0.002 else 0.0
            if d:
                actual += d * (landed if i == short_at else 1.0)
                g.frame_totals = (0.0, g.frame_totals[1] + d)
        return g

    def test_jump_is_a_step_not_drift(self):
        g, _, _ = self.make()
        with tempfile.TemporaryDirectory() as d:
            g.csv_path = Path(d) / "guide_log.csv"
            self.run_night(g, dict(DEFAULTS), jump_at=8, jump=-0.36,
                           frames=["light_20261220043211_00.jpg", "light_20261220043306_00.jpg"])
            self.assertEqual(g.jumps, 1)
            self.assertAlmostEqual(g.rate[1] * 3600, 0.8, delta=0.2)   # Still the real drift, not the jump.
            listed = (Path(d) / "suspect_frames.txt").read_text()
            self.assertIn("light_20261220043306_00.jpg", listed)

    def test_short_tune_is_reported(self):
        g, _, _ = self.make()
        notes = []
        orig = g._update_rate

        def spy(*a, **k):
            r = orig(*a, **k)
            notes.append((r, g.landed[1]))
            return r
        g._update_rate = spy
        # A big error to Tune away early on (as at the start of a run), and that Tune lands only 30%.
        g.history = []
        cfg = dict(DEFAULTS)
        from datetime import datetime, timezone
        t0 = datetime(2026, 12, 20, 4, 0, tzinfo=timezone.utc).timestamp()
        g._update_rate(datetime.fromtimestamp(t0, timezone.utc), 0.0, 0.3, 40.0, cfg)
        g.prev_totals, g.frame_totals = g.frame_totals, (0.0, 0.24)       # Tune +0.24 deg asked...
        need = 0.3 - 0.24 * 0.3                                          # ...0.072 deg happened.
        g._update_rate(datetime.fromtimestamp(t0 + 60, timezone.utc), 0.0, need, 40.0, cfg)
        note, landed = notes[-1]
        self.assertAlmostEqual(landed, 30.0, delta=3)
        self.assertIn("came up short", note)

    def test_good_night_has_no_jumps(self):
        g, _, _ = self.make()
        self.run_night(g, dict(DEFAULTS))
        self.assertEqual(g.jumps, 0)
        self.assertAlmostEqual(g.rate[1] * 3600, 0.8, delta=0.1)

if __name__ == "__main__":
    unittest.main()
