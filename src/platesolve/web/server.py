"""Web page for Pi-lomar with plate solving.

Based on jabb1123's Pi-lomar web UI (https://github.com/jabb1123/pilomar,
branch feature/web_ui, pilomar/web/): the status panel that refreshes itself,
target selection, GOTO / observation / home actions, one operation at a time,
a live log, and the picture gallery with thumbnails and a lightbox. That
version runs on jabb1123's restructured Pi-lomar with FastAPI, Jinja2 and HTMX;
this one is rewritten for Pi-lomar 1.3.0 and changes:

* Python standard library only (http.server): nothing to pip-install on the
  Pi, and no internet needed at a dark site (HTMX came from a CDN).
* Plate solving: centre, GOTO + centre, solve, alignment, backlash, nudges,
  and the last solve's annotated picture.
* Safety: the terminal and the page take turns (jobs.Gate); a Stop button
  that always works; an optional PIN for anything that moves the telescope;
  POSTs need a custom header and JSON body, so another web site can't trigger
  them from your browser; picture paths are checked to stay inside Pi-lomar's
  data folder (the gallery checked only the file name, not the campaign and
  session parts); thumbnails are cached instead of rebuilt on every request.
* Night use: a red night-vision mode, a sky dial instead of plain numbers.
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..service import NeedsConfirmation

STATIC = Path(__file__).parent / "static"
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
FONT_FILES = {"Asap-Regular.ttf", "Asap-Medium.ttf", "Asap-SemiBold.ttf", "Asap-Bold.ttf"}
MAX_BODY = 16 * 1024
SETTINGS_ACTIONS = {"guiding", "auto-centre", "focus-step"}  # Move nothing: allowed while something is running.
OBSERVATION_KEYS = {"p": "preview picture", "t": "drift tracking on/off", "+": "longer exposure",
                    "-": "shorter exposure"}


class WebServer:
    def __init__(self, service):
        self.service = service
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def running(self) -> bool:
        return self.httpd is not None

    def start(self):
        if self.httpd is not None:
            return
        w = self.service.cfg["web"]
        handler = type("Handler", (_Handler,), {"app": self})
        self.httpd = ThreadingHTTPServer((w.get("host", "0.0.0.0"), int(w.get("port", 8080))), handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="platesolve-web", daemon=True)
        self.thread.start()
        self.service.adapter.log("platesolve: web page started at", self.url())

    def stop(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    def url(self) -> str:
        w = self.service.cfg["web"]
        host = w.get("host", "0.0.0.0")
        if host in ("0.0.0.0", ""):
            host = _lan_address()
        port = self.httpd.server_address[1] if self.httpd else int(w.get("port", 8080))
        return f"http://{host}:{port}/"

    # ------------------------------------------------------------------ actions

    def _menu_label(self, key: str) -> str:
        for o in self.service.adapter.menu_options():
            if o["key"] == key:
                return o["label"]
        raise ValueError(f"no main menu option '{key}'")

    def actions(self):
        s = self.service
        return {
            # name: (job name or None for instant, function(body) -> result, needs PIN)
            "select": (None, lambda b: s.select(_text(b, "target"), bool(b.get("session_complete"))), True),
            "goto": ("GOTO", lambda b: ("job", s.goto, {"name": _text(b, "target", ""),
                                                       "session_complete": bool(b.get("session_complete")),
                                                       "centre": bool(b.get("centre"))}), True),
            "centre": ("Centre on target", lambda b: ("job", s.centre, {}), True),
            "capture": ("Take picture and solve", lambda b: ("job", s.capture_and_solve, {}), True),
            "solve-last": ("Solve newest picture", lambda b: ("job", s.solve_last, {}), True),
            "align": ("Startup alignment", lambda b: ("job", s.align, {
                "min_alt": float(b.get("min_alt", 30)), "session_complete": bool(b.get("session_complete"))}), True),
            "backlash": ("Measure gear slack", lambda b: ("job", s.backlash, {}), True),
            "focus": ("Focus meter", lambda b: ("job", s.focus_live, {}), False),  # Doesn't move anything.
            "focus-step": (None, lambda b: s.focus_step(_text(b, "turned")), False),
            # The web app: Pi-lomar's own options, their questions answered on the page (remote_io.py).
            "session": ("Session settings", lambda b: ("job", s.apply_session, {
                "exposure_s": _num(b, "exposure_s"), "gain": _num(b, "gain"), "batch_size": _num(b, "batch_size", int),
                "control_batch_size": _num(b, "control_batch_size", int),
                "session_complete": bool(b.get("session_complete"))}), True),
            "observe": ("Observation", lambda b: ("job", s.begin_observation, {}), True),
            "pilomar": (lambda b: self._menu_label(_text(b, "key")),
                        lambda b: ("job", s.run_pilomar, {"key": _text(b, "key")}), True),
            "nudge": ("Nudge", lambda b: ("job", s.nudge, {"d_az_deg": float(b.get("d_az", 0)),
                                                        "d_alt_deg": float(b.get("d_alt", 0))}), True),
            "home": ("Home motors", lambda b: ("job", s.home, {}), True),
            "set-level": ("Set this as level", lambda b: ("job", s.set_level, {}), True),
            "auto-centre": (None, lambda b: {"auto_centre": s.set_auto_centre(bool(b.get("on")))}, True),
            "guiding": (None, lambda b: {"guiding": s.set_guiding(bool(b.get("on")))}, True),
            "gps-use": (None, lambda b: s.use_gps_location(), True),
        }


def _num(body: dict, key: str, kind=float):
    """An optional number from the page: None when missing or blank."""
    v = body.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        n = kind(float(v))
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number") from None
    if n < 0 or n > 100000:
        raise ValueError(f"'{key}' is out of range")
    return n


def _text(body: dict, key: str, default=None) -> str:
    v = body.get(key, default)
    if v is None:
        raise ValueError(f"'{key}' is missing")
    v = str(v).strip()
    if len(v) > 80:
        raise ValueError(f"'{key}' is too long")
    return v


def _lan_address() -> str:
    """Best guess at this Pi's address on the local network (no traffic is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET address: nothing is sent for UDP connect.
            return s.getsockname()[0]
    except OSError:
        return socket.gethostname() + ".local"


