"""The only code that knows Pi-lomar's internals.

pilomar.py calls three hooks (each a single line):

    import platesolve.pilomar_adapter as PlateSolveHooks  # before MainMenu is created
    PlateSolveHooks.install(globals())                     #   adds "Plate solve tools"
    PlateSolveHooks.attach(MainMenu)                       # after MainMenu is created
    keypress = PlateSolveHooks.remote_keypress(keypress)   # in ObservationRun()'s keyboard check
    PlateSolveHooks.shutdown()                             # before Pi-lomar's own cleanup

Everything else in the platesolve folder talks to Pi-lomar through the
``PilomarAdapter`` class below, so a future Pi-lomar release that renames
something only needs changes here. Each lookup goes through ``_g()``, which
raises a clear error naming the missing piece instead of a NameError deep
inside a plate solve.
"""

from __future__ import annotations

import collections
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .engine.astro import Site
from .engine.mount import Correction, Mount
from .engine.camera import CaptureError, Source
from .engine.pilomar_bridge import parse_lat_lon


class PilomarMissing(RuntimeError):
    """Pi-lomar doesn't have something this code expects (a different version?)."""


SOLAR_NAMES = ["sun", "mercury", "venus", "moon", "mars", "jupiter", "saturn", "uranus",
               "neptune", "pluto"]  # ChooseSolar()'s AvailableTargets in Pi-lomar 1.3.0.


