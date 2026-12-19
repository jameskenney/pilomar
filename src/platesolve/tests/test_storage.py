"""Storage panel numbers (platesolve/storage.py), measured on real temporary folders."""
import shutil
import tempfile
import unittest
from pathlib import Path

from platesolve import storage


def write(p: Path, size: int):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * size)


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.session = self.root / "campaign_m42_e15s" / "session_20261218"
        self.light = self.session / "light"

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_disk_numbers_match_the_drive(self):
        s = storage.summary(self.root, self.session, self.light)
        du = shutil.disk_usage(self.root)
        self.assertEqual(s["total_bytes"], du.total)
        self.assertAlmostEqual(s["free_bytes"], du.free, delta=10_000_000)  # Other programs may write meanwhile.
        self.assertGreaterEqual(s["percent_used"], 0)
        self.assertLessEqual(s["percent_used"], 100)

    def test_nothing_saved_yet_gives_no_estimate(self):
        s = storage.summary(self.root, self.session, self.light)  # Session folders don't exist yet.
        self.assertEqual(s["session_bytes"], 0)
        self.assertEqual(s["session_light_frames"], 0)
        self.assertIsNone(s["bytes_per_frame"])
        self.assertIsNone(s["frames_remaining"])
        self.assertIsNone(s["basis"])

    def test_session_average_counts_jpg_and_dng_as_one_frame(self):
        for i in range(4):
            write(self.light / f"m42_{i:04d}.jpg", 3000)
            write(self.light / f"m42_{i:04d}.dng", 17000)
        write(self.light / "notes.txt", 999)                    # Not a frame.
        write(self.session / "dark" / "dark_0001.jpg", 5000)    # In the session, not a light frame.
        s = storage.summary(self.root, self.session, self.light)
        self.assertEqual(s["session_light_frames"], 4)
        self.assertEqual(s["bytes_per_frame"], 20000)
        self.assertEqual(s["basis"], "session")
        self.assertEqual(s["session_bytes"], 4 * 20000 + 999 + 5000)
        self.assertEqual(s["frames_remaining"], s["free_bytes"] // 20000)

    def test_newest_frame_is_used_before_the_session_has_one(self):
        old = self.root / "campaign_m31_e10s" / "session_20261217" / "light"
        write(old / "m31_0009.jpg", 4000)
        write(old / "m31_0009.dng", 16000)
        write(old / "m31_0008.jpg", 99999)  # A different frame: not counted.
        s = storage.summary(self.root, self.session, self.light, newest_light=old / "m31_0009.jpg")
        self.assertEqual(s["bytes_per_frame"], 20000)
        self.assertEqual(s["basis"], "last frame")

    def test_missing_image_root_is_an_error_not_another_drive(self):
        s = storage.summary(self.root / "usb" / "not" / "mounted")
        self.assertIn("image folder not found", s["error"])
        self.assertNotIn("total_bytes", s)


if __name__ == "__main__":
    unittest.main()
