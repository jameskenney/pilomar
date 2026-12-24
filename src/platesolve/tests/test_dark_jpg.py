"""Dark frames keep only the raw .dng (pilomarcamera.astrocamera.DropDarkJpg)."""

import sys
import tempfile
import types
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

try:
    from pilomarcamera import astrocamera
except Exception as e:  # Pi-lomar's own libraries aren't installed here.
    astrocamera, WHY = None, str(e)
else:
    WHY = ""


@unittest.skipIf(astrocamera is None, f"pilomarcamera can't be loaded: {WHY}")
class DropDarkJpgTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.jpg = Path(self.tmp.name) / "dark_20261224044900_00.jpg"
        self.dng = self.jpg.with_suffix(".dng")
        self.jpg.write_bytes(b"jpg")
        self.cam = types.SimpleNamespace(CameraSaveDng=True, Lastjpg=str(self.jpg), Log=lambda *a, **k: None)

    def tearDown(self):
        self.tmp.cleanup()

    def drop(self):
        return astrocamera.DropDarkJpg(self.cam, str(self.jpg))

    def test_jpg_goes_when_the_raw_file_is_there(self):
        self.dng.write_bytes(b"raw")
        self.assertTrue(self.drop())
        self.assertFalse(self.jpg.exists())
        self.assertTrue(self.dng.exists())
        self.assertIsNone(self.cam.Lastjpg)

    def test_jpg_stays_without_a_good_raw_file(self):
        self.assertFalse(self.drop())
        self.dng.write_bytes(b"")
        self.assertFalse(self.drop())
        self.assertTrue(self.jpg.exists())

    def test_jpg_stays_when_raw_files_are_switched_off(self):
        self.dng.write_bytes(b"raw")
        self.cam.CameraSaveDng = False
        self.assertFalse(self.drop())
        self.assertTrue(self.jpg.exists())


if __name__ == "__main__":
    unittest.main()
