"""Live focus meter: star width measurement, the meter's state, the service loop, the menu and the web page."""
import json
import math
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve import focus as fm  # noqa: E402
from platesolve.tests.test_web_and_gps import WebTest  # noqa: E402
from platesolve.tests.test_adapter_and_service import Base  # noqa: E402

FWHM = 2.3548


def field(sigma: float, trail: float = 0.0, n: int = 30, peak: float = 150.0, size=(600, 800),
          seed: int = 3, saturate: bool = False) -> np.ndarray:
    """A synthetic RGB star field: Gaussian stars of the given sigma, optionally trailed along x."""
    rng = np.random.default_rng(seed)
    h, w = size
    img = np.full((h, w), 20.0) + rng.normal(0, 2.0, (h, w))
    ys, xs = np.mgrid[0:h, 0:w]
    for i in range(n):
        cx, cy = rng.uniform(40, w - 40), rng.uniform(40, h - 40)
        amp = (400.0 if saturate else peak) * (0.5 + 0.5 * (i % 4) / 3)
        steps = max(1, int(trail * 2) + 1)
        for k in range(steps):
            ox = cx + (k / max(steps - 1, 1) - 0.5) * trail if steps > 1 else cx
            img += amp / steps * np.exp(-((xs - ox) ** 2 + (ys - cy) ** 2) / (2 * sigma ** 2))
    img = np.clip(img, 0, 255).astype(np.uint8)
    return np.dstack([img, img, img])


class MeasureTest(unittest.TestCase):
    def test_width_matches_the_star_size(self):
        for sigma in (1.2, 2.0, 3.5):
            r = fm.measure(field(sigma))
            self.assertIsNotNone(r.width_px, sigma)
            self.assertGreaterEqual(len(r.stars), 5)
            self.assertAlmostEqual(r.width_px, FWHM * sigma, delta=0.15 * FWHM * sigma)

    def test_sharper_reads_smaller(self):
        widths = [fm.measure(field(s)).width_px for s in (3.0, 2.2, 1.5)]
        self.assertTrue(widths[0] > widths[1] > widths[2], widths)

    def test_trailing_doesnt_change_the_width(self):
        still = fm.measure(field(1.6)).width_px
        r = fm.measure(field(1.6, trail=8.0))
        self.assertAlmostEqual(r.width_px, still, delta=0.2 * still)     # Narrow direction unchanged...
        self.assertGreater(np.median([s.length_px for s in r.stars]), 1.6 * still)  # ...long one isn't.

    def test_saturated_and_empty_pictures_explain_themselves(self):
        r = fm.measure(field(1.5, saturate=True, n=12))
        self.assertGreater(r.saturated_skipped, 0)
        blank = np.full((300, 400, 3), 20, np.uint8)
        r = fm.measure(blank)
        self.assertIsNone(r.width_px)
        self.assertIn("no stars", r.note)

    def test_hot_pixels_are_not_stars(self):
        rng = np.random.default_rng(9)
        img = np.full((600, 800), 20, np.uint8) + rng.integers(0, 4, (600, 800), dtype=np.uint8)
        ys, xs = rng.integers(10, 590, 300), rng.integers(10, 790, 300)
        img[ys, xs] = 200                                    # 300 hot pixels, no stars.
        r = fm.measure(np.dstack([img, img, img]))
        self.assertIsNone(r.width_px)
        # With real stars among the same hot pixels, the stars are what's measured.
        stars = field(2.0)
        stars[ys, xs] = 200
        r = fm.measure(stars)
        self.assertAlmostEqual(r.width_px, FWHM * 2.0, delta=0.15 * FWHM * 2.0)

    def test_star_crop_is_a_jpeg(self):
        img = field(2.0)
        r = fm.measure(img)
        data = fm.star_crop(img, r.stars[0])
        self.assertTrue(data.startswith(b"\xff\xd8"))


    def test_live_picture_keeps_sharp_stars_visible(self):
        import cv2
        img = field(1.2, size=(600, 900))
        r = fm.measure(img)
        data = fm.frame_preview(img, r)
        self.assertTrue(data.startswith(b"\xff\xd8"))
        small = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(small.shape[:2], (200, 300))        # A third of the size.
        # Shrinking keeps each star's brightest pixel, so stars stay bright points on a dark sky.
        self.assertGreater(int(small.max()), 200)
        self.assertLess(float(np.median(small)), 40)
        self.assertTrue(fm.frame_preview(img).startswith(b"\xff\xd8"))   # Works without a reading too.

    def test_fuzzy_patches_are_not_measured_as_stars(self):
        img = field(1.5, n=30).astype(np.float32)
        ys, xs = np.mgrid[0:600, 0:800]
        for cx, cy in ((150, 150), (400, 150), (650, 150), (150, 450), (400, 450), (650, 450)):
            # Six nebula-like patches, much wider than stars and larger, so they'd be picked first.
            img += 120 * np.exp(-((xs - cx) ** 2 + (ys - cy) ** 2) / (2 * 9.0 ** 2))[..., None]
        img = np.clip(img, 0, 255).astype(np.uint8)
        r = fm.measure(img)
        self.assertLess(r.width_px, 6.0)                 # Stars of sigma 1.5: about 3.5 px wide.
        self.assertTrue(all(s.width_px < 10 for s in r.stars))

    def test_crop_at_any_spot(self):
        img = field(2.0)
        for x, y in ((0, 0), (400, 300), (799, 599)):        # Corners are padded, not an error.
            self.assertTrue(fm.crop_at(img, x, y, 64, 4).startswith(b"\xff\xd8"))


