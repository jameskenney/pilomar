import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve import pilomar_adapter as hooks  # noqa: E402
from platesolve.jobs import Cancelled, Gate, JobRunner  # noqa: E402
from platesolve.pilomar_adapter import PilomarAdapter  # noqa: E402
from platesolve.service import NeedsConfirmation, PlateSolveService  # noqa: E402
from platesolve.tests.fake_pilomar_globals import FakeSolver, make_globals  # noqa: E402

POLARIS = "37.95 89.264"   # Always about 35° up from Oklahoma, far from the Sun.


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.g = make_globals(self.root)
        cfgdir = self.root / "data" / "platesolve"
        cfgdir.mkdir(parents=True)
        (cfgdir / "config.json").write_text(json.dumps({"centering": {"settle_s": 0}}))
        self.adapter = PilomarAdapter(self.g)
        self.service = PlateSolveService(self.adapter)
        cam = self.g["CameraInUse"]
        self.service.make_solver = lambda cfg, workdir: FakeSolver(cam)

    def tearDown(self):
        self.tmp.cleanup()


class AdapterTest(Base):
    def test_radec_definition_is_accepted_by_pilomar(self):
        for ra, dec in [(10.6847, 41.2690), (83.8221, -5.3911), (359.99999, -0.5), (0.0, 0.0),
                        (201.365, -43.019), (37.95, 89.264)]:
            line = PilomarAdapter.radec_definition(ra, dec, "M 31/test")
            t = self.g["RadecObject"](prechosen=line)
            self.assertAlmostEqual(t.dec, dec, places=3, msg=line)
            d_ra = (t.ra - ra + 180) % 360 - 180
            self.assertAlmostEqual(d_ra, 0, places=2, msg=line)
            self.assertEqual(line.split()[8], "m_31_test")

    def test_camera_command_uses_our_exposure_and_gain(self):
        cmd = self.adapter.camera_command(2.5, 8)
        self.assertIn("--shutter 2500000", cmd)
        self.assertIn("--analoggain 8", cmd)
        self.g["Parameters"]._CameraTrackingCommand = "rpicam-still --analoggain 16.0 --shutter {&shutter}"
        self.assertIn("--analoggain 4", self.adapter.camera_command(1, 4))
        self.assertNotIn("16.0", self.adapter.camera_command(1, 4))

    def test_tune_waits_for_acknowledgement_and_keeps_logical_position(self):
        before = self.adapter.position()
        self.assertTrue(self.adapter.tune_steps(1067, -534, timeout_s=5))
        self.assertEqual(self.adapter.position(), before)
        self.assertAlmostEqual(self.g["_sky"].tune_az, 1.0, places=2)
        self.assertAlmostEqual(self.g["_sky"].tune_alt, -0.5, places=2)
        self.assertGreaterEqual(type(self.g["DriftTracker"]).resets, 1)

    def test_tune_not_acknowledged_returns_false(self):
        self.g["MotorControls"][0].never_ack = True
        self.assertFalse(self.adapter.tune_steps(100, 0, timeout_s=0.5))

    def test_unconfigured_motor_is_reported_not_waited_for(self):
        self.g["MotorControls"][0].MotorConfigured = False
        with self.assertRaisesRegex(RuntimeError, "isn't ready"):
            self.adapter.tune_steps(100, 0, timeout_s=5)
        self.assertEqual(self.g["MotorControls"][0].tunes, [])

    def test_no_moves_when_pilomar_needs_restart(self):
        self.g["Parameters"].RequireRestart = True
        with self.assertRaises(RuntimeError):
            self.adapter.tune_steps(10, 0)
        with self.assertRaises(RuntimeError):
            self.adapter.goto_current()

    def test_set_home_location_uses_pilomar_format(self):
        lat, lon = self.adapter.set_home_location(35.4581, -97.3903, "GPS test")
        p = self.g["Parameters"]
        self.assertEqual((p.HomeLat, p.HomeLon), ("35.4581 N", "97.3903 W"))
        self.assertEqual(p.evaluated, 1)
        self.assertIn("GPS test", p.LocationList)
        self.assertEqual(self.g["ObsSession"].Target.home_set, 1)

    def test_missing_pilomar_piece_gives_clear_error(self):
        del self.g["GoToTarget"]
        with self.assertRaisesRegex(RuntimeError, "GoToTarget"):
            self.adapter.goto_current()


