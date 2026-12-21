"""Step-by-step focusing (focus_steps.py): the V, the messages, automatic exposure and the page's calls."""
import json
import math
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve import focus as fm  # noqa: E402
from platesolve.focus_steps import Step, Steps  # noqa: E402
from platesolve.tests.test_focus import FakeStream, field  # noqa: E402
from platesolve.tests.test_web_and_gps import WebTest  # noqa: E402


class Person:
    """Someone at the telescope doing what the page says, with uneven turns, a slack ring and unsteady air."""

    SHARP = 1.8

    def __init__(self, seed, start, noise=0.05, uneven=0.3, slack=0.3):
        self.rng = np.random.default_rng(seed)
        self.t, self.ring, self.noise, self.uneven, self.slack = 0.0, start, noise, uneven, slack
        self.steps, self.way, self.log = Steps(now=lambda: self.t), 0, []

    def width(self, noisy=True):
        w = math.hypot(self.SHARP, 1.3 * self.ring)       # One turn from best: 2.2 px; two: 3.2 px.
        return w * (1 + self.rng.normal(0, self.noise)) if noisy else w

    def measure(self, turned):
        self.steps.start(turned, 0.5)
        while self.steps.busy:
            self.t += 0.7
            self.steps.feed(self.width())

    def turn(self, way, size=1.0):
        size *= 1 + self.rng.uniform(-self.uneven, self.uneven)
        if self.way and way != self.way:
            size -= self.slack                            # The ring moves a little before the lens does.
        self.way = way
        self.ring += way * size

    def focus(self, most=25):
        self.measure(0)
        for n in range(1, most):
            text, kind = self.steps.verdict()
            self.log.append((round(self.ring, 2), text))
            if kind == "good":
                return n
            m = re.search(r"\b(left|right)\b", text)
            way = {"left": -1, "right": 1}[m.group(1)] if m else 1
            self.turn(way, 0.4 if "touch" in text else 1.0)
            self.measure(way)
        return None


class StepsTest(unittest.TestCase):
    def test_following_the_messages_ends_in_focus(self):
        counts = []
        for seed in range(150):
            start = np.random.default_rng(1000 + seed).uniform(-5, 5)
            p = Person(seed, start)
            n = p.focus()
            self.assertIsNotNone(n, (seed, start, p.log))
            self.assertLess(p.width(noisy=False), 1.3 * p.SHARP, (seed, start, p.log))
            counts.append(len(p.steps.points))
        self.assertLess(np.median(counts), 14)

    def test_in_focus_needs_both_sides(self):
        s = Steps(now=lambda: 0.0)
        for x, w in ((0, 5.0), (1, 3.0), (2, 1.9)):
            s.points.append(Step(x, w, 0.05, 5))
        text, kind = s.verdict()
        self.assertEqual(kind, "better")
        self.assertIn("Keep turning right", text)
        s.points.append(Step(3, 3.1, 0.05, 5))
        text, kind = s.verdict()
        self.assertEqual(kind, "passed")
        self.assertIn("Turn left. Best is about 1 turn back", text)
        self.assertAlmostEqual(s.fit()["x0"], 2.0, delta=0.5)
        s.points.append(Step(2, 1.95, 0.05, 5))
        self.assertEqual(s.verdict()[1], "good")

    def test_wrong_way_first(self):
        s = Steps(now=lambda: 0.0)
        s.points = [Step(0, 3.0, 0.05, 5), Step(1, 4.0, 0.05, 5)]
        self.assertIn("Turn left", s.verdict()[0])

    def test_pictures_before_the_ring_settled_dont_count(self):
        t = [0.0]
        s = Steps(now=lambda: t[0])
        s.start(0, 0.5)
        for i in range(12):
            t[0] += 0.5
            got = s.feed(9.0 if t[0] < 2.0 else 2.0)
            if got:
                break
        self.assertEqual((got.width, got.pictures), (2.0, Steps.PICTURES))

    def test_unmeasurable_step_says_so_and_adds_no_dot(self):
        t = [0.0]
        s = Steps(now=lambda: t[0])
        s.start(1, 0.5)
        while s.busy:
            t[0] += 1.0
            s.feed(None)
        self.assertEqual(s.points, [])
        self.assertIn("Tap again", s.verdict()[0])


