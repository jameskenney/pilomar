"""The Focus tab: the live picture, zooming in on a star, and the automatic exposure."""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve import focus as fm, live_view as lv  # noqa: E402
from platesolve.tests.test_web_and_gps import WebTest  # noqa: E402


def sky(stars=(), size=(1200, 1600), level=12, seed=1):
    """A night picture. stars: (x, y, brightness, width)."""
    img = np.random.default_rng(seed).normal(level, 1.2, size)
    ys, xs = np.mgrid[0:size[0], 0:size[1]]
    for x, y, b, s in stars:
        img += b * np.exp(-((xs - x) ** 2 + (ys - y) ** 2) / (2 * s * s))
    return np.clip(img, 0, 255).astype(np.uint8)


def dots(x, y, spread, b=180):
    """A Hartmann mask's three dots round (x, y)."""
    return [(x, y - spread, b, 3), (x - spread * .87, y + spread / 2, b, 3), (x + spread * .87, y + spread / 2, b, 3)]


def decode(jpeg):
    return cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)


class PictureTest(unittest.TestCase):
    def test_whole_picture_keeps_sharp_stars(self):
        small = decode(lv.whole(sky([(800, 600, 200, 1.2)])))
        self.assertEqual(small.shape, (400, 533))
        self.assertGreater(int(small.max()), 200)
        self.assertLess(float(np.median(small)), 20)

    def test_daylight_is_shown_as_it_is(self):
        scene = np.tile(np.linspace(20, 230, 1600), (1200, 1)).astype(np.uint8)
        small = decode(lv.whole(scene))
        self.assertLess(small[200, 20], 40)
        self.assertTrue(100 < small[200, 266] < 160)

    def test_tap_near_a_star_centres_all_three_dots(self):
        v = lv.LiveView()
        v.show(sky(dots(900, 500, 20)))
        self.assertFalse(v.state()["zoomed"])
        n = v.n
        v.zoom((900 + 130) / 1600, (500 - 110) / 1200)          # A finger lands well off the star.
        self.assertTrue(v.state()["zoomed"])
        self.assertGreater(v.n, n)                               # Shown at once, without a new picture.
        self.assertLess(np.hypot(v.centre[0] - 900, v.centre[1] - 500), 3)
        close = decode(v.jpeg)
        self.assertEqual(close.shape, (lv.ZOOM_H * lv.ZOOM_SCALE, lv.ZOOM_W * lv.ZOOM_SCALE))
        _, blobs, stats, _ = cv2.connectedComponentsWithStats((close > 150).astype(np.uint8))
        self.assertEqual(int((stats[1:, 4] > 100).sum()), 3)

    def test_follows_a_drifting_star_then_goes_back(self):
        v = lv.LiveView()
        v.show(sky(dots(700, 500, 15)))
        v.zoom(700 / 1600, 500 / 1200)
        for i in range(1, 12):
            v.show(sky(dots(700 + 25 * i, 500, 15), seed=i))
        self.assertLess(abs(v.centre[0] - 975), 3)
        at = v.centre
        v.show(sky(seed=30))                                     # A cloud: stay there.
        self.assertEqual(v.centre, at)
        v.zoom_out()
        self.assertEqual(decode(v.jpeg).shape, (400, 533))

    def test_edges_and_empty_sky_are_no_error(self):
        v = lv.LiveView()
        with self.assertRaises(RuntimeError):
            v.zoom(0.5, 0.5)
        v.show(sky([(1597, 2, 200, 2)]))
        for x, y in ((0, 0), (1, 1), (1, 0), (-3, 7)):
            v.zoom(x, y)
            self.assertTrue(v.jpeg)


class ExposureTest(unittest.TestCase):
    def settle(self, picture, centre=None):
        e = lv.Exposure()
        for _ in range(60):
            e.judge(picture(e.seconds), centre)
        last = e.seconds
        for _ in range(9):
            e.judge(picture(e.seconds), centre)
        self.assertEqual(e.seconds, last, "the exposure keeps changing")
        return last

    def test_daylight_goes_short_and_dark_sky_long(self):
        self.assertLess(self.settle(lambda t: np.full((600, 800), min(255, int(200 * t / 0.002)), np.uint8)), 0.01)
        self.assertEqual(self.settle(lambda t: sky(size=(600, 800))), 2.0)

    def test_zoomed_dots_are_neither_burnt_out_nor_faint(self):
        for power in (150, 1500, 15000):
            def pic(t, power=power):
                return sky(dots(400, 300, 20, power * t), size=(600, 800))
            t = self.settle(pic, (400, 300))
            self.assertLessEqual(int((pic(t) >= 250).sum()), 80)
            self.assertGreater(int(pic(t).max()), 90)


class Camera:
    name = "fake"

    def __init__(self):
        self.closed, self.exposures = False, []

    def grab(self):
        time.sleep(0.01)
        return np.repeat(sky(dots(400, 300, 20), size=(600, 800))[:, :, None], 3, axis=2)

    def set_exposure(self, s):
        self.exposures.append(s)

    def close(self):
        self.closed = True


class WebLiveTest(WebTest):
    def test_start_zoom_and_stop(self):
        self.assertEqual(self.post("focus-zoom", {})[0], 409)                          # Not started.
        cam = Camera()
        with mock.patch.object(fm, "open_camera", return_value=(cam, "")):
            code, body = self.post("focus")
            self.assertEqual(code, 202, body)
            for _ in range(200):
                f = json.loads(self.get("/api/focus")[2])
                if f.get("n", 0) >= 2:
                    break
                time.sleep(0.05)
            self.assertTrue(f["running"] and f["picture"] and not f["zoomed"])
            code, headers, data = self.get("/focus.jpg")
            self.assertEqual((code, headers["Content-Type"], data[:2]), (200, "image/jpeg", b"\xff\xd8"))
            self.assertEqual(self.post("focus-zoom", {"x": 0.5, "y": 0.5})[0], 200)
            self.assertTrue(json.loads(self.get("/api/focus")[2])["zoomed"])
            self.assertEqual(self.post("focus-zoom", {})[0], 200)
            self.assertFalse(json.loads(self.get("/api/focus")[2])["zoomed"])
            self.assertEqual(self.post("stop")[0], 200)
            self.assertTrue(self.service.jobs.wait(10))
        self.assertTrue(cam.closed)
        f = json.loads(self.get("/api/focus")[2])
        self.assertFalse(f["running"] or f["picture"])
        self.assertEqual(self.get("/focus.jpg")[0], 404)

    def test_refuses_during_an_observation(self):
        Path(self.g["ObservationRunningFile"]).write_text("running")
        with self.assertRaisesRegex(RuntimeError, "observation"):
            self.service.live_view()


def load_tests(loader, tests, pattern):
    """Only this module's own tests: WebLiveTest borrows WebTest's set-up, not its tests."""
    suite = unittest.TestSuite()
    for case in (PictureTest, ExposureTest):
        suite.addTests(loader.loadTestsFromTestCase(case))
    for name in ("test_start_zoom_and_stop", "test_refuses_during_an_observation"):
        suite.addTest(WebLiveTest(name))
    return suite