class ServiceTest(Base):
    def test_select_asks_before_leaving_a_session_with_pictures(self):
        self.g["_images"] = "light=12"
        with self.assertRaises(NeedsConfirmation):
            self.service.select("m31")
        self.assertEqual(self.g["_folders"], [])
        self.service.select("m31", session_complete=True)
        self.assertEqual(self.g["_folders"], ["m31"])
        self.assertEqual(self.g["ObsSession"].Target.Name, "m31")

    def test_sun_cannot_be_selected(self):
        with self.assertRaisesRegex(RuntimeError, "Sun"):
            self.service.select("sun")

    def test_goto_and_centre_removes_the_mount_error(self):
        res = self.service.goto(name=POLARIS, centre=True)
        self.assertTrue(res["centre"]["success"], res)
        self.assertLess(res["centre"]["final_error_deg"], 0.1)
        sky = self.g["_sky"]
        # The Tune moves cancelled the fixed error...
        self.assertAlmostEqual(sky.tune_az, -sky.err_az, delta=0.15)
        self.assertAlmostEqual(sky.tune_alt, -sky.err_alt, delta=0.1)
        # ...without touching Pi-lomar's logical position.
        t = self.g["ObsSession"].Target
        az, alt = t.AzAltDegrees()
        self.assertAlmostEqual(self.adapter.position()[1], alt, delta=0.2)
        self.assertIsNotNone(self.service.last_solution)

    def test_centre_on_its_own_does_a_fresh_goto_first(self):
        # Pi-lomar doesn't track at its menu, so its position goes stale; centring must not trust it.
        self.service.goto(name=POLARIS, centre=False)
        calls = []
        real = self.adapter.goto_current
        self.adapter.goto_current = lambda: calls.append(1) or real()
        res = self.service.centre()
        self.assertEqual(len(calls), 1)
        self.assertTrue(res["success"], res)
        # During an observation Pi-lomar is tracking, so no GOTO.
        Path(self.g["ObservationRunningFile"]).write_text("running")
        try:
            self.service.centre()
        except RuntimeError:
            pass
        self.assertEqual(len(calls), 1)

    def test_tune_record_is_reanchored_after_centring(self):
        from platesolve.engine.model import PointingModel, PointingState
        d = Path(self.service.cfg["data_dir"])
        d.mkdir(parents=True, exist_ok=True)
        model = PointingModel(params={"IA": 0.4, "IE": 0.3})
        state = PointingState(d / "pointing_state.json")
        state.tune_az, state.tune_alt = -0.9, 0.7     # Drifted after slack losses.
        self.service._reanchor_ledger(model, state)
        az, alt = self.adapter.position()
        need_az, need_alt = model.mount_for_actual(az, alt)
        now_az, now_alt = state.mount_position(az, alt)
        self.assertAlmostEqual(((need_az - now_az + 180) % 360) - 180, 0.0, places=6)
        self.assertAlmostEqual(need_alt - now_alt, 0.0, places=6)
        self.assertEqual(json.loads((d / "pointing_state.json").read_text())["tune_az"], state.tune_az)

    def test_long_goto_is_followed_by_a_short_one(self):
        calls = []
        real = self.adapter.goto_current

        def slow_goto():
            calls.append(1)
            time.sleep(0.05)
            return real()
        self.adapter.goto_current = slow_goto
        self.service.cfg["pilomar"]["regoto_after_s"] = 0.01
        self.service.goto(name=POLARIS, centre=False)
        self.assertEqual(len(calls), 2)
        calls.clear()
        self.service.cfg["pilomar"]["regoto_after_s"] = 60
        self.service.goto(centre=False)
        self.assertEqual(len(calls), 1)

    def test_final_approach_ends_pressed_forward_and_learns_the_slack(self):
        # The fake mount has no slack, so coming back by approach + 0.5 setting overshoots by 0.5:
        # the check picture should measure that and halve the setting towards 0.
        from platesolve.engine.model import PointingState
        d = Path(self.service.cfg["data_dir"])
        d.mkdir(parents=True, exist_ok=True)
        # Centre first with no slack setting: the fake mount has none, and a 0.5 setting during the GOTO's own
        # centring can make it overshoot back and forth at some times of day (it failed this way at 06:40 CST).
        (d / "backlash.json").write_text(json.dumps({"az_deg": 0.0, "alt_deg": 0.0}))
        self.service.goto(name=POLARIS, centre=True)
        # Now the slack setting this test is about.
        (d / "backlash.json").write_text(json.dumps({"az_deg": 0.5, "alt_deg": 0.0}))
        target = self.service.current_engine_target()
        site, source, solver, mount, log = self.service._parts()
        # Which way Polaris moves depends on the time of day (near its elongations azimuth barely changes),
        # so fix the tracking direction for this test.
        self.service._tracking_dirs = lambda target, site: (1, 0)
        t_az, t_alt = self.service._tracking_dirs(target, site)
        state = PointingState(d / "pointing_state.json")
        state.set_dirs(-t_az, None)                 # Last azimuth move went against the sky's motion.
        az_m = self.g["MotorControls"][0]
        n = len(az_m.tunes)
        self.service._final_approach(target, mount, state, site, source, solver, {"d_az_deg": 0.0}, None)
        moves = az_m.tunes[n:]
        self.assertEqual(moves[0], -t_az * 1067)    # Back off 1 degree (same direction as before)...
        self.assertEqual(moves[1], t_az * 1600)     # ...then forward by 1 + 0.5.
        self.assertEqual(state.dir_az, t_az)
        saved = json.loads((d / "backlash.json").read_text())
        self.assertAlmostEqual(saved["az_deg"], 0.25, delta=0.05)
        # Already pressed the right way: nothing happens.
        n = len(az_m.tunes)
        self.service._final_approach(target, mount, state, site, source, solver, None, None)
        self.assertEqual(len(az_m.tunes), n)

    def test_capture_and_solve_reports_the_error(self):
        self.service.goto(name=POLARIS, centre=False)
        out = self.service.capture_and_solve(annotate=False)
        err = out["error"]
        self.assertAlmostEqual(err["separation_deg"], 0.6, delta=0.35)
        saved = Path(self.service.cfg["data_dir"]) / "solutions"
        self.assertTrue(any(saved.iterdir()))

    def test_solve_last_finds_the_newest_picture(self):
        self.service.goto(name=POLARIS, centre=False)
        self.adapter.capture(1.0, 8.0)
        newest = self.service.newest_picture()
        self.assertIsNotNone(newest)
        out = self.service.solve_last(annotate=False)
        self.assertEqual(out["image"], str(newest))

    def test_nudge_is_limited(self):
        with self.assertRaises(RuntimeError):
            self.service.nudge(d_az_deg=20)
        r = self.service.nudge(d_az_deg=1.0)
        self.assertEqual(r["az_steps"], 1067)

    def test_stop_during_observation_presses_x(self):
        Path(self.g["ObservationRunningFile"]).write_text("running")
        msg = self.service.stop()
        self.assertIn("observation", msg.lower())
        hooks._service = self.service
        try:
            self.assertEqual(hooks.remote_keypress(""), "x")
            self.assertEqual(hooks.remote_keypress(""), "")
            self.assertEqual(hooks.remote_keypress("t"), "t")  # Real keys always win.
        finally:
            hooks._service = None

    def test_status_has_the_essentials(self):
        st = self.service.status()
        for key in ("az_deg", "alt_deg", "target", "busy", "camera_enabled", "sun", "moon"):
            self.assertIn(key, st)
        json.dumps(st, default=str)

    def test_auto_centre_setting_is_saved(self):
        self.service.set_auto_centre(True)
        saved = json.loads(Path(self.service.cfg["_config_file"]).read_text())
        self.assertTrue(saved["pilomar"]["auto_centre_after_goto"])
        self.assertEqual(saved["centering"]["settle_s"], 0)  # Other settings kept.


