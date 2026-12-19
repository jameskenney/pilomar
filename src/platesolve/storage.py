"""Disk space for the web page's Storage panel.

Measures the drive that holds Pi-lomar's image root (which may be a USB drive, not the SD card), the size of
the current session folder, and how many more light frames fit. Read-only: nothing here writes, deletes or
touches the camera or motors. Callers cache the answer (see PlateSolveService.storage) so a night's sessions
with thousands of files aren't walked on every page refresh.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

IMAGE_TYPES = ("jpg", "dng", "fits")  # The types Pi-lomar's own ImageCount_Session() counts as frames.


def folder_bytes(folder: Path | None) -> int:
    """Total size of every file under folder (0 if it doesn't exist yet)."""
    if folder is None or not Path(folder).is_dir():
        return 0
    total = 0
    for root, _dirs, files in os.walk(folder):
        for f in files:
            try:
                total += os.stat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def light_frames(folder: Path | None) -> tuple[int, int]:
    """(frames, bytes) in a light folder. A frame is one picture name, whatever files it was saved as
    (eg m42_0001.jpg + m42_0001.dng count once), the same rule as Pi-lomar's ImageCount_Session()."""
    if folder is None or not Path(folder).is_dir():
        return 0, 0
    names, size = set(), 0
    for e in os.scandir(folder):
        if not e.is_file():
            continue
        stem, _, ext = e.name.rpartition(".")
        if ext.lower() in IMAGE_TYPES and stem:
            names.add(stem)
            try:
                size += e.stat().st_size
            except OSError:
                pass
    return len(names), size


def frame_set_bytes(picture: Path | None) -> int:
    """Size of one saved frame: the picture plus its siblings with the same name (eg .jpg and .dng)."""
    if picture is None or not Path(picture).is_file():
        return 0
    picture = Path(picture)
    stem = picture.name.rpartition(".")[0]
    total = 0
    for e in os.scandir(picture.parent):
        s, _, ext = e.name.rpartition(".")
        if s == stem and ext.lower() in IMAGE_TYPES and e.is_file():
            try:
                total += e.stat().st_size
            except OSError:
                pass
    return total


def summary(image_root: Path, session_dir: Path | None = None, light_dir: Path | None = None,
            newest_light: Path | None = None) -> dict:
    """What the Storage panel shows. Every value comes from the disk; nothing is assumed.

    bytes_per_frame: the current session's average light frame, or else the newest saved light frame
    (basis says which); None when there is nothing to measure yet, and then frames_remaining is None too.
    """
    out: dict = {"path": str(image_root)}
    if not Path(image_root).is_dir():
        # Eg a USB image drive that isn't mounted: say so rather than measure some other drive.
        out["error"] = f"image folder not found ({image_root})"
        return out
    try:
        du = shutil.disk_usage(image_root)
    except OSError as e:
        out["error"] = str(e)
        return out
    # free = space this user can write (what "available" means in df); used = what's taken.
    out.update(total_bytes=du.total, used_bytes=du.used, free_bytes=du.free,
               percent_used=round(du.used / du.total * 100, 1) if du.total else None)
    out["session_bytes"] = folder_bytes(session_dir)
    n, light_bytes = light_frames(light_dir)
    out["session_light_frames"] = n
    per, basis = None, None
    if n > 0 and light_bytes > 0:
        per, basis = light_bytes / n, "session"
    else:
        b = frame_set_bytes(newest_light)
        if b > 0:
            per, basis = float(b), "last frame"
    out["bytes_per_frame"] = round(per) if per else None
    out["basis"] = basis
    out["frames_remaining"] = int(du.free // per) if per else None
    return out
