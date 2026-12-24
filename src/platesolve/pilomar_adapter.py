"""The only code that knows Pi-lomar's internals.

pilomar.py has eight hooks, 15 lines in all (search pilomar.py for PlateSolveHooks):

    try:                                                   # just before MainMenu is created:
        import platesolve.pilomar_adapter as PlateSolveHooks
        PlateSolveHooks.install(globals())                 #   adds "Plate solve tools" as the last option
    except Exception as e: ...                             #   Pi-lomar starts normally if this fails
    PlateSolveHooks.attach(MainMenu)                       # just after MainMenu is created
    keypress = PlateSolveHooks.remote_keypress(keypress)   # in ObservationRun()'s keyboard check
    PlateSolveHooks.shutdown()                             # before Pi-lomar's own '# Cleanup.'
    PlateSolveHooks.tracking_started()                     # ObservationRun(), just before SetMotorControlMode('trajectory')
    targetobj = PlateSolveHooks.tracking_target(targetobj) # top of motorcontrol.ExtendTrajectory()
    PlateSolveHooks.light_frame_done()                     # CameraHandler, after each light frame is saved
    PlateSolveHooks.tracking_stopped()                     # ObservationRun(), after SetMotorControlMode('idle')

install() receives pilomar.py's globals() and keeps them in PilomarAdapter.g.
Everything else in the platesolve folder talks to Pi-lomar through the
PilomarAdapter class below, so a future Pi-lomar release that renames
something only needs changes in this one file. Each lookup goes through
_g(), which raises a clear error naming the missing piece instead of a
NameError deep inside a plate solve.

Every method below says which Pi-lomar function or object it uses, and why
it is used that way.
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
        self.g = g  # pilomar.py's module globals: Parameters, MotorControls, CameraInUse, ObsSession...
        # Keys the web page wants 'pressed' on Pi-lomar's observation screen. ObservationRun() collects
        # them through remote_keypress() below. A short queue, so a burst of clicks can't pile up.
        self.remote_keys: collections.deque[str] = collections.deque(maxlen=8)
        # A crash or power cut during an observation leaves Pi-lomar's 'observation running' file behind.
        # Remember that old file, so it isn't mistaken for an observation (observation_running() below).
        self._stale_flag = self._flag_stamp()
        self._gain_noted = None  # (info.txt path, gain) last written by note_session_gain().

    # ------------------------------------------------------------------ basics

    def _g(self, name: str):
        """Look up one of pilomar.py's globals by name, with a clear error if it isn't there."""
        try:
            return self.g[name]
        except KeyError:
            raise PilomarMissing(f"Pi-lomar has no '{name}' (plate solving was written for 1.3.0)") from None

    @property
    def project_root(self) -> Path:
        return Path(self._g("ProjectRoot"))

    @property
    def data_root(self) -> Path:
        """Pi-lomar's data folder, from folderhandler so a USB image drive or other layout is respected."""
        try:
            return Path(self._g("FolderHandler").GetPath("dataroot"))
        except Exception:
            return self.project_root / "data"

    def log(self, *items, level: str = "info") -> None:
        """Write to Pi-lomar's own main log file (never the terminal), so one log tells the whole story."""
        try:
            self._g("MainLog").Log(*items, level=level, terminal=False)
        except Exception:
            pass

    def require_restart(self) -> bool:
        """True after a settings change Pi-lomar wants a restart for (eg Choose lens). Nothing may move then."""
        return bool(getattr(self._g("Parameters"), "RequireRestart", False))

    # ------------------------------------------------------------------ site and motors

    def site(self) -> Site:
        """The observer's location from Parameters.HomeLat/HomeLon, which are text such as '35.47 N'."""
        p = self._g("Parameters")
        lat = parse_lat_lon(getattr(p, "HomeLat", None), "N", "S")
        lon = parse_lat_lon(getattr(p, "HomeLon", None), "E", "W")
        if lat is None or lon is None:
            raise RuntimeError("Pi-lomar's home location isn't set (Miscellaneous tools)")
        return Site(lat, lon, 0.0)

    def _motor(self, which: str):
        """The motorcontrol object for 'az' or 'alt', found by name in MotorControls like Pi-lomar does."""
        name = self._g("NAME_AZIMUTH" if which == "az" else "NAME_ALTITUDE")
        for m in self._g("MotorControls"):
            if m.MotorName == name:
                return m
        raise PilomarMissing(f"no {name} motor in MotorControls")

    def steps_per_degree(self) -> tuple[float, float]:
        """motorcontrol.AngleToStep(1.0) for each axis (1067 on the reference build, 1/4 microstepping)."""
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
        if self.require_restart():  # Same rule as Pi-lomar's own menus.
            raise RuntimeError("Pi-lomar needs a restart before the motors can move (parameters changed)")
        moved = []  # (motor, the numbers of the Tune commands sent to it here).
        for which, steps in (("az", int(az_steps)), ("alt", int(alt_steps))):
            if steps == 0:
                continue
            m = self._motor(which)
            if not getattr(m, "MotorConfigured", True):
                # Pi-lomar would log an error and send nothing; say so instead of waiting.
                raise RuntimeError(f"the {m.MotorName} motor isn't ready (no microcontroller link?)")
            self.log("platesolve: Tune", m.MotorName, steps, "steps")
            # motorcontrol.TunePosition() sends a 'tune' command to the microcontroller and returns at once.
            # The command's number stays in m.OpenTuneCommands until the microcontroller reports the move done.
            before = set(m.OpenTuneCommands)
            m.TunePosition(steps)
            moved.append((m, set(m.OpenTuneCommands) - before))
        if not moved:
            return True
        # Wait for those reports: the next picture must be taken after the motors have stopped, not during the move.
        deadline = time.monotonic() + timeout_s
        # Only our own commands: one that was never confirmed (microcontroller reset) must not hold up later ones.
        while any(mine & set(m.OpenTuneCommands) for m, mine in moved):
            if cancelled and cancelled():
                return False
            if time.monotonic() > deadline:
                self.log("platesolve: Tune not acknowledged within", timeout_s, "s", level="warning")
                for m, mine in moved:
                    for n in mine & set(m.OpenTuneCommands):
                        try:
                            m.OpenTuneCommands.remove(n)
                        except ValueError:
                            pass  # Confirmed just now.
                return False
            time.sleep(0.2)
        try:
            self._g("DriftTracker").Reset()  # As Pi-lomar's own TunePosition() menu option does.
        except PilomarMissing:
            pass
        return True

    # ------------------------------------------------------------------ camera

    def camera_enabled(self) -> bool:
        """Parameters.CameraEnabled (Camera tools 15/16). When False, CaptureSet() makes simulated pictures."""
        return bool(getattr(self._g("Parameters"), "CameraEnabled", False))

    def camera_command(self, exposure_s: float, gain: float) -> str:
        """Pi-lomar's 'tracking' camera command for the active driver, with our exposure and gain."""
        # Start from Pi-lomar's own 'tracking' command, so the camera driver, sensor mode and output
        # options are exactly what Pi-lomar uses. Only the exposure (microseconds) and gain are ours.
        cmd = self._g("Parameters")._CameraTrackingCommand
        cmd = cmd.replace("{&shutter}", str(int(round(exposure_s * 1_000_000))))
        if "--analoggain" in cmd:
            cmd = re.sub(r"--analoggain\s+\S+", f"--analoggain {gain:g}", cmd)
        elif " -ag " in cmd:
            cmd = re.sub(r" -ag\s+\S+", f" -ag {gain:g}", cmd)
        elif "rpicam" in cmd or "libcamera" in cmd:
            cmd += f" --analoggain {gain:g}"
        return cmd

    # ------------------------------------------------------------------ camera gain for Pi-lomar's own pictures

    # The camera commands in pilomar_params.json that carry the gain. Darks, bias and flats get the same gain as
    # the lights, so calibration frames always match. 'tracking' and 'auto' have no gain switch and are left alone
    # (plate-solve pictures set their own gain in camera_command() above).
    GAIN_COMMANDS = ("light", "dark", "bias", "flat", "darkflat")
    GAIN_LIMITS = (1.0, 22.0)  # Pi HQ (IMX477) analogue gain; above about 22 the camera only multiplies digitally.
    _GAIN_RE = re.compile(r"(--analoggain|--gain|(?<!\S)-ag)(\s+)([0-9]*\.?[0-9]+)")

    @classmethod
    def gain_in(cls, cmd) -> float | None:
        """The gain written in one camera command, or None when it has no gain switch."""
        m = cls._GAIN_RE.search(cmd) if isinstance(cmd, str) else None
        return float(m.group(3)) if m else None

    @classmethod
    def with_gain(cls, cmd: str, gain: float) -> str:
        """The same command with its gain switch set to gain (rpicam --analoggain, pilomarfits --gain, raspistill -ag)."""
        return cls._GAIN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{gain:g}", cmd)

    def camera_gain(self) -> float | None:
        """The gain Pi-lomar's light frames use now: from Parameters._CameraLightCommand."""
        p = self.g.get("Parameters")
        return self.gain_in(getattr(p, "_CameraLightCommand", None)) if p is not None else None

    def set_camera_gain(self, gain: float) -> float:
        """Change the gain of Pi-lomar's own pictures (lights, darks, bias, flats, dark flats) for the camera driver
        in use, as if pilomar_params.json had been edited, but with no restart.

        Works like Pi-lomar's own 'Set exposure time': CheckImageSet() asks 'Is this session complete?' when the
        session has pictures, and a new session folder is started, because darks taken at the old gain don't match
        lights at the new one. The file is saved at once, so the change survives a crash or power cut.
        """
        gain = float(gain)
        lo, hi = self.GAIN_LIMITS
        if not lo <= gain <= hi:
            raise ValueError(f"gain must be between {lo:g} and {hi:g}")
        if self.observation_running():
            raise RuntimeError("stop the observation before changing the gain")
        p = self._g("Parameters")
        driver = getattr(p, "CameraDriver", None)
        cmds = (getattr(p, "CameraCommands", None) or {}).get(driver)
        if not isinstance(cmds, dict):
            raise PilomarMissing(f"no camera commands for camera driver '{driver}'")
        keys = [k for k in self.GAIN_COMMANDS if self.gain_in(cmds.get(k)) is not None]
        if "light" not in keys:
            raise RuntimeError(f"the '{driver}' light command in pilomar_params.json has no gain switch to change")
        old = self.gain_in(cmds["light"])
        if old == gain and all(self.gain_in(cmds[k]) == gain for k in keys):
            return gain
        if not self._g("CheckImageSet")():
            raise RuntimeError(f"gain left at {old:g}: the current session isn't complete")
        for k in keys:
            cmds[k] = self.with_gain(cmds[k], gain)
        p.SetCameraDriver(driver)  # Reloads _CameraLightCommand, _CameraDarkCommand... from CameraCommands.
        try:
            p.SaveAttributes(p.ParamFileName)  # Pi-lomar's own save, as it does on exit.
        except Exception as e:
            self.log("platesolve: gain changed but pilomar_params.json not saved yet:", repr(e), level="warning")
        # A new session folder, exactly as MenuSetExposureTime() does after a new exposure.
        self._g("DefineSessionFolders")(self._g("ObsSession").Target.Name, self._g("CameraInUse").ExposureSeconds)
        self._g("DocumentSession")()
        try:
            self._g("DriftTracker").Reset()
        except PilomarMissing:
            pass
        self._gain_noted = None
        self.note_session_gain()
        self.log("platesolve: camera gain", old, "->", gain, "for", driver, "commands", ", ".join(keys))
        return gain

    def note_session_gain(self) -> None:
        """Add 'Analogue gain' to the session's info.txt (Pi-lomar writes the rest of that file), once per session.

        Pi-lomar rewrites info.txt whenever it starts a session folder, so this is also called after each light frame.
        """
        try:
            gain = self.camera_gain()
            path = Path(self._g("FolderHandler").PrepFile("session", "info.txt"))
            if gain is None or getattr(self, "_gain_noted", None) == (path, gain):
                return
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            lines = [ln for ln in lines if not ln.startswith("Analogue gain\t")] + [f"Analogue gain\t{gain:g}"]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self._gain_noted = (path, gain)
        except Exception as e:  # A note only: never stop Pi-lomar's camera for it.
            self.log("platesolve: could not note the gain in info.txt:", repr(e), level="warning")

    def capture(self, exposure_s: float, gain: float) -> tuple[Path, datetime]:
        """Take one picture with Pi-lomar's camera code. Returns (jpg, UTC at mid-exposure).

        With Pi-lomar's camera disabled, Pi-lomar draws a simulated star field
        instead, which plate-solves too: handy for testing indoors.
        """
        cam = self._g("CameraInUse")
        folders = self._g("FolderHandler")
        file_root = folders.PrepFile("preview", "platesolve_")  # Into the session's preview folder, as AutoPreview() does.
        cam.SetImageType("auto")  # Treated like Pi-lomar's own auto/preview pictures, not as light frames.
        cmd = self.camera_command(exposure_s, gain)
        self.log("platesolve: capture", cmd)
        cam.Lastjpg = None  # Cleared first, so an old picture can never be mistaken for this one.
        # CaptureSet() runs in this thread and returns when the picture is saved; it leaves the file name
        # in Lastjpg. cleanup=False keeps the jpg (the solver needs it).
        ok = cam.CaptureSet(file_root=file_root, batch_size=1, camera_command=cmd,
                            terminal=False, cleanup=False)
        jpg = getattr(cam, "Lastjpg", None)
        if not ok or not jpg or not Path(jpg).exists():
            raise CaptureError("Pi-lomar's camera didn't produce a picture (see Pi-lomar's log)")
        # The sky turns during the exposure, so compare the solve with where the telescope pointed at mid-exposure.
        start = getattr(cam, "CaptureStart", None)
        if isinstance(start, datetime):
            when = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
            when = when + timedelta(seconds=exposure_s / 2)
        else:
            when = datetime.now(timezone.utc) - timedelta(seconds=exposure_s / 2)
        return Path(jpg), when

    # ------------------------------------------------------------------ targets

    def current_target(self) -> dict | None:
        """ObsSession.Target as a dict. RaDecDegrees() is ICRS (J2000-compatible), as the solver reports."""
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

    def storage_folders(self) -> dict:
        """Where pictures go, from folderhandler: the image root (the drive to measure, maybe USB), the
        current session folder and its light folder. A key is missing when Pi-lomar can't say."""
        out = {}
        fh = self.g.get("FolderHandler")
        for key in ("imageroot", "session", "light"):
            try:
                out[key] = Path(fh.GetPath(key))
            except Exception:
                pass
        if "imageroot" not in out:
            out["imageroot"] = self.data_root
        return out

    def session_images(self) -> str | None:
        """Pi-lomar's image count for the current session ('light=12 dark=5'), or None."""
        try:
            text = self._g("ImageCount_Session")()
        except Exception:
            return None
        return None if not text or text == "None" else text

    def _select(self, obstarget):
        """The same steps as Pi-lomar's SelectTarget(), minus its CheckImageSet() question.

        CheckImageSet() asks 'Is this session complete? [y/N]' at the keyboard. A web page request
        can't answer that, so callers ask it themselves first: the menu calls Pi-lomar's own question
        (ask_session_complete), the web page shows a dialog.
        """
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
        """Select an RA/Dec target. RadecObject(prechosen=...) parses the text and never prompts."""
        line = self.radec_definition(ra_deg, dec_deg, name)
        self._select(self._g("RadecObject")(prechosen=line))

    def set_target_solar(self, name: str) -> None:
        """Select a planet or the Moon with ChooseSolar(prechosen=...)."""
        name = name.lower()
        if name not in SOLAR_NAMES:  # ChooseSolar() would fall back to asking at the keyboard for an unknown name.
            raise RuntimeError(f"'{name}' isn't one of Pi-lomar's solar system targets")
        self._select(self._g("ChooseSolar")(prechosen=name))

    # ------------------------------------------------------------------ moving

    def goto_current(self) -> bool:
        """Pi-lomar's own GoToTarget() for the current target. It never prompts and returns when the motors stop."""
        if self.require_restart():
            raise RuntimeError("Pi-lomar needs a restart before the motors can move (parameters changed)")
        sess = self._g("ObsSession")
        result = self._g("GoToTarget")(sess.Target)
        return result is not False and result is not None

    def home(self) -> None:
        """Pi-lomar's HomePosition(): both motors back to azimuth 180, altitude 0."""
        if self.require_restart():
            raise RuntimeError("Pi-lomar needs a restart before the motors can move (parameters changed)")
        self._g("HomePosition")()

    def session_folder(self) -> str | None:
        """FolderHandler.GetPath('session'): the current session's folder (light/, dark/... are inside it)."""
        try:
            return str(self._g("FolderHandler").GetPath("session"))
        except Exception:
            return None

    def last_light(self) -> tuple[str | None, datetime]:
        """The light frame CameraInUse.TakePhoto() just saved (Lastjpg), and UTC at mid-exposure."""
        cam = self._g("CameraInUse")
        jpg = getattr(cam, "Lastjpg", None)
        exposure = float(getattr(cam, "ExposureSeconds", 0.0) or 0.0)
        start = getattr(cam, "CaptureStart", None)
        if isinstance(start, datetime):
            when = (start if start.tzinfo else start.replace(tzinfo=timezone.utc)) + timedelta(seconds=exposure / 2)
        else:
            when = datetime.now(timezone.utc) - timedelta(seconds=exposure / 2)
        return jpg, when

    def set_pilomar_drift_tracking(self, on: bool) -> bool:
        """Parameters.UseTracking, the switch the 't' key toggles during an observation. Returns the old value."""
        p = self._g("Parameters")
        old = bool(getattr(p, "UseTracking", False))
        p.UseTracking = bool(on)
        self.log("platesolve: Pi-lomar drift tracking", "on" if on else "paused")
        return old

    def set_plan_ahead(self, seconds: float, dynamic: bool) -> tuple[float, bool]:
        """How far ahead ObsSession.CheckTrajectory() plans the motors' moves (Parameters.TrajectoryWindow), and
        whether the pieces may be stretched (UseDynamicTrajectoryPeriods). Returns the old values."""
        p = self._g("Parameters")
        old = (p.TrajectoryWindow, bool(p.UseDynamicTrajectoryPeriods))
        p.TrajectoryWindow, p.UseDynamicTrajectoryPeriods = seconds, bool(dynamic)
        self.log("platesolve: motor moves planned", seconds, "s ahead", "(stretched pieces)" if dynamic else "")
        return old

    def planned_until(self) -> float | None:
        """Epoch seconds up to which the microcontroller already has moves (the later of the two motors)."""
        ends = [m.TrajectoryValidUntil for m in self._g("MotorControls") if getattr(m, "TrajectoryValidUntil", None)]
        return max((e if e.tzinfo else e.replace(tzinfo=timezone.utc)).timestamp() for e in ends) if ends else None

    def observation_running(self) -> bool:
        """Pi-lomar creates ObservationRunningFile while Begin observation runs, and removes it afterwards."""
        stamp = self._flag_stamp()
        return stamp is not None and stamp != self._stale_flag

    def _flag_stamp(self) -> int | None:
        """When the 'observation running' file was written, or None without one. A new observation rewrites it."""
        try:
            return os.stat(self._g("ObservationRunningFile")).st_mtime_ns
        except (PilomarMissing, OSError):
            return None

    # ------------------------------------------------------------------ Pi-lomar's own menu, from the web app

    # Options the web app can't run usefully: they open their own window on the Pi's desktop.
    WINDOW_ONLY = {"AuroraForecast": "opens its own window on the Pi's desktop"}

    def menu_options(self) -> list[dict]:
        """Pi-lomar's main menu options in order, as the web app lists them (not our own Plate solve tools)."""
        out = []
        for key, opt in self._g("MainMenuOptions").items():
            if key == "PlateSolveMenu":
                continue
            out.append({"key": key, "label": opt.get("label", key),
                        "unavailable": self.WINDOW_ONLY.get(key)})
        return out

    def run_menu_option(self, key: str) -> None:
        """Run one of Pi-lomar's main menu options as the terminal would, call then postcall.

        Its questions go through input(): remote_io answers them from the page when this runs in a web job.
        """
        opts = self._g("MainMenuOptions")
        if key not in opts or key == "PlateSolveMenu":
            raise ValueError(f"no main menu option '{key}'")
        if key in self.WINDOW_ONLY:
            raise RuntimeError(f"{opts[key].get('label', key)} {self.WINDOW_ONLY[key]}; use it at the Pi")
        if key == "OvernightForecast":
            self._g("OvernightForecast")(independent=False)  # In this output, not a new terminal window.
            return
        call = opts[key]["call"]
        try:
            self._run_option(call)
        except Exception:
            # As Pi-lomar's own menu does: tidy up even when the option failed (after Begin observation that
            # stops the motors and removes the 'observation running' file). Not auto-centre after a GOTO.
            if key != "GotoTarget":
                self._run_postcall(opts[key])
            raise
        self._run_postcall(opts[key])

    @staticmethod
    def _run_postcall(opt: dict) -> None:
        post = opt.get("postcall")
        if post:
            post()

    def _run_option(self, call) -> None:
        if hasattr(call, "Prompt") and hasattr(call, "Dictionary"):
            # A submenu (Motor tools, Camera tools, Miscellaneous tools...): a textcolor.proceduremenu
            # object, not a function. Pi-lomar's own menu runs these with Prompt(), which draws the
            # submenu and asks 'Menu option :' through input(), so it appears on the page; 'x' closes it.
            self._prompt_submenu(call)
        else:
            call()

    @staticmethod
    def _prompt_submenu(menu) -> None:
        """menu.Prompt(), keeping Pi-lomar's list of open menus right even when Stop ends it mid-question
        (Prompt only removes itself from that shared list when it closes normally)."""
        stack_owner = type(menu)
        stack = getattr(stack_owner, "menu_stack", None)
        depth = len(stack) if isinstance(stack, list) else None
        try:
            menu.Prompt()
        finally:
            if depth is not None and isinstance(getattr(stack_owner, "menu_stack", None), list):
                stack_owner.menu_stack = stack_owner.menu_stack[:depth]

    def session_settings(self) -> dict:
        """Exposure and batch sizes, as Pi-lomar's main menu options 6, 7 and 8 set them."""
        p = self._g("Parameters")
        cam = self.g.get("CameraInUse")
        return {"exposure_s": getattr(cam, "ExposureSeconds", None),
                "batch_size": getattr(p, "BatchSize", None),
                "control_batch_size": getattr(p, "ControlBatchSize", None),
                "gain": self.camera_gain()}

    def press_key(self, key: str) -> None:
        """Queue a key for Pi-lomar's observation screen (x = stop, p = preview...)."""
        if key == "x" and "x" in self.remote_keys:
            return  # Stop pressed twice: one is enough.
        self.remote_keys.append(key)

    def stop_motors(self) -> None:
        """ObsSession.StopMotors(), as FlagObservationEnd() uses: tells the microcontroller to stop both motors."""
        self._g("ObsSession").StopMotors()

    # ------------------------------------------------------------------ settings

    def set_home_location(self, lat_deg: float, lon_east_deg: float, label: str) -> tuple[str, str]:
        """Change Pi-lomar's home location as its own 'Change home location' option does."""
        p = self._g("Parameters")
        # Pi-lomar's own text format for HomeLat/HomeLon ('35.4580 N', '97.3900 W'); a minus sign isn't accepted.
        lat = f"{abs(lat_deg):.4f} {'N' if lat_deg >= 0 else 'S'}"
        lon = f"{abs(lon_east_deg):.4f} {'E' if lon_east_deg >= 0 else 'W'}"
        p.HomeLat, p.HomeLon = lat, lon  # Saved to pilomar_params.json by Pi-lomar when it exits, as usual.
        try:
            p.LocationList[label] = {"HomeLat": lat, "HomeLon": lon}  # Listed with the other saved locations.
        except Exception:
            pass
        p.EvaluateHomeLocation()  # Recalculates Pi-lomar's observer position from the new text.
        try:
            self._g("ObsSession").Target.SetHome()  # The current target's alt/az now uses the new location.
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
        az = self.g.get("AzimuthControl")  # VMotVolts: Pi-lomar's estimate of the motor supply voltage, from the microcontroller's reading.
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
        """The engine's correction, as Tune steps on both axes."""
        if self.cancelled():
            return False
        print(f"    Tune: azimuth {corr.az_steps:+d} steps, altitude {corr.alt_steps:+d} steps")
        ok = self.adapter.tune_steps(corr.az_steps, corr.alt_steps, self.tune_timeout_s, self.cancelled)
        if not ok and not self.cancelled():
            raise RuntimeError(f"the microcontroller didn't confirm the Tune within {self.tune_timeout_s:g} s, so it's "
                               "not known whether the motors moved. Check the motor power, then Centre on target")
        return ok

    def position(self):
        return self.adapter.position()

    def goto(self, target) -> bool:
        """Used by startup alignment: select the target in Pi-lomar, then Pi-lomar's own GOTO."""
        if self.cancelled():
            return False
        before = self.adapter.position()
        self.adapter.set_target_radec(target.ra_deg, target.dec_deg, target.id)
        print(f"    GOTO {target.id} ...")
        ok = self.adapter.goto_current()
        after = self.adapter.position()
        # Remember which way each motor last turned: the gear slack (backlash) correction depends on it.
        sign = lambda x: (x > 0.01) - (x < -0.01)
        self.last_goto_dir = (sign(after[0] - before[0]), sign(after[1] - before[1]))
        return ok and not self.cancelled()


