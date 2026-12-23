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

from . import settings, storage as storage_mod
from .horizon import Horizon
from .engine import astro
from .engine.catalog import Catalog, Target
from .engine.centering import (Logbook, UnsafeTarget, apply_model_correction, center_target,
                               check_goto_safe, expected_fov_width, note_goto, pointing_error,
                               backlash_settings, solve_with_fallback, tune)
from .engine.model import PointingModel, PointingState, write_atomic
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
        self.focus_meter = None  # The live focus meter's readings, for the web page.
        from .remote_io import RemoteIO
        self.remote = RemoteIO()  # Answers Pi-lomar's input() questions from the web page in web jobs.
        self.last_solution: dict | None = None  # Shown on the web page and in Plate solving status.
        self.web = None
        self.gps = None
        self._target: Target | None = None   # J2000 target chosen through plate solving.
        self.make_solver = make_solver        # Replaceable in tests.
        self._sync_from_pilomar()
        from .tracking import ModelTracking
        tr = self.cfg["pilomar"].get("tracking", {})
        # Pointing model applied while Pi-lomar tracks (tracking.py). Off unless pilomar.tracking.apply_model.
        self.tracking = ModelTracking(enabled=lambda: bool(self.cfg["pilomar"].get("tracking", {}).get("apply_model")),
                                      load_model=lambda: self._model()[0], log=adapter.log,
                                      max_deg=float(tr.get("max_change_deg", 1.0)))
        from .guiding import Guider
        # Plate-solve guiding during observations (guiding.py). Off unless pilomar.guiding.enabled.
        self.guider = Guider(adapter, get_cfg=lambda: self.cfg, make_solver=lambda cfg, wd: self.make_solver(cfg, wd),
                             workdir=self._workdir() / "guide", log=adapter.log)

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
        # Centring tolerance as a share of the field: 0.1 degree on the 16mm lens's 22.7 degree field,
        # about 0.03 on a 50mm lens. A fixed 0.1 would leave a 50mm target visibly off-centre.
        if "tolerance_deg" not in self._user_cfg().get("centering", {}):
            try:
                tol = expected_fov_width(self.cfg) * 0.0044
                # At least 0.05 degree: on the 50mm, 0.032 was smaller than the gear slack varies, so the
                # last corrections overshot back and forth (M42, 7 Dec: 0.059 after 6 pictures).
                self.cfg["centering"]["tolerance_deg"] = round(min(0.2, max(0.05, tol)), 3)
            except Exception as e:
                self.adapter.log("platesolve: tolerance not scaled to the field:", e, level="warning")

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
        if not self.adapter.observation_running():
            self.adapter.remote_keys.clear()
            self.guider.finish()  # Belt and braces after Begin observation; does nothing if guiding isn't running.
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
        if self.horizon().blocked(*self._az_alt(target, site, astro.utcnow())):
            print(f"Warning: {target.id} is behind your horizon mask ({self.horizon().describe()}); "
                  "pictures may show the obstruction, not stars.")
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
        if not res.success and self._close_enough(res):
            res.success = True
            res.reason = (f"close enough: {res.final_error:.3f}° (the corrections were swinging either side, "
                          f"usually gear slack; tolerance {self.cfg['centering']['tolerance_deg']}°)")
            print(f"  {res.reason}")
        if not res.success:
            raise RuntimeError(res.reason + self._obstruction_hint(target, site, res))
        self._reanchor_ledger(model, state)
        if not self.adapter.observation_running():
            last_err = res.iterations[-1].error if res.iterations else None
            self._final_approach(target, mount, state, site, source, solver, last_err, job)
        if job:
            job.message = res.reason
        return {"success": res.success, "reason": res.reason, "final_error_deg": res.final_error,
                "pictures": len(res.iterations)}

    SWING_ACCEPT_DEG = 0.3

    def _close_enough(self, res) -> bool:
        """Accept a centring that ends swinging either side of the target within SWING_ACCEPT_DEG.

        When gear slack is larger than the setting, each correction can overshoot and the error
        flips sign on an axis. More pictures don't help; the final approach then fixes the slack.
        """
        errs = [it.error for it in res.iterations if it.error]
        if len(errs) < 3 or res.final_error is None or res.final_error > self.SWING_ACCEPT_DEG:
            return False
        if res.final_error <= 2 * float(self.cfg["centering"]["tolerance_deg"]):
            return True     # Within twice the tolerance after several pictures: on target for any photo.
        for key in ("d_az_deg", "d_alt_deg"):
            signs = [(e[key] > 0) - (e[key] < 0) for e in errs[-3:]]
            if 0 not in signs and signs[0] != signs[1] and signs[1] != signs[2]:
                return True
        return False

    def _obstruction_hint(self, target: Target, site, res) -> str:
        """For a failed solve, say what usually causes it here: something in the way, dew, cloud."""
        if "solve" not in res.reason:
            return ""
        az, alt = self._az_alt(target, site, astro.utcnow())
        if self.horizon().blocked(az, alt):
            return f". {target.id} is behind your horizon mask: something is probably in the way"
        times = [it.solution.get("solve_seconds") for it in res.iterations
                 if it.solution and it.solution.get("solve_seconds")]
        slow = f" (solves were taking up to {max(times):.0f} s)" if times and max(times) > 20 else ""
        return (f". At azimuth {az:.0f}°, altitude {alt:.0f}°{slow}: check for a tree or building in the way, "
                "dew on the lens, or cloud. If it's an obstruction, add it to the horizon mask")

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

    def _tracking_dirs(self, target: Target, site) -> tuple[int, int]:
        """Which way each motor will turn (+1/-1/0) while Pi-lomar tracks the target over the next 2 minutes."""
        now = astro.utcnow()
        alt1, az1 = astro.j2000_to_altaz(target.ra_deg, target.dec_deg, site, now)
        alt2, az2 = astro.j2000_to_altaz(target.ra_deg, target.dec_deg, site, now + timedelta(seconds=120))
        sign = lambda x: (x > 0.005) - (x < -0.005)
        return sign(((az2 - az1 + 180) % 360) - 180), sign(alt2 - alt1)

    def _final_approach(self, target: Target, mount, state: PointingState, site, source, solver,
                        last_err: dict | None, job=None) -> None:
        """Finish with each gear pressed the way Pi-lomar will track, checked with a picture.

        Centring often ends with a move against the sky's motion. When the observation starts, Pi-lomar
        turns the motors the other way, and the first part of that turn only takes up the gear slack, so
        the camera starts behind the target. On the sky test the azimuth slack was about 1 degree, not
        the 0.52 setting, so simply turning by the setting left the gear floating in the gap (M37 began
        0.29 degree behind). So, on each axis that would reverse:

        1. Tune a further approach_deg against the tracking direction (same way as the last move: exact).
        2. Tune back by approach_deg plus the slack setting. The gear engages; the camera ends behind the
           start by however much the real slack is bigger than the setting (or ahead, if smaller).
        3. Take a picture. That difference is measured, Tuned out FORWARD (no reversal, so exact), and the
           slack setting is updated from it, so next time step 2 lands right.

        None of these moves end up moving the camera relative to the target, so the Tune record isn't changed.
        """
        if not self.cfg["pilomar"].get("final_approach", True):
            return
        b_az, b_alt = backlash_settings(self.cfg)
        t_az, t_alt = self._tracking_dirs(target, site)
        rev_az = bool(t_az and state.dir_az and t_az != state.dir_az)
        rev_alt = bool(t_alt and state.dir_alt and t_alt != state.dir_alt)
        if not (rev_az or rev_alt):
            return
        d = float(self.cfg["pilomar"].get("approach_deg", 1.0))
        print("  Final approach: back off and come forward, so the gears are pressed the way Pi-lomar tracks...")
        back = mount.to_steps(-t_az * d if rev_az else 0.0, -t_alt * d if rev_alt else 0.0)
        fwd = mount.to_steps(t_az * (d + b_az) if rev_az else 0.0, t_alt * (d + b_alt) if rev_alt else 0.0)
        if not mount.apply(back) or not mount.apply(fwd):
            raise Cancelled()
        state.set_dirs(t_az if rev_az else None, t_alt if rev_alt else None)
        cancellable_sleep(job)(float(self.cfg["centering"]["settle_s"]))
        image, when = source.capture()
        check_cancel(job)
        hint = SolveHint(target.ra_deg, target.dec_deg, float(self.cfg["solver"]["search_radius_deg"]),
                         expected_fov_width(self.cfg))
        try:
            sol = solve_with_fallback(solver, image, hint, True)
        except SolveError as e:
            print(f"  Final approach check picture didn't solve ({e}); the drift tracker will have to catch up.")
            return
        err = pointing_error(target, sol, site, when, mount.position())
        before_az = float((last_err or {}).get("d_az_deg", 0.0))
        before_alt = float((last_err or {}).get("d_alt_deg", 0.0))
        corr_az = corr_alt = 0.0
        learned = {}
        for axis, rev, t, now_c, before_c, b in (("az", rev_az, t_az, err.d_az_deg, before_az, b_az),
                                                  ("alt", rev_alt, t_alt, err.d_alt_deg, before_alt, b_alt)):
            if not rev:
                continue
            lag = (now_c - before_c) * t          # > 0: the real slack is bigger than the setting.
            learned[axis] = min(2.0, max(0.0, b + lag))
            name = "azimuth" if axis == "az" else "altitude"
            print(f"  {name}: slack setting {b:.3f}°, measured {learned[axis]:.3f}°")
            if now_c * t > 0:                     # Behind the target: a forward Tune, no reversal.
                if axis == "az":
                    corr_az = now_c
                else:
                    corr_alt = now_c
        small = float(self.cfg["centering"]["min_correction_deg"])
        if abs(corr_az) >= small or abs(corr_alt) >= small:
            print(f"  Closing the remaining gap forward: azimuth {corr_az:+.3f}°, altitude {corr_alt:+.3f}°")
            if not mount.apply(mount.to_steps(corr_az, corr_alt)):
                raise Cancelled()
        self._learn_slack(learned)

    def _learn_slack(self, measured: dict) -> None:
        """Move the saved slack halfway to each new measurement (one picture is a noisy measurement)."""
        if not measured:
            return
        p = Path(self.cfg["data_dir"]) / "backlash.json"
        try:
            d = json.loads(p.read_text()) if p.exists() else {}
        except ValueError:
            d = {}
        b_az, b_alt = backlash_settings(self.cfg)
        old = {"az": b_az, "alt": b_alt}
        for axis, v in measured.items():
            d[f"{axis}_deg"] = round(0.5 * old[axis] + 0.5 * v, 3)
        d["learned_at"] = astro.utcnow().isoformat(timespec="seconds")
        write_atomic(p, json.dumps(d, indent=2))
        print(f"  Gear slack setting now azimuth {d.get('az_deg', b_az):.3f}°, altitude {d.get('alt_deg', b_alt):.3f}°")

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
        now = astro.utcnow()
        horizon = self.horizon()
        candidates = [t for t in Catalog(self.cfg["pilomar_root"]).all()
                      if not horizon.blocked(*self._az_alt(t, site, now))]
        max_alt = float(al.get("max_alt_deg", 80))
        targets = choose_alignment_targets(candidates, site, now, points, min_alt=min_alt,
                                           max_alt=max_alt, az_range=al.get("az_range"))
        targets = self._with_high_stars(targets, candidates, site, now, max_alt)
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
        model = self._safer_model(model, samples)
        model.save(Path(self.cfg["data_dir"]) / "pointing_model.json")
        log.event("model_fitted", model=model.to_dict())
        print(model.describe())
        if job:
            job.message = f"Model fitted from {len(samples)} points: {model.rms_after_deg:.2f}° rms"
        return {"points": len(samples), "rms_before_deg": model.rms_before_deg,
                "rms_after_deg": model.rms_after_deg, "description": model.describe()}

    PLAUSIBLE_TERM_DEG = 3.0   # A home offset or tilt bigger than this is a bad fit, not a real mount error.

    def _safer_model(self, model: PointingModel, samples) -> PointingModel:
        """Drop the collimation (CA) and axes-not-square (NPAE) terms unless the stars can pin them down.

        Both mostly change with altitude, so they need stars high AND low. On the first sky test 5 of 6
        stars were at 39-49 degrees and one at 75: the 6-term fit gave IA +11.6, CA -21.4, NPAE +19.4
        (terms cancelling each other), while the 4-term fit was a sensible 0.4 degrees.
        """
        from .engine.model import fit_model
        extra = [t for t in ("CA", "NPAE") if t in model.params]
        if not extra:
            return model
        alts = [s.mount_alt for s in samples]
        high, low = sum(a >= 60 for a in alts), sum(a <= 45 for a in alts)
        big = {t: v for t, v in model.params.items() if abs(v) > self.PLAUSIBLE_TERM_DEG}
        why = None
        if high < 2 or low < 2:
            why = f"needs 2+ stars above 60° and 2+ below 45° (had {high} and {low})"
        elif big:
            why = "implausible terms " + ", ".join(f"{t} {v:+.1f}°" for t, v in big.items())
        if why is None:
            return model
        simple = fit_model(samples, terms=["IA", "IE", "AN", "AW"])
        print(f"Using the 4-term model, not {', '.join(extra)}: {why}.")
        return simple

    def _with_high_stars(self, chosen, candidates, site, now, max_alt, need: int = 2):
        """Swap in high targets until 2 are above 60 degrees, so the full model can be fitted.

        Spreading points evenly over the visible sky picks mostly low ones (there is more sky low down);
        the collimation and axes-not-square terms need some high points too. Each swap replaces the low
        target that has another chosen target closest to it, so the spread suffers least.
        """
        def alt_az(t):
            az, alt = self._az_alt(t, site, now)
            return alt, az
        chosen = list(chosen)
        high = lambda t: 60 <= alt_az(t)[0] <= max_alt
        spare = [t for t in candidates if high(t) and t not in chosen]
        while sum(map(high, chosen)) < need and spare and len(chosen) > need:
            def gap(t, others):
                a1, z1 = alt_az(t)
                return min(astro.angular_separation(z1, a1, alt_az(o)[1], alt_az(o)[0]) for o in others)
            lows = [t for t in chosen if not high(t)]
            drop = min(lows, key=lambda t: gap(t, [o for o in chosen if o is not t]))
            chosen.remove(drop)
            pick = max(spare, key=lambda t: gap(t, chosen))
            spare.remove(pick)
            chosen.append(pick)
        chosen.sort(key=lambda t: alt_az(t)[1])          # One sweep round in azimuth.
        return chosen

    def horizon(self) -> Horizon:
        return Horizon(self.cfg.get("horizon"))

    @staticmethod
    def _az_alt(target: Target, site, when) -> tuple[float, float]:
        alt, az = astro.j2000_to_altaz(target.ra_deg, target.dec_deg, site, when)
        return az, alt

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

    def set_level(self, job=None) -> dict:
        """'The camera now points where Pi-lomar thinks': forget the Nudges recorded so far.

        Nudges (Tune) move the camera without changing Pi-lomar's position, and are remembered so later
        GOTOs allow for them. That's right for centring, but wrong after levelling the camera at home with
        Nudge: the next GOTO 'undid' the levelling (6 Dec: 10 degrees too high, the solve failed). Use this
        at home, after nudging the camera level and facing south; then run the Startup alignment.
        """
        _, state = self._model()
        print(f"Forgetting recorded nudges: azimuth {state.tune_az:+.3f}°, altitude {state.tune_alt:+.3f}°.")
        state.tune_az = state.tune_alt = 0.0
        state.save()
        print("The camera's current aim is now Pi-lomar's position. Run the Startup alignment next.")
        return {"tune_az": 0.0, "tune_alt": 0.0}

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
        j = self.jobs.current
        web_obs = bool(j and j.state == "running" and j.name == "Observation" and j.console is not None)
        if self.adapter.observation_running():
            if web_obs:
                # Started from the page: Pi-lomar's 'Do you want to stop this observation?' gets yes here,
                # and the observation ends its own way. Cancelling the job instead would interrupt it.
                j.console.expect(r"stop this observation", "y")
            else:
                # Started at the terminal: answer the question there, as nobody may be watching it.
                self.remote.expect_at_terminal(r"stop this observation", "y")
            self.adapter.press_key("x")
            said.append("observation stopping (as if 'x' was pressed)")
        if web_obs and self.adapter.observation_running():
            pass  # Ending through Pi-lomar's own question (above).
        elif self.jobs.cancel():
            name = self.jobs.current.name
            said.append(f"'{name}' stopping")
            if name in ("GOTO", "Home motors"):
                # The microcontroller finishes a slew before it reads 'stop'.
                said.append("the motors finish this move first: switch off the motor power if you need them to stop now")
        if not said:
            self.adapter.stop_motors()
            said.append("motors told to stop (a slew already under way finishes first)")
        text = "; ".join(said)
        return text[:1].upper() + text[1:] + "."

    # ------------------------------------------------------------------ settings and services

    def set_auto_centre(self, on: bool) -> bool:
        settings.save_user_value(self.cfg, "pilomar.auto_centre_after_goto", bool(on))
        return bool(on)

    def set_model_tracking(self, on: bool) -> bool:
        """Takes effect at the next observation start (tracking.py)."""
        settings.save_user_value(self.cfg, "pilomar.tracking.apply_model", bool(on))
        return bool(on)

    def set_guiding(self, on: bool) -> bool:
        """Plate-solve guiding on/off. Takes effect at once if an observation is running, else at the next one."""
        settings.save_user_value(self.cfg, "pilomar.guiding.enabled", bool(on))
        if on and self.adapter.observation_running():
            self.guider.start(new_run=False)
        elif not on:
            self.guider.finish(coast=self.adapter.observation_running())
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

    def storage(self, max_age_s: float = 30.0) -> dict | None:
        """The web page's Storage panel: disk space on the image drive, this session's size and how many
        more light frames fit. Measured at most every max_age_s seconds (walking a session folder is
        cheap but not free, and the page asks every second during an observation). Read-only."""
        cached = getattr(self, "_storage_cache", None)
        if cached and time.monotonic() - cached[0] < max_age_s:
            return cached[1]
        result = None
        try:
            f = self.adapter.storage_folders()
            newest = self.newest_picture(max_age_s=4.0)
            newest_light = newest if newest is not None and newest.parent.name == "light" else None
            result = storage_mod.summary(f["imageroot"], f.get("session"), f.get("light"), newest_light)
        except Exception as e:
            result = {"error": str(e)}
        self._storage_cache = (time.monotonic(), result)
        return result

    def newest_picture(self, max_age_s: float = 0.0) -> Path | None:
        """Newest jpg in any campaign_*/session_*/<type>/ folder, skipping our own labelled and cleaned copies.

        max_age_s > 0 reuses an answer that young (the web page asks every second or so, and a night's
        sessions can hold thousands of pictures).
        """
        cached = getattr(self, "_newest_cache", None)
        if max_age_s > 0 and cached and time.monotonic() - cached[0] < max_age_s:
            return cached[1]
        best = self._find_newest_picture()
        self._newest_cache = (time.monotonic(), best)
        return best

    def _find_newest_picture(self) -> Path | None:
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

    # ------------------------------------------------------------------ Pi-lomar's own options, from the web app

    def run_pilomar(self, job, key: str, scripted=None):
        """Run a Pi-lomar main menu option in a web job; its questions appear on the page."""
        return self.remote.run(job, self.adapter.run_menu_option, key, scripted=scripted)

    def answer(self, job_id: int, text: str) -> None:
        j = self.jobs.current
        if j is None or j.id != int(job_id) or j.state != "running" or j.console is None:
            raise RuntimeError("that job isn't waiting for an answer any more")
        if j.prompt is None:
            raise RuntimeError("Pi-lomar isn't asking anything right now")
        j.console.answer(text)

    def apply_session(self, job, exposure_s=None, batch_size=None, control_batch_size=None,
                      session_complete: bool = False, gain=None) -> dict:
        """Change gain, exposure and batch sizes; the last three through Pi-lomar's own options 6, 7 and 8.

        Gain goes first: like a new exposure it starts a new session folder, so a new exposure after it finds an
        empty session and isn't asked about twice.

        Their own questions are answered from the form; Pi-lomar's own checks (limits, 'Is this session
        complete?') still apply. 'Session complete' is only answered yes when the page said so; otherwise
        that question is shown on the page.
        """
        now = self.adapter.session_settings()
        complete = [("Is this session complete", "y")] if session_complete else []
        if gain is not None and float(gain) != (now.get("gain") or 0):
            self.remote.run(job, self.adapter.set_camera_gain, float(gain), scripted=list(complete))
        if exposure_s is not None and float(exposure_s) != float(now["exposure_s"] or 0):
            self.run_pilomar(job, "SetExposureTime",
                             scripted=complete + [("New exposure time", f"{float(exposure_s):g}")])
        if batch_size is not None and int(batch_size) != now["batch_size"]:
            self.run_pilomar(job, "SetLightBatchSize",
                             scripted=[("Light images batch size", str(int(batch_size)))])
        if control_batch_size is not None and int(control_batch_size) != now["control_batch_size"]:
            self.run_pilomar(job, "SetControlBatchSize",
                             scripted=[("Control batch size", str(int(control_batch_size)))])
        after = self.adapter.session_settings()
        gain_text = f" at gain {after['gain']:g}" if after.get("gain") is not None else ""
        job.message = (f"Exposure {after['exposure_s']:g} s{gain_text}, light batch {after['batch_size']}, "
                       f"control batch {after['control_batch_size']}")
        return after

    def begin_observation(self, job) -> None:
        """Pi-lomar's Begin observation, with its 'OK to start?' answered by pressing Start on the page."""
        if self.adapter.observation_running():
            raise RuntimeError("an observation is already running")
        self.adapter.remote_keys.clear()
        try:
            self.run_pilomar(job, "BeginObservation", scripted=[("OK to start observation", "y")])
        finally:
            self.guider.finish()  # Normally done by Pi-lomar's tracking_stopped hook already; harmless twice.

    # ------------------------------------------------------------------ live focus meter

    def focus_live(self, job=None, on_update=None, stop=None) -> dict:
        """Stream pictures and measure star width until stopped (Stop on the page, Enter at the terminal).

        Point at a part of the sky with plenty of stars first. Turn the focus ring slowly and watch the width
        fall; when it starts rising again you've passed the best point: come back to the 'best' value.
        """
        if self.adapter.observation_running():
            raise RuntimeError("an observation is using the camera; stop it first")
        c = self.cfg["pilomar"].get("focus", {})
        exposure = c.get("exposure_s")
        from . import focus as fm
        auto = None
        if not exposure:   # None: start short and lengthen only if there aren't enough stars.
            auto = fm.AutoExposure()
            exposure = auto.exposure_s
        gain = float(c.get("gain", 16.0))
        limit = time.monotonic() + 60 * float(c.get("max_minutes", 30))
        cam, why = fm.open_camera(self.adapter, float(exposure), gain, bool(c.get("stream", True)))
        meter = fm.FocusMeter(cam.name)
        meter.exposure_s = float(exposure)
        self.focus_meter = meter
        print(f"Focus meter: {cam.name}, {exposure:g} s at gain {gain:g}.")
        if why:
            print(why)
        next_frame = 0.0
        try:
            while time.monotonic() < limit:
                if stop is not None and stop.is_set():
                    break
                check_cancel(job)
                image = cam.grab()
                reading = fm.measure(image)
                meter.image = image
                meter.add(reading)
                if auto is not None and not meter.steps.busy:
                    longer = auto.vote(reading)
                    if longer is not None:
                        cam.set_exposure(longer)
                        meter.exposure_s = longer
                        print(f"Focus meter: exposure now {longer:g} s.")
                if job:
                    job.message = meter.line().strip()
                if on_update:
                    on_update(meter)
                if time.monotonic() < next_frame:
                    continue                 # The pictures for the page are the slow part: about one a second.
                next_frame = time.monotonic() + 0.8
                if reading.stars:
                    meter.crop = fm.star_crop(image, max(reading.stars, key=lambda st: st.flux))  # Brightest.
                try:
                    meter.frame = fm.frame_preview(image, reading)   # The live view on the Focus tab.
                    meter.frame_n += 1
                except Exception as e:                              # Never let the picture stop the meter.
                    print(f"Focus meter: live view picture failed: {e}")
        finally:
            cam.close()
        st = meter.state()
        if st["best_px"] is not None:
            print(f"Best star width {st['best_px']:.2f} px (reading #{st['best_n']} of {st['n']}).")
        return st

    def focus_running(self) -> bool:
        j = self.jobs.current
        return bool(j and j.state == "running" and j.name == "Focus meter")

    def focus_state(self) -> dict | None:
        """Just the focus meter, for the Focus tab to ask for several times a second (status() does much more)."""
        meter = self.focus_meter
        return None if meter is None else dict(meter.state(), running=self.focus_running())

    def focus_step(self, turned: str) -> dict:
        """Step-by-step focusing: measure after turning 'left' or 'right', or 'none'; 'clear' starts again."""
        meter = self.focus_meter
        if meter is None or not self.focus_running():
            raise RuntimeError("press Start on the Focus tab first")
        if turned == "clear":
            meter.steps.clear()
            meter.best_patch = None
        elif turned not in ("left", "right", "none"):
            raise ValueError("turned must be left, right, none or clear")
        elif meter.steps.busy:
            raise RuntimeError("still measuring: wait for it to finish")
        else:
            meter.steps.start({"left": -1, "right": 1, "none": 0}[turned], meter.exposure_s)
        return self.focus_state()

    def status(self) -> dict:
        """Everything the web page shows, read fresh each time (the page asks every 1-3 seconds)."""
        a = self.adapter
        out = {"time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "busy": self.gate.owner, "observation_running": a.observation_running(),
               "camera_enabled": a.camera_enabled(), "restart_required": a.require_restart(),
               "auto_centre": bool(self.cfg["pilomar"].get("auto_centre_after_goto")),
               "model_tracking": dict(self.tracking.status(),
                                      enabled=bool(self.cfg["pilomar"].get("tracking", {}).get("apply_model"))),
               "guiding": self.guider.status(),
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
        try:
            out["session"] = a.session_settings()
        except Exception:
            pass
        try:
            out["menu"] = a.menu_options()
        except Exception:
            pass
        out["storage"] = self.storage()
        newest = self.newest_picture(max_age_s=4.0)
        if newest is not None:
            try:
                out["newest_picture"] = str(newest.relative_to(a.data_root))
            except ValueError:
                pass
        focus = self.focus_state()
        if focus is not None:
            out["focus"] = focus
        return out


def _clean(name: str) -> str:
    import re
    return re.sub(r"[^a-z0-9_]+", "_", str(name).lower()).strip("_")
