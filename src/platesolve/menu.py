"""The 'Plate solve tools' menu in Pi-lomar's main menu.

Built with Pi-lomar's own proceduremenu class (passed in by the adapter), so it
looks and behaves like the other tools menus. Each option runs in the
terminal, prints as it goes, and returns to this menu.

While this menu is open the terminal holds the shared gate (Pi-lomar's main
menu PreCall took it when 'Plate solve tools' was chosen), so the web page
only watches. Options ask their questions with input(), like Pi-lomar does.
"""

from __future__ import annotations

import threading
import traceback

from .service import NeedsConfirmation


def _ask(prompt: str, default: str = "") -> str:
    text = input(prompt).strip()
    return text or default


def _friendly(func):
    """Show a one-line reason instead of Pi-lomar's OOPS traceback for expected problems.

    proceduremenu catches any error from an option and prints a full traceback. For things a user
    can fix (no target, clouds, a refused GOTO) one plain line is kinder; unexpected errors still
    show the traceback.
    """
    def wrapper():
        try:
            func()
        except KeyboardInterrupt:
            print("\nStopped.")
        except (RuntimeError, ValueError) as e:
            print(f"Plate solving: {e}")
        except Exception as e:  # Unexpected: show the detail too.
            print(f"Plate solving failed: {e}")
            traceback.print_exc()
    wrapper.__name__ = getattr(func, "__name__", "platesolve_option")
    return wrapper


