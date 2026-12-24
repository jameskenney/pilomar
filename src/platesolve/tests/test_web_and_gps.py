import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve.gps import NmeaState, checksum_ok, describe_dop, with_checksum  # noqa: E402
from platesolve.pilomar_adapter import PilomarAdapter  # noqa: E402
from platesolve.service import PlateSolveService  # noqa: E402
from platesolve.tests.fake_pilomar_globals import FakeSolver, make_globals  # noqa: E402
from platesolve.web.server import WebServer  # noqa: E402

GGA = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
RMC = "$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A"


class GpsTest(unittest.TestCase):
    def test_checksums(self):
        self.assertTrue(checksum_ok(GGA))
        self.assertFalse(checksum_ok(GGA.replace("4807", "4808")))
        self.assertTrue(checksum_ok(with_checksum(b"PMTK220,1000").decode().strip()))

    def test_fix_and_clock(self):
        s = NmeaState()
        self.assertTrue(s.feed(GGA))
        received = datetime(1994, 3, 23, 12, 35, 22, tzinfo=timezone.utc)
        self.assertTrue(s.feed(RMC, received=received))
        f = s.fix()
        self.assertTrue(f["has_fix"])
        self.assertAlmostEqual(f["lat_deg"], 48.1173, places=4)
        self.assertAlmostEqual(f["lon_deg"], 11.516667, places=4)
        self.assertEqual(f["satellites"], 8)
        self.assertEqual(f["precision"], "ideal")
        self.assertAlmostEqual(f["clock_offset_s"], 3.0)

    def test_west_and_south_are_negative(self):
        body = "GPGGA,010203,3527.480,N,09723.400,W,1,07,1.4,380.0,M,,M,,"
        s = NmeaState()
        s.feed(with_checksum(body.encode()).decode())
        self.assertAlmostEqual(s.lat_deg, 35.458, places=3)
        self.assertAlmostEqual(s.lon_deg, -97.39, places=3)
        self.assertEqual(describe_dop(1.4), "excellent")

    def test_no_fix_and_garbage(self):
        s = NmeaState()
        s.feed(with_checksum(b"GPGGA,010203,,,,,0,00,,,M,,M,,").decode())
        self.assertFalse(s.fix()["has_fix"])
        self.assertFalse(s.feed("garbage"))
        self.assertFalse(s.feed("$GPGGA,1,2*00"))
        self.assertEqual(s.bad_checksums, 1)


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.g = make_globals(root)
        cfgdir = root / "data" / "platesolve"
        cfgdir.mkdir(parents=True)
        (cfgdir / "config.json").write_text(json.dumps({
            "centering": {"settle_s": 0}, "web": {"host": "127.0.0.1", "port": 0}}))
        (root / "fonts" / "Asap").mkdir(parents=True)
        (root / "fonts" / "Asap" / "Asap-Regular.ttf").write_bytes(b"font")
        self.service = PlateSolveService(PilomarAdapter(self.g))
        cam = self.g["CameraInUse"]
        self.service.make_solver = lambda cfg, workdir: FakeSolver(cam)
        self.web = WebServer(self.service)
        self.web.start()
        self.base = f"http://127.0.0.1:{self.web.httpd.server_address[1]}"

    def tearDown(self):
        self.web.stop()
        self.service.jobs.wait(5)
        self.tmp.cleanup()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=5) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def post(self, action, body=None, headers=None, raw=None):
        h = {"Content-Type": "application/json", "X-Pilomar": "1"}
        h.update(headers or {})
        data = raw if raw is not None else json.dumps(body or {}).encode()
        req = urllib.request.Request(self.base + "/api/" + action, data=data, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def wait_job(self):
        self.assertTrue(self.service.jobs.wait(10))
        return self.service.jobs.current

    def test_page_and_status(self):
        code, headers, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Pi-lomar", body)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        for path in ("/app.js", "/style.css", "/favicon.svg", "/fonts/Asap-Regular.ttf"):
            self.assertEqual(self.get(path)[0], 200, path)
        self.assertEqual(self.get("/fonts/../../etc/passwd")[0], 404)
        code, _, body = self.get("/api/status")
        st = json.loads(body)
        self.assertEqual(code, 200)
        self.assertIn("az_deg", st)

    def test_other_sites_cannot_post(self):
        code, _ = self.post("centre", headers={"X-Pilomar": ""})
        self.assertEqual(code, 403)
        code, _ = self.post("centre", headers={"Content-Type": "text/plain"})
        self.assertEqual(code, 403)
        code, _ = self.post("centre", raw=b"x" * 20000)
        self.assertEqual(code, 413)

    def test_pin_guards_moves_but_never_stop(self):
        self.service.cfg["web"]["control_pin"] = "4321"
        code, body = self.post("nudge", {"d_az": 0.5})
        self.assertEqual((code, body.get("pin")), (401, True))
        code, body = self.post("nudge", {"d_az": 0.5}, headers={"X-Pilomar-Pin": "0000"})
        self.assertEqual(code, 401)
        code, _ = self.post("stop")
        self.assertEqual(code, 200)
        code, body = self.post("nudge", {"d_az": 0.5}, headers={"X-Pilomar-Pin": "4321"})
        self.assertEqual(code, 202, body)
        self.assertEqual(self.wait_job().state, "done")

    def test_goto_centre_job_runs_and_asks_about_the_session(self):
        self.g["_images"] = "light=3"
        code, body = self.post("goto", {"target": "37.95 89.264", "centre": True})
        self.assertEqual((code, body.get("confirm")), (409, "session"))
        code, body = self.post("goto", {"target": "37.95 89.264", "centre": True, "session_complete": True})
        self.assertEqual(code, 202, body)
        job = self.wait_job()
        self.assertEqual(job.state, "done", job.to_dict())
        self.assertTrue(job.result["centre"]["success"])
        self.assertTrue(any("Tune" in line for line in job.log))
        code, _, img = self.get("/solution-picture")
        self.assertEqual(code, 200)

    def test_busy_terminal_makes_the_page_wait(self):
        self.service.gate.acquire("terminal")
        try:
            code, body = self.post("centre")
            self.assertEqual(code, 409)
            self.assertIn("terminal", body["error"])
            self.assertEqual(self.post("stop")[0], 200)  # Stop still works.
        finally:
            self.service.gate.release()

    def test_pictures_stay_inside_the_data_folder(self):
        self.service.goto(name="37.95 89.264", centre=False)
        import cv2
        import numpy as np
        jpg, _ = self.service.adapter.capture(1, 8)
        cv2.imwrite(str(jpg), np.zeros((600, 800, 3), np.uint8))
        rel = str(jpg.relative_to(self.service.adapter.data_root))
        sessions = json.loads(self.get("/api/pictures")[2])
        self.assertTrue(sessions)
        listed = json.loads(self.get("/api/session?dir=" + sessions[0]["dir"])[2])
        self.assertIn(rel, [p["path"] for p in listed])
        self.assertEqual(self.get("/picture?path=" + rel)[0], 200)
        code, _, thumb = self.get("/thumb?path=" + rel)
        self.assertEqual(code, 200)
        self.assertLess(len(thumb), jpg.stat().st_size + 1)
        outside = Path(self.tmp.name) / "secret.jpg"
        outside.write_bytes(b"secret")
        for bad in ("../secret.jpg", str(outside), "../../../../etc/passwd", "campaign_x/../../secret.jpg"):
            self.assertEqual(self.get("/picture?path=" + urllib.request.quote(bad))[0], 404, bad)
        self.assertEqual(json.loads(self.get("/api/session?dir=..")[2]), [])

    def test_darks_saved_as_raw_files_only_are_counted(self):
        self.service.goto(name="37.95 89.264", centre=False)
        d = self.service.adapter.data_root / "campaign_m31_e10.0s" / "session_20261224031857" / "dark"
        d.mkdir(parents=True)
        for name in ("dark_1.dng", "dark_2.dng", "dark_2.jpg"):     # An older dark with both counts once.
            (d / name).write_bytes(b"x")
        sessions = json.loads(self.get("/api/pictures")[2])
        self.assertEqual([s["folders"] for s in sessions if s["campaign"] == "m31_e10.0s"], [{"dark": 2}])

    def test_viewer_gets_a_1600px_copy(self):
        self.service.goto(name="37.95 89.264", centre=False)
        import cv2
        import numpy as np
        jpg, _ = self.service.adapter.capture(1, 8)
        rng = np.random.default_rng(1)
        cv2.imwrite(str(jpg), rng.integers(0, 255, (3040, 4056, 3), dtype=np.uint8))   # A full-size HQ frame.
        rel = str(jpg.relative_to(self.service.adapter.data_root))
        code, _, data = self.get("/view?path=" + rel)
        self.assertEqual(code, 200)
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(max(img.shape[:2]), 1600)
        self.assertEqual(self.get("/view?path=" + urllib.request.quote("../secret.jpg"))[0], 404)

    def test_observation_keys(self):
        code, body = self.post("key", {"key": "p"})
        self.assertEqual(code, 409)
        Path(self.g["ObservationRunningFile"]).write_text("x")
        self.assertEqual(self.post("key", {"key": "rm -rf"})[0], 400)
        self.assertEqual(self.post("key", {"key": "p"})[0], 200)
        self.assertEqual(self.service.adapter.remote_keys.popleft(), "p")

    def test_unknown_action(self):
        self.assertEqual(self.post("format-disk")[0], 404)


if __name__ == "__main__":
    unittest.main()
