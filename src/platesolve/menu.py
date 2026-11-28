"""The 'Plate solve tools' menu in Pi-lomar's main menu.

Built with Pi-lomar's own proceduremenu class (passed in by the adapter), so it
looks and behaves like the other tools menus. Each option runs in the
terminal, prints as it goes, and returns to this menu.
"""

from __future__ import annotations

import traceback

from .service import NeedsConfirmation


def _ask(prompt: str, default: str = "") -> str:
    text = input(prompt).strip()
    return text or default


def _friendly(func):
    """Show a one-line reason instead of Pi-lomar's OOPS traceback for expected problems."""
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
        print("Centre on the current target: picture -> plate solve -> Tune, repeated.")
        if not s.adapter.camera_enabled():
            print("Note: Pi-lomar's camera is disabled, so it will use a simulated star field "
                  "(Camera tools -> Enable camera for the real sky).")
        print(s.centre().get("reason", ""))

    def goto_centre():
        name = _ask("Target (e.g. m31, ngc 7000, Andromeda, '10.68 41.27', jupiter; x to quit): ")
        if not name or name.lower() == "x":
            return
        try:
            s.goto(name=name, centre=True)
        except NeedsConfirmation:
            if s.adapter.ask_session_complete():  # Pi-lomar's own question.
                s.goto(name=name, session_complete=True, centre=True)

    def capture_solve():
        show_result(s.capture_and_solve(annotate=True))

    def solve_last():
        p = s.newest_picture()
        if p is None:
            print("No pictures found in Pi-lomar's data folder yet.")
            return
        print(f"Newest picture: {p}")
        show_result(s.solve_last(annotate=True))

    def align():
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
        print(r["description"])

    def backlash():
        print("Measure gear slack: Tune +2°, -2°, +2° on each axis with a plate solve after each.")
        print("Point at clear sky 30-60° up first (GOTO any target). About 2 minutes.")
        if _ask("Start? [y/N] ").lower() != "y":
            return
        r = s.backlash()
        print(f"Azimuth {r['az_deg']:.3f}°, altitude {r['alt_deg']:.3f}°. Re-run alignment afterwards.")

    def toggle_auto():
        on = not bool(s.cfg["pilomar"].get("auto_centre_after_goto"))
        s.set_auto_centre(on)
        print("Auto-centre after GOTO is now " + ("ON: main menu 'GOTO target' will centre "
                                                  "with a picture afterwards." if on else "OFF."))

    def web():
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
        st = s.status()
        print(f"Pi-lomar position : azimuth {st.get('az_deg')}°, altitude {st.get('alt_deg')}°")
        t = st.get("target") or {}
        print(f"Target            : {t.get('name', 'none')}")
        m = st.get("model")
        print("Pointing model    : " + (f"{m['rms_after_deg']:.2f}° rms, fitted {m['fitted_at'][:16]}"
                                       if m else "none yet (run alignment)"))
        print(f"Auto-centre       : {'on' if st['auto_centre'] else 'off'}")
        print(f"Web page          : {s.web.url() if s.web and s.web.running() else 'off'}")
        print(f"Settings file     : {s.cfg['_config_file']}")
        ls = st.get("last_solution")
        if ls:
            sol = ls["solution"]
            print(f"Last solve        : {ls['time']}  RA {sol.get('ra_deg', 0):.3f}° "
                  f"Dec {sol.get('dec_deg', 0):+.3f}°  ({ls['image']})")

    options = {
        "Centre":     {"label": "Centre on current target",        "bold": True, "call": _friendly(centre)},
        "GotoCentre": {"label": "GOTO and centre a target",        "bold": True, "call": _friendly(goto_centre)},
        "Capture":    {"label": "Take picture and solve",          "call": _friendly(capture_solve)},
        "SolveLast":  {"label": "Solve newest picture",            "call": _friendly(solve_last), "break": True},
        "Align":      {"label": "Startup alignment",               "call": _friendly(align)},
        "Backlash":   {"label": "Measure gear slack (backlash)",   "call": _friendly(backlash), "break": True},
        "AutoCentre": {"label": "Auto-centre after GOTO on/off",   "call": _friendly(toggle_auto)},
        "Web":        {"label": "Web page start/stop",             "call": _friendly(web)},
        "Gps":        {"label": "GPS location (optional)",         "call": _friendly(gps)},
        "Status":     {"label": "Plate solving status",            "call": _friendly(status)},
    }
    return proceduremenu(options, "Plate solve tools", titlefg=titlefg, titlebg=titlebg)
