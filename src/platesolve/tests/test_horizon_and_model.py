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


class CentringRulesTest(Base):
    def test_tolerance_scales_with_the_field(self):
        tol16 = self.service.cfg["centering"]["tolerance_deg"]
        self.assertAlmostEqual(tol16, 0.1, delta=0.015)          # 16mm, ~22.6 degree field.
        self.g["Parameters"].LensLength = 50.0
        self.service._sync_from_pilomar()
        tol50 = self.service.cfg["centering"]["tolerance_deg"]
        self.assertAlmostEqual(tol50, 0.05)   # Floor: 0.032 was finer than the gear slack varies (7 Dec).

    def test_swinging_errors_are_close_enough(self):
        from types import SimpleNamespace as NS
        it = lambda az, alt: NS(error={"d_az_deg": az, "d_alt_deg": alt})
        swing = NS(iterations=[it(0.4, 0.05), it(-0.2, 0.04), it(0.15, 0.03)], final_error=0.12)
        self.assertTrue(self.service._close_enough(swing))
        tol = self.service.cfg["centering"]["tolerance_deg"]
        steady = NS(iterations=[it(0.4, 0.05), it(0.3, 0.04), it(0.25, 0.03)], final_error=2.5 * tol)
        self.assertFalse(self.service._close_enough(steady))
        near = NS(iterations=[it(0.4, 0.05), it(0.3, 0.04), it(0.2, 0.03)], final_error=1.8 * tol)
        self.assertTrue(self.service._close_enough(near))      # Within 2x tolerance after 3+ pictures.
        far = NS(iterations=[it(0.9, 0), it(-0.8, 0), it(0.7, 0)], final_error=0.7)
        self.assertFalse(self.service._close_enough(far))

    def test_set_level_forgets_recorded_nudges(self):
        _, state = self.service._model()
        state.tune_az, state.tune_alt = 1.2, -10.0
        state.save()
        self.service.set_level()
        _, again = self.service._model()
        self.assertEqual((again.tune_az, again.tune_alt), (0.0, 0.0))

    def test_alignment_gets_two_high_targets_when_it_can(self):
        from platesolve.engine import astro
        from platesolve.engine.align import choose_alignment_targets
        from platesolve.engine.catalog import Catalog
        site, now = self.adapter.site(), astro.utcnow()
        cands = Catalog(self.service.cfg["pilomar_root"]).all()
        alt = lambda t: astro.j2000_to_altaz(t.ra_deg, t.dec_deg, site, now)[0]
        if sum(60 <= alt(t) <= 80 for t in cands) < 2:
            self.skipTest("not enough high targets in the test catalogue right now")
        first = choose_alignment_targets(cands, site, now, 6, min_alt=25, max_alt=80)
        picked = self.service._with_high_stars(first, cands, site, now, 80)
        self.assertEqual(len(picked), len(first))
        self.assertGreaterEqual(sum(60 <= alt(t) <= 80 for t in picked), 2)
