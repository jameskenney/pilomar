"""Measure tracking drift after a night: plate-solve an observation's saved light frames.

    cd ~/pilomar-dev/src
    python3 -m platesolve.drift_log ~/pilomar-dev/data/campaign_.../light --every 3

Each picture's centre is compared with the first picture's centre (or with --ra/--dec), using the
file's time. Nothing moves and Pi-lomar doesn't need to be running (but don't run this during an
observation: solving takes the Pi's CPU). Writes drift_log.csv beside the pictures and prints:

  - the steady drift in each direction (degrees an hour; a straight-line fit),
  - what is left after taking the straight line out (periodic error, gear slack, step noise),
  - the same in pixels a minute for the 50 mm and the 135 mm lens.
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import settings
from .engine.centering import expected_fov_width
from .engine.solvers import SolveError, SolveHint, make_solver

SCALE_ARCSEC = {"50 mm": 6.19, "135 mm": 2.37}  # HQ camera, 1.55 um pixels.
PICTURES = (".jpg", ".jpeg", ".png", ".fits", ".fit")


def offsets(ra, dec, ra0, dec0) -> tuple[float, float]:
    """(east, north) offset in degrees on the sky of (ra, dec) from (ra0, dec0)."""
    d_ra = ((ra - ra0 + 180) % 360) - 180
    return d_ra * math.cos(math.radians(dec0)), dec - dec0


def line_fit(t: list[float], y: list[float]) -> tuple[float, float, float]:
    """Slope, intercept and rms left over for y = a*t + b."""
    n = len(t)
    if n < 2:
        return 0.0, (y[0] if y else 0.0), 0.0
    mt, my = sum(t) / n, sum(y) / n
    stt = sum((x - mt) ** 2 for x in t)
    a = sum((x - mt) * (v - my) for x, v in zip(t, y)) / stt if stt else 0.0
    b = my - a * mt
    rms = math.sqrt(sum((v - (a * x + b)) ** 2 for x, v in zip(t, y)) / n)
    return a, b, rms


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", type=Path, help="folder of light frames from one observation")
    p.add_argument("--every", type=int, default=1, help="solve every Nth picture (default every one)")
    p.add_argument("--ra", type=float, help="target RA (deg); default: the first picture's centre")
    p.add_argument("--dec", type=float, help="target Dec (deg)")
    p.add_argument("--fov", type=float, help="field width (deg); default from Pi-lomar's lens setting")
    a = p.parse_args(argv)

    root = Path(__file__).resolve().parents[2]
    cfg = settings.load(root, root / "data")
    files = sorted((f for f in a.folder.iterdir() if f.suffix.lower() in PICTURES), key=lambda f: f.stat().st_mtime)
    files = files[::max(1, a.every)]
    if not files:
        print("No pictures in", a.folder)
        return 1
    fov = a.fov or expected_fov_width(cfg)
    work = root / "data" / "platesolve" / "work" / "drift_log"
    work.mkdir(parents=True, exist_ok=True)
    solver = make_solver(cfg, work)
    print(f"{len(files)} pictures, field about {fov:.2f} deg")

    rows, ref, hint_ra, hint_dec = [], None, a.ra, a.dec
    t0 = datetime.fromtimestamp(files[0].stat().st_mtime, timezone.utc)
    for f in files:
        when = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc)
        hint = SolveHint(ra_deg=hint_ra, dec_deg=hint_dec, radius_deg=fov if hint_ra is not None else None,
                         fov_width_deg=fov)
        try:
            s = solver.solve(f, hint)
        except SolveError as e:
            print(f"  {f.name}: not solved ({e})")
            continue
        hint_ra, hint_dec = s.ra_deg, s.dec_deg  # Next picture is close by: much faster.
        if ref is None:
            ref = (a.ra, a.dec) if a.ra is not None and a.dec is not None else (s.ra_deg, s.dec_deg)
        east, north = offsets(s.ra_deg, s.dec_deg, *ref)
        minutes = (when - t0).total_seconds() / 60
        rows.append({"file": f.name, "utc": when.isoformat(timespec="seconds"), "minutes": round(minutes, 2),
                     "ra_deg": round(s.ra_deg, 5), "dec_deg": round(s.dec_deg, 5),
                     "east_deg": round(east, 5), "north_deg": round(north, 5),
                     "off_deg": round(math.hypot(east, north), 5), "rotation_deg": round(s.rotation_deg, 3)})
        print(f"  {minutes:6.1f} min  east {east:+.4f}  north {north:+.4f}  ({f.name})")

    if len(rows) < 3:
        print("Too few pictures solved to measure drift.")
        return 1
    out = a.folder / "drift_log.csv"
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    t = [r["minutes"] / 60 for r in rows]
    se, _, re = line_fit(t, [r["east_deg"] for r in rows])
    sn, _, rn = line_fit(t, [r["north_deg"] for r in rows])
    rate = math.hypot(se, sn)
    left = math.hypot(re, rn)
    print()
    print(f"Solved {len(rows)} of {len(files)} over {t[-1] * 60:.0f} min. Written to {out}")
    print(f"Steady drift: east {se:+.3f}, north {sn:+.3f} deg/h  (total {rate:.3f} deg/h)")
    print(f"Left after the straight line (periodic error, slack, steps): {left * 3600:.1f} arcsec rms")
    for lens, scale in SCALE_ARCSEC.items():
        px_min = rate * 3600 / scale / 60
        print(f"  {lens}: drift {px_min:.2f} px/min ({px_min / 3:.2f} px in 20 s), "
              f"left-over {left * 3600 / scale:.1f} px rms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
