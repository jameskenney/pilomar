"""Tests for the fixes to Pi-lomar's own solver, src/pilomarplatesolve.py.

A fake solve-field (written below) stands in for astrometry.net so the tests
run anywhere. astropy, pandas and pytz are only needed by parts of
pilomarplatesolve.py these tests don't touch, so they are stubbed if missing.
"""

import json
import math
import os
import stat
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

for _name in ["astropy", "astropy.io", "astropy.io.fits", "pandas", "pytz"]:
    try:
        __import__(_name)
    except Exception:  # Not installed in this environment.
        sys.modules[_name] = types.ModuleType(_name)
if not hasattr(sys.modules["astropy.io"], "fits"):
    sys.modules["astropy.io"].fits = sys.modules["astropy.io.fits"]

import pilomarplatesolve  # noqa: E402

FAKE_SOLVE_FIELD = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Fake solve-field. Behaviour is chosen by FAKE_SOLVE_MODE."""
    import json, os, sys, time
    args = sys.argv[1:]
    with open(os.environ["FAKE_SOLVE_ARGS"], "w") as f:
        json.dump(args, f)
    mode = os.environ.get("FAKE_SOLVE_MODE", "solve")
    if mode == "sleep":
        time.sleep(60)
    if mode == "crash":
        sys.exit(3)
    image = args[-1]
    base = os.path.splitext(image)[0]
    if mode == "solve":
        # 90 degree rotation: CD1_1 and CD2_2 are zero, scale 40 arcsec/px.
        s = 40.0 / 3600.0
        cards = [("CRVAL1", 10.5), ("CRVAL2", 41.2), ("CRPIX1", 1014.5), ("CRPIX2", 760.5),
                 ("CD1_1", 0.0), ("CD1_2", s), ("CD2_1", -s), ("CD2_2", 0.0)]
        text = "".join(f"{k:<8}= {v:>20.12E}".ljust(80) for k, v in cards) + "END".ljust(80)
        open(base + ".wcs", "w").write(text)
        open(base + ".solved", "w").write("1")
    print("Field center: fake")
''')


class SolverFixesTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / "project with space"
        (root / "data").mkdir(parents=True)
        (root / "temp").mkdir()
        (root / "data" / "pilomar_params.json").write_text(
            json.dumps({"LensLength": 16.0, "LensHorizontalFov": 21.8}))
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        fake = bindir / "solve-field"
        fake.write_text(FAKE_SOLVE_FIELD)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.args_file = Path(self.tmp.name) / "args.json"
        self.old_env = dict(os.environ)
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ["PATH"]
        os.environ["FAKE_SOLVE_ARGS"] = str(self.args_file)
        self.root = root
        self.solver = pilomarplatesolve.PlateSolver("test", projectroot=str(root))
        self.solver.Markup = lambda **kwargs: True  # Needs the Hipparcos cache; not under test.
        self.image = root / "temp" / "light 01.PNG"  # Space in the name, upper-case, not a .jpg.
        self.image.write_bytes(b"not really an image")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def args(self):
        return json.loads(self.args_file.read_text())

    def test_rotated_solution_has_the_right_scale(self):
        ok = self.solver.PlateSolve(str(self.image), hint_ra=10.0, hint_dec=41.0, hint_radius=12.0,
                                    preset="16mm", timeout=30)
        self.assertTrue(ok, self.solver.LastError)
        sol = self.solver.SolutionDict
        # abs(CD1_1) would give 0 here; the fix gives the real 40"/px on both axes.
        self.assertAlmostEqual(sol["scale_arcsec"], 40.0, places=6)
        self.assertAlmostEqual(sol["scale_x_arcsec"], 40.0, places=6)
        self.assertAlmostEqual(sol["scale_y_arcsec"], 40.0, places=6)
        self.assertAlmostEqual(abs(sol["rotation_deg"]), 90.0, places=6)
        self.assertIsNone(self.solver.LastError)

    def test_hints_preset_and_timeout_reach_solve_field(self):
        self.solver.PlateSolve(str(self.image), hint_ra=10.0, hint_dec=41.0, hint_radius=12.0,
                               preset="16mm", timeout=30)
        a = self.args()
        for flag, value in [("--ra", "10.0"), ("--dec", "41.0"), ("--radius", "12.0"),
                            ("--cpulimit", "30"), ("--objs", "120"), ("--sigma", "6")]:
            self.assertEqual(a[a.index(flag) + 1], value, flag)
        self.assertEqual(a[-1], str(self.image.resolve()))  # Path with a space arrives in one piece.

    def test_no_match_gives_a_clear_reason(self):
        os.environ["FAKE_SOLVE_MODE"] = "nomatch"
        self.assertFalse(self.solver.PlateSolve(str(self.image)))
        self.assertIn("no star pattern matched", self.solver.LastError)

    def test_stale_wcs_from_an_earlier_run_is_not_reused(self):
        self.assertTrue(self.solver.PlateSolve(str(self.image)))
        os.environ["FAKE_SOLVE_MODE"] = "nomatch"
        self.assertFalse(self.solver.PlateSolve(str(self.image)))

    def test_crash_reports_the_return_code(self):
        os.environ["FAKE_SOLVE_MODE"] = "crash"
        self.assertFalse(self.solver.PlateSolve(str(self.image)))
        self.assertIn("return code 3", self.solver.LastError)

    def test_missing_solve_field_says_to_install_it(self):
        os.environ["PATH"] = "/usr/bin:/bin"  # Keeps 'timeout', loses the fake solve-field.
        if Path("/usr/bin/solve-field").exists():
            self.skipTest("a real solve-field is installed")
        self.assertFalse(self.solver.PlateSolve(str(self.image)))
        self.assertIn("not installed", self.solver.LastError)

    def test_timeout(self):
        os.environ["FAKE_SOLVE_MODE"] = "sleep"
        self.assertFalse(self.solver.PlateSolve(str(self.image), timeout=1))
        self.assertIn("timed out", self.solver.LastError)

    def test_solvefile_returns_the_error_instead_of_crashing(self):
        os.environ["FAKE_SOLVE_MODE"] = "nomatch"
        self.solver.PrepImage = lambda filename: str(self.image)
        ok, result = self.solver.SolveFile(str(self.image))
        self.assertFalse(ok)
        self.assertIn("no star pattern matched", result["error"])

    def test_lens_preset_and_scale_come_from_the_parameter_file(self):
        self.assertEqual(self.solver.LensPreset(), "16mm")
        low, high = self.solver.ScaleHint()
        self.assertTrue(low < 21.8 < high)
        self.solver.PilomarParameters = {"LensLength": 50.0}
        self.assertEqual(self.solver.LensPreset(), "50mm")
        self.assertEqual(self.solver.ScaleHint(), (5.0, 60.0))
        self.solver.PilomarParameters = {}
        self.assertIsNone(self.solver.LensPreset())

    def test_solvefile_uses_lens_preset_and_scale(self):
        self.solver.PrepImage = lambda filename: str(self.image)
        self.solver.GetImageCentreRADEC = lambda: (10.5, 41.2)
        self.solver.ExportAllJSON = lambda filename: True
        self.solver.IdentitiesToDict = lambda: {}
        ok, result = self.solver.SolveFile(str(self.image), hint_ra=10.0, hint_dec=41.0)
        self.assertTrue(ok)
        a = self.args()
        self.assertEqual(a[a.index("--objs") + 1], "120")
        self.assertEqual(a[a.index("--radius") + 1], "15.0")  # Default radius when only a position is given.
        self.assertTrue(float(a[a.index("--scale-low") + 1]) < 21.8 < float(a[a.index("--scale-high") + 1]))

    def test_work_files_have_unique_names(self):
        names = set()

        class FakeImage:
            def __init__(self, name=None): pass
            def LoadFile(self, f): pass
            def SetScriptSource(self, s): pass
            def RunFilterScript(self, s): pass
            def SaveFile(self, f): names.add(f)
            def GetExif(self, f): pass

        old = pilomarplatesolve.pilomarimage
        pilomarplatesolve.pilomarimage = FakeImage
        try:
            self.solver.PrepImage(str(self.image))
            self.solver.PrepImage(str(self.image))
            self.solver.PrepImage(str(self.root / "temp" / "other.jpg"))
        finally:
            pilomarplatesolve.pilomarimage = old
        self.assertEqual(len(names), 3)


if __name__ == "__main__":
    unittest.main()
