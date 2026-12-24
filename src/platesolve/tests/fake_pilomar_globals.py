"""A stand-in for pilomar.py's module globals, for testing the adapter without hardware.

It copies the behaviour the adapter relies on, as read from Pi-lomar 1.3.0:
* motorcontrol.TunePosition() sends a command and returns at once; the
  command number stays in OpenTuneCommands until the microcontroller's
  acknowledgement arrives (here: a short timer).
* Tune moves the camera physically but leaves CurrentAngle (the logical
  position) unchanged. GOTO sets CurrentAngle to the target.
* CameraInUse.CaptureSet() writes a jpg and sets Lastjpg and CaptureStart.
* RadecObject(prechosen=...) parses 'ra h m s dec d m s name' like Pi-lomar.

The 'sky' is simple: the camera really points at the logical position plus a
fixed mount error plus every Tune made so far. A FakeSolver reports that.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from platesolve.engine import astro
from platesolve.engine.solvers import Solver
from platesolve.engine.wcs import solution_from_header

SPD = 384000 / 360.0  # steps per degree


class Log:
    def __init__(self):
        self.lines = []

    def Log(self, *items, level="info", terminal=True):
        self.lines.append(" ".join(str(i) for i in items))


class Folders:
    def __init__(self, root: Path):
        self.root = root

    def GetPath(self, key):
        return str(self.root / "data")

    def PrepFile(self, key, filename):
        d = self.root / "data" / "campaign_test_e1.0s" / "session_1" / key
        d.mkdir(parents=True, exist_ok=True)
        return str(d / filename)


class Params:
    TrajectoryWindow = 1200
    UseDynamicTrajectoryPeriods = True

    def __init__(self):
        self.HomeLat, self.HomeLon = "35.47 N", "97.52 W"
        self.RequireRestart = False
        self.CameraEnabled = True
        self.LensLength = 16.0
        self._CameraTrackingCommand = ("rpicam-still --output {&output} --timeout 1 --nopreview "
                                       "--quality 100 --width {&width} --height {&height} "
                                       "--denoise off --shutter {&shutter}")
        self.LocationList = {}
        self.evaluated = 0
        # Like pilomar_params.json's CameraCommands (Pi-lomar 1.3.0 rpicam-still set, shortened).
        rp = "rpicam-still --output {&output} --timeout 1 --denoise off"
        self.CameraCommands = {"rpicam-still": {
            "light": rp + " --analoggain 16.0 --shutter {&shutter}",
            "dark": rp + " --analoggain 16.0 --shutter {&shutter}",
            "bias": rp + " --analoggain 16.0 --shutter {&shutter}",
            "flat": rp + " --analoggain 16.0",
            "darkflat": rp + " --analoggain 16.0 --shutter {&shutter}",
            "auto": rp,
            "tracking": rp + " --shutter {&shutter}",
            "rawswitch": "--raw"}}
        self.CameraDriver = "rpicam-still"
        self.ParamFileName = None
        self.saves = 0
        self.SetCameraDriver(self.CameraDriver)

    def SetCameraDriver(self, driver):
        c = self.CameraCommands[driver]
        self.CameraDriver = driver
        self._CameraLightCommand, self._CameraDarkCommand = c["light"], c["dark"]
        self._CameraBiasCommand, self._CameraFlatCommand = c["bias"], c["flat"]
        self._CameraDarkFlatCommand = c["darkflat"]

    def SaveAttributes(self, filename):
        self.saves += 1

    def EvaluateHomeLocation(self):
        self.evaluated += 1


class Sky:
    """Where the camera really points."""

    def __init__(self, err_az=0.6, err_alt=-0.35):
        self.err_az, self.err_alt = err_az, err_alt
        self.tune_az = self.tune_alt = 0.0
        self.site = astro.Site(35.47, -97.52, 0)


class Motor:
    def __init__(self, name, sky: Sky, axis: str, angle: float):
        self.MotorName = name
        self.CurrentAngle = angle
        self.OpenTuneCommands = []
        self.count = 0
        self.sky, self.axis = sky, axis
        self.tunes = []
        self.ack_delay = 0.05
        self.never_ack = False

    def AngleToStep(self, deg=0.0):
        return int(round(deg * SPD))

    def TunePosition(self, delta):
        self.count += 1
        n = self.count
        self.OpenTuneCommands.append(n)
        self.tunes.append(delta)
        if self.never_ack:
            return

        def ack():
            time.sleep(self.ack_delay)
            if self.axis == "az":
                self.sky.tune_az += delta / SPD
            else:
                self.sky.tune_alt += delta / SPD
            self.OpenTuneCommands.remove(n)
        threading.Thread(target=ack, daemon=True).start()


class Target:
    def __init__(self, name, ra=None, dec=None, sky=None):
        self.Name = name
        self.ra, self.dec, self.sky = ra, dec, sky
        self.home_set = 0

    def RaDecDegrees(self):
        return self.ra, self.dec

    def AzAltDegrees(self):
        alt, az = astro.j2000_to_altaz(self.ra, self.dec, self.sky.site, astro.utcnow())
        return az, alt

    def SetHome(self):
        self.home_set += 1


class Session:
    def __init__(self, sky):
        self.Target = Target("moon", 10.0, 10.0, sky)
        self.stops = 0

    def StopMotors(self):
        self.stops += 1


class Camera:
    def __init__(self, g):
        self.g = g
        self.Lastjpg = None
        self.CaptureStart = None
        self.ExposureSeconds = 1.0
        self.commands = []
        self.truth = {}

    def SetImageType(self, t):
        self.imagetype = t

    def SetObservationParameters(self):
        pass

    def CaptureSet(self, file_root, batch_size, camera_command, tempfile=False, terminal=True,
                   cleanup=True, astrotime=None):
        self.commands.append(camera_command)
        self.CaptureStart = datetime.now(timezone.utc)
        out = file_root + self.CaptureStart.strftime("%Y%m%d%H%M%S%f") + "_00.jpg"
        Path(out).write_bytes(b"fake jpg")
        g = self.g
        sky = g["_sky"]
        az = g["MotorControls"][0].CurrentAngle + sky.err_az + sky.tune_az
        alt = g["MotorControls"][1].CurrentAngle + sky.err_alt + sky.tune_alt
        self.truth[Path(out).name] = astro.altaz_to_j2000(alt, az, sky.site, self.CaptureStart)
        self.Lastjpg = out
        return True


class FakeSolver(Solver):
    name = "fake"

    def __init__(self, camera: Camera):
        self.camera = camera

    def available(self):
        return True

    def solve(self, image, hint=None):
        ra, dec = self.camera.truth[Path(image).name]
        s = 40.0 / 3600
        hdr = {"CRVAL1": ra, "CRVAL2": dec, "CRPIX1": 1014.5, "CRPIX2": 760.5,
               "CD1_1": -s, "CD1_2": 0.0, "CD2_1": 0.0, "CD2_2": -s, "IMAGEW": 2028, "IMAGEH": 1520}
        sol = solution_from_header(hdr, solver=self.name, image=str(image), y_down=True)
        sol.solve_seconds = 0.0
        return sol


def make_globals(root: Path) -> dict:
    sky = Sky()
    g: dict = {"_sky": sky}
    g["ProjectRoot"] = str(root)
    (root / "data").mkdir(parents=True, exist_ok=True)
    g["FolderHandler"] = Folders(root)
    g["MainLog"] = Log()
    g["Parameters"] = Params()
    g["NAME_AZIMUTH"], g["NAME_ALTITUDE"] = "azimuth", "altitude"
    g["MotorControls"] = [Motor("azimuth", sky, "az", 180.0), Motor("altitude", sky, "alt", 0.0)]

    class Drift:
        resets = 0

        def Reset(self):
            Drift.resets += 1
    g["DriftTracker"] = Drift()
    g["ObsSession"] = Session(sky)
    g["CameraInUse"] = Camera(g)
    g["_images"] = None
    g["ImageCount_Session"] = lambda: g["_images"] or "None"
    g["_folders"] = []
    g["DefineSessionFolders"] = lambda name, exp: g["_folders"].append(name)
    g["DocumentSession"] = lambda: None
    g["ObservationRunningFile"] = str(root / "data" / "observationrunningflag.txt")
    g["_check_answer"] = True
    g["CheckImageSet"] = lambda: g["_check_answer"]

    def RadecObject(prechosen=None):
        li = prechosen.lower().split()
        assert li[0] == "ra" and li[4] == "dec", prechosen
        rah, ram, ras = int(li[1]), int(li[2]), float(li[3])
        ded, dem, des = int(li[5]), int(li[6]), float(li[7])
        assert 0 <= rah <= 23 and 0 <= ram <= 59 and 0 <= ras < 60, prechosen
        assert -90 <= ded <= 90 and -60 < dem < 60 and -60 < des < 60, prechosen
        neg = ded < 0 or dem < 0 or des < 0 or li[5].startswith("-")
        ra = (rah + ram / 60 + ras / 3600) * 15
        dec = abs(ded) + abs(dem) / 60 + abs(des) / 3600
        return Target(li[8], ra, -dec if neg else dec, sky)
    g["RadecObject"] = RadecObject

    def ChooseSolar(prechosen=None):
        return Target(prechosen, 120.0, 20.0, sky) if prechosen else None
    g["ChooseSolar"] = ChooseSolar

    g["_gotos"] = []

    def GoToTarget(t):
        az, alt = t.AzAltDegrees()
        g["MotorControls"][0].CurrentAngle = az
        g["MotorControls"][1].CurrentAngle = alt
        g["_gotos"].append(t.Name)
        return True
    g["GoToTarget"] = GoToTarget

    def HomePosition():
        g["MotorControls"][0].CurrentAngle = 180.0
        g["MotorControls"][1].CurrentAngle = 0.0
    g["HomePosition"] = HomePosition
    return g