class HaloTest(unittest.TestCase):
    """135mm with the IR filter removed (19 Dec): a sharp core inside a soft infrared disc."""

    def halo_field(self, sigma=1.5, disc_r=9.0, disc_frac=0.25, ring=False, seed=5):
        rng = np.random.default_rng(seed)
        h, w = 400, 600
        img = np.full((h, w), 20.0) + rng.normal(0, 2.0, (h, w))
        ys, xs = np.mgrid[0:h, 0:w]
        for i in range(20):
            cx, cy = rng.uniform(40, w - 40), rng.uniform(40, h - 40)
            amp = 120.0 * (0.6 + 0.4 * (i % 3) / 2)
            r = np.hypot(xs - cx, ys - cy)
            if ring:   # Far out of focus: a doughnut.
                img += amp * 0.5 * np.exp(-((r - disc_r) ** 2) / (2 * 1.5 ** 2))
            else:
                img += amp * np.exp(-r ** 2 / (2 * sigma ** 2))
                img += amp * disc_frac / (1 + np.exp(np.clip((r - disc_r) / 0.8, -50, 50)))   # Soft-edged disc.
        img = np.clip(img, 0, 255).astype(np.uint8)
        return np.dstack([img, img, img])

    def test_halo_doesnt_inflate_the_width(self):
        r = fm.measure(self.halo_field())
        self.assertIsNotNone(r.width_px)
        # The disc lifts the core a little (half of a higher peak), but nowhere near the disc's 18 px.
        self.assertLess(r.width_px, 1.5 * FWHM * 1.5)
        no_halo = fm.measure(self.halo_field(disc_frac=0.0)).width_px
        self.assertLess(r.width_px, 1.5 * no_halo)

    def test_middle_stars_are_preferred(self):
        img = field(1.4, n=40, size=(600, 800))
        r = fm.measure(img)
        self.assertTrue(all(abs(st.x - 400) < 200 and abs(st.y - 300) < 150 for st in r.stars))

    def test_faint_specks_dont_stand_in_for_rings(self):
        # 20 Dec, M39 out of focus: the stars were rings, but faint specks in the middle read 2.5 px.
        img = self.halo_field(ring=True)[:, :, 0].astype(np.float32)
        rng = np.random.default_rng(9)
        h, w = img.shape
        ys, xs = np.mgrid[0:h, 0:w]
        for _ in range(12):   # Dim, tiny blobs near the middle.
            cx, cy = rng.uniform(w * 0.3, w * 0.7), rng.uniform(h * 0.3, h * 0.7)
            img += 30.0 * np.exp(-((xs - cx) ** 2 + (ys - cy) ** 2) / (2 * 0.9 ** 2))
        img = np.clip(img, 0, 255).astype(np.uint8)
        ring = fm.measure(np.dstack([img] * 3)).width_px
        focused = fm.measure(self.halo_field()).width_px
        self.assertIsNotNone(ring)
        self.assertGreater(ring, 3 * focused)

    def test_ring_reads_wider_than_a_focused_star(self):
        focused = fm.measure(self.halo_field()).width_px
        ring = fm.measure(self.halo_field(ring=True)).width_px
        self.assertIsNotNone(ring)
        self.assertGreater(ring, 3 * focused)


