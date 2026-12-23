#!/usr/bin/env python3
"""Make the settings of a 50mm Pi-lomar from files copied off another one. Called by setup_pi.

    settings_50mm.py <folder of copied files> <this Pi-lomar's data folder>

Uses the other Pi's saved 50mm settings if there are any, else its present ones, and then sets everything that
belongs to this telescope: normal (not reversed) cradle, home due south and level, 50mm lens, Pico reset on GPIO 23,
this Pi's own serial port. Motor positions and the pointing model are never copied.
"""
import json
import shutil
import sys
from pathlib import Path


def telescope_settings(params: dict) -> dict:
    for axis, rest in (("azimuth", 180.0), ("altitude", 0.0)):
        motor = find_motor(params, axis)
        motor.update({"RestAngle": rest, "Orientation": 1, "Driver": "tmc2209",
                      "MicrostepRatio": 4, "SlewMicrostepRatio": 4})
    params.update({"LensLength": 50.0, "LensHorizontalFov": 6.98, "LensVerticalFov": 5.23,
                   "MctlResetPin": 23, "UARTOverride": None, "CameraEnabled": True})
    return params


def find_motor(node, axis):
    """The motor's block of settings, wherever it sits in the file."""
    found = []

    def walk(n):
        if isinstance(n, dict):
            for k, v in n.items():
                if k.lower() == axis and isinstance(v, dict) and "Orientation" in v:
                    found.append(v)
                walk(v)
    walk(node)
    if len(found) != 1:
        raise SystemExit(f"Expected one '{axis}' motor block in the settings, found {len(found)}. Nothing written.")
    return found[0]


def solver_settings(config: dict) -> dict:
    config.setdefault("web", {})["enabled"] = True
    return config


def main(src: Path, data: Path) -> None:
    saved = src / "pilomar_params.backup_50mm.json"
    source = saved if saved.exists() else src / "pilomar_params.json"
    if not source.exists():
        raise SystemExit("No Pi-lomar settings were copied: check the address and password, then run this again.")
    params = telescope_settings(json.loads(source.read_text()))
    present = src / "pilomar_params.json"
    if present.exists():   # Where it stands: the present settings are the newest.
        now = json.loads(present.read_text())
        params.update({k: now[k] for k in ("HomeLat", "HomeLon", "LocalTZ") if k in now})
    configs = [src / "old_50mm/platesolve/config.json", src / "old_50mm/config.json", src / "platesolve/config.json"]
    config = next((c for c in configs if c.exists()), None)
    solver = solver_settings(json.loads(config.read_text()) if config else {})

    (data / "platesolve").mkdir(parents=True, exist_ok=True)
    (data / "platesolve/config.json").write_text(json.dumps(solver, indent=2) + "\n")
    for f in src.iterdir():
        if f.is_file() and "hip" in f.name.lower():
            shutil.copy2(f, data / f.name)
            print("Copied", f.name)
    # Last, because setup_pi takes this file as the sign that the settings are in place.
    (data / "pilomar_params.json").write_text(json.dumps(params, indent=4) + "\n")
    print(f"Settings made from {source.name}" + (f" and {config.relative_to(src)}" if config else ""))
    print("Home:", params.get("HomeLat"), params.get("HomeLon"), "- lens:", params["LensLength"], "mm")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
