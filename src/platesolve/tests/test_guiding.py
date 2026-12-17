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


if __name__ == "__main__":
    unittest.main()