class PilomarCameraSource(Source):
    """Engine picture source that uses Pi-lomar's own camera code."""

    def __init__(self, cfg: dict, adapter: PilomarAdapter):
        self.cfg = cfg
        self.adapter = adapter

    def capture(self):
        from .settings import solve_exposure
        exposure, gain, _source = solve_exposure(self.cfg)
        return self.adapter.capture(exposure, gain)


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
        # Added LAST, so every existing main menu number stays the same. proceduremenu numbers the options
        # when it is created, which is why install() runs just before 'MainMenu = proceduremenu(...)'.
        options["PlateSolveMenu"] = {"label": "Plate solve tools",
                                     "call": build_menu(_service, g["proceduremenu"],
                                                        g.get("MENU_TITLE_FG"), g.get("MENU_TITLE_BG"))}
        # The main menu's 'GOTO target' gets a postcall: centre with a picture afterwards, only when the
        # 'Auto-centre after GOTO' setting is on (off by default). An existing postcall is never replaced.
        goto = options.get("GotoTarget")
        if goto is not None and "postcall" not in goto:
            goto["postcall"] = _service.after_menu_goto
        _service.remote.install(g)  # Web jobs answer Pi-lomar's questions on the page (remote_io.py).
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
    # proceduremenu runs PreCall before every main menu option and PostCall after it (textcolor.py).
    # PreCall takes the shared gate, so the web page can't move the motors while an option is running
    # at the terminal; PostCall gives it back. While the menu waits at its prompt, the gate is free.
    main_menu.PreCall = _service.terminal_begin
    main_menu.PostCall = _service.terminal_end