class HookTest(Base):
    def test_install_adds_menu_last_and_attach_shares_the_telescope(self):
        made = {}

        class FakeMenu:
            def __init__(self, options, title, titlefg=None, titlebg=None):
                made["options"], made["title"] = options, title
                self.PreCall = self.PostCall = None
        self.g["proceduremenu"] = FakeMenu
        self.g["MainMenuOptions"] = {"SelectTarget": {"label": "Select target", "call": None},
                                     "GotoTarget": {"label": "GOTO target", "call": None},
                                     "DevMenu": {"label": "Development tools", "call": None}}
        hooks.install(self.g)
        try:
            keys = list(self.g["MainMenuOptions"])
            self.assertEqual(keys[-1], "PlateSolveMenu")
            self.assertEqual(keys[:-1], ["SelectTarget", "GotoTarget", "DevMenu"])
            self.assertEqual(made["title"], "Plate solve tools")
            self.assertIn("postcall", self.g["MainMenuOptions"]["GotoTarget"])
            main = FakeMenu({}, "Pilomar main menu")
            hooks.attach(main)
            main.PreCall()
            self.assertEqual(hooks._service.gate.owner, "terminal")
            main.PostCall()
            self.assertIsNone(hooks._service.gate.owner)
        finally:
            hooks._service = None

    def test_install_never_stops_pilomar_starting(self):
        bad = {"MainMenuOptions": {}}  # Almost nothing there.
        hooks.install(bad)             # Must not raise.
        self.assertIsNone(hooks._service)


