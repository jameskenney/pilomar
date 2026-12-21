"""Faults found in the 21 Dec 2026 code review: each test failed before its fix."""

import json
import sys
import tempfile
import time
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve import guiding, pilomar_adapter as hooks  # noqa: E402
from platesolve.engine.mount import Correction  # noqa: E402
from platesolve.guiding import DEFAULTS  # noqa: E402
from platesolve.pilomar_adapter import PilomarAdapter, PilomarMount  # noqa: E402
from platesolve.service import PlateSolveService  # noqa: E402
from platesolve.tests.fake_pilomar_globals import make_globals  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.g = make_globals(self.root)
        self.flag = Path(self.g["ObservationRunningFile"])

    def make(self):
        self.adapter = PilomarAdapter(self.g)
        self.service = PlateSolveService(self.adapter)
        return self.service


class DriftTest(Base):
    """Simulated azimuth drift with perfect solves; deg/h."""

    T0 = 1.8e9

    def drive(self, sky, interval=60.0, minutes=90, solved=lambda m: True):
        """sky(minute) -> how far the view would have drifted by then. Returns [(minute, learned rate, offset)]."""
        guider = self.make().guider
        guider.active = True
        clock, out = [self.T0], []
        with mock.patch.object(guiding.time, "time", lambda: clock[0]):
            for i in range(int(minutes * 60 / interval)):
                t = clock[0] = self.T0 + interval * i
                if solved(interval * i / 60):
                    need = sky(interval * i / 60) - guider.offset_at(t)[0]
                    guider._update_rate(datetime.fromtimestamp(t, timezone.utc), need, 0.0, 40.0, dict(DEFAULTS))
                out.append((interval * i / 60, guider.rate[0] * 3600, guider.offset_at(t)[0]))
        return guider, out

    def test_fast_drift_is_learned_and_isnt_a_jump(self):
        for interval in (60, 90, 120):
            g, out = self.drive(lambda m: -3.9 * m / 60, interval)
            self.assertEqual(g.jumps, 0, interval)
            self.assertAlmostEqual(out[-1][1], -3.9, delta=0.05)   # Still going after 3 degrees in total.
            self.assertLess(out[-1][2], -5.0)

    def test_drift_that_changes_speed_is_learned_again(self):
        g, out = self.drive(lambda m: 0.0 if m < 20 else -3.9 * (m - 20) / 60, interval=90)
        self.assertAlmostEqual(out[-1][1], -3.9, delta=0.1)
        self.assertLessEqual(g.jumps, 2)

    def test_real_jumps_still_count(self):
        g, out = self.drive(lambda m: -1.0 * m / 60 + (0.3 if m >= 20 else 0) + (0.3 if m >= 21 else 0))
        self.assertEqual(g.jumps, 2)
        self.assertAlmostEqual(out[-1][1], -1.0, delta=0.05)

    def test_a_jump_before_the_first_fit_counts(self):
        g, _ = self.drive(lambda m: 0.3 if m >= 2 else 0.0)
        self.assertEqual(g.jumps, 1)

    def test_no_solves_for_long_stops_at_three_degrees(self):
        _, out = self.drive(lambda m: -3.9 * m / 60, minutes=120, solved=lambda m: m < 30)
        last_solve = next(o for m, _, o in out if m == 29)
        self.assertAlmostEqual(out[-1][2], last_solve - 3.0, delta=0.01)

    def test_switching_off_and_on_mid_run_never_moves_the_view(self):
        g, _ = self.drive(lambda m: -3.9 * m / 60, minutes=30)

        class Sky:
            def IsFixedPoint(self):
                return False

            def AzAltDegrees(self, time=None, updatespeed=False):
                return 100.0, 40.0

        def az():
            return g.rate_target(Sky()).AzAltDegrees()[0]
        with mock.patch.object(guiding, "datetime", wraps=datetime) as dt:
            dt.now.return_value = datetime.fromtimestamp(self.T0 + 1800, timezone.utc)
            before = az()
            self.assertLess(before, 98.5)
            g.finish(coast=True)
            self.assertAlmostEqual(az(), before)
            self.service.cfg["pilomar"]["guiding"]["enabled"] = True
            g.start(new_run=False)
            self.assertTrue(g.active)
            self.assertAlmostEqual(az(), before)
            g.finish()                       # The observation ends: nothing is carried into the next one.
            self.assertEqual(az(), 100.0)
            g.start()
            self.assertEqual(az(), 100.0)

    def test_failed_solve_keeps_its_frames_and_tune(self):
        g = self.make().guider
        g.active, g.target, g.csv_path = True, ("t", 1.0, 1.0), self.root / "guide_log.csv"
        g._solve = lambda *a: None

        def frame(name):
            p = self.root / name
            p.write_bytes(b"x")
            self.adapter.last_light = lambda: (str(p), datetime.now(timezone.utc))
            g.busy, g.next_solve = False, 0
            g.frame_done()

        def solved(minute, need):
            return g._update_rate(datetime.fromtimestamp(self.T0 + 60 * minute, timezone.utc), need, 0.0, 40.0,
                                  dict(DEFAULTS))
        frame("f1.jpg")
        solved(0, 0.5)
        g.total_az = 0.5
        frame("f2.jpg")            # Cloud: this one never solves.
        frame("f3.jpg")
        note = solved(2, 0.5)      # The Tune did nothing.
        self.assertIn("came up short", note)
        self.assertAlmostEqual(g.landed[0], 0.0, delta=1)
        listed = (self.root / "suspect_frames.txt").read_text()
        self.assertIn("f2.jpg", listed)
        self.assertIn("f3.jpg", listed)
        self.assertNotIn("f1.jpg", listed)

    def test_solve_from_an_earlier_run_is_dropped(self):
        g = self.make().guider
        g.active, g.target, g.run = True, ("t", 1.0, 1.0), 2
        g.busy = True
        img = self.root / "old.jpg"
        img.write_bytes(b"x")
        g._measure = mock.Mock(side_effect=guiding._OldRun)
        g._solve(img, "old.jpg", datetime.now(timezone.utc), 1)
        self.assertEqual((g.failed, g.busy), (0, True))