def remote_keypress(keypress: str) -> str:
    """Let the web page press a key on Pi-lomar's observation screen.

    Called once per pass of ObservationRun()'s loop. A real key from the keyboard always wins; only when
    nothing was typed is the next queued web key handed over, and Pi-lomar treats it exactly as typed.
    """
    if keypress or _service is None:
        return keypress
    try:
        return _service.adapter.remote_keys.popleft()
    except IndexError:
        return keypress


def tracking_started() -> None:
    """ObservationRun() is about to switch Pi-lomar to trajectory mode (hook just before SetMotorControlMode('trajectory'))."""
    if _service is not None:
        try:
            _service.tracking.start()
        except Exception as e:
            _service.adapter.log("platesolve: tracking_started:", e, level="warning")
        try:
            _service.guider.start()
        except Exception as e:
            _service.adapter.log("platesolve: guiding start:", e, level="warning")


def light_frame_done() -> None:
    """Pi-lomar's camera thread has just saved a light frame. Plate-solve guiding (guiding.py) may solve a copy
    in the background, or make its Tune now, before the next frame starts. Returns at once when guiding is off."""
    if _service is not None:
        _service.adapter.note_session_gain()  # Cheap: writes only when the session or gain is new.
        try:
            _service.guider.frame_done()
        except Exception as e:
            _service.adapter.log("platesolve: light_frame_done:", e, level="warning")


def tracking_stopped() -> None:
    """ObservationRun() has stopped the motors and gone back to 'idle': guiding ends, Pi-lomar's drift tracker
    setting is put back."""
    if _service is not None:
        _service.adapter.remote_keys.clear()  # A second press of Stop must not stop the next observation.
        try:
            _service.guider.finish()
        except Exception as e:
            _service.adapter.log("platesolve: tracking_stopped:", e, level="warning")


def tracking_target(targetobj):
    """motorcontrol.ExtendTrajectory() asks for angles through this: Pi-lomar's target, or the same target
    moved by the pointing model when Plate solve tools -> Settings -> Model while tracking is on."""
    if _service is None:
        return targetobj
    try:
        targetobj = _service.tracking.target(targetobj)
    except Exception:
        pass
    try:
        return _service.guider.rate_target(targetobj)  # Guiding's drift-rate correction (guiding.py), while guiding runs.
    except Exception:
        return targetobj


def shutdown() -> None:
    """Called after the main menu loop ends: let a running web job finish, then stop the web page and GPS."""
    if _service is not None:
        try:
            _service.shutdown()
        except Exception as e:
            print(f"Plate solving shutdown: {e}")