class GateAndJobsTest(unittest.TestCase):
    def test_one_job_at_a_time_and_terminal_waits(self):
        gate = Gate()
        runner = JobRunner(gate)
        started, release = threading.Event(), threading.Event()

        def slow(job):
            started.set()
            print("working")
            release.wait(5)
            return 42
        job = runner.start("slow", slow)
        self.assertTrue(started.wait(2))
        with self.assertRaisesRegex(RuntimeError, "Busy"):
            runner.start("second", slow)
        self.assertFalse(gate.try_acquire("terminal"))
        waited = []
        t = threading.Thread(target=lambda: (gate.acquire("terminal", waiting=waited.append, poll_s=0.05),
                                             gate.release()))
        t.start()
        time.sleep(0.2)
        release.set()
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertTrue(waited)
        self.assertTrue(runner.wait(2))
        self.assertEqual(job.state, "done")
        self.assertEqual(job.result, 42)
        self.assertTrue(any("working" in line for line in job.log))

    def test_terminal_busy_blocks_web_jobs(self):
        gate = Gate()
        runner = JobRunner(gate)
        gate.acquire("terminal")
        try:
            with self.assertRaisesRegex(RuntimeError, "terminal"):
                runner.start("x", lambda job: None)
        finally:
            gate.release()

    def test_cancel(self):
        from platesolve.jobs import cancellable_sleep
        runner = JobRunner(Gate())
        job = runner.start("sleepy", lambda job: cancellable_sleep(job)(30))
        time.sleep(0.1)
        self.assertTrue(runner.cancel())
        self.assertTrue(runner.wait(3))
        self.assertEqual(job.state, "cancelled")

    def test_job_output_is_routed_and_terminal_untouched(self):
        import io
        import sys as _sys
        from platesolve import jobs as jobs_mod

        class Tty(io.StringIO):
            def isatty(self): return True
            def fileno(self): return 1
        real = Tty()
        router = jobs_mod._ThreadRouter(real)
        self.assertTrue(router.isatty())
        self.assertEqual(router.fileno(), 1)
        old = _sys.stdout
        _sys.stdout = router
        try:
            runner = JobRunner(Gate())
            job = runner.start("colours", lambda job: print("\x1b[33mGoToTarget: Done.\x1b[0m"))
            runner.wait(3)
            print("terminal text")
        finally:
            _sys.stdout = old
        self.assertIn("GoToTarget: Done.", job.log[-1])
        self.assertNotIn("\x1b", job.log[-1])
        self.assertIn("terminal text", real.getvalue())
        self.assertNotIn("GoToTarget", real.getvalue())

    def test_failure_is_reported_not_raised(self):
        runner = JobRunner(Gate())

        def boom(job):
            raise RuntimeError("plate solve failed: clouds")
        job = runner.start("boom", boom)
        runner.wait(3)
        self.assertEqual(job.state, "failed")
        self.assertIn("clouds", job.message)

    def test_release_by_another_thread_is_ignored(self):
        gate = Gate()
        gate.acquire("terminal")
        t = threading.Thread(target=gate.release)
        t.start()
        t.join()
        self.assertEqual(gate.owner, "terminal")
        gate.release()
        self.assertIsNone(gate.owner)


if __name__ == "__main__":
    unittest.main()