class TuneTest(Base):
    def test_one_lost_confirmation_doesnt_hold_up_the_next_tune(self):
        self.make()
        m = self.g["MotorControls"][0]
        m.never_ack = True
        self.assertFalse(self.adapter.tune_steps(10, 0, timeout_s=0.3))
        m.never_ack = False
        self.assertTrue(self.adapter.tune_steps(10, 0, timeout_s=3))

    def test_unconfirmed_tune_isnt_called_stopped_by_user(self):
        s = self.make()
        self.g["MotorControls"][0].never_ack = True
        mount = PilomarMount(s.cfg["mount"], self.adapter, None, 0.3)
        with self.assertRaisesRegex(RuntimeError, "didn't confirm the Tune"):
            mount.apply(Correction(0.01, 0.0, 10, 0))


class FlagTest(Base):
    def test_flag_left_by_a_crash_isnt_an_observation(self):
        self.flag.write_text("left behind")
        s = self.make()
        self.assertFalse(self.adapter.observation_running())
        self.assertIn("told to stop", s.stop())
        self.assertEqual(self.g["ObsSession"].stops, 1)
        self.assertTrue(self.flag.exists())          # Pi-lomar's own warning about it still works.
        time.sleep(0.02)
        self.flag.write_text("a new one")            # As FlagObservationStart() does.
        self.assertTrue(self.adapter.observation_running())
        self.flag.unlink()
        self.assertFalse(self.adapter.observation_running())

    def test_postcall_runs_when_the_option_fails(self):
        self.make()
        done = []

        def boom():
            raise ValueError("x")
        self.g["MainMenuOptions"] = {"BeginObservation": {"call": boom, "postcall": lambda: done.append("tidy")},
                                     "GotoTarget": {"call": boom, "postcall": lambda: done.append("centre")}}
        for key in ("BeginObservation", "GotoTarget"):
            with self.assertRaises(ValueError):
                self.adapter.run_menu_option(key)
        self.assertEqual(done, ["tidy"])


class StopTest(Base):
    def test_stop_twice_leaves_nothing_for_the_next_observation(self):
        s = self.make()
        self.flag.write_text("running")
        s.stop()
        s.stop()
        self.assertEqual(list(self.adapter.remote_keys), ["x"])
        with mock.patch.object(hooks, "_service", s):
            self.assertEqual(hooks.remote_keypress(""), "x")
            s.stop()                                  # Pressed again while it's ending.
            hooks.tracking_stopped()
            self.assertEqual(hooks.remote_keypress(""), "")

    def test_stop_answers_the_question_at_the_terminal(self):
        s = self.make()
        asked = []
        with mock.patch("builtins.input", lambda p="": asked.append(p) or "typed"):
            s.remote.install({})
            self.flag.write_text("running")           # Started at the terminal: no web job.
            s.stop()
            self.assertEqual(input("Something else? "), "typed")
            self.assertEqual(input("Do you want to stop this observation? [y/N]"), "y")
            self.assertEqual(input("Do you want to stop this observation? [y/N]"), "typed")   # Only once.
        self.assertEqual(len(asked), 2)

    def test_stop_during_a_goto_says_the_move_finishes_first(self):
        s = self.make()
        s.jobs.start("GOTO", lambda job: job.cancel_requested.wait(5))
        self.assertIn("motor power", s.stop())
        s.jobs.wait(5)


class OtherTest(Base):
    def test_half_written_files_dont_break_anything(self):
        s = self.make()
        d = Path(s.cfg["data_dir"])
        d.mkdir(parents=True, exist_ok=True)
        (d / "pointing_state.json").write_text('{"tune_az": 0.')
        (d / "pointing_model.json").write_text("")
        s.status()
        self.assertTrue((d / "pointing_state.json.damaged").exists())
        model, state = s._model()
        self.assertIsNone(model)
        state.add(0.5, 0.0)
        self.assertEqual(json.loads((d / "pointing_state.json").read_text())["tune_az"], 0.5)
        self.assertEqual(list(d.glob("*.tmp")), [])

    def test_guiding_can_be_switched_while_something_runs(self):
        s = self.make()
        s.cfg["web"].update(host="127.0.0.1", port=0)
        s.start_web()
        self.addCleanup(s.stop_web)
        s.jobs.start("Observation", lambda job: job.cancel_requested.wait(5))
        port = s.web.httpd.server_address[1]
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/guiding", data=b'{"on": true}',
                                     headers={"X-Pilomar": "1", "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 200)
        self.assertTrue(s.guider.enabled())
        s.jobs.cancel()
        s.jobs.wait(5)

    def test_exit_inside_a_job_ends_it(self):
        s = self.make()

        def gives_up(job):
            raise SystemExit
        s.jobs.start("X", gives_up)
        self.assertTrue(s.jobs.wait(3))
        self.assertEqual(s.jobs.current.state, "failed")


if __name__ == "__main__":
    unittest.main()
