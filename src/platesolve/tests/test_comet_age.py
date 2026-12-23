"""The age of the comet list, when the Minor Planet Center leaves the date blank for some comets."""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[2] / "pilomar.py").read_text(encoding="utf-8")
NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)


def age(tmp_path, stamps):
    (tmp_path / "data").mkdir()
    (tmp_path / "data/CometEls.txt").write_text("".join(f"{'x' * 81}{s:8}  -2.0  4.0  C/1995 O1\n" for s in stamps))
    log = type("Log", (), {"Log": lambda self, *a, **k: None})()
    names = {"ProjectRoot": str(tmp_path), "MainLog": log, "NowUTC": lambda: NOW, "os": __import__("os"),
             "MctlStringToDatetime": lambda t: datetime.strptime(t, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)}
    exec(re.search(r"^def CometDataAge\(\):.*?^    return filedays$", SOURCE, re.S | re.M).group(0), names)
    return names["CometDataAge"]()


def test_blank_first_date_uses_the_next_dated_comet(tmp_path):
    day = (NOW - timedelta(days=5)).strftime("%Y%m%d")
    assert age(tmp_path, ["", day, "20200101"]) == 5


def test_no_dates_at_all_does_not_stop_pilomar(tmp_path):
    assert age(tmp_path, ["", ""]) is None