class _Handler(BaseHTTPRequestHandler):
    app: WebServer = None  # Set by WebServer.start().
    server_version = "pilomar-platesolve"

    def log_message(self, fmt, *args):  # Quiet: Pi-lomar's terminal is busy enough.
        pass

    # ------------------------------------------------------------------ helpers

    def _send(self, status: int, body: bytes, ctype: str, cache: str = "no-store"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self'; "
                             "script-src 'self'; font-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data):
        self._send(status, json.dumps(data, default=str).encode(), "application/json")

    def _error(self, status: int, message: str, **extra):
        self._json(status, {"error": message, **extra})

    def _file(self, path: Path, ctype: str | None = None, cache: str = "no-cache"):
        try:
            data = path.read_bytes()
        except OSError:
            return self._error(404, "not found")
        self._send(200, data, ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream", cache)

    def _safe_image(self, raw: str | None) -> Path | None:
        """Resolve a picture path and make sure it stays inside Pi-lomar's data folder."""
        if not raw:
            return None
        root = self.app.service.adapter.data_root.resolve()
        try:
            p = (root / raw).resolve()
        except (OSError, ValueError):
            return None
        if p.suffix.lower() not in IMAGE_TYPES or not p.is_file():
            return None
        try:
            p.relative_to(root)
        except ValueError:
            return None
        return p

    # ------------------------------------------------------------------ GET

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        path = url.path
        s = self.app.service
        try:
            if path in ("/", "/index.html"):
                return self._file(STATIC / "index.html", "text/html; charset=utf-8")
            if path in ("/app.js", "/style.css", "/favicon.svg"):
                return self._file(STATIC / path[1:])
            if path.startswith("/fonts/"):
                name = path.rsplit("/", 1)[-1]
                if name not in FONT_FILES:
                    return self._error(404, "not found")
                return self._file(Path(s.cfg["pilomar_root"]) / "fonts" / "Asap" / name, "font/ttf",
                                  cache="max-age=604800")
            if path == "/api/status":
                return self._json(200, s.status())
            if path == "/api/focus":
                return self._json(200, s.focus_state() or {})
            if path == "/api/pictures":
                return self._json(200, self._pictures())
            if path == "/api/session":
                return self._json(200, self._session(q.get("dir", [""])[0]))
            if path in ("/picture", "/thumb", "/view"):
                p = self._safe_image(q.get("path", [None])[0])
                if p is None:
                    return self._error(404, "picture not found")
                if path == "/thumb":
                    p = self._thumbnail(p)
                elif path == "/view":
                    p = self._view_copy(p)
                return self._file(p, IMAGE_TYPES.get(p.suffix.lower()), cache="max-age=3600")
            if path == "/focus-star.jpg":
                meter = s.focus_meter
                if meter is None or not meter.crop:
                    return self._error(404, "no star measured yet")
                return self._send(200, meter.crop, "image/jpeg", "no-store")
            if path in ("/focus-now.jpg", "/focus-best.jpg"):   # The same star now and at its sharpest.
                meter = s.focus_meter
                now, best = (meter.now_patch, meter.best_patch) if meter is not None else (None, None)
                if now is None or best is None:
                    return self._error(404, "no star measured yet")
                from .. import focus as fm
                return self._send(200, fm.patch_jpeg(now if path == "/focus-now.jpg" else best, best),
                                  "image/jpeg", "no-store")
            if path == "/focus-frame.jpg":
                meter = s.focus_meter
                if meter is None or not meter.frame:
                    return self._error(404, "no picture yet")
                return self._send(200, meter.frame, "image/jpeg", "no-store")
            if path == "/focus-zoom.jpg":
                # Any spot of the latest focus picture, enlarged: x and y are fractions of its width and height.
                meter = s.focus_meter
                image = None if meter is None else meter.image
                if image is None:
                    return self._error(404, "no picture yet")
                try:
                    fx = min(max(float(q.get("x", ["0.5"])[0]), 0.0), 1.0)
                    fy = min(max(float(q.get("y", ["0.5"])[0]), 0.0), 1.0)
                except ValueError:
                    return self._error(400, "x and y must be numbers")
                from .. import focus as fm
                h, w = image.shape[:2]
                return self._send(200, fm.crop_at(image, fx * w, fy * h, 64, 4), "image/jpeg", "no-store")
            if path == "/solution-picture":
                ls = s.last_solution or {}
                p = Path(ls.get("annotated") or ls.get("image") or "")
                if not p.is_file():
                    return self._error(404, "no solved picture yet")
                return self._file(p, IMAGE_TYPES.get(p.suffix.lower(), "image/jpeg"))
            return self._error(404, "not found")
        except Exception as e:
            return self._error(500, str(e))

    # ------------------------------------------------------------------ POST

    def do_POST(self):
        s = self.app.service
        name = urlparse(self.path).path.removeprefix("/api/")
        # A custom header and a JSON body can't be sent by a form on another web site,
        # so a page elsewhere can't move the telescope through your browser.
        if self.headers.get("X-Pilomar") != "1" or \
                not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._error(403, "requests must come from this page")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            return self._error(413, "request too large")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._error(400, "body must be a JSON object")

        if name == "stop":  # Always allowed, PIN or not, busy or not.
            return self._json(200, {"message": s.stop()})
        if name == "check-pin":
            return self._json(200, {"ok": self._pin_ok()})

        if name == "answer":  # Answers the question the running job is waiting on: allowed while busy.
            if not self._pin_ok():
                return self._error(401, "PIN needed", pin=True)
            try:
                s.answer(int(body.get("job", 0)), str(body.get("text", ""))[:200])
            except (RuntimeError, ValueError) as e:
                return self._error(409, str(e))
            return self._json(200, {"message": "Answered"})

        if name == "key":
            if not self._pin_ok():
                return self._error(401, "PIN needed", pin=True)
            key = str(body.get("key", ""))
            j = s.jobs.current
            web_observation = bool(j and j.state == "running" and j.name == "Observation")
            # 'x' (stop) only for an observation started here: Pi-lomar then asks 'stop?' on this page,
            # not at a terminal nobody may be watching.
            if key not in OBSERVATION_KEYS and not (key == "x" and web_observation):
                return self._error(400, "unknown key")
            if not s.adapter.observation_running():
                return self._error(409, "no observation is running")
            s.adapter.press_key(key)
            return self._json(200, {"message": f"Sent '{key}' ({OBSERVATION_KEYS.get(key, 'stop')})"})

        actions = self.app.actions()
        if name not in actions:
            return self._error(404, "unknown action")
        job_name, func, needs_pin = actions[name]
        if callable(job_name):
            try:
                job_name = job_name(body)
            except ValueError as e:
                return self._error(400, str(e))
        if needs_pin and not self._pin_ok():
            return self._error(401, "PIN needed", pin=True)
        busy = s.gate.owner
        if busy and name not in SETTINGS_ACTIONS:
            return self._error(409, f"Busy: {busy}. " + ("Finish what's open at Pi-lomar's terminal, "
                                                        "or go back to its main menu."
                                                        if busy == "terminal" else "Wait or press Stop."))
        try:
            result = func(body)
            if isinstance(result, tuple) and result and result[0] == "job":
                _, fn, kwargs = result
                if name == "goto" and kwargs.get("name") == "":
                    kwargs["name"] = None
                changes_target = (name == "goto" and kwargs.get("name")) or name == "align"
                images = s.adapter.session_images() if changes_target else None
                if images and not body.get("session_complete"):
                    raise NeedsConfirmation(images)
                job = s.jobs.start(job_name, self._guarded(fn), **kwargs)
                return self._json(202, {"job": job.to_dict()})
            return self._json(200, {"result": result})
        except NeedsConfirmation as e:
            return self._error(409, str(e), confirm="session", images=e.images)
        except (RuntimeError, ValueError) as e:
            return self._error(409, str(e))
        except Exception as e:  # Unexpected: still answer the page.
            s.adapter.log("platesolve: web action", name, "failed:", repr(e), level="warning")
            return self._error(500, f"{name} failed: {e}")

    def _guarded(self, fn):
        """Turn 'session has pictures' inside a job into a clear job failure message."""
        def run(job, **kwargs):
            try:
                return fn(job, **kwargs)
            except NeedsConfirmation as e:
                raise RuntimeError(str(e)) from None
        return run

    def _pin_ok(self) -> bool:
        pin = self.app.service.cfg["web"].get("control_pin")
        if not pin:
            return True
        given = self.headers.get("X-Pilomar-Pin") or ""
        return hmac.compare_digest(given.encode(), str(pin).encode())

    # ------------------------------------------------------------------ pictures

    def _pictures(self) -> list[dict]:
        """Sessions with pictures, newest first (jabb1123's gallery, extended to every image folder)."""
        root = self.app.service.adapter.data_root
        out = []
        for session in root.glob("campaign_*/session_*"):
            folders = {}
            newest = 0.0
            for d in sorted(p for p in session.iterdir() if p.is_dir()):
                jpgs = [f for f in d.glob("*.jpg") if ".solution." not in f.name]
                if jpgs:
                    folders[d.name] = len(jpgs)
                    newest = max(newest, max(f.stat().st_mtime for f in jpgs))
            if folders:
                out.append({"campaign": session.parent.name.removeprefix("campaign_"),
                            "session": session.name.removeprefix("session_"),
                            "dir": str(session.relative_to(root)), "folders": folders, "newest": newest})
        ann = Path(self.app.service.cfg["data_dir"]) / "annotated"
        if ann.is_dir():
            files = list(ann.glob("*.jpg"))
            if files:
                out.append({"campaign": "Plate solving", "session": "annotated pictures",
                            "dir": str(ann.relative_to(root)) if ann.is_relative_to(root) else "",
                            "folders": {"": len(files)}, "newest": max(f.stat().st_mtime for f in files)})
        return sorted(out, key=lambda x: x["newest"], reverse=True)

    def _session(self, rel: str) -> list[dict]:
        root = self.app.service.adapter.data_root.resolve()
        try:
            d = (root / rel).resolve()
            d.relative_to(root)
        except (ValueError, OSError):
            return []
        if not d.is_dir():
            return []
        files = [f for f in d.rglob("*.jpg") if ".solution." not in f.name]
        files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        return [{"path": str(f.relative_to(root)), "name": f.name, "folder": f.parent.name,
                 "kb": round(f.stat().st_size / 1024), "mtime": f.stat().st_mtime} for f in files[:500]]

    VIEW_PX = 1600      # Long side of the copy the picture viewer shows.
    VIEW_KEEP = 150     # Newest viewer copies kept on the card (about 0.5 MB each).

    def _view_copy(self, p: Path) -> Path:
        """1600 px copy for the picture viewer, made once and kept in data/platesolve/views.

        A full frame is 10-15 MB, which crawled over the Pi's Wi-Fi (19 Dec); this copy is about 0.5 MB and
        still shows trailing, haloes and focus clearly. The viewer links to the full picture as well. Only
        the newest VIEW_KEEP copies are kept, so the card doesn't fill up.
        """
        cache = Path(self.app.service.cfg["data_dir"]) / "views"
        root = self.app.service.adapter.data_root.resolve()
        out = cache / str(p.relative_to(root)).replace("/", "__")
        try:
            if out.exists() and out.stat().st_mtime >= p.stat().st_mtime:
                return out
            import cv2
            img = cv2.imread(str(p))
            if img is None:
                return p
            h, w = img.shape[:2]
            scale = float(self.VIEW_PX) / max(h, w)
            if scale >= 1:
                return p
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
            cache.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, 88])
            old = sorted(cache.glob("*"), key=lambda f: f.stat().st_mtime)[:-self.VIEW_KEEP]
            for f in old:
                try:
                    f.unlink()
                except OSError:
                    pass
            return out
        except Exception:
            return p  # No OpenCV or unreadable: serve the full picture.

    def _thumbnail(self, p: Path) -> Path:
        """320 px copy, made once and kept in data/platesolve/thumbs."""
        cache = Path(self.app.service.cfg["data_dir"]) / "thumbs"
        root = self.app.service.adapter.data_root.resolve()
        key = str(p.relative_to(root)).replace("/", "__")
        out = cache / key
        try:
            if out.exists() and out.stat().st_mtime >= p.stat().st_mtime:
                return out
            import cv2
            img = cv2.imread(str(p))
            if img is None:
                return p
            h, w = img.shape[:2]
            scale = 320.0 / max(h, w)
            if scale < 1:
                img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
            cache.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, 75])
            return out
        except Exception:
            return p  # No OpenCV or unreadable: serve the full picture.
