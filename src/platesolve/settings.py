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
        # Picture used for plate solving, taken with Pi-lomar's camera settings.
        "capture": {"exposure_s": 2.0, "gain": 8.0},
        # Live focus meter. exposure_s None: 1 s, or 2 s for lenses over 30mm (fewer stars per picture; trailing
        # where Pi-lomar doesn't track). stream: keep the camera open with Picamera2 when it's installed.
        "focus": {"exposure_s": None, "gain": 16.0, "stream": True, "max_minutes": 30},
        # Wait this long for a Tune move to be acknowledged by the microcontroller.
        "tune_timeout_s": 120,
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
