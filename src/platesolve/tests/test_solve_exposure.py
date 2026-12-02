import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve.settings import PILOMAR_DEFAULTS, solve_exposure  # noqa: E402
import copy  # noqa: E402


def cfg(focal, **capture):
    c = {"pilomar": copy.deepcopy(PILOMAR_DEFAULTS["pilomar"]), "optics": {"focal_length_mm": focal}}
    c["pilomar"]["capture"].update(capture)
    return c


class SolveExposureTests(unittest.TestCase):
    def test_each_pilomar_lens_has_its_own_default(self):
        expected = {6: (1.0, 4.0), 16: (2.0, 8.0), 25: (2.0, 12.0), 35: (2.0, 16.0), 50: (2.0, 16.0)}
        for focal, (exp, gain) in expected.items():
            e, g, source = solve_exposure(cfg(focal))
            self.assertEqual((e, g), (exp, gain), focal)
            self.assertIn(f"{focal}mm lens default", source)

    def test_unlisted_lens_uses_nearest(self):
        e, g, source = solve_exposure(cfg(85))
        self.assertEqual((e, g), (2.0, 16.0))
        self.assertIn("nearest", source)
        self.assertEqual(solve_exposure(cfg(12))[:2], (2.0, 8.0))

    def test_settings_file_values_win(self):
        e, g, source = solve_exposure(cfg(50, exposure_s=4, gain=None))
        self.assertEqual((e, g), (4.0, 16.0))
        self.assertEqual(source, "settings file")
        self.assertEqual(solve_exposure(cfg(16, gain=12))[:2], (2.0, 12.0))

    def test_own_table_entry(self):
        c = cfg(50)
        c["pilomar"]["capture"]["by_lens"]["50"] = [3, 20]
        self.assertEqual(solve_exposure(c)[:2], (3.0, 20.0))

    def test_broken_table_falls_back(self):
        c = cfg(50)
        c["pilomar"]["capture"]["by_lens"] = {"x": "bad"}
        self.assertEqual(solve_exposure(c)[:2], (2.0, 8.0))

    def test_independent_of_pilomar_exposure(self):
        # The camera source asks solve_exposure, never Pi-lomar's ExposureSeconds.
        from platesolve.pilomar_adapter import PilomarCameraSource

        class FakeAdapter:
            def capture(self, exposure_s, gain):
                self.got = (exposure_s, gain)
                return "x.jpg", None
        a = FakeAdapter()
        PilomarCameraSource(cfg(50), a).capture()
        self.assertEqual(a.got, (2.0, 16.0))


if __name__ == "__main__":
    unittest.main()
