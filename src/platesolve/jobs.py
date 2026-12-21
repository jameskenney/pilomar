"""One-at-a-time control of the telescope, shared by the terminal and the web page.

Pi-lomar's terminal menu runs in the main thread and waits at its prompt with
``input()``. The web page runs in other threads. Both can move the motors, so a
single ``Gate`` decides who may act:

* While a terminal menu option is running, the terminal holds the gate
  (Pi-lomar's main menu PreCall/PostCall hooks take and release it). The web
  page stays read-only and says the terminal is busy.
* While a web job runs, the web holds the gate. If you pick a menu option at
  the terminal meanwhile, the terminal waits for the job to finish (it prints
  what it is waiting for) and then carries on.

The idea of one long-running operation at a time, with a status record the
page can poll, comes from jabb1123's web UI for Pi-lomar
(https://github.com/jabb1123/pilomar, branch feature/web_ui, ``_OpState``).
This version adds an atomic start (two quick clicks can't start two jobs),
cooperative cancelling, and a per-job log.
"""

from __future__ import annotations

import collections
import re
import sys
import threading
import time
import traceback
from datetime import datetime, timezone


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")  # Pi-lomar's terminal colours.


class Cancelled(Exception):
    """Raised inside a job when the user pressed Stop."""


class Gate:
    """A lock that remembers who holds it ('terminal' or 'web: <job name>')."""

    def __init__(self):
        self._cond = threading.Condition()
        self._owner: str | None = None
        self._thread: int | None = None
        self._depth = 0

    @property
    def owner(self) -> str | None:
        with self._cond:
            return self._owner

    def try_acquire(self, owner: str) -> bool:
        with self._cond:
            me = threading.get_ident()
            if self._owner is None:
                self._owner, self._thread, self._depth = owner, me, 1
                return True
            if self._thread == me:  # Re-entrant for the same thread.
                self._depth += 1
                return True
            return False

    def acquire(self, owner: str, waiting=None, poll_s: float = 5.0) -> None:
        """Block until free. ``waiting(current_owner)`` is called every poll_s while waiting."""
        with self._cond:
            me = threading.get_ident()
            while self._owner is not None and self._thread != me:
                if waiting:
                    waiting(self._owner)
                self._cond.wait(poll_s)
            if self._owner is None:
                self._owner, self._thread, self._depth = owner, me, 1
            else:
                self._depth += 1

    def release(self) -> None:
        """Release if this thread holds the gate; otherwise do nothing."""
        with self._cond:
            if self._thread != threading.get_ident() or self._owner is None:
                return
            self._depth -= 1
            if self._depth <= 0:
                self._owner, self._thread, self._depth = None, None, 0
                self._cond.notify_all()

    def held_by_me(self) -> bool:
        with self._cond:
            return self._owner is not None and self._thread == threading.get_ident()


class Job:
    def __init__(self, job_id: int, name: str):
        self.id = job_id
        self.name = name
        self.state = "running"          # running / done / failed / cancelled
        self.message = ""
        self.result = None
        self.started = datetime.now(timezone.utc)
        self.finished: datetime | None = None
        self.log: collections.deque[str] = collections.deque(maxlen=400)
        self.cancel_requested = threading.Event()
        self.prompt: str | None = None   # A question from Pi-lomar waiting for an answer on the page.
        self.console = None              # remote_io.Console while a Pi-lomar function runs in this job.

    _SET = re.compile(r"CaptureSetFull: (\d+) of (\d+)")
    _ALIGN = re.compile(r"^\S+ \[(\d+)/(\d+)\] (.*)")
    _PICTURE = re.compile(r"^\S+ \[(\d+)\] Capturing")

    def progress(self) -> str:
        """One plain line saying what the job is doing now, read from its own output."""
        if self.state != "running":
            return ""
        lines = list(self.log)
        name = self.name.lower()
        for line in reversed(lines[-80:]):
            m = self._SET.search(line)
            if m:
                kind = ("dark frames" if "dark flat" not in name and "dark" in name else
                        "dark flat frames" if "dark flat" in name else
                        "flat frames" if "flat" in name else "bias frames" if "bias" in name else "frames")
                cap = " · keep the lens cap on" if kind in ("dark frames", "bias frames", "dark flat frames") else ""
                return f"Taking {kind}: {m.group(1)} of {m.group(2)}{cap}"
            m = self._ALIGN.search(line)
            if m:
                solved = sum("Solved by" in l for l in lines)
                failed = sum("solve failed" in l for l in lines)
                return (f"Alignment: spot {m.group(1)} of {m.group(2)} ({m.group(3).strip()}) · "
                        f"{solved} solved, {failed} failed so far")
            m = self._PICTURE.search(line)
            if m:
                return f"Centring: picture {m.group(1)}, solving…"
        return ""

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "state": self.state, "message": self.message,
                "progress": self.progress(),
                "result": self.result, "started": self.started.isoformat(timespec="seconds"),
                "finished": self.finished.isoformat(timespec="seconds") if self.finished else None,
                "log": list(self.log)[-200:], "prompt": self.prompt}


