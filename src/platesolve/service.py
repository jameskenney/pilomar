"""Plate-solving actions shared by the terminal menu and the web page.

Every action takes an optional ``job`` (from jobs.JobRunner). From the
terminal it is None; from the web page it carries the Stop button. Actions
print as they go: at the terminal you see it, from the web page it goes into
that job's log.

All Pi-lomar access goes through ``self.adapter`` (pilomar_adapter.PilomarAdapter).
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import settings
from .engine import astro
from .engine.catalog import Catalog, Target
from .engine.centering import (Logbook, UnsafeTarget, apply_model_correction, center_target,
                               check_goto_safe, expected_fov_width, note_goto, pointing_error,
                               backlash_settings, solve_with_fallback, tune)
from .engine.model import PointingModel, PointingState
from .engine.mount import Correction
from .engine.solvers import SolveError, SolveHint, make_solver
from .jobs import Cancelled, Gate, JobRunner, cancellable_sleep, check_cancel
from .pilomar_adapter import SOLAR_NAMES, PilomarCameraSource, PilomarMount


class NeedsConfirmation(RuntimeError):
    """Changing target would start a new session while the current one has pictures."""

    def __init__(self, images: str):
        super().__init__("The current session already has pictures (" + images + "). "
                         "Changing target starts a new session folder; nothing is deleted. "
                         "Confirm that this session is complete to continue.")
        self.images = images


class PlateSolveService:
    """One instance, made by pilomar_adapter.install() when Pi-lomar starts. The menu and the web page share it."""

    def __init__(self, adapter):
        self.adapter = adapter
        self.cfg = settings.load(adapter.project_root, adapter.data_root)
        self.gate = Gate()  # Who may move the motors right now: the terminal or one web job (jobs.py).
        self.jobs = JobRunner(self.gate, logger=lambda text: adapter.log(text))  # Web jobs; their output also goes to Pi-lomar's log.
        self.last_solution: dict | None = None  # Shown on the web page and in Plate solving status.
        self.web = None
        self.gps = None
        self._target: Target | None = None   # J2000 target chosen through plate solving.
        self.make_solver = make_solver        # Replaceable in tests.
        self._sync_from_pilomar()

    # ------------------------------------------------------------------ setup

    def _sync_from_pilomar(self):
        """Steps per degree and lens from Pi-lomar unless the config file says otherwise.

        Taking them from Pi-lomar means a change of microstepping or lens (Camera tools -> Choose lens)
        is followed automatically: the solver's field-size hint and lens preset come from LensLength.
        """
        user_mount = self._user_cfg().get("mount", {})
        try:
            az, alt = self.adapter.steps_per_degree_exact()
            if "steps_per_degree_az" not in user_mount:
                self.cfg["mount"]["steps_per_degree_az"] = az
            if "steps_per_degree_alt" not in user_mount:
                self.cfg["mount"]["steps_per_degree_alt"] = alt
        except Exception as e:
            self.adapter.log("platesolve: steps per degree not read from Pi-lomar:", e, level="warning")
        p = self.adapter.g.get("Parameters")
        lens = getattr(p, "LensLength", None)
        if isinstance(lens, (int, float)) and "optics" not in self._user_cfg():
            self.cfg["optics"]["focal_length_mm"] = float(lens)

    def _user_cfg(self) -> dict:
        try:
            return json.loads(Path(self.cfg["_config_file"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _workdir(self) -> Path:
        p = Path(self.cfg["data_dir"]) / "work"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _model(self) -> tuple[PointingModel | None, PointingState]:
        """The pointing model from startup alignment (None until it has been run), and the record of
        Tune moves and last motor directions that the model and gear slack correction depend on."""
        d = Path(self.cfg["data_dir"])
        d.mkdir(parents=True, exist_ok=True)
        return PointingModel.load(d / "pointing_model.json"), PointingState(d / "pointing_state.json")

    def _mount(self, job=None) -> PilomarMount:
        cancelled = (lambda: job.cancel_requested.is_set()) if job is not None else None
        return PilomarMount(self.cfg["mount"], self.adapter, cancelled,
                            float(self.cfg["pilomar"].get("tune_timeout_s", 120)))

    def _parts(self, job=None):
        """Everything the engine needs for one action: where we are, a camera, a solver, the motors, a log."""
        site = self.adapter.site()
        return (site, PilomarCameraSource(self.cfg, self.adapter),
                self.make_solver(self.cfg, self._workdir()), self._mount(job), Logbook(self.cfg["data_dir"]))

    def start_background(self):
        if self.cfg.get("_config_error"):
            print("Plate solving:", self.cfg["_config_error"])
        if self.cfg["web"].get("enabled"):
            try:
                self.start_web()
            except Exception as e:
                print(f"Plate solving web page not started: {e}")
        if self.cfg["gps"].get("enabled"):
            try:
                self.start_gps()
            except Exception as e:
                print(f"GPS not started: {e}")

    def shutdown(self):
        if self.jobs.current and self.jobs.current.state == "running":
            print("Waiting for the web page's '" + self.jobs.current.name + "' to finish...")
            if not self.jobs.wait(90):
                self.jobs.cancel()
                self.jobs.wait(30)
        if self.web:
            self.web.stop()
        if self.gps:
            self.gps.stop()

    # ------------------------------------------------------------------ terminal sharing

    def terminal_begin(self):
        """Pi-lomar main menu PreCall: the terminal takes the telescope.

        If a web job is running, the terminal waits for it (printing what it waits for) rather than
        refusing: the option the user picked then runs as normal once the job is done.
        """
        def waiting(owner):
            print(f"Waiting for the web page to finish ({owner}). It can be stopped from the page.")
        self.gate.acquire("terminal", waiting=waiting)

    def terminal_end(self):
        """Pi-lomar main menu PostCall."""
        self.gate.release()

    # ------------------------------------------------------------------ targets

    def resolve(self, text: str) -> Target:
        """Messier/NGC id or name, a built-in name, 'RA Dec', or a solar system body."""
        text = (text or "").strip()
        if not text:
            raise RuntimeError("no target given")
        if text.lower() in SOLAR_NAMES:  # Planets move: Pi-lomar works out their position (ChooseSolar).
            return Target(text.lower(), text.capitalize(), float("nan"), float("nan"), kind="solar system")
        try:
            return Catalog(self.cfg["pilomar_root"]).resolve(text)
        except KeyError as e:
            raise RuntimeError(e.args[0]) from None

    def select(self, text: str, session_complete: bool = False) -> dict:
        """Make 'text' Pi-lomar's current target, as Select target would."""
        t = self.resolve(text)
        images = self.adapter.session_images()
        if images and not session_complete:  # Pi-lomar's CheckImageSet() rule: ask before leaving a session with pictures.
            raise NeedsConfirmation(images)
        if t.kind == "solar system":
            if t.id == "sun":
                raise RuntimeError("The Sun can't be selected from plate solving tools (camera safety)")
            self.adapter.set_target_solar(t.id)
            cur = self.adapter.current_target() or {}
            self._target = Target(t.id, t.name, cur.get("ra_deg", 0.0), cur.get("dec_deg", 0.0),
                                  kind="solar system")
        else:
            if t.id == "coords":  # Typed co-ordinates: give the session folder a readable name.
                t = Target(f"ra{t.ra_deg:.2f}_dec{t.dec_deg:+.2f}".replace(".", "p").replace("+", ""),
                           t.name, t.ra_deg, t.dec_deg, source=t.source)
            self.adapter.set_target_radec(t.ra_deg, t.dec_deg, t.id)
            self._target = t
        print(f"Target: {t.id} {t.name}")
        return self.target_info()

    def current_engine_target(self) -> Target:
        """The current Pi-lomar target as a J2000 engine Target."""
        cur = self.adapter.current_target()
        if not cur or "ra_deg" not in cur:
            raise RuntimeError("Pi-lomar has no target selected")
        if self._target is not None and self._target.kind != "solar system" and \
                self._target.id == _clean(cur["name"]):
            return self._target
        # Chosen at the terminal, or a moving body: use Pi-lomar's position for it now.
        return Target(_clean(cur["name"]), cur["name"], cur["ra_deg"], cur["dec_deg"])

    def target_info(self) -> dict | None:
        cur = self.adapter.current_target()
        if not cur:
            return None
        return cur

    # ------------------------------------------------------------------ actions

    def goto(self, job=None, name: str | None = None, session_complete: bool = False,
             centre: bool | None = None) -> dict:
        """Select (optionally) and GOTO, apply the pointing model, then centre if asked."""
        if name:
            self.select(name, session_complete)
        target = self.current_engine_target()
        site = self.adapter.site()
        try:
            # Pi-lomar's GoToTarget() has no Sun check. Refuse below 5 degrees or within 30 degrees of the Sun.
            check_goto_safe(target, site, astro.utcnow(), self.cfg)
        except UnsafeTarget as e:
            raise RuntimeError(str(e)) from None
        check_cancel(job)
        model, state = self._model()
        mount = self._mount(job)
        before = self.adapter.position()
        print(f"GOTO {target.id}: Pi-lomar is moving the telescope...")
        started = time.monotonic()
        if not self.adapter.goto_current():
            raise RuntimeError("Pi-lomar's GOTO didn't complete (see Pi-lomar's log)")
        # Pi-lomar works out the target's position when the GOTO starts. A long slew (from home it can take
        # minutes) ends where the target WAS; the sky turns 0.25 degree a minute. A second, short GOTO catches up.
        long_s = float(self.cfg["pilomar"].get("regoto_after_s", 30))
        if long_s > 0 and time.monotonic() - started > long_s:
            check_cancel(job)
            print(f"  That took {time.monotonic() - started:.0f} s; a short second GOTO to catch up with the sky...")
            if not self.adapter.goto_current():
                raise RuntimeError("Pi-lomar's second GOTO didn't complete (see Pi-lomar's log)")
        after = self.adapter.position()
        # Which way each motor turned to get here: the gear slack correction for the next Tune depends on it.
        sign = lambda x: (x > 0.01) - (x < -0.01)
        mount.last_goto_dir = (sign(after[0] - before[0]), sign(after[1] - before[1]))
        note_goto(mount, state)
        check_cancel(job)
        # With a pointing model (from startup alignment), Tune by the predicted error straight away, no picture needed.
        if model is not None and model.params:
            apply_model_correction(target, model, state, site, mount, self.cfg, astro.utcnow())
        result = {"target": target.id, "position": self.adapter.position()}
        if centre is None:
            centre = bool(self.cfg["pilomar"].get("auto_centre_after_goto"))
        if centre:  # skip_model: the model correction was applied just above, don't apply it twice.
            result["centre"] = self.centre(job, target=target, skip_model=True)
        return result

    def after_menu_goto(self):
        """Main menu 'GOTO target' postcall: centre automatically if that's switched on.

        Runs at the terminal, inside the GOTO option (the terminal still holds the gate), so its
        output appears under Pi-lomar's own GOTO messages.
        """
        if not self.cfg["pilomar"].get("auto_centre_after_goto"):
            return
        if not self.adapter.camera_enabled():
            print("Auto-centre skipped: Pi-lomar's camera is disabled (Camera tools).")
            return
        try:
            print("Auto-centre after GOTO (switch off in Plate solve tools)...")
            self.centre()
        except Exception as e:
            print(f"Auto-centre stopped: {e}")

    def centre(self, job=None, target: Target | None = None, skip_model: bool = False,
               fresh_goto: bool | None = None) -> dict:
        """Picture, solve, Tune, repeated until the target is within centering.tolerance_deg (0.1 by default).

        The loop itself is the engine's center_target(); this only supplies Pi-lomar's camera and motors.

        fresh_goto: Pi-lomar stops tracking while it sits at its menu, so its position goes stale (the
        sky turns 0.25 degrees a minute). Centring against a stale position lines the camera up on the
        empty patch of sky where the target was. So when called on its own (no target given) and no
        observation is running, GOTO the target first; goto() then calls back here with the target.
        """
        if fresh_goto is None:
            fresh_goto = target is None and not self.adapter.observation_running()
        if fresh_goto:
            print("Fresh GOTO first, so the centring uses where the target is now...")
            result = self.goto(job, centre=True)
            return result.get("centre") or {}
        target = target or self.current_engine_target()
        site, source, solver, mount, log = self._parts(job)
        model, state = self._model()
        log.event("start", command="centre", target=target.id, mount=mount.name)
        res = center_target(target, cfg=self.cfg, site=site, source=source, solver=solver,
                            mount=mount, log=log, model=None if skip_model else model, state=state,
                            sleep=cancellable_sleep(job))
        check_cancel(job)
        log.event("end", success=res.success, reason=res.reason, final_error=res.final_error)
        if res.iterations and res.iterations[-1].solution:
            last = res.iterations[-1]
            self._remember(last.image, last.solution, target, last.error)
        if not res.success:
            raise RuntimeError(res.reason)
        self._reanchor_ledger(model, state)
        if not self.adapter.observation_running():
            self._preload_slack(target, mount, state, site)
        if job:
            job.message = res.reason
        return {"success": res.success, "reason": res.reason, "final_error_deg": res.final_error,
                "pictures": len(res.iterations)}

    def _reanchor_ledger(self, model: PointingModel | None, state: PointingState) -> None:
        """After a successful centring the camera is on target, so set the Tune record to what the model says.

        The model correction after a GOTO is 'where the model wants the motors' minus 'the Tunes applied so
        far'. A gear-slack reversal that loses more than the slack setting allows makes that record claim the
        camera moved further than it did, and the next prediction is off by the difference (on the sky test
        the prediction for M45 grew from +0.8 to +1.5 degrees). Re-anchoring here stops the error building up.
        """
        if model is None or not model.params:
            return
        az, alt = self.adapter.position()
        need_az, need_alt = model.mount_for_actual(az, alt)
        new_az, new_alt = ((need_az - az + 180) % 360) - 180, need_alt - alt
        if abs(new_az - state.tune_az) > 0.05 or abs(new_alt - state.tune_alt) > 0.05:
            print(f"  Tune record re-anchored: azimuth {state.tune_az:+.3f} -> {new_az:+.3f}°, "
                  f"altitude {state.tune_alt:+.3f} -> {new_alt:+.3f}°")
        state.tune_az, state.tune_alt = new_az, new_alt
        state.save()

    def _preload_slack(self, target: Target, mount, state: PointingState, site) -> None:
        """Leave each gear pressed the way Pi-lomar will track, so tracking doesn't start by losing the slack.

        Centring often ends with a small move against the sky's motion. When the observation starts,
        Pi-lomar turns the motors the other way, and the first part of that turn only takes up the gear
        slack: the camera lags by the slack (about 0.5 degree in azimuth on this build). Turning each
        reversed motor by the slack now, in the tracking direction, takes it up without moving the
        camera, and Tune moves don't change Pi-lomar's position. Nothing is added to the Tune ledger.
        """
        b_az, b_alt = backlash_settings(self.cfg)
        if b_az <= 0 and b_alt <= 0:
            return
        now = astro.utcnow()
        alt1, az1 = astro.j2000_to_altaz(target.ra_deg, target.dec_deg, site, now)
        alt2, az2 = astro.j2000_to_altaz(target.ra_deg, target.dec_deg, site,
                                         now + timedelta(seconds=120))
        sign = lambda x, small: (x > small) - (x < -small)
        track_az = sign(((az2 - az1 + 180) % 360) - 180, 0.005)
        track_alt = sign(alt2 - alt1, 0.005)
        m = self.cfg["mount"]
        steps_az = steps_alt = 0
        if b_az > 0 and track_az and state.dir_az and track_az != state.dir_az:
            steps_az = track_az * int(round(b_az * float(m.get("steps_per_degree_az", 1066.67))))
        if b_alt > 0 and track_alt and state.dir_alt and track_alt != state.dir_alt:
            steps_alt = track_alt * int(round(b_alt * float(m.get("steps_per_degree_alt", 1066.67))))
        if not steps_az and not steps_alt:
            return
        print("  Taking up gear slack in the tracking direction (the camera shouldn't move)...")
        if mount.apply(Correction(0.0, 0.0, steps_az, steps_alt)):
            state.set_dirs(track_az if steps_az else None, track_alt if steps_alt else None)

    def capture_and_solve(self, job=None, annotate: bool = True) -> dict:
        site, source, solver, mount, log = self._parts(job)
        print("Taking a picture...")
        image, when = source.capture()
        check_cancel(job)
        return self._solve_file(image, when, annotate, job)

    def solve_last(self, job=None, annotate: bool = True) -> dict:
        """Solve the newest picture Pi-lomar saved (preview or light frame)."""
        image = self.newest_picture()
        if image is None:
            raise RuntimeError("no pictures found in Pi-lomar's data folder yet")
        when = datetime.fromtimestamp(image.stat().st_mtime, timezone.utc)  # Saved time: close enough for a hint.
        return self._solve_file(image, when, annotate, job)

    def _solve_file(self, image: Path, when: datetime, annotate: bool, job=None) -> dict:
        site = self.adapter.site()
        # Hint for the solver: where Pi-lomar thinks the camera pointed when the picture was taken. With a hint
        # and the expected field size a solve takes seconds; without, it searches the whole sky.
        az, alt = self.adapter.position()
        ra, dec = astro.altaz_to_j2000(alt, az, site, when)
        hint = SolveHint(ra, dec, float(self.cfg["solver"]["search_radius_deg"]),
                         expected_fov_width(self.cfg))
        solver = self.make_solver(self.cfg, self._workdir())
        print(f"Solving {image.name}...")
        try:
            sol = solve_with_fallback(solver, image, hint, bool(self.cfg["solver"].get("blind_retry", True)))
        except SolveError as e:
            raise RuntimeError(f"no solution: {e}") from None
        check_cancel(job)
        print(sol.summary())
        target = None
        try:
            target = self.current_engine_target()
        except RuntimeError:
            pass
        # How far the picture's centre is from where Pi-lomar thinks it points: the error centring would remove.
        err = pointing_error(target, sol, site, when, (az, alt)) if target else None
        if err:
            print(f"  {err.describe()}")
        out = self._remember(image, sol.to_dict(), target, asdict(err) if err else None)
        if annotate:
            out["annotated"] = self._annotate(image, sol, target, when)
            self.last_solution["annotated"] = out["annotated"]
        return out

    def _remember(self, image, solution: dict, target, error) -> dict:
        """Keep the result for the status page, and save it as data/platesolve/solutions/<picture>.solution.json."""
        self.last_solution = {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "image": str(image), "solution": solution,
            "target": asdict(target) if target is not None else None, "error": error,
            "annotated": None,
        }
        dest = Path(self.cfg["data_dir"]) / "solutions" / (Path(image).stem + ".solution.json")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(self.last_solution, indent=2, default=str))
        return dict(self.last_solution)

    def _annotate(self, image, sol, target, when) -> str | None:
        """A labelled copy: Hipparcos stars from Pi-lomar's hip_main.dat, Messier and bright NGC objects."""
        from .engine import annotate as ann
        if not ann.available():
            print("Annotated picture skipped: OpenCV is not installed")
            return None
        root = Path(self.cfg["pilomar_root"])
        hip = root / "data" / "hip_main.dat"
        stars = ann.load_stars(hip) if hip.exists() else None
        dsos = [t for t in Catalog(root).all()
                if (t.magnitude is not None and t.magnitude <= 10.0) or t.id.startswith("m")]
        out = Path(self.cfg["data_dir"]) / "annotated" / (Path(image).stem + ".annotated.jpg")
        title = ann._label(target.id, target.name) if target else Path(image).name
        try:
            res = ann.annotate(image, sol, out, stars=stars, dsos=dsos, target=target, when=when, title=title)
        except ValueError as e:
            print(f"Annotated picture skipped: {e}")
            return None
        print(f"Annotated picture: {res['path']}")
        return str(res["path"])

    def align(self, job=None, points: int = 6, min_alt: float | None = None,
              session_complete: bool = False) -> dict:
        """Startup alignment: GOTO and solve about 6 targets spread over the sky, then fit the mount's
        fixed errors (home offsets, base tilt, axes not square). Each target starts its own session folder."""
        from .engine.align import choose_alignment_targets, run_alignment
        site, source, solver, mount, log = self._parts(job)
        al = self.cfg.get("align", {})
        min_alt = float(min_alt if min_alt is not None else al.get("min_alt_deg", 30))
        targets = choose_alignment_targets(Catalog(self.cfg["pilomar_root"]).all(), site,
                                           astro.utcnow(), points, min_alt=min_alt,
                                           az_range=al.get("az_range"))
        if len(targets) < 3:
            raise RuntimeError("fewer than 3 usable targets above the horizon")
        images = self.adapter.session_images()
        if images and not session_complete:
            # Alignment selects several targets, each starting a new session folder.
            raise NeedsConfirmation(images)
        print("Alignment targets: " + ", ".join(t.id for t in targets))
        _, state = self._model()
        log.event("align_start", targets=[t.id for t in targets], mount=mount.name)
        model, samples = run_alignment(targets, cfg=self.cfg, site=site, source=source,
                                       solver=solver, mount=mount, state=state, log=log)
        check_cancel(job)
        if model is None:
            raise RuntimeError(f"only {len(samples)} picture(s) solved; need at least 2")
        model.save(Path(self.cfg["data_dir"]) / "pointing_model.json")
        log.event("model_fitted", model=model.to_dict())
        print(model.describe())
        if job:
            job.message = f"Model fitted from {len(samples)} points: {model.rms_after_deg:.2f}° rms"
        return {"points": len(samples), "rms_before_deg": model.rms_before_deg,
                "rms_after_deg": model.rms_after_deg, "description": model.describe()}

    def backlash(self, job=None, move_deg: float = 2.0) -> dict:
        """Measure gear slack: Tune +2, -2, +2 degrees on each axis with a solve after each. The difference
        between how far the motor was told to turn and how far the picture moved, on reversing, is the slack."""
        from .engine.backlash import BacklashError, measure_backlash, save_backlash
        site, source, solver, mount, log = self._parts(job)
        _, state = self._model()
        sleeper = cancellable_sleep(job)
        try:
            res = measure_backlash(cfg=self.cfg, site=site, source=source, solver=solver,
                                   mount=mount, state=state, move_deg=move_deg,
                                   settle=lambda: sleeper(float(self.cfg["centering"]["settle_s"])))
        except BacklashError as e:
            raise RuntimeError(str(e)) from None
        save_backlash(self.cfg["data_dir"], res, move_deg)
        b_az, b_alt = backlash_settings(self.cfg)
        print(f"Gear slack saved: azimuth {b_az:.3f}°, altitude {b_alt:.3f}°")
        return {"az_deg": b_az, "alt_deg": b_alt}

    def nudge(self, job=None, d_az_deg: float = 0.0, d_alt_deg: float = 0.0) -> dict:
        """Move the view by a small amount with Tune (logical position unchanged): the web page's arrow pad."""
        if abs(d_az_deg) > 10 or abs(d_alt_deg) > 10:
            raise RuntimeError("nudges are limited to 10° (use GOTO for big moves)")
        mount = self._mount(job)
        _, state = self._model()
        corr = mount.to_steps(d_az_deg, d_alt_deg)
        if not tune(mount, corr, state, self.cfg):
            raise Cancelled()
        return {"az_steps": corr.az_steps, "alt_steps": corr.alt_steps}

    def home(self, job=None) -> dict:
        print("Homing all motors...")
        self.adapter.home()
        return {"position": self.adapter.position()}

    def stop(self) -> str:
        """Stop button: whatever is running, stop it safely.

        Never needs the gate or the PIN. During an observation it 'presses' x, so Pi-lomar ends the
        observation its own way (saving its records); a web job is cancelled at its next safe point;
        otherwise the microcontroller is told to stop both motors.
        """
        said = []
        if self.adapter.observation_running():
            self.adapter.press_key("x")
            said.append("observation stopping (as if 'x' was pressed)")
        if self.jobs.cancel():
            said.append(f"'{self.jobs.current.name}' stopping")
        if not said:
            self.adapter.stop_motors()
            said.append("motors told to stop")
        return "; ".join(said).capitalize() + "."

    # ------------------------------------------------------------------ settings and services

    def set_auto_centre(self, on: bool) -> bool:
        settings.save_user_value(self.cfg, "pilomar.auto_centre_after_goto", bool(on))
        return bool(on)

    def start_web(self):
        from .web.server import WebServer
        if self.web is None:
            self.web = WebServer(self)
        self.web.start()
        print(f"Plate solving web page: {self.web.url()}")
        return self.web.url()

    def stop_web(self):
        if self.web:
            self.web.stop()

    def start_gps(self):
        from .gps import GpsReader
        if self.gps is None:
            g = self.cfg["gps"]
            self.gps = GpsReader(g["device"], int(g["baud"]))
        self.gps.start()
        return self.gps.device

    def use_gps_location(self) -> dict:
        if self.gps is None:
            raise RuntimeError("GPS is not running")
        fix = self.gps.fix()
        if not fix.get("has_fix"):
            raise RuntimeError("no GPS fix yet")
        label = "GPS " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lat, lon = self.adapter.set_home_location(fix["lat_deg"], fix["lon_deg"], label)
        print(f"Home location set from GPS: {lat}, {lon}")
        return {"HomeLat": lat, "HomeLon": lon}

    # ------------------------------------------------------------------ status

    def newest_picture(self) -> Path | None:
        """Newest jpg in any campaign_*/session_*/<type>/ folder, skipping our own labelled and cleaned copies."""
        best, best_t = None, 0.0
        root = self.adapter.data_root
        for p in list(root.glob("campaign_*/session_*/*/*.jpg")):
            n = p.name
            if ".solution." in n or ".annotated." in n or "_clean" in n:
                continue
            try:
                t = p.stat().st_mtime
            except OSError:
                continue
            if t > best_t:
                best, best_t = p, t
        return best

    def status(self) -> dict:
        """Everything the web page shows, read fresh each time (the page asks every 1-3 seconds)."""
        a = self.adapter
        out = {"time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "busy": self.gate.owner, "observation_running": a.observation_running(),
               "camera_enabled": a.camera_enabled(), "restart_required": a.require_restart(),
               "auto_centre": bool(self.cfg["pilomar"].get("auto_centre_after_goto")),
               "pin_required": bool(self.cfg["web"].get("control_pin"))}
        try:
            out["az_deg"], out["alt_deg"] = [round(v, 3) for v in a.position()]
        except Exception as e:
            out["position_error"] = str(e)
        out["target"] = a.current_target()
        out["session_images"] = a.session_images()
        out["job"] = self.jobs.current.to_dict() if self.jobs.current else None
        out["last_solution"] = self.last_solution
        model, state = self._model()
        out["model"] = ({"rms_after_deg": model.rms_after_deg, "fitted_at": model.fitted_at}
                        if model is not None else None)
        try:
            site = a.site()
            now = astro.utcnow()
            s_alt, s_az = astro.body_altaz("sun", site, now)
            m_alt, m_az = astro.body_altaz("moon", site, now)
            out["sun"] = {"alt_deg": round(s_alt, 1), "az_deg": round(s_az, 1)}
            out["moon"] = {"alt_deg": round(m_alt, 1), "az_deg": round(m_az, 1)}
        except Exception:
            pass
        out.update(a.status_extra())
        if self.gps is not None:
            out["gps"] = self.gps.fix()
        return out


def _clean(name: str) -> str:
    import re
    return re.sub(r"[^a-z0-9_]+", "_", str(name).lower()).strip("_")
