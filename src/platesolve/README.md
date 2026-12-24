# Plate solving for Pi-lomar

Plate solving takes a picture, works out exactly where in the sky it points (astrometry.net), and corrects the telescope with Pi-lomar's own Tune moves. Pi-lomar's idea of where it points is never changed, so tracking carries on as normal.

Everything lives in this folder. `pilomar.py` has 11 added lines (search for `PlateSolveHooks`). If anything here fails to load, Pi-lomar starts as usual without it.

## Install

astrometry.net and its index files (once):

```
sudo apt install astrometry.net astrometry-data-2mass-08-19
```

Nothing else is needed: the web page uses only Python's standard library, and OpenCV and pyserial are already installed by Pi-lomar.

## Plate solve tools menu

The last option on Pi-lomar's main menu. Existing option numbers don't change.

| Option | What it does |
|---|---|
| 1 Centre on current target | A fresh GOTO (Pi-lomar's position goes stale at its menu), then picture, plate solve, Tune, repeated until the target is within 0.1°. Ends with the gears pressed the way Pi-lomar will track, checked with one more picture. |
| 2 GOTO and centre a target | Type `m31`, `ngc 7000`, `Andromeda`, `jupiter` or co-ordinates (`10.68 41.27`). Refuses targets below 5° or within 30° of the Sun; warns about targets behind your horizon mask. |
| 3 Solve a picture | Take a new picture, or solve the newest one Pi-lomar saved (preview or light frame): position, error, and a labelled copy. |
| 4 Startup alignment | Visits about 6 targets clear of your horizon mask and fits the mount's fixed errors (home offsets, base tilt, axes not square). Later GOTOs are corrected automatically. 10–25 minutes. |
| 5 Measure gear slack (backlash) | Tune +2°, −2°, +2° on each axis with a solve after each. Point 30–60° up first. Centring keeps refining it afterwards. |
| 6 Web page start/stop | Starts the web page and shows its address. |
| 7 Live focus meter | Streams short pictures and shows the star width in pixels (smaller is sharper), better/worse, and the best so far, while you turn the focus ring. It measures the core of up to 8 stars near the middle of the picture (the part brighter than half the star's peak), so faint haloes don't count, and a single odd reading can't become the best. Enter stops it. The web page's Focus tab doesn't measure: it shows the live picture, for focusing by eye with a mask. Not during an observation (it needs the camera). |
| 8 Settings and status | Position, target, pointing model, horizon mask, settings file; then auto-centre after GOTO on/off, keep centred (guiding) on/off and the optional GPS. |

Plate-solve pictures use Pi-lomar's camera with their own exposure, separate from Pi-lomar's exposure setting (main menu 6), so the photos can use whatever suits the target: a planet at 0.5 s, say, while the solver still sees enough stars. The default follows the lens chosen in Camera tools → Choose lens:

| Lens | Solve picture |
|---|---|
| 6mm | 1 s, gain 4 |
| 16mm | 2 s, gain 8 |
| 25mm | 2 s, gain 12 |
| 35mm | 2 s, gain 16 |
| 50mm | 2 s, gain 16 |

Other focal lengths use the nearest one. Long lenses get more gain rather than longer exposures, because Pi-lomar doesn't track while it waits at the menu: 2 s keeps star trails under about 5 pixels on the 50mm. Settings and status shows what's in use; change it in the settings file (`capture.exposure_s` / `capture.gain` for every lens, or `capture.by_lens`). With Pi-lomar's camera disabled, Pi-lomar draws a simulated star field instead, so everything can be tried indoors.

## Dark frames

Dark frames are saved as raw `.dng` files only, since stacking doesn't use their jpgs. The jpg is kept if raw files are switched off or the `.dng` didn't save. Darks are counted on the Pictures tab but have no thumbnails.

## Keep centred: plate-solve guiding

Off by default. Switch it on with Plate solve tools → Settings and status → `k`, or the tick box on the web page's Observe tab (it starts or stops straight away during an observation).

During an observation, about once a minute a copy of the newest light frame is plate-solved in the background (about 5 s on a Pi 5; the camera carries on). The solve is compared with where the target was at mid-exposure, and if it is off by more than 3 pixels, 80% of the error is Tuned back in the next gap between frames: no frame is taken while the motors move. Pi-lomar's own drift tracker is paused while guiding runs and put back when the observation ends.

- A Tune against the tracking direction first takes up gear slack, so the camera stands still while the sky moves on: that is the correction. The camera thread waits that long (at most 20 s) so the next frame starts sharp.
- A jump bigger than 0.25° (a bad solve, or a skipped gear tooth) is only corrected when the next solve agrees; nothing over 1° is ever corrected; above 80° altitude it does nothing.
- **Tracking speed:** guiding also fits how fast the view drifts (from the last 15 minutes of solves) and adds that rate to the angles Pi-lomar's trajectory asks for, so the motors track at the corrected speed and stars stay round in longer frames. It starts after 4 solves over 4 minutes, changes smoothly, and is limited to 4°/h. With no solve to confirm it (cloud) it stops after another 3°. Unticking guiding during an observation stops the solves and Tunes but keeps the learned speed. The Observe tab shows the correction.
- **Moves planned ahead:** Pi-lomar normally sends the motors their tracking moves 20 minutes ahead, so a new tracking speed would arrive 20 minutes late and with a jump. While guiding runs they are planned only `plan_ahead_s` (150 s) ahead, and a new speed starts where the moves already sent end. Pi-lomar's own settings (`TrajectoryWindow`, `UseDynamicTrajectoryPeriods`) are put back when the observation ends.
- Every solve and Tune goes in `guide_log.csv` in the session folder, beside `light/`.
- Sudden jumps (a step bigger than `jump_deg` between solves) are kept out of the drift-rate fit, and the frames saved since the previous solve are listed in `suspect_frames.txt` beside the log, so stacking can leave them out. When a Tune was made, the log's `landed_az_pct` and `landed_alt_pct` show how much of it really happened (a warning when under `short_tune_pct`).
- Settings (`pilomar.guiding` in the settings file): `interval_s` 60, `gain` 0.8, `min_px` 3, `confirm_deg` 0.25, `max_deg` 1.0, `max_pause_s` 20, `pause_pilomar_tracker` true, `solve_cpulimit_s` 20, `rate_correction` true, `rate_window_s` 900, `rate_min_points` 4, `rate_min_span_s` 240, `rate_smooth` 0.7, `rate_max_deg_per_h` 4, `rate_max_offset_deg` 3, `plan_ahead_s` 150, `jump_deg` 0.06, `short_tune_pct` 50.

## Web page

From Plate solve tools → Web page, or set `"web": {"enabled": true}` to start it with Pi-lomar. Open the address it prints (for example `http://192.168.1.119:8080/`) on a phone or laptop on the same network.

- A sky dial: horizon at the edge, overhead in the middle, north up, as if looking down on the observatory. It shows the camera, the target, the last plate solve, the Moon and the Sun.
- GOTO with centring, centre, solve, alignment, gear slack, a nudge pad, home.
- While an observation runs: preview, tracking on/off, longer or shorter exposure (the same keys as Pi-lomar's observation screen).
- Observe: begin and stop an observation, its progress and newest picture; exposure, light frames and calibration frames; darks, flats, bias and dark flats.
- Gain (Observe tab, beside the exposure): the camera gain of Pi-lomar's own pictures, 1 to 22 on the Pi HQ camera, with presets (Moon and planets 1, bright sky 8, normal 16, dark site 22). It changes the `--analoggain` (or `--gain` / `-ag`) in the light, dark, bias, flat and dark flat commands of the camera driver in use, so calibration frames always match the lights, and Pi-lomar uses the new commands straight away, no restart. pilomar_params.json is saved at once. Like a new exposure it starts a new session folder (Pi-lomar asks "Is this session complete?" first), and the session's info.txt gets an "Analogue gain" line. Take new darks after changing it. Not while an observation runs. Plate-solve pictures and the focus meter keep their own gain.
- Focus: the live picture and a Start/Stop button, for focusing by eye with a Hartmann or Bahtinov mask. Tap a star to zoom in on it, tap again for the whole picture. Zoomed in, the view follows the star as it drifts. The exposure is chosen automatically; set `pilomar.focus.exposure_s` to fix it.
- Pictures: every session's pictures with thumbnails and a full-size viewer.
- Tools: every option of Pi-lomar's main menu, as at the terminal, with its output.
- Night: red night-vision mode.
- Stop: always available. It stops a running observation (like pressing `x`), stops a plate-solving job, or tells the motors to stop. A GOTO or homing move already under way finishes first (the microcontroller reads 'stop' only after the move): switch off the motor power if you need the motors to stop at once. For an observation started at the terminal, Pi-lomar's "stop this observation?" is answered yes for you.

**Pi-lomar's questions on the page.** Observe and Tools run Pi-lomar's own menu options (Begin observation, Set exposure time, Take dark frame set, Camera tools...), so its own checks and limits still apply. Whatever it asks ("Is this session complete? [y/N]", "[RETURN] to begin", "Choose option") appears on the page, and the option waits for your answer. The forms answer the obvious ones for you: the exposure you typed answers "New exposure time", Begin observation answers "OK to start". When Pi-lomar only waits for Enter ("[RETURN] to begin"), the page shows Start and Cancel; for darks, flats, bias and dark flats it also says how many frames, the exposure and whether the lens cap goes on. Stop ends a wait. Only the web job is answered this way; the terminal's own questions stay at the terminal. Aurora forecast opens its own window on the Pi's desktop, so it isn't available from the page.

The terminal and the web page take turns. While a menu option is open at Pi-lomar's terminal, the page waits; while the page is running something, a terminal menu option waits for it (and says so).

**Security:** anyone on your network who can open the page can see the status. To stop them moving the telescope, set a PIN: `"web": {"control_pin": "1234"}`. Stop never needs the PIN. Requests from other web sites are refused. To keep the page to the Pi itself, set `"web": {"host": "127.0.0.1"}`.

## GPS (optional)

For a GPS receiver such as the Adafruit Ultimate GPS Breakout on the Pi's UART5 (GPIO 12 TX, GPIO 13 RX, broken out on the Pi-lomar PCB):

1. Add `dtoverlay=uart5` to `/boot/firmware/config.txt` and reboot. The receiver appears as `/dev/ttyAMA5`.
2. Plate solve tools → Settings and status → `g`, or set `"gps": {"enabled": true}`.

It shows the fix, the number of satellites and how far the Pi's clock is from GPS time. A clock that is a minute out shifts the sky by a quarter of a degree, which matters at a dark site without internet. The location is copied into Pi-lomar only when you ask (menu, or "Use GPS as home location" on the web page).

## Settings

`data/platesolve/config.json` inside Pi-lomar's folder, kept separate from `pilomar_params.json`. Only list what you change, for example:

```json
{
  "pilomar": {"auto_centre_after_goto": true, "capture": {"by_lens": {"50": [3, 16]}}},
  "web": {"enabled": true, "control_pin": "2468"},
  "centering": {"tolerance_deg": 0.05}
}
```

### Horizon mask

Tell it which parts of your sky are blocked (trees, houses, hills). Each entry blocks the sky from `az_from` clockwise to `az_to`, from the horizon up to `up_to_alt`:

```json
{
  "horizon": [
    {"az_from": 200, "az_to": 260, "up_to_alt": 60},
    {"az_from": 340, "az_to": 20,  "up_to_alt": 35}
  ]
}
```

Startup alignment won't pick stars behind it, and a GOTO into it gets a warning (not a refusal: you know your sky).

All settings and their defaults: `settings.py` (Pi-lomar ones) and `engine/config.py` (plate solving). Steps per degree and the lens come from Pi-lomar automatically.

Logs, solutions, annotated pictures, the pointing model and thumbnails go in `data/platesolve/`.

## Files

| File | Role |
|---|---|
| `pilomar_adapter.py` | The only code that touches Pi-lomar's internals, and the hooks `pilomar.py` calls. |
| `service.py` | The actions, shared by the menu and the web page. |
| `menu.py` | Plate solve tools. |
| `jobs.py` | The shared turn-taking between terminal and web page, and background jobs. |
| `web/` | The web page (standard library HTTP server, one HTML, CSS and JS file). |
| `guiding.py` | Keep centred: plate-solve guiding during observations. |
| `gps.py` | Optional GPS. |
| `settings.py` | Settings file. |
| `engine/` | pilomar-platesolve v0.4.2 (MIT), unchanged: solving, centring, pointing model, backlash, annotation. |
| `tests/` | `python3 -m pytest src/platesolve/tests` (or `python3 -m unittest discover -s src/platesolve/tests -t src`). No hardware needed. |

Credits: `CREDITS.md`.