class _ThreadRouter:
    """Stand-in for sys.stdout: text printed by a web job goes to that job's log.

    Printing from any other thread (the terminal, Pi-lomar's own threads) goes
    to the real stdout exactly as before. Not an io.TextIOBase subclass on
    purpose: that would answer isatty(), fileno() and encoding itself instead
    of passing them through to the real terminal.
    """

    def __init__(self, real):
        self._real = real
        self._sinks: dict[int, object] = {}
        self._lock = threading.Lock()

    def attach(self, sink) -> None:
        with self._lock:
            self._sinks[threading.get_ident()] = sink

    def detach(self) -> None:
        with self._lock:
            self._sinks.pop(threading.get_ident(), None)

    def write(self, text):
        sink = self._sinks.get(threading.get_ident())
        if sink is None:
            return self._real.write(text)
        sink(text)
        return len(text)

    def flush(self):
        try:
            self._real.flush()
        except Exception:
            pass

    def isatty(self):
        return self._real.isatty()

    def fileno(self):
        return self._real.fileno()

    def __getattr__(self, name):  # encoding, buffer, errors... behave like the real stdout.
        return getattr(self._real, name)


class JobRunner:
    """Runs one web job at a time in a background thread, holding the gate."""

    def __init__(self, gate: Gate, logger=None, history: int = 20):
        self.gate = gate
        self.logger = logger            # Optional callable(text) -> Pi-lomar's log file.
        self._lock = threading.Lock()
        self._next_id = 1
        self.current: Job | None = None
        self.history: collections.deque[Job] = collections.deque(maxlen=history)
        self._router: _ThreadRouter | None = None

    def _install_router(self):
        if self._router is None:
            if isinstance(sys.stdout, _ThreadRouter):
                self._router = sys.stdout
            else:
                self._router = _ThreadRouter(sys.stdout)
                sys.stdout = self._router

    def busy(self) -> str | None:
        """Who is using the telescope right now, or None."""
        return self.gate.owner

    def start(self, name: str, func, /, *args, **kwargs) -> Job:
        """Start ``func(job, *args, **kwargs)`` in the background.

        Raises RuntimeError with a plain message if something else is running.
        """
        with self._lock:
            owner = self.gate.owner
            if owner is not None:
                raise RuntimeError(f"Busy: {owner}. Try again when it has finished.")
            job = Job(self._next_id, name)
            self._next_id += 1
            self.current = job
            self.history.appendleft(job)
            ready = threading.Event()
            t = threading.Thread(target=self._run, args=(job, func, args, kwargs, ready),
                                 name=f"platesolve-job-{job.id}", daemon=True)
            t.start()
            ready.wait(5)
            return job

    def _run(self, job: Job, func, args, kwargs, ready: threading.Event):
        if not self.gate.try_acquire("web: " + job.name):
            job.state, job.message = "failed", f"Busy: {self.gate.owner}"
            job.finished = datetime.now(timezone.utc)
            ready.set()
            return
        ready.set()
        self._install_router()
        buf = [""]

        def sink(text):
            buf[0] += text
            while "\n" in buf[0]:
                line, buf[0] = buf[0].split("\n", 1)
                self._log(job, line)

        self._router.attach(sink)
        try:
            job.result = func(job, *args, **kwargs)
            job.state = "done"
            if not job.message:
                job.message = "Finished"
        except Cancelled:
            job.state, job.message = "cancelled", "Stopped by you"
        except SystemExit:  # Pi-lomar's code calls exit() when it gives up: end the job, not leave it 'running'.
            job.state, job.message = "failed", "Pi-lomar gave up on this (see Pi-lomar's log)"
            self._log(job, "✘ " + job.message)
        except Exception as e:  # Report, never crash Pi-lomar.
            job.state, job.message = "failed", str(e) or e.__class__.__name__
            if isinstance(e, (RuntimeError, ValueError, TimeoutError)):
                self._log(job, "✘ " + job.message)          # An expected failure: plain words only.
            else:
                for line in traceback.format_exc().splitlines()[-6:]:
                    self._log(job, line)
        finally:
            if buf[0]:
                self._log(job, buf[0])
            self._router.detach()
            job.finished = datetime.now(timezone.utc)
            self.gate.release()

    def _log(self, job: Job, line: str):
        line = _ANSI.sub("", line).replace("\r", "")
        stamp = datetime.now().strftime("%H:%M:%S")
        job.log.append(f"{stamp} {line}")
        # Pi-lomar's own options (web app) log what matters themselves; copying their screen output too
        # (an observation redraws its dashboard every second) would flood Pi-lomar's log file.
        if self.logger and not getattr(job, "quiet_log", False):
            try:
                self.logger(f"platesolve[{job.name}]: {line}")
            except Exception:
                pass

    def cancel(self) -> bool:
        job = self.current
        if job and job.state == "running":
            job.cancel_requested.set()
            return True
        return False

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for the current job to finish (used at shutdown). True if idle."""
        end = None if timeout is None else time.monotonic() + timeout
        while self.current and self.current.state == "running":
            if end is not None and time.monotonic() > end:
                return False
            time.sleep(0.2)
        return True


def check_cancel(job: Job | None):
    if job is not None and job.cancel_requested.is_set():
        raise Cancelled()


def cancellable_sleep(job: Job | None):
    """A sleep() for the engine's loops that wakes up early and stops if Stop is pressed."""
    def _sleep(seconds: float):
        if job is None:
            time.sleep(seconds)
            return
        if job.cancel_requested.wait(seconds):
            raise Cancelled()
    return _sleep
