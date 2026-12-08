import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve.jobs import Job  # noqa: E402


class ProgressTest(unittest.TestCase):
    def job(self, name, lines):
        j = Job(1, name)
        j.log.extend(lines)
        return j

    def test_dark_frames(self):
        j = self.job("Take dark frame set", ["19:56:27 2026-12-08 01:56:22 astrocamera CaptureSetFull: 12 of 30 (40.0%)"])
        self.assertEqual(j.progress(), "Taking dark frames: 12 of 30 · keep the lens cap on")
        self.assertIn("flat frames: 3 of 30", self.job("Take flat frame set",
                      ["x astrocamera CaptureSetFull: 3 of 30 (10%)"]).progress())
        self.assertNotIn("lens cap", self.job("Take flat frame set",
                         ["x astrocamera CaptureSetFull: 3 of 30 (10%)"]).progress())

    def test_alignment(self):
        j = self.job("Startup alignment", ["18:50:01 ", "18:50:01 [1/6] HIP 1 Alpha", "18:51:00   Solved by    : astrometry in 5 s",
                                            "18:52:00 [2/6] HIP 2 Beta", "18:53:00 ✘ plate solve failed: timed out",
                                            "18:53:10 [3/6] NGC 7831 NGC 7831"])
        self.assertEqual(j.progress(), "Alignment: spot 3 of 6 (NGC 7831 NGC 7831) · 1 solved, 1 failed so far")

    def test_centring_and_finished(self):
        j = self.job("GOTO", ["20:02:55 [2] Capturing..."])
        self.assertEqual(j.progress(), "Centring: picture 2, solving…")
        j.state = "done"
        self.assertEqual(j.progress(), "")
        self.assertEqual(self.job("Nudge", ["anything"]).progress(), "")


if __name__ == "__main__":
    unittest.main()