class PilomarAdapter:
    def __init__(self, g: dict):
        self.g = g  # pilomar.py's module globals.
        self.remote_keys: collections.deque[str] = collections.deque(maxlen=8)

    # ------------------------------------------------------------------ basics

    def _g(self, name: str):
        try:
            return self.g[name]
        except KeyError:
            raise PilomarMissing(f"Pi-lomar has no '{name}' (plate solving was written for 1.3.0)") from None

    @property
    def project_root(self) -> Path:
        return Path(self._g("ProjectRoot"))

    @property
    def data_root(self) -> Path:
        try:
            return Path(self._g("FolderHandler").GetPath("dataroot"))
        except Exception:
            return self.project_root / "data"

    def log(self, *items, level: str = "info") -> None:
        try:
            self._g("MainLog").Log(*items, level=level, terminal=False)
        except Exception:
            pass

    def require_restart(self) -> bool:
        return bool(getattr(self._g("Parameters"), "RequireRestart", False))

    # ------------------------------------------------------------------ site and motors

    def site(self) -> Site:
        p = self._g("Parameters")
        lat = parse_lat_lon(getattr(p, "HomeLat", None), "N", "S")
        lon = parse_lat_lon(getattr(p, "HomeLon", None), "E", "W")
        if lat is None or lon is None:
            raise RuntimeError("Pi-lomar's home location isn't set (Miscellaneous tools)")
        return Site(lat, lon, 0.0)

    def _motor(self, which: str):
        name = self._g("NAME_AZIMUTH" if which == "az" else "NAME_ALTITUDE")
        for m in self._g("MotorControls"):
            if m.MotorName == name:
                return m
        raise PilomarMissing(f"no {name} motor in MotorControls")

    def steps_per_degree(self) -> tuple[float, float]:
        return (float(self._motor("az").AngleToStep(1.0)) or 1066.67,
                float(self._motor("alt").AngleToStep(1.0)) or 1066.67)

    def steps_per_degree_exact(self) -> tuple[float, float]:
        """AngleToStep rounds to whole steps; a full turn gives the exact figure."""
        return (self._motor("az").AngleToStep(360.0) / 360.0,
                self._motor("alt").AngleToStep(360.0) / 360.0)

    def position(self) -> tuple[float, float]:
        """Where Pi-lomar thinks the camera points (azimuth, altitude). Tune moves don't change it."""
        return float(self._motor("az").CurrentAngle), float(self._motor("alt").CurrentAngle)

    def tune_steps(self, az_steps: int, alt_steps: int, timeout_s: float = 120.0,
                   cancelled=None) -> bool:
        """Tune both motors and wait until the microcontroller confirms each move.

        Same effect as Motor tools -> Tune: the motor turns, Pi-lomar's idea of
        the angle stays the same. Returns False if the moves weren't confirmed.
        """
        if self.require_restart():
            raise RuntimeError("Pi-lomar needs a restart before the motors can move (parameters changed)")
        moved = []
        for which, steps in (("az", int(az_steps)), ("alt", int(alt_steps))):
            if steps == 0:
                continue
            m = self._motor(which)
            if not getattr(m, "MotorConfigured", True):
                # Pi-lomar would log an error and send nothing; say so instead of waiting.
                raise RuntimeError(f"the {m.MotorName} motor isn't ready (no microcontroller link?)")
            self.log("platesolve: Tune", m.MotorName, steps, "steps")
            m.TunePosition(steps)
            moved.append(m)
        if not moved:
            return True
        deadline = time.monotonic() + timeout_s
        while any(len(m.OpenTuneCommands) > 0 for m in moved):
            if cancelled and cancelled():
                return False
            if time.monotonic() > deadline:
                self.log("platesolve: Tune not acknowledged within", timeout_s, "s", level="warning")
                return False
            time.sleep(0.2)
        try:
            self._g("DriftTracker").Reset()  # As Pi-lomar's own TunePosition() menu option does.
        except PilomarMissing:
            pass
        return True

    # ------------------------------------------------------------------ camera

    def camera_enabled(self) -> bool:
        return bool(getattr(self._g("Parameters"), "CameraEnabled", False))

    def camera_command(self, exposure_s: float, gain: float) -> str:
        """Pi-lomar's 'tracking' camera command for the active driver, with our exposure and gain."""
        cmd = self._g("Parameters")._CameraTrackingCommand
        cmd = cmd.replace("{&shutter}", str(int(round(exposure_s * 1_000_000))))
        if "--analoggain" in cmd:
            cmd = re.sub(r"--analoggain\s+\S+", f"--analoggain {gain:g}", cmd)
        elif " -ag " in cmd:
            cmd = re.sub(r" -ag\s+\S+", f" -ag {gain:g}", cmd)
        elif "rpicam" in cmd or "libcamera" in cmd:
            cmd += f" --analoggain {gain:g}"
        return cmd

    def capture(self, exposure_s: float, gain: float) -> tuple[Path, datetime]:
        """Take one picture with Pi-lomar's camera code. Returns (jpg, UTC at mid-exposure).

        With Pi-lomar's camera disabled, Pi-lomar draws a simulated star field
        instead, which plate-solves too: handy for testing indoors.
        """
        cam = self._g("CameraInUse")
        folders = self._g("FolderHandler")
        file_root = folders.PrepFile("preview", "platesolve_")
        cam.SetImageType("auto")
        cmd = self.camera_command(exposure_s, gain)
        self.log("platesolve: capture", cmd)
        cam.Lastjpg = None
        ok = cam.CaptureSet(file_root=file_root, batch_size=1, camera_command=cmd,
                            terminal=False, cleanup=False)
        jpg = getattr(cam, "Lastjpg", None)
        if not ok or not jpg or not Path(jpg).exists():
            raise CaptureError("Pi-lomar's camera didn't produce a picture (see Pi-lomar's log)")
        start = getattr(cam, "CaptureStart", None)
        if isinstance(start, datetime):
            when = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
            when = when + timedelta(seconds=exposure_s / 2)
        else:
            when = datetime.now(timezone.utc) - timedelta(seconds=exposure_s / 2)
        return Path(jpg), when

    # ------------------------------------------------------------------ targets

    def current_target(self) -> dict | None:
        try:
            t = self._g("ObsSession").Target
        except PilomarMissing:
            return None
        if t is None:
            return None
        out = {"name": getattr(t, "Name", "?")}
        try:
            out["ra_deg"], out["dec_deg"] = [float(v) for v in t.RaDecDegrees()]
            out["az_deg"], out["alt_deg"] = [float(v) for v in t.AzAltDegrees()]
        except Exception:
            pass
        return out

    def session_images(self) -> str | None:
        """Pi-lomar's image count for the current session ('light=12 dark=5'), or None."""
        try:
            text = self._g("ImageCount_Session")()
        except Exception:
            return None
        return None if not text or text == "None" else text

    def _select(self, obstarget):
        """SelectTarget() without its keyboard question (the caller asks it instead)."""
        if obstarget is None:
            raise RuntimeError("Pi-lomar couldn't create that target")
        sess, cam = self._g("ObsSession"), self._g("CameraInUse")
        sess.Target = obstarget
        cam.SetObservationParameters()
        self._g("DefineSessionFolders")(obstarget.Name, cam.ExposureSeconds)
        self._g("DocumentSession")()
        self._g("DriftTracker").Reset()
        self.log("platesolve: target set to", obstarget.Name)

    def ask_session_complete(self) -> bool:
        """Terminal only: Pi-lomar's own 'Is this session complete? [y/N]' question."""
        return bool(self._g("CheckImageSet")())

    @staticmethod
    def radec_definition(ra_deg: float, dec_deg: float, name: str) -> str:
        """Text for Pi-lomar's RA-DEC target prompt: 'ra hh mm ss.s dec dd mm ss name'."""
        ra_h = (ra_deg % 360.0) / 15.0
        h = int(ra_h)
        m = int((ra_h - h) * 60)
        s = round(((ra_h - h) * 60 - m) * 60, 2)
        if s >= 60:
            s, m = 0.0, m + 1
        if m >= 60:
            m, h = 0, (h + 1) % 24
        sign = "-" if dec_deg < 0 else ""
        d_abs = abs(dec_deg)
        d = int(d_abs)
        dm = int((d_abs - d) * 60)
        ds = round(((d_abs - d) * 60 - dm) * 60, 1)
        if ds >= 60:
            ds, dm = 0.0, dm + 1
        if dm >= 60:
            dm, d = 0, d + 1
        clean = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "target"
        # Pi-lomar makes every term negative if any is; give it the sign on each term.
        return (f"ra {h} {m} {s:.2f} dec {sign}{d} {sign}{dm} {sign}{ds:.1f} {clean}")

    def set_target_radec(self, ra_deg: float, dec_deg: float, name: str) -> None:
        line = self.radec_definition(ra_deg, dec_deg, name)
        self._select(self._g("RadecObject")(prechosen=line))

    def set_target_solar(self, name: str) -> None:
        name = name.lower()
        if name not in SOLAR_NAMES:
            raise RuntimeError(f"'{name}' isn't one of Pi-lomar's solar system targets")
        self._select(self._g("ChooseSolar")(prechosen=name))

    # ------------------------------------------------------------------ moving

    def goto_current(self) -> bool:
        if self.require_restart():
            raise RuntimeError("Pi-lomar needs a restart before the motors can move (parameters changed)")
        sess = self._g("ObsSession")
        result = self._g("GoToTarget")(sess.Target)
        return result is not False and result is not None

    def home(self) -> None:
        if self.require_restart():
            raise RuntimeError("Pi-lomar needs a restart before the motors can move (parameters changed)")
        self._g("HomePosition")()

    def observation_running(self) -> bool:
        try:
            return os.path.exists(self._g("ObservationRunningFile"))
        except PilomarMissing:
            return False

    def press_key(self, key: str) -> None:
        """Queue a key for Pi-lomar's observation screen (x = stop, p = preview...)."""
        self.remote_keys.append(key)

    def stop_motors(self) -> None:
        self._g("ObsSession").StopMotors()

    # ------------------------------------------------------------------ settings

    def set_home_location(self, lat_deg: float, lon_east_deg: float, label: str) -> tuple[str, str]:
        """Change Pi-lomar's home location as its own 'Change home location' option does."""
        p = self._g("Parameters")
        lat = f"{abs(lat_deg):.4f} {'N' if lat_deg >= 0 else 'S'}"
        lon = f"{abs(lon_east_deg):.4f} {'E' if lon_east_deg >= 0 else 'W'}"
        p.HomeLat, p.HomeLon = lat, lon
        try:
            p.LocationList[label] = {"HomeLat": lat, "HomeLon": lon}
        except Exception:
            pass
        p.EvaluateHomeLocation()
        try:
            self._g("ObsSession").Target.SetHome()
        except Exception:
            pass
        self.log("platesolve: home location set to", lat, lon, "from", label)
        return lat, lon

    def status_extra(self) -> dict:
        """Odds and ends for the status page; every item is optional."""
        out = {}
        p = self.g.get("Parameters")
        if p is not None:
            out["home"] = f"{getattr(p, 'HomeLat', '?')}, {getattr(p, 'HomeLon', '?')}"
            out["exposure_s"] = getattr(self.g.get("CameraInUse"), "ExposureSeconds", None)
        az = self.g.get("AzimuthControl")
        v = getattr(az, "VMotVolts", None) if az is not None else None
        if isinstance(v, (int, float)):
            out["motor_volts"] = round(float(v), 1)
        mctl = self.g.get("Mctl")
        v = getattr(mctl, "RemoteRestarts", None) if mctl is not None else None
        if isinstance(v, int):
            out["mctl_restarts"] = v
        return out