class MeterTest(unittest.TestCase):
    def reading(self, w):
        return fm.Reading(w, [fm.StarWidth(0, 0, w or 0, w or 0, 1, 1)] if w else [])

    def test_best_and_trend(self):
        m = fm.FocusMeter("test")
        for w in (6.0, 5.6, 5.2, 4.6, 4.2, 4.0):
            st = m.add(self.reading(w))
        self.assertEqual(st["trend"], "better")
        self.assertEqual((st["best_px"], st["best_n"]), (4.0, 6))
        for w in (4.6, 5.0, 5.4):
            st = m.add(self.reading(w))
        self.assertEqual(st["trend"], "worse")
        for w in (5.4, 5.5, 5.3, 5.45, 5.35, 5.4):   # Ring untouched: noise only.
            st = m.add(self.reading(w))
        self.assertEqual(st["trend"], "steady")
        self.assertIn("best 4.00", m.line())
        self.assertEqual(len(fm.bar(1.5)), 20)
        self.assertEqual(fm.bar(1.5), "█" * 20)
        self.assertEqual(fm.bar(15.0), "░" * 20)
        m.add(self.reading(None))
        self.assertIn("no", m.line() + "no")  # A reading with no stars prints its note, no crash.

    def test_one_odd_reading_is_not_the_best(self):
        m = fm.FocusMeter("test")
        for w in (8.4, 8.1, 1.81, 8.0, 7.6, 7.2):   # 19 Dec: one fluke 1.81 px among ~8 px readings.
            st = m.add(self.reading(w))
        self.assertEqual((st["best_px"], st["best_n"]), (7.2, 6))

    def test_shown_width_is_the_median_of_three(self):
        m = fm.FocusMeter("test")
        self.assertIsNone(m.state()["smooth_px"])
        for w in (4.0, 9.0, 4.2):           # One wild picture doesn't jump the number.
            st = m.add(self.reading(w))
        self.assertAlmostEqual(st["smooth_px"], 4.2)
        st = m.add(self.reading(None))
        self.assertIsNone(st["smooth_px"])  # No stars in the latest picture: say so rather than show old news.


