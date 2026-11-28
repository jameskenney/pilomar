import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from platesolve.engine.config import DEFAULTS, _merge
from platesolve.engine.mount import Correction, TmuxMount

HERE = Path(__file__).parent
SESSION = "pps_test_pilomar"


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class TestTmuxMount(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "fake.log"
        subprocess.run(["tmux", "kill-session", "-t", SESSION], capture_output=True)
        subprocess.run(["tmux", "new", "-d", "-s", SESSION, "-x", "160", "-y", "50",
                        f"python3 {HERE / 'fake_pilomar.py'} {self.log} 1.0"], check=True)
        time.sleep(0.8)

    def tearDown(self):
        subprocess.run(["tmux", "kill-session", "-t", SESSION], capture_output=True)
        self.tmp.cleanup()

    def mount(self, **tmux):
        cfg = _merge(DEFAULTS, {"mount": {"tmux": {"session": SESSION, "poll_s": 0.1,
                                                   "settle_s": 0.1, **tmux}}})
        return TmuxMount(cfg["mount"])

    def moves(self):
        return [ln for ln in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_verified_mode_survives_slow_moves(self):
        m = self.mount()
        m.apply(Correction(1, -1, 1500, -1500))   # each move takes 1.5 s in the fake
        m.apply(Correction(0, 0.5, 0, 533))
        self.assertEqual(self.moves(), ["TUNE Azimuth 1500", "TUNE Altitude -1500", "TUNE Altitude 533"])
        self.assertEqual(m._state()[0], "main")

    def test_recovers_when_left_in_motor_tools_or_tune(self):
        m = self.mount()
        subprocess.run(["tmux", "send-keys", "-t", SESSION, "21", "Enter"], check=True)
        time.sleep(0.5)
        subprocess.run(["tmux", "send-keys", "-t", SESSION, "4", "Enter"], check=True)
        time.sleep(0.5)
        self.assertEqual(m._state()[0], "tune_prompt")
        m.apply(Correction(0, 1, 0, 200))
        self.assertEqual(self.moves(), ["TUNE Altitude 200"])   # no stray azimuth move
        self.assertEqual(m._state()[0], "main")
        self.assertNotIn("EXIT", self.moves())

    def test_blind_mode_loses_keys_like_real_hardware(self):
        m = self.mount(mode="blind", key_delay_s=0.2)
        m.apply(Correction(0, 1, 0, 1500))
        time.sleep(2.5)
        self.assertEqual(self.moves(), ["TUNE Azimuth 0", "TUNE Altitude 1500"])
        self.assertNotEqual(m._state()[0], "main")   # the bug the verified mode fixes

    def test_never_exits_pilomar_from_main_menu(self):
        m = self.mount()
        self.assertEqual(m._state()[0], "main")   # "1 Select target" is not the Select menu
        m.ensure_main_menu()
        time.sleep(0.5)
        self.assertNotIn("EXIT", self.moves())


    def test_goto_via_radec(self):
        from platesolve.engine.catalog import Catalog
        m = self.mount()
        m.goto(Catalog().resolve("m31"))
        self.assertEqual(self.moves(), ["TARGET ra 00 42 44 dec +41 16 09 m31", "GOTO"])
        self.assertEqual(m._state()[0], "main")

    def test_reads_pilomar_position(self):
        from platesolve.engine.catalog import Catalog
        m = self.mount()
        az, alt = m.position()
        self.assertAlmostEqual(az, 180.0, places=2)
        self.assertAlmostEqual(alt, 0.0, places=2)
        m.goto(Catalog().resolve("m31"))
        az, alt = m.position()
        self.assertAlmostEqual(az, 120.007, places=2)
        self.assertAlmostEqual(alt, 15.006, places=2)
        self.assertEqual(m._state()[0], "main")

    def test_answers_session_question_during_goto(self):
        from platesolve.engine.catalog import Catalog
        m = self.mount()
        m.goto(Catalog().resolve("m31"))          # first GOTO moves it
        m.goto(Catalog().resolve("m42"))          # next selection asks the question
        self.assertEqual([x for x in self.moves() if x.startswith(("TARGET", "GOTO"))],
                         ["TARGET ra 00 42 44 dec +41 16 09 m31", "GOTO",
                          "TARGET ra 05 35 17 dec -05 23 28 m42", "GOTO"])
        self.assertEqual(m._state()[0], "main")

    def test_three_gotos_each_answer_session_question(self):
        # Real Pi-lomar asks on every new selection once images exist; 'N'
        # would drop back to the main menu (the align failure on 27 Nov).
        from platesolve.engine.catalog import Catalog
        m = self.mount()
        for name in ("m31", "m42", "m45"):
            m.goto(Catalog().resolve(name))
        self.assertEqual(sum(x.startswith("TARGET") for x in self.moves()), 3)
        self.assertEqual(m._state()[0], "main")

    def test_ensure_main_menu_answers_n_to_session_question(self):
        from platesolve.engine.catalog import Catalog
        m = self.mount()
        m.goto(Catalog().resolve("m31"))
        subprocess.run(["tmux", "send-keys", "-t", SESSION, "1", "Enter"], check=True)
        time.sleep(0.5)
        self.assertEqual(m._state()[0], "session_question")
        m.ensure_main_menu()
        self.assertEqual(m._state()[0], "main")

    def test_position_reads_survive_full_scrollback(self):
        # tmux keeps a limited scrollback; once full, old menus scroll away as
        # new ones arrive. Simulate a small limit: every Status read must work.
        m = self.mount()
        real = m._screen
        m._screen = lambda: real()[-60:]
        for _ in range(12):
            self.assertIsNotNone(m.position())

    def test_answers_no_to_shutdown_question(self):
        m = self.mount()
        subprocess.run(["tmux", "send-keys", "-t", SESSION, "x", "Enter"], check=True)
        time.sleep(0.5)
        self.assertEqual(m._state()[0], "shutdown_question")
        m.apply(Correction(0.5, 0, 533, 0))
        self.assertEqual(self.moves(), ["TUNE Azimuth 533"])
        self.assertEqual(m._state()[0], "main")

    def test_backs_out_of_radec_prompt(self):
        m = self.mount()
        for k in ("1", "11"):
            subprocess.run(["tmux", "send-keys", "-t", SESSION, k, "Enter"], check=True)
            time.sleep(0.4)
        self.assertEqual(m._state()[0], "radec_prompt")
        m.ensure_main_menu()
        self.assertEqual(m._state()[0], "main")
        self.assertEqual(self.moves(), [])


class TestRadecDefinition(unittest.TestCase):
    def test_format(self):
        from platesolve.engine.catalog import Catalog, Target
        self.assertEqual(TmuxMount.radec_definition(Catalog().resolve("m42")),
                         "ra 05 35 17 dec -05 23 28 m42")
        t = Target("x y!", "", 359.99999, -0.0001)
        self.assertEqual(TmuxMount.radec_definition(t), "ra 00 00 00 dec -00 00 00 xy")


if __name__ == "__main__":
    unittest.main()