def build_menu(service, proceduremenu, titlefg=None, titlebg=None):
    s = service

    def show_result(result: dict | None):
        if not result:
            return
        sol = (result.get("solution") or {})
        if result.get("annotated"):
            print(f"Annotated copy: {result['annotated']}")
        if sol:
            print(f"Saved in {s.cfg['data_dir']}/solutions")

    def centre():
        # Option 1. Fresh GOTO to the current Pi-lomar target (unless an observation is running), then centres.
        # Tune moves only, so Pi-lomar's position stays put.
        print("Centre on the current target: picture -> plate solve -> Tune, repeated.")
        if not s.adapter.camera_enabled():
            print("Note: Pi-lomar's camera is disabled, so it will use a simulated star field "
                  "(Camera tools -> Enable camera for the real sky).")
        print(s.centre().get("reason", ""))

    def goto_centre():
        # Option 2. Selects the target (RadecObject/ChooseSolar), Pi-lomar's GoToTarget(), then centres.
        name = _ask("Target (e.g. m31, ngc 7000, Andromeda, '10.68 41.27', jupiter; x to quit): ")
        if not name or name.lower() == "x":
            return
        try:
            s.goto(name=name, centre=True)
        except NeedsConfirmation:  # The session has pictures: ask exactly as Select target would.
            if s.adapter.ask_session_complete():  # Pi-lomar's own question.
                s.goto(name=name, session_complete=True, centre=True)

    def solve_picture():
        # Option 3. A new picture with Pi-lomar's camera (simulated if the camera is disabled), or the newest
        # picture Pi-lomar already saved (eg the last light frame of an observation). Solved and labelled.
        newest = s.newest_picture()
        if newest is not None:
            print(f"Newest saved picture: {newest}")
        choice = _ask("1 Take a new picture   2 Solve the newest saved picture  [" +
                      ("2" if newest is not None else "1") + "]: ", "2" if newest is not None else "1")
        if choice == "2":
            if newest is None:
                print("No pictures found in Pi-lomar's data folder yet.")
                return
            show_result(s.solve_last(annotate=True))
        elif choice == "1":
            show_result(s.capture_and_solve(annotate=True))

    def align():
        # Option 4. The result is used by every later GOTO from plate solving tools (and auto-centre).
        print("Startup alignment: Pi-lomar visits about 6 stars or clusters spread over the sky,")
        print("plate-solves each, and fits the mount's fixed errors (home offsets, base tilt).")
        print("Takes 10-25 minutes. Don't Tune by hand meanwhile.")
        min_alt = _ask("Lowest altitude to use in degrees [30]: ", "30")
        if _ask("Start? [y/N] ").lower() != "y":
            return
        try:
            r = s.align(min_alt=float(min_alt))
        except NeedsConfirmation:
            if not s.adapter.ask_session_complete():  # Pi-lomar's own question.
                return
            r = s.align(min_alt=float(min_alt), session_complete=True)

    def backlash():
        # Option 5. Saved in data/platesolve/backlash.json and added to Tune moves that reverse a motor.
        print("Measure gear slack: Tune +2°, -2°, +2° on each axis with a plate solve after each.")
        print("Point at clear sky 30-60° up first (GOTO any target). About 2 minutes.")
        if _ask("Start? [y/N] ").lower() != "y":
            return
        r = s.backlash()
        print(f"Azimuth {r['az_deg']:.3f}°, altitude {r['alt_deg']:.3f}°. Re-run alignment afterwards.")

    def toggle_auto():
        # Settings and status -> a. Saved in data/platesolve/config.json; the main menu's GOTO target checks it.
        on = not bool(s.cfg["pilomar"].get("auto_centre_after_goto"))
        s.set_auto_centre(on)
        print("Auto-centre after GOTO is now " + ("ON: main menu 'GOTO target' will centre "
                                                  "with a picture afterwards." if on else "OFF."))

    def toggle_model_tracking():
        # Settings and status -> m. Saved in data/platesolve/config.json; read when an observation starts.
        on = not bool(s.cfg["pilomar"].get("tracking", {}).get("apply_model"))
        s.set_model_tracking(on)
        print("Model while tracking is now " + ("ON: from the next observation, Pi-lomar's tracking is corrected "
                                                "for the base tilt found by Startup alignment." if on else "OFF."))

    def toggle_guiding():
        # Settings and status -> k. Saved in data/platesolve/config.json; starts/stops at once during an observation.
        on = not bool(s.cfg["pilomar"].get("guiding", {}).get("enabled"))
        s.set_guiding(on)
        print("Plate-solve guiding is now " + ("ON: during observations a light frame is solved about once a "
                                               "minute and the target is Tuned back to the centre between frames. "
                                               "Pi-lomar's own drift tracker is paused while it runs." if on else "OFF."))

    def web():
        # Option 6. The web page runs in its own thread inside Pi-lomar, and stops when Pi-lomar exits.
        if s.web and s.web.running():
            print(f"Web page is running at {s.web.url()}")
            if _ask("Stop it? [y/N] ").lower() == "y":
                s.stop_web()
                print("Web page stopped.")
            return
        url = s.start_web()
        print(f"Open {url} on a phone or laptop on the same network.")
        if _ask("Start it automatically every time Pi-lomar starts? [y/N] ").lower() == "y":
            from . import settings
            settings.save_user_value(s.cfg, "web.enabled", True)
        if not s.cfg["web"].get("control_pin"):
            print("Tip: set web.control_pin in " + s.cfg["_config_file"] +
                  " to require a PIN before the page can move the telescope.")

    def gps():
        # Settings and status -> g. Reads the receiver in the background; changes the home location only when you answer y.
        if s.gps is None:
            print(f"GPS is off. Device: {s.cfg['gps']['device']} at {s.cfg['gps']['baud']} baud.")
            if _ask("Start reading the GPS now? [y/N] ").lower() != "y":
                return
            s.start_gps()
            print("Reading. Run this option again in a minute to see the fix.")
            return
        fix = s.gps.fix()
        for line in s.gps.describe():
            print(line)
        if fix.get("has_fix") and _ask("Use this as Pi-lomar's home location? [y/N] ").lower() == "y":
            s.use_gps_location()

    def status():
        # Part of option 7. The same information as the web page's status, as text.
        st = s.status()
        print(f"Pi-lomar position : azimuth {st.get('az_deg')}°, altitude {st.get('alt_deg')}°")
        t = st.get("target") or {}
        print(f"Target            : {t.get('name', 'none')}")
        m = st.get("model")
        print("Pointing model    : " + (f"{m['rms_after_deg']:.2f}° rms, fitted {m['fitted_at'][:16]}"
                                       if m else "none yet (run alignment)"))
        print(f"Auto-centre       : {'on' if st['auto_centre'] else 'off'}")
        mt = st.get("model_tracking") or {}
        print(f"Model tracking    : {'on' if mt.get('enabled') else 'off'}"
              + (f" (running: change {mt['change_az_deg']:+.3f}° az, {mt['change_alt_deg']:+.3f}° alt)"
                 if mt.get("active") else ""))
        gd = st.get("guiding") or {}
        print(f"Guiding           : {'on' if gd.get('enabled') else 'off'}"
              + (f" (running: {gd['solves']} solves, {gd['corrections']} corrections)" if gd.get("active") else ""))
        print(f"Web page          : {s.web.url() if s.web and s.web.running() else 'off'}")
        print(f"Horizon mask      : {s.horizon().describe()}")
        from .settings import solve_exposure
        exp, gain, source = solve_exposure(s.cfg)
        print(f"Solve pictures    : {exp:g} s at gain {gain:g} ({source}; Pi-lomar's own exposure is separate)")
        print(f"Settings file     : {s.cfg['_config_file']}")
        ls = st.get("last_solution")
        if ls:
            sol = ls["solution"]
            print(f"Last solve        : {ls['time']}  RA {sol.get('ra_deg', 0):.3f}° "
                  f"Dec {sol.get('dec_deg', 0):+.3f}°  ({ls['image']})")

    def focus_meter():
        # Option 7. Live star width while you turn the focus ring; Enter stops it. Runs in a thread so this
        # (main) thread can wait for Enter; the terminal keeps its turn the whole time.
        print("Live focus meter: point at a patch of sky with plenty of stars, then turn the focus ring")
        print("slowly. Smaller is sharper. When the width starts rising again, come back to the best value.")
        print("Press Enter to stop.")
        stop = threading.Event()
        result = {}

        def run():
            try:
                result["state"] = s.focus_live(stop=stop, on_update=lambda m: print(m.line()))
            except Exception as e:  # Shown after Enter, so it isn't lost among the readings.
                result["error"] = e
                stop.set()
                print(f"Focus meter stopped: {e}. Press Enter.")

        t = threading.Thread(target=run, name="platesolve-focus", daemon=True)
        t.start()
        try:
            input()
        except EOFError:
            pass
        stop.set()
        t.join(timeout=15)
        if "error" in result:
            raise RuntimeError(str(result["error"]))

    def settings_status():
        # Option 8. Status, then the switches that are rarely changed (kept out of the main list).
        status()
        print()
        print("a  Auto-centre after GOTO on/off    m  Model while tracking on/off")
        print("k  Keep centred (guiding) on/off    g  GPS location (optional)")
        print("Enter  back")
        choice = _ask("Choose: ").lower()
        if choice == "a":
            toggle_auto()
        elif choice == "k":
            toggle_guiding()
        elif choice == "m":
            toggle_model_tracking()
        elif choice == "g":
            gps()

    options = {
        "Centre":     {"label": "Centre on current target",        "bold": True, "call": _friendly(centre)},
        "GotoCentre": {"label": "GOTO and centre a target",        "bold": True, "call": _friendly(goto_centre)},
        "Solve":      {"label": "Solve a picture",                 "call": _friendly(solve_picture)},
        "Align":      {"label": "Startup alignment",               "call": _friendly(align), "break": True},
        "Backlash":   {"label": "Measure gear slack (backlash)",   "call": _friendly(backlash)},
        "Web":        {"label": "Web page start/stop",             "call": _friendly(web)},
        "Focus":      {"label": "Live focus meter",                "call": _friendly(focus_meter)},
        "Settings":   {"label": "Settings and status",             "call": _friendly(settings_status)},
    }
    return proceduremenu(options, "Plate solve tools", titlefg=titlefg, titlebg=titlebg)
