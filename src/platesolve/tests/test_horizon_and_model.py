import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve.horizon import Horizon  # noqa: E402
from platesolve.engine.model import Sample, fit_model  # noqa: E402
from platesolve.tests.test_adapter_and_service import Base  # noqa: E402


class HorizonTest(unittest.TestCase):
    def test_zones(self):
        h = Horizon([{"az_from": 200, "az_to": 260, "up_to_alt": 60},
                     {"az_from": 340, "az_to": 20, "up_to_alt": 35}])
        self.assertTrue(h.blocked(230, 40))
        self.assertFalse(h.blocked(230, 65))     # Above the tree.
        self.assertFalse(h.blocked(180, 20))
        self.assertTrue(h.blocked(355, 10))      # Wraps through north.
        self.assertTrue(h.blocked(10, 30))
        self.assertFalse(h.blocked(30, 10))
        self.assertFalse(Horizon().blocked(230, 5))
        self.assertIn("200-260", h.describe())

    def test_bad_entry_is_explained(self):
        with self.assertRaisesRegex(ValueError, "az_from"):
            Horizon([{"az": 200}])


def samples(alts, truth):
    """Synthetic alignment samples from a known 4-term mount, with a little noise."""
    from platesolve.engine.model import PointingModel
    m = PointingModel(params=truth)
    out = []
    for i, alt in enumerate(alts):
        az = (40 + 57 * i) % 360
        a_az, a_alt = m.actual_for_mount(az, alt)
        out.append(Sample(az, alt, a_az + 0.01 * (-1) ** i, a_alt - 0.01 * (-1) ** i, f"s{i}"))
    return out


class SaferModelTest(Base):
    truth = {"IA": 0.4, "IE": 0.34, "AN": 0.68, "AW": -0.26}

    def test_narrow_altitudes_fall_back_to_four_terms(self):
        ss = samples([39, 42, 45, 47, 49, 75], self.truth)   # Like the first sky test.
        full = fit_model(ss)
        self.assertIn("NPAE", full.params)
        safe = self.service._safer_model(full, ss)
        self.assertEqual(sorted(safe.params), ["AN", "AW", "IA", "IE"])
        self.assertAlmostEqual(safe.params["IA"], 0.4, delta=0.1)

    def test_wide_altitudes_keep_all_terms(self):
        ss = samples([30, 35, 42, 62, 70, 78], self.truth)
        full = fit_model(ss)
        safe = self.service._safer_model(full, ss)
        if all(abs(v) <= self.service.PLAUSIBLE_TERM_DEG for v in full.params.values()):
            self.assertEqual(set(safe.params), set(full.params))


if __name__ == "__main__":
    unittest.main()
