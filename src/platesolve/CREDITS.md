# Credits

Plate solving inside Pi-lomar builds on other people's work. Thank you to all of them.

## Pi-lomar

**Short-bus** wrote Pi-lomar: the observatory design, the software this plugs into, and `pilomarplatesolve.py`, Pi-lomar's own astrometry.net solver. The fixes to that solver in this branch keep his design. His comments in it also gave the per-lens star-detection settings (16 mm: `--objs 120 --uniformize 120 --sigma 6`; 50 mm: `--objs 80 --uniformize 80 --sigma 8`) and the idea for the annotated overlay picture.
https://github.com/Short-bus/pilomar (GPL-3.0)

## Code and ideas from Pi-lomar forks

| Who | What we used | Where it went |
|---|---|---|
| **jabb1123** (Jacob Riedel) | The Pi-lomar web UI on the `feature/web_ui` branch: a self-refreshing status panel, target selection, GOTO / observation / home actions, one operation at a time with a status record (`_OpState`), a live log, and the picture gallery with thumbnails and a lightbox. https://github.com/jabb1123/pilomar | `web/server.py`, `web/static/*`, `jobs.py` |
| **tproffen** (Thomas Proffen) | The PiGPS extension: Adafruit Ultimate GPS on UART5 (GPIO 12/13, broken out on the Pi-lomar PCB), `dtoverlay=uart5`, the PMTK start-up commands, and the precision (DOP) wording. https://github.com/tproffen/ORCSpilomar | `gps.py` |
| **mhenman** | The launcher finds its own folder instead of assuming `/home/pi/pilomar`. https://github.com/mhenman/pilomar | `src/pilomar` |
| **Kgotso-Koete** | Found that `folderhandler.AddProjectFolder()` strips characters from the whole folder path, and fixed it in his fork by cutting paths at `pilomar/`. Fixed here by cleaning only the part below Pi-lomar's folder (or the USB drive), so any folder name works. https://github.com/Kgotso-Koete/pilomar | `src/pilomar.py` (`AddProjectFolder`) |

The web page is a rewrite for Pi-lomar 1.3.0, not a copy: jabb1123's version runs on his restructured Pi-lomar with FastAPI, Jinja2 and HTMX. The design and the features listed above are his. The changes made here are listed at the top of `web/server.py`.

The GPS code is also a rewrite. tproffen's version uses an adapted copy of the Adafruit CircuitPython GPS library (MIT, Tony DiCola and James Carr); this one has a small NMEA parser of its own, so nothing from that library is included.

All four forks are of Pi-lomar and carry its GPL-3.0 licence, like this branch.

## Plate-solving engine

`engine/` is **pilomar-platesolve** by jameskenney, copied unchanged from v0.4.2. MIT licence (`engine/LICENSE`), which allows its use inside this GPL project.
https://github.com/jameskenney/pilomar-platesolve

## Other software

- **astrometry.net** (Dustin Lang, David W. Hogg and others) does the actual plate solving: `solve-field` and the 2MASS-based index files. https://astrometry.net
- **Hipparcos catalogue** (ESA, 1997), read from Pi-lomar's `hip_main.dat`, for star circles and names on annotated pictures.
- **Asap** typeface by The Asap Project Authors (Omnibus-Type; SIL Open Font License 1.1), already in Pi-lomar's `fonts` folder, used by the web page.
- **OpenCV**, already installed by Pi-lomar, for picture clean-up, annotation and thumbnails.
