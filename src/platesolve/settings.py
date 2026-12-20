"""Settings for plate solving inside Pi-lomar.

Stored in ``<pilomar>/data/platesolve/config.json``, separate from
pilomar_params.json (Pi-lomar rewrites that file on exit, so extra keys there
could be lost or confuse it). Anything missing falls back to the defaults
below and to the engine's defaults (engine/config.py).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .engine.config import DEFAULTS as ENGINE_DEFAULTS, _merge

PILOMAR_DEFAULTS: dict = {
    "pilomar": {
        # After Pi-lomar's own GOTO target, take a picture and centre it.
        "auto_centre_after_goto": False,
        "regoto_after_s": 30,           # A GOTO longer than this is followed by a short second GOTO (0 = never).
        # Pictures taken for plate solving. These are separate from Pi-lomar's own exposure (main menu 6), which
        # stays free for the photos: a planet can be shot at 0.5 s while the solver still sees enough stars.
        # exposure_s / gain null = the default for the lens chosen in Pi-lomar (Camera tools -> Choose lens),
        # from "by_lens" below; a number here is used for every lens.
        "capture": {
            "exposure_s": None,
            "gain": None,
            # Focal length (mm) -> [exposure s, gain]. Lenses not listed use the nearest one.
            # Pi-lomar doesn't track while it waits at the menu, so long lenses get more gain rather than
            # longer exposures: 2 s keeps star trails under about 5 pixels even on the 50mm.
            "by_lens": {
                "6": [1.0, 4.0],
                "16": [2.0, 8.0],
                "25": [2.0, 12.0],
                "35": [2.0, 16.0],
                "50": [2.0, 16.0],
            },
        },
        # Live focus meter. exposure_s None: 1 s, or 2 s for lenses over 30mm (fewer stars per picture; trailing
        # where Pi-lomar doesn't track). stream: keep the camera open with Picamera2 when it's installed.
        "focus": {"exposure_s": None, "gain": 16.0, "stream": True, "max_minutes": 30},
        # Wait this long for a Tune move to be acknowledged by the microcontroller.
        "tune_timeout_s": 120,
        # Apply the startup-alignment model while Pi-lomar tracks (tracking.py): removes the slow drift
        # caused by the tilted base. Off by default. Takes effect when the next observation starts.
        # max_change_deg: the most it may move either axis away from Pi-lomar's own angles in one observation.
        "tracking": {"apply_model": False, "max_change_deg": 1.0},
        # Plate-solve guiding (guiding.py): during an observation, solve a light frame about once a minute and
        # Tune the target back to the centre between frames. Off by default. See guiding.py for each setting.
        "guiding": {"enabled": False, "interval_s": 60, "gain": 0.8, "min_px": 3, "confirm_deg": 0.25,
                    "max_deg": 1.0, "max_pause_s": 20, "pause_pilomar_tracker": True, "solve_cpulimit_s": 20,
                    "rate_correction": True, "rate_window_s": 900, "rate_min_points": 4, "rate_min_span_s": 240,
                    "rate_smooth": 0.7, "rate_max_deg_per_h": 4.0, "rate_max_offset_deg": 3.0,
                    "jump_deg": 0.06, "short_tune_pct": 50.0},
    },
    "web": {
        # Off until switched on from Plate solve tools (or here).
        "enabled": False,
        # 0.0.0.0 = reachable from phones and laptops on your network. 127.0.0.1 = this Pi only.
        "host": "0.0.0.0",
        "port": 8080,
        # Optional PIN needed for anything that moves the telescope or changes settings.
        # Reading the status page never needs it. null = no PIN.
        "control_pin": None,
    },
    "gps": {
        # Optional GPS receiver on a spare UART (see platesolve/README.md).
        "enabled": False,
        "device": "/dev/ttyAMA5",   # UART5 = GPIO 12 (TX) / 13 (RX) with dtoverlay=uart5
        "baud": 9600,
    },
}

# The engine's tmux and 'advisor' back ends are not used inside Pi-lomar.
ENGINE_OVERRIDES: dict = {
    "mount": {"backend": "pilomar"},
    # Parts of the sky you can't see: [{"az_from": 200, "az_to": 260, "up_to_alt": 60}, ...]. See horizon.py.
    "horizon": [],
    "capture": {"source": "pilomar"},
}


def config_file(data_root: str | Path) -> Path:
    return Path(data_root) / "platesolve" / "config.json"


def load(project_root: str | Path, data_root: str | Path | None = None) -> dict:
    """Return the merged settings. Never raises for a broken file: falls back to defaults."""
    data_root = Path(data_root or Path(project_root) / "data")
    path = config_file(data_root)
    user, error = {}, None
    if path.exists():
        try:
            user = json.loads(path.read_text(encoding="utf-8"))
            user.pop("_comment", None)
        except (OSError, ValueError) as e:
            error = f"{path}: {e} (using defaults)"
    cfg = _merge(_merge(_merge(ENGINE_DEFAULTS, PILOMAR_DEFAULTS), ENGINE_OVERRIDES), user)
    cfg["pilomar_root"] = str(project_root)
    cfg["data_dir"] = str(data_root / "platesolve")
    cfg["_config_file"] = str(path)
    cfg["_config_error"] = error
    return cfg


def save_user_value(cfg: dict, dotted_key: str, value) -> Path:
    """Change one setting (e.g. 'web.enabled') in the user's config file, keeping the rest."""
    path = Path(cfg["_config_file"])
    user = {}
    if path.exists():
        try:
            user = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            user = {}
    node, cfg_node = user, cfg
    parts = dotted_key.split(".")
    for p in parts[:-1]:
        node = node.setdefault(p, {})
        cfg_node = cfg_node.setdefault(p, {})
    node[parts[-1]] = value
    cfg_node[parts[-1]] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(user, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def solve_exposure(cfg: dict) -> tuple[float, float, str]:
    """(exposure s, gain, where it came from) for plate-solve pictures, for the lens in use."""
    c = cfg["pilomar"]["capture"]
    table = {}
    for k, v in (c.get("by_lens") or {}).items():
        try:
            table[float(k)] = (float(v[0]), float(v[1]))
        except (TypeError, ValueError, IndexError):
            continue
    try:
        f = float(cfg.get("optics", {}).get("focal_length_mm") or 16)
    except (TypeError, ValueError):
        f = 16.0
    if table:
        nearest = min(table, key=lambda k: (abs(k - f), k))
        exp, gain = table[nearest]
        source = f"{f:g}mm lens default" if nearest == f else f"default for {nearest:g}mm, nearest to {f:g}mm"
    else:
        exp, gain, source = 2.0, 8.0, "built-in default"
    if c.get("exposure_s") is not None or c.get("gain") is not None:
        source = "settings file"
    if c.get("exposure_s") is not None:
        exp = float(c["exposure_s"])
    if c.get("gain") is not None:
        gain = float(c["gain"])
    return exp, gain, source