class PilomarMount(Mount):
    """Engine mount back end that drives Pi-lomar directly (no tmux, no typing)."""

    name = "pilomar"

    def __init__(self, cfg: dict, adapter: PilomarAdapter, cancelled=None, tune_timeout_s: float = 120.0):
        super().__init__(cfg)
        self.adapter = adapter
        self.cancelled = cancelled or (lambda: False)
        self.tune_timeout_s = tune_timeout_s
        self.last_goto_dir = None

    def apply(self, corr: Correction) -> bool:
        if self.cancelled():
            return False
        print(f"    Tune: azimuth {corr.az_steps:+d} steps, altitude {corr.alt_steps:+d} steps")
        return self.adapter.tune_steps(corr.az_steps, corr.alt_steps, self.tune_timeout_s, self.cancelled)

    def position(self):
        return self.adapter.position()

    def goto(self, target) -> bool:
        if self.cancelled():
            return False
        before = self.adapter.position()
        self.adapter.set_target_radec(target.ra_deg, target.dec_deg, target.id)
        print(f"    GOTO {target.id} ...")
        ok = self.adapter.goto_current()
        after = self.adapter.position()
        sign = lambda x: (x > 0.01) - (x < -0.01)
        self.last_goto_dir = (sign(after[0] - before[0]), sign(after[1] - before[1]))
        return ok and not self.cancelled()


