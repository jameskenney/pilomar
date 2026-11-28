"""Optional GPS receiver: location for Pi-lomar's home setting, and a clock check.

Off unless switched on (settings: gps.enabled, or Plate solve tools -> GPS).
Nothing is changed automatically: the location is only copied into Pi-lomar
when you choose "Use GPS as home location".

Hardware and setup follow tproffen's PiGPS extension for Pi-lomar
(https://github.com/tproffen/ORCSpilomar, extensions/PiGPS): an Adafruit
Ultimate GPS Breakout (or any 9600-baud NMEA receiver) on UART5, which uses
GPIO 12 and 13. Those pins are broken out on the Pi-lomar PCB. Enable it in
/boot/firmware/config.txt with:

    dtoverlay=uart5

and the receiver appears as /dev/ttyAMA5. The PMTK start-up commands and
the precision (DOP) wording below come from tproffen's gpsFix.py. His version
uses a copy of the Adafruit CircuitPython GPS library; this one has a small
parser for the two sentences it needs (GGA for the fix, RMC for date and
time), with checksum checks, so it can be tested without hardware.

Why a clock check: Pi-lomar, plate solving and GOTO all depend on the Pi's
clock. At a dark site without internet the clock can drift (the Pi 5 keeps
time only with a battery on its RTC connector). A few seconds is harmless;
minutes move the sky by a noticeable amount (1 minute of time = 0.25° of RA).
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

PMTK_OUTPUT_GGA_RMC = b"PMTK314,0,1,0,1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0"  # From tproffen's gpsRead.py.
PMTK_RATE_1HZ = b"PMTK220,1000"


def checksum_ok(sentence: str) -> bool:
    s = sentence.strip()
    if not s.startswith("$") or "*" not in s:
        return False
    body, _, given = s[1:].partition("*")
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    try:
        return calc == int(given[:2], 16)
    except ValueError:
        return False


def with_checksum(body: bytes) -> bytes:
    calc = 0
    for b in body:
        calc ^= b
    return b"$" + body + b"*" + f"{calc:02X}".encode() + b"\r\n"


def _coord(value: str, hemi: str, deg_digits: int) -> float | None:
    """NMEA ddmm.mmmm / dddmm.mmmm to signed degrees."""
    if not value or not hemi:
        return None
    try:
        deg = float(value[:deg_digits])
        minutes = float(value[deg_digits:])
    except ValueError:
        return None
    v = deg + minutes / 60.0
    return -v if hemi in ("S", "W") else v


def describe_dop(dop: float | None) -> str:
    """Dilution of precision in words (wording from tproffen's gpsFix.py)."""
    if dop is None:
        return "unknown"
    if dop > 20:
        return "poor"
    if dop > 10:
        return "fair"
    if dop > 5:
        return "moderate"
    if dop > 2:
        return "good"
    if dop > 1:
        return "excellent"
    return "ideal"


class NmeaState:
    """What the receiver has told us so far."""

    def __init__(self):
        self.has_fix = False
        self.lat_deg: float | None = None
        self.lon_deg: float | None = None
        self.altitude_m: float | None = None
        self.satellites: int | None = None
        self.hdop: float | None = None
        self.gps_time: datetime | None = None
        self.clock_offset_s: float | None = None   # Pi clock minus GPS time.
        self.updated: float | None = None
        self.sentences = 0
        self.bad_checksums = 0

    def feed(self, line: str, received: datetime | None = None) -> bool:
        """Parse one NMEA line. Returns True if it was understood."""
        line = line.strip()
        if not line.startswith("$"):
            return False
        if not checksum_ok(line):
            self.bad_checksums += 1
            return False
        fields = line[1:line.index("*")].split(",")
        kind = fields[0][2:]  # GPGGA, GNGGA... -> GGA
        self.sentences += 1
        if kind == "GGA" and len(fields) >= 10:
            quality = int(fields[6]) if fields[6].isdigit() else 0
            self.has_fix = quality > 0
            if self.has_fix:
                self.lat_deg = _coord(fields[2], fields[3], 2)
                self.lon_deg = _coord(fields[4], fields[5], 3)
                self.satellites = int(fields[7]) if fields[7].isdigit() else None
                self.hdop = _float(fields[8])
                self.altitude_m = _float(fields[9])
                self.updated = time.time()
            return True
        if kind == "RMC" and len(fields) >= 10:
            if fields[2] == "A" and len(fields[1]) >= 6 and len(fields[9]) == 6:
                try:
                    t = datetime.strptime(fields[9] + fields[1][:6], "%d%m%y%H%M%S").replace(tzinfo=timezone.utc)
                    frac = float("0" + fields[1][6:]) if len(fields[1]) > 6 else 0.0
                    t = t.replace(microsecond=int(frac * 1e6))
                except ValueError:
                    return True
                self.gps_time = t
                now = received or datetime.now(timezone.utc)
                self.clock_offset_s = (now - t).total_seconds()
            return True
        return True

    def fix(self) -> dict:
        return {"has_fix": self.has_fix and self.lat_deg is not None and self.lon_deg is not None,
                "lat_deg": self.lat_deg, "lon_deg": self.lon_deg, "altitude_m": self.altitude_m,
                "satellites": self.satellites, "hdop": self.hdop, "precision": describe_dop(self.hdop),
                "gps_time": self.gps_time.isoformat() if self.gps_time else None,
                "clock_offset_s": round(self.clock_offset_s, 2) if self.clock_offset_s is not None else None,
                "age_s": round(time.time() - self.updated, 1) if self.updated else None}


def _float(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


class GpsReader:
    """Reads the receiver in a background thread."""

    def __init__(self, device: str = "/dev/ttyAMA5", baud: int = 9600):
        self.device, self.baud = device, baud
        self.state = NmeaState()
        self.error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="platesolve-gps", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        try:
            import serial  # pyserial: already installed for Pi-lomar's microcontroller link.
        except ImportError:
            self.error = "pyserial is not installed"
            return
        while not self._stop.is_set():
            try:
                with serial.Serial(self.device, baudrate=self.baud, timeout=1) as port:
                    self.error = None
                    port.write(with_checksum(PMTK_OUTPUT_GGA_RMC))
                    port.write(with_checksum(PMTK_RATE_1HZ))
                    while not self._stop.is_set():
                        raw = port.readline()
                        if raw:
                            self.state.feed(raw.decode("ascii", errors="ignore"))
            except Exception as e:  # Unplugged, wrong device, permissions...
                self.error = f"{self.device}: {e}"
                self._stop.wait(10)

    def fix(self) -> dict:
        out = self.state.fix()
        if self.error:
            out["error"] = self.error
        return out

    def describe(self) -> list[str]:
        f = self.fix()
        lines = [f"GPS device {self.device} at {self.baud} baud"]
        if f.get("error"):
            lines.append(f"  problem: {f['error']}")
        if not f["has_fix"]:
            lines.append(f"  no fix yet ({self.state.sentences} sentences received)")
            return lines
        lines.append(f"  position  {f['lat_deg']:.5f}°, {f['lon_deg']:.5f}°  "
                     f"({f['satellites']} satellites, precision {f['precision']})")
        if f["clock_offset_s"] is not None:
            off = f["clock_offset_s"]
            note = "fine" if abs(off) < 5 else "check the Pi's clock: the sky will be offset"
            lines.append(f"  Pi clock  {off:+.1f} s compared with GPS ({note})")
        return lines