class LiveTest(unittest.TestCase):
    def test_live_message_only_claims_focus_after_both_sides(self):
        m = fm.FocusMeter()

        def show(w):
            m.add(fm.Reading(w, [fm.StarWidth(100.0, 100.0, w, w, 900.0, 200.0)]))
        for w in (5, 4, 3.2, 2.5, 2.1, 2.0, 2.0, 2.0, 2.0, 2.0):
            show(w)
        self.assertIn("to be sure", m.guide()[0])
        for w in (2.6, 2.8, 2.9, 2.5, 2.1, 2.0, 2.0, 2.0, 2.0, 2.0):
            show(w)
        self.assertEqual(m.guide()[1], "good")


class ExposureTest(unittest.TestCase):
    @staticmethod
    def reading(n, skipped=0):
        s = fm.StarWidth(1.0, 1.0, 2.0, 2.0, 100.0, 100.0)
        return fm.Reading(2.0 if n >= 3 else None, [s] * n, 20, 2, skipped)

    def test_longer_with_too_few_stars_then_shorter_again(self):
        a = fm.AutoExposure()
        self.assertEqual([a.vote(self.reading(0)) for _ in range(6)], [None, None, 1.0, None, None, 2.0])
        self.assertTrue(all(a.vote(self.reading(0)) is None for _ in range(10)))      # 2 s is the longest.
        self.assertIn(1.0, [a.vote(self.reading(8)) for _ in range(40)])

    def test_clipped_stars_shorten(self):
        a = fm.AutoExposure()
        self.assertEqual([a.vote(self.reading(1, skipped=9)) for _ in range(3)][-1], 0.25)

    def test_enough_stars_leaves_it_alone(self):
        a = fm.AutoExposure()
        self.assertTrue(all(a.vote(self.reading(5)) is None for _ in range(50)))


class PairTest(unittest.TestCase):
    def test_blurred_star_shows_dimmer_than_its_best(self):
        import cv2
        patches = []
        for sigma, peak in ((1.4, 150.0), (4.0, 150.0)):
            img = field(sigma, n=12, peak=peak)
            patches.append(fm.star_patch(img, max(fm.measure(img).stars, key=lambda s: s.flux)))
        best, soft = patches
        top = [cv2.imdecode(np.frombuffer(fm.patch_jpeg(p, best), np.uint8), 0).max() for p in (best, soft)]
        self.assertGreater(top[0], 240)
        self.assertLess(top[1], 0.6 * top[0])


class WebStepsTest(WebTest):
    def test_steps_from_the_page(self):
        cam = FakeStream([2.0] * 100000)
        self.assertEqual(self.post("focus-step", {"turned": "none"})[0], 409)      # Not started.
        with mock.patch.object(fm, "open_camera", return_value=(cam, "")), \
                mock.patch.object(Steps, "SETTLE_S", 0.1):
            self.assertEqual(self.post("focus")[0], 202)

            def meter(ready):
                for _ in range(200):
                    f = json.loads(self.get("/api/focus")[2])
                    if f and ready(f):
                        return f
                    time.sleep(0.05)
                self.fail(f)
            meter(lambda f: f["n"] >= 3)
            for turned, x in (("none", 0), ("right", 1), ("left", 0)):
                self.assertEqual(self.post("focus-step", {"turned": turned})[0], 200)
                self.assertEqual(self.post("focus-step", {"turned": turned})[0], 409)   # Still measuring.
                f = meter(lambda f: not f["steps"]["busy"])
                self.assertEqual(f["steps"]["points"][-1]["x"], x)
            self.assertTrue(f["pair"])
            for name in ("now", "best"):
                code, headers, data = self.get(f"/focus-{name}.jpg")
                self.assertEqual((code, data[:2]), (200, b"\xff\xd8"))
            self.assertEqual(self.post("focus-step", {"turned": "up"})[0], 409)
            self.post("focus-step", {"turned": "clear"})
            self.assertEqual(json.loads(self.get("/api/focus")[2])["steps"]["points"], [])
            self.post("stop")
            self.assertTrue(self.service.jobs.wait(10))


def load_tests(loader, tests, pattern):
    """Only this module's own tests: WebStepsTest borrows WebTest's set-up, not its tests."""
    suite = unittest.TestSuite()
    for cls in (StepsTest, LiveTest, ExposureTest, PairTest, WebStepsTest):
        for name in loader.getTestCaseNames(cls):
            if name in cls.__dict__:
                suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
