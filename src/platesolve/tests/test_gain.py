"""Camera gain for Pi-lomar's own pictures, set from the web page (PilomarAdapter.set_camera_gain)."""
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve.pilomar_adapter import PilomarAdapter  # noqa: E402
from platesolve.tests.fake_pilomar_globals import make_globals  # noqa: E402


class GainTextTest(unittest.TestCase):
    def test_reads_and_rewrites_each_drivers_switch(self):
        A = PilomarAdapter
        self.assertEqual(A.gain_in("rpicam-still --analoggain 16.0 --shutter 5"), 16.0)
        self.assertEqual(A.gain_in("python3 pilomarfits.py --gain 4 --shutter 5"), 4.0)
        self.assertEqual(A.gain_in("raspistill -ag 16.0 -ss 5"), 16.0)
        self.assertIsNone(A.gain_in("rpicam-still --shutter {&shutter}"))
        self.assertIsNone(A.gain_in("rpicam-still --output x-ag.jpg"))  # '-ag' inside a word isn't the switch.
        self.assertIsNone(A.gain_in(None))
        self.assertEqual(A.with_gain("rpicam-still --analoggain 16.0 --shutter {&shutter}", 8),
                         "rpicam-still --analoggain 8 --shutter {&shutter}")
        self.assertEqual(A.with_gain("raspistill -ag 16.0 -ss 5", 1.5), "raspistill -ag 1.5 -ss 5")


class SetGainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.g = make_globals(Path(self.tmp.name))
        self.a = PilomarAdapter(self.g)
        self.p = self.g["Parameters"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_all_calibration_commands_change_together_and_are_saved(self):
        self.assertEqual(self.a.camera_gain(), 16.0)
        self.assertEqual(self.a.set_camera_gain(8), 8.0)
        cmds = self.p.CameraCommands["rpicam-still"]
        for k in ("light", "dark", "bias", "flat", "darkflat"):
            self.assertIn("--analoggain 8 ", cmds[k] + " ", k)
        self.assertNotIn("analoggain", cmds["tracking"])  # Plate solving sets its own gain.
        self.assertNotIn("analoggain", cmds["auto"])
        # Live, no restart: the commands TakePhoto and the dark sets use now.
        self.assertIn("--analoggain 8 ", self.p._CameraLightCommand)
        self.assertIn("--analoggain 8 ", self.p._CameraDarkCommand)
        self.assertEqual(self.p.saves, 1)
        self.assertEqual(self.g["_folders"], ["moon"])  # A new session folder, like a new exposure.
        self.assertEqual(self.a.session_settings()["gain"], 8.0)
        info = Path(self.g["FolderHandler"].PrepFile("session", "info.txt")).read_text()
        self.assertIn("Analogue gain\t8\n", info)

    def test_same_gain_changes_nothing(self):
        self.a.set_camera_gain(16)
        self.assertEqual(self.p.saves, 0)
        self.assertEqual(self.g["_folders"], [])

    def test_refused_out_of_range_during_observation_or_incomplete_session(self):
        for bad in (0.5, 23, 100):
            with self.assertRaises(ValueError):
                self.a.set_camera_gain(bad)
        Path(self.g["ObservationRunningFile"]).write_text("running")
        self.a._stale_flag = None
        with self.assertRaises(RuntimeError):
            self.a.set_camera_gain(8)
        Path(self.g["ObservationRunningFile"]).unlink()
        self.g["_check_answer"] = False  # 'Is this session complete?' answered no.
        with self.assertRaises(RuntimeError):
            self.a.set_camera_gain(8)
        self.assertEqual(self.a.camera_gain(), 16.0)
        self.assertEqual(self.p.saves, 0)

    def test_info_txt_rewritten_by_pilomar_gets_the_gain_again(self):
        self.a.set_camera_gain(4)
        info = Path(self.g["FolderHandler"].PrepFile("session", "info.txt"))
        info.write_text("# PI-LOMAR session settings:\nExposure time\t10seconds\n")  # DocumentSession() again.
        self.a._gain_noted = None  # A new session as far as the note is concerned.
        self.a.note_session_gain()
        self.a.note_session_gain()
        text = info.read_text()
        self.assertEqual(text.count("Analogue gain"), 1)
        self.assertTrue(text.startswith("# PI-LOMAR"))


if __name__ == "__main__":
    unittest.main()
