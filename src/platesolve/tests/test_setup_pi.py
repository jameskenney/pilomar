"""The settings a second, 50mm Pi-lomar starts with, and the Pi 3 being allowed to run it."""
import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("settings_50mm", ROOT / "scripts/settings_50mm.py")
settings_50mm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settings_50mm)


def params_135():
    return {"MotorParameters": {"azimuth": {"RestAngle": 0.0, "Orientation": 1, "GearRatio": 240},
                                "altitude": {"RestAngle": 0.0, "Orientation": -1, "GearRatio": 240}},
            "LensLength": 135.0, "HomeLat": "35.0 N", "UARTOverride": "/dev/ttyAMA0"}


def test_reversed_135_settings_become_normal_50mm_ones(tmp_path):
    src, data = tmp_path / "src", tmp_path / "data"
    (src / "old_50mm/platesolve").mkdir(parents=True)
    (src / "pilomar_params.json").write_text(json.dumps(params_135()))
    (src / "old_50mm/platesolve/config.json").write_text(json.dumps({"horizon": [1], "web": {"port": 8080}}))
    (src / "hipparcos.pkl").write_bytes(b"stars")
    settings_50mm.main(src, data)
    p = json.loads((data / "pilomar_params.json").read_text())
    assert p["MotorParameters"]["azimuth"]["RestAngle"] == 180.0
    assert p["MotorParameters"]["altitude"]["Orientation"] == 1
    assert p["MotorParameters"]["altitude"]["GearRatio"] == 240
    assert (p["LensLength"], p["MctlResetPin"], p["UARTOverride"], p["HomeLat"]) == (50.0, 23, None, "35.0 N")
    c = json.loads((data / "platesolve/config.json").read_text())
    assert c["horizon"] == [1] and c["web"] == {"port": 8080, "enabled": True}
    assert (data / "hipparcos.pkl").read_bytes() == b"stars"


def test_saved_50mm_settings_win_but_the_home_is_the_present_one(tmp_path):
    (tmp_path / "pilomar_params.json").write_text(json.dumps(params_135()))
    (tmp_path / "pilomar_params.backup_50mm.json").write_text(
        json.dumps({**params_135(), "HomeLat": "36.0 N", "MarkupInterval": 77}))
    settings_50mm.main(tmp_path, tmp_path / "data")
    p = json.loads((tmp_path / "data/pilomar_params.json").read_text())
    assert (p["MarkupInterval"], p["HomeLat"]) == (77, "35.0 N")


def test_pi_3_with_bookworm_is_allowed():
    text = (ROOT / "src/pilomar.py").read_text(encoding="utf-8")
    assert "'3/bookworm/64'" in re.search(r"SUPPORTED_SYSTEMS = \[.*?\]", text, re.S).group(0)
