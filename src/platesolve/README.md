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
| Centre on current target | Picture, plate solve, Tune, repeated until the target is within 0.1° of the centre. |
| GOTO and centre a target | Type `m31`, `ngc 7000`, `Andromeda`, `jupiter` or co-ordinates (`10.68 41.27`). Refuses targets below 5° or within 30° of the Sun. |
| Take picture and solve | One picture, its position, the error against Pi-lomar's position, and a labelled copy. |
| Solve newest picture | The most recent picture Pi-lomar saved (preview or light frame). |
| Startup alignment | Visits about 6 targets and fits the mount's fixed errors (home offsets, base tilt, axes not square). Later GOTOs are corrected automatically. 10–25 minutes. |
| Measure gear slack (backlash) | Tune +2°, −2°, +2° on each axis with a solve after each. Point 30–60° up first. |
| Auto-centre after GOTO on/off | When on, the main menu's GOTO target centres with a picture afterwards. Off by default. |
| Web page start/stop | Starts the web page and shows its address. |
| GPS location (optional) | Reads a GPS receiver; can copy its location into Pi-lomar's home setting. |
| Plate solving status | Position, target, pointing model, settings file. |

Pictures use Pi-lomar's camera with a 2 s exposure at gain 8 (change in the settings file). With Pi-lomar's camera disabled, Pi-lomar draws a simulated star field instead, so everything can be tried indoors.

## Web page

From Plate solve tools → Web page, or set `"web": {"enabled": true}` to start it with Pi-lomar. Open the address it prints (for example `http://192.168.1.119:8080/`) on a phone or laptop on the same network.

- A sky dial: horizon at the edge, overhead in the middle, north up, as if looking down on the observatory. It shows the camera, the target, the last plate solve, the Moon and the Sun.
- GOTO with centring, centre, solve, alignment, gear slack, a nudge pad, home.
- While an observation runs: preview, tracking on/off, longer or shorter exposure (the same keys as Pi-lomar's observation screen).
- Pictures: every session's pictures with thumbnails and a full-size viewer.
- Night: red night-vision mode.
- Stop: always available. It stops a running observation (like pressing `x`), stops a plate-solving job, or tells the motors to stop.

The terminal and the web page take turns. While a menu option is open at Pi-lomar's terminal, the page waits; while the page is running something, a terminal menu option waits for it (and says so).

**Security:** anyone on your network who can open the page can see the status. To stop them moving the telescope, set a PIN: `"web": {"control_pin": "1234"}`. Stop never needs the PIN. Requests from other web sites are refused. To keep the page to the Pi itself, set `"web": {"host": "127.0.0.1"}`.

## GPS (optional)

For a GPS receiver such as the Adafruit Ultimate GPS Breakout on the Pi's UART5 (GPIO 12 TX, GPIO 13 RX, broken out on the Pi-lomar PCB):

1. Add `dtoverlay=uart5` to `/boot/firmware/config.txt` and reboot. The receiver appears as `/dev/ttyAMA5`.
2. Plate solve tools → GPS location, or set `"gps": {"enabled": true}`.

It shows the fix, the number of satellites and how far the Pi's clock is from GPS time. A clock that is a minute out shifts the sky by a quarter of a degree, which matters at a dark site without internet. The location is copied into Pi-lomar only when you ask (menu, or "Use GPS as home location" on the web page).

## Settings

`data/platesolve/config.json` inside Pi-lomar's folder, kept separate from `pilomar_params.json`. Only list what you change, for example:

```json
{
  "pilomar": {"auto_centre_after_goto": true, "capture": {"exposure_s": 4, "gain": 16}},
  "web": {"enabled": true, "control_pin": "2468"},
  "centering": {"tolerance_deg": 0.05}
}
```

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
| `gps.py` | Optional GPS. |
| `settings.py` | Settings file. |
| `engine/` | pilomar-platesolve v0.4.2 (MIT), unchanged: solving, centring, pointing model, backlash, annotation. |
| `tests/` | `python3 -m pytest src/platesolve/tests` (or `python3 -m unittest discover -s src/platesolve/tests -t src`). No hardware needed. |

Credits: `CREDITS.md`.