class PilomarCameraSource(Source):
    """Engine picture source that uses Pi-lomar's own camera code."""

    def __init__(self, cfg: dict, adapter: PilomarAdapter):
        self.cfg = cfg
        self.adapter = adapter

    def capture(self):
        c = self.cfg["pilomar"]["capture"]
        return self.adapter.capture(float(c["exposure_s"]), float(c["gain"]))


# ---------------------------------------------------------------------- hooks used by pilomar.py

_service = None
_lock = threading.Lock()


def install(g: dict) -> None:
    """Add 'Plate solve tools' to Pi-lomar's main menu and start optional services.

    Never stops Pi-lomar from starting: any problem is printed and logged, and
    Pi-lomar carries on without plate solving.
    """
    global _service
    try:
        from .service import PlateSolveService
        from .menu import build_menu
        with _lock:
            adapter = PilomarAdapter(g)
            _service = PlateSolveService(adapter)
        options = g["MainMenuOptions"]
        options["PlateSolveMenu"] = {"label": "Plate solve tools",
                                     "call": build_menu(_service, g["proceduremenu"],
                                                        g.get("MENU_TITLE_FG"), g.get("MENU_TITLE_BG"))}
        goto = options.get("GotoTarget")
        if goto is not None and "postcall" not in goto:
            goto["postcall"] = _service.after_menu_goto
        _service.start_background()
    except Exception as e:  # Report and carry on: Pi-lomar must still start.
        _service = None
        print(f"Plate solving not available: {e}")
        try:
            g["MainLog"].Log("platesolve: install failed:", e, level="warning", terminal=False)
        except Exception:
            pass


def attach(main_menu) -> None:
    """Share the telescope between the terminal menu and the web page."""
    if _service is None:
        return
    main_menu.PreCall = _service.terminal_begin
    main_menu.PostCall = _service.terminal_end


def remote_keypress(keypress: str) -> str:
    """Let the web page press a key on Pi-lomar's observation screen."""
    if keypress or _service is None:
        return keypress
    try:
        return _service.adapter.remote_keys.popleft()
    except IndexError:
        return keypress


def shutdown() -> None:
    if _service is not None:
        try:
            _service.shutdown()
        except Exception as e:
            print(f"Plate solving shutdown: {e}")