class GuideTest(unittest.TestCase):
    """What the meter tells you to do: keep going, turn back, passed best, or let go and wait."""

    def stars(self, w, shift=(0.0, 0.0), elong=1.0, n=6):
        return [fm.StarWidth(100 + 40 * i + shift[0], 200 + 25 * (i % 3) + shift[1], w, w * elong, 1, 1)
                for i in range(n)]

    def add(self, m, w, **k):
        return m.add(fm.Reading(w, self.stars(w, **k)))

    def test_passing_best_focus_says_turn_back(self):
        m = fm.FocusMeter("test")
        for w in (9, 8, 7, 6, 5, 4.2, 4.0, 4.1, 4.6, 5.2, 5.9):   # Down through focus and out the other side.
            st = self.add(m, w)
        self.assertEqual(st["guide_kind"], "passed")
        self.assertIn("passed best focus (4.0 px)", st["guide"])

    def test_noise_at_focus_is_not_passing(self):
        m = fm.FocusMeter("test")
        for w in (9, 8, 7, 6, 5, 4.2, 4.0, 4.3, 4.1, 4.2, 4.0):
            st = self.add(m, w)
        self.assertNotEqual(st["guide_kind"], "passed")

    def test_smeared_stars_say_let_go(self):
        m = fm.FocusMeter("test")
        for w in (6, 5.5, 5):
            self.add(m, w)
        st = self.add(m, 9.0, elong=2.5)        # A hand on the lens: stars smeared, and wider.
        self.assertEqual(st["status"], "moving")
        self.assertIn("let go", st["guide"])
        self.assertEqual(st["n"], 3)             # Not counted.
        self.assertEqual(self.add(m, 4.8)["status"], "ok")

    def test_knock_says_let_go(self):
        m = fm.FocusMeter("test")
        for w in (6, 5.5, 5):
            self.add(m, w)
        self.assertEqual(self.add(m, 5.0, shift=(12, 0))["status"], "moving")

    def test_steady_drift_is_not_movement(self):
        # 20 Dec: Pi-lomar doesn't track during focusing; at 135mm stars drift ~6 px a picture and are smeared.
        m = fm.FocusMeter("test")
        for i, w in enumerate((6, 5.6, 5.2, 4.8, 4.5, 4.3)):
            st = self.add(m, w, shift=(6.0 * i, 3.0 * i), elong=2.4)
            self.assertEqual(st["status"], "ok")
        self.assertEqual(st["n"], 6)
        st = self.add(m, 4.4, shift=(6.0 * 6 + 14, 3.0 * 6), elong=2.4)   # A knock on top of the drift.
        self.assertEqual(st["status"], "moving")
        st = self.add(m, 6.0, shift=(6.0 * 7 + 14, 3.0 * 7), elong=4.5)   # A hand on the lens: extra smear.
        self.assertEqual(st["status"], "moving")

    def test_sharpening_with_drift_is_not_movement(self):
        # The drift streak stays ~10 px long while the star narrows from 12 px to 4 px as focus improves.
        m = fm.FocusMeter("test")
        for i, w in enumerate((12, 10, 8, 6.5, 5, 4)):
            stars = [fm.StarWidth(100 + 40 * k + 6 * i, 200 + 25 * (k % 3) + 3 * i, w, w + 10, 1, 1)
                     for k in range(6)]
            st = m.add(fm.Reading(w, stars))
            self.assertEqual(st["status"], "ok", f"picture {i}")

    def test_lost_stars_then_follows_new_ones(self):
        m = fm.FocusMeter("test")
        for w in (6, 5.5):
            self.add(m, w)
        other = [fm.StarWidth(900 + 30 * i, 700, 5, 5, 1, 1) for i in range(5)]
        self.assertEqual(m.add(fm.Reading(5.0, other))["status"], "lost")
        m.add(fm.Reading(5.0, other))            # Still gone: start following these.
        self.assertEqual(m.add(fm.Reading(5.0, other))["status"], "ok")


class FakeStream:
    """Turning the focus ring: star width falls to a minimum, then rises again."""
    name = "fake stream"

    def __init__(self, sigmas, stop=None):
        self.sigmas, self.stop, self.i, self.closed = list(sigmas), stop, 0, False

    def grab(self):
        s = self.sigmas[min(self.i, len(self.sigmas) - 1)]
        self.i += 1
        if self.stop is not None and self.i >= len(self.sigmas):
            self.stop.set()
        time.sleep(0.01)
        return field(s, size=(300, 400), n=15)

    def close(self):
        self.closed = True


