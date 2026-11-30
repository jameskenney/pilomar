"""Pi-lomar's drift tracker: why drift is measured at the picture centre, not from transform.translation.

The real sky test on 29 Nov 2026 (16mm lens, camera rolled 1.4 degrees, lens FoV setting 21.8 vs 22.7
measured) reported 113 px of drift with the camera centred to 0.04 degrees. This reproduces that number.
"""
import math
import unittest

import numpy as np

try:
    from skimage.transform import estimate_transform
except ImportError:  # Pi-lomar's astroalign needs scikit-image, but the PC tests may not have it.
    estimate_transform = None


@unittest.skipIf(estimate_transform is None, "scikit-image not installed")
class DriftAtCentreTest(unittest.TestCase):
    W, H = 4056, 3040

    def drift(self, roll_deg, scale, true_shift):
        c = np.array([self.W / 2, self.H / 2])
        pts = np.random.default_rng(1).uniform([0, 0], [self.W, self.H], (40, 2))
        a = math.radians(roll_deg)
        r = np.array([[math.cos(a), -math.sin(a)], [math.sin(a), math.cos(a)]]) / scale
        on_map = (pts - c) @ r.T + c + np.array(true_shift)
        t = estimate_transform("similarity", pts, on_map)
        old = -t.translation
        new = -(t(np.array([c]))[0] - c)  # What pilomar.py SearchMasterImage now does.
        return old, new

    def test_rotation_and_scale_no_longer_look_like_drift(self):
        old, new = self.drift(1.4, 22.69 / 21.8, (0, 0))
        self.assertGreater(abs(old[0]), 100)        # The old way: ~116 px of false drift.
        self.assertLess(np.abs(new).max(), 1.0)     # The centre hasn't moved.

    def test_real_drift_is_unchanged(self):
        old, new = self.drift(0.0, 1.0, (30, -12))
        np.testing.assert_allclose(old, new, atol=0.5)
        old, new = self.drift(1.4, 1.03, (30, -12))
        np.testing.assert_allclose(new, (-30, 12), atol=0.5)


if __name__ == "__main__":
    unittest.main()
