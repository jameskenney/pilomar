"""Horizon mask: the parts of the sky this observer can't see (trees, houses, hills).

Set once in data/platesolve/config.json, for example a tree to the south-west and a house to the north:

    "horizon": [
        {"az_from": 200, "az_to": 260, "up_to_alt": 60},
        {"az_from": 340, "az_to": 20,  "up_to_alt": 35}
    ]

Each entry blocks the sky from az_from clockwise to az_to (so 340 -> 20 passes through north), from the
horizon up to up_to_alt degrees. Startup alignment skips stars behind it; a GOTO into it gets a warning
(the observer may know better, so it isn't refused).
"""
from __future__ import annotations


class Horizon:
    def __init__(self, entries=None):
        self.zones = []
        for e in entries or []:
            try:
                self.zones.append((float(e["az_from"]) % 360, float(e["az_to"]) % 360, float(e["up_to_alt"])))
            except (KeyError, TypeError, ValueError):
                raise ValueError(f"horizon entry {e!r} needs az_from, az_to and up_to_alt numbers") from None

    @staticmethod
    def _in_arc(az: float, a: float, b: float) -> bool:
        az %= 360
        return a <= az <= b if a <= b else (az >= a or az <= b)

    def blocked(self, az: float, alt: float) -> bool:
        return any(self._in_arc(az, a, b) and alt < top for a, b, top in self.zones)

    def describe(self) -> str:
        if not self.zones:
            return "none set"
        return "; ".join(f"az {a:.0f}-{b:.0f} below alt {t:.0f}" for a, b, t in self.zones)