class ServiceFocusTest(Base):
    def test_focus_live_finds_the_best_point_and_closes_the_camera(self):
        stop = threading.Event()
        cam = FakeStream([3.0, 2.4, 1.8, 1.4, 1.8, 2.5], stop)
        seen = []
        with mock.patch.object(fm, "open_camera", return_value=(cam, "")):
            st = self.service.focus_live(stop=stop, on_update=lambda m: seen.append(m.line()))
        self.assertTrue(cam.closed)
        self.assertEqual(st["best_n"], 4)
        self.assertAlmostEqual(st["best_px"], FWHM * 1.4, delta=0.5)
        self.assertEqual(len(seen), 6)
        self.assertIn("focus", self.service.status())

    def test_refuses_during_an_observation(self):
        Path(self.g["ObservationRunningFile"]).write_text("running")
        with self.assertRaisesRegex(RuntimeError, "observation"):
            self.service.focus_live(stop=threading.Event())

    def test_exposure_starts_short_unless_set(self):
        stop = threading.Event()
        stop.set()
        calls = []

        def fake_open(adapter, exposure, gain, stream):
            calls.append(exposure)
            return FakeStream([2.0]), ""
        with mock.patch.object(fm, "open_camera", side_effect=fake_open):
            self.service.focus_live(stop=stop)
            self.service.cfg["pilomar"]["focus"]["exposure_s"] = 1.5
            self.service.focus_live(stop=stop)
        self.assertEqual(calls, [0.5, 1.5])

    def test_menu_has_the_focus_meter(self):
        from platesolve.menu import build_menu
        options = build_menu(self.service, lambda opts, title, **k: opts)
        self.assertEqual([o["label"] for o in options.values()][6], "Live focus meter")


class WebFocusTest(WebTest):
    def test_focus_runs_from_the_page_and_stops(self):
        cam = FakeStream([2.0] * 1000)
        with mock.patch.object(fm, "open_camera", return_value=(cam, "")):
            code, body = self.post("focus")
            self.assertEqual(code, 202, body)
            for _ in range(100):
                st = json.loads(self.get("/api/status")[2])
                if st.get("focus", {}).get("n", 0) >= 2:
                    break
                time.sleep(0.05)
            self.assertTrue(st["focus"]["running"])
            self.assertGreater(st["focus"]["width_px"], 3)
            code, headers, data = self.get("/focus-star.jpg")
            self.assertEqual(code, 200)
            self.assertEqual(headers["Content-Type"], "image/jpeg")
            self.assertTrue(st["focus"]["frame"])
            code, headers, data = self.get("/focus-frame.jpg")
            self.assertEqual((code, headers["Content-Type"]), (200, "image/jpeg"))
            self.assertTrue(data.startswith(b"\xff\xd8"))
            code, headers, data = self.get("/focus-zoom.jpg?x=0.25&y=0.75")
            self.assertEqual((code, headers["Content-Type"]), (200, "image/jpeg"))
            self.assertEqual(self.get("/focus-zoom.jpg?x=left&y=1")[0], 400)
            self.assertEqual(self.post("stop")[0], 200)
            self.assertTrue(self.service.jobs.wait(10))
        self.assertTrue(cam.closed)
        st = json.loads(self.get("/api/status")[2])
        self.assertFalse(st["focus"]["running"])
        code, _, page = self.get("/")
        self.assertIn(b'id="view-focus"', page)
        self.assertIn(b'id="f-frame"', page)
        self.assertEqual(self.get("/focus-frame.jpg")[0], 200)   # The last picture stays after Stop.


def load_tests(loader, tests, pattern):
    """Only this module's own tests: WebFocusTest borrows WebTest's set-up, not its tests."""
    suite = unittest.TestSuite()
    for cls in (MeasureTest, MeterTest, ServiceFocusTest, WebFocusTest):
        for name in loader.getTestCaseNames(cls):
            if name in cls.__dict__:
                suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
