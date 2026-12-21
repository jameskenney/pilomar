"""Remote console: run Pi-lomar's own menu options from the web page, with their questions answered there.

Pi-lomar asks everything through Python's input() (AskYesNo, AskExposureTime, '[RETURN] to begin', every
menu's 'Choose option') and reads single keys during an observation through its Keyboard object (curses).
Both are fine at the terminal, but a web job runs in a background thread with nobody at the keyboard.

So while a web job runs a Pi-lomar function:
  * input() called *from that job's thread* is answered by the job's console: first from answers the page
    supplied up front (for example the exposure typed into the Observe form, matched by the question's
    wording), otherwise the question is shown on the page and the thread waits for the answer. Stop on the
    page ends the wait.
  * Keyboard.Check() from that thread returns "" (no key), so curses never touches the terminal from a
    second thread; keys from the page reach the observation through the remote_keypress hook as before.
Every other thread, the terminal's included, gets the real input() and Keyboard exactly as before.
"""
from __future__ import annotations

import builtins
import queue
import re
import threading
import time

from .jobs import Cancelled

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def clean(text) -> str:
    return _ANSI.sub("", str(text)).replace("\r", "").strip()


class Console:
    """One web job's answers: scripted ones from the page's form, then the person at the page."""

    def __init__(self, job, scripted=None):
        self.job = job
        # [(regular expression for the question, answer)], each used once, in order of matching.
        self.scripted = [(re.compile(p, re.I), str(a)) for p, a in (scripted or [])]
        self.answers: queue.Queue[str] = queue.Queue()

    def ask(self, prompt) -> str:
        text = clean(prompt)
        print(f"? {text}")
        for i, (pattern, answer) in enumerate(self.scripted):
            if pattern.search(text):
                del self.scripted[i]
                print(f"> {answer if answer else '(Enter)'}   (from the page)")
                return answer
        self.job.prompt = text or "Pi-lomar is waiting for Enter"
        try:
            while True:
                if self.job.cancel_requested.is_set():
                    raise Cancelled()
                try:
                    answer = self.answers.get(timeout=0.3)
                    break
                except queue.Empty:
                    continue
        finally:
            self.job.prompt = None
        print(f"> {answer if answer else '(Enter)'}")
        return answer

    def answer(self, text: str) -> None:
        self.answers.put(str(text))

    def expect(self, pattern: str, answer: str) -> None:
        """Answer a question that is about to come (eg 'stop this observation?' after the Stop button)."""
        self.scripted.append((re.compile(pattern, re.I), str(answer)))
        if self.job.prompt and re.search(pattern, self.job.prompt, re.I):
            self.answer(answer)  # Already waiting on exactly that question.


class _KeyboardProxy:
    """Pi-lomar's Keyboard for every thread except a web job's (which gets 'no key')."""

    def __init__(self, real, remote: "RemoteIO"):
        self._real = real
        self._remote = remote

    def Check(self, *args, **kwargs):  # noqa: N802 (Pi-lomar's name)
        if self._remote.current() is not None:
            return ""
        return self._real.Check(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


class RemoteIO:
    def __init__(self):
        self._consoles: dict[int, Console] = {}
        self._lock = threading.Lock()
        self._real_input = None
        self._terminal: tuple | None = None   # (question, answer, until): see expect_at_terminal().

    def install(self, g: dict | None = None) -> None:
        """Wrap input() (process-wide, but only web job threads are affected) and Pi-lomar's Keyboard."""
        if self._real_input is None:
            real = builtins.input
            if getattr(real, "_remote_io", None) is not None:   # Already wrapped (a second service in tests).
                real = real._remote_io._real_input
            self._real_input = real

            def remote_input(prompt=""):
                c = self.current()
                if c is None:
                    answer = self._terminal_answer(prompt)
                    return self._real_input(prompt) if answer is None else answer
                return c.ask(prompt)
            remote_input._remote_io = self
            builtins.input = remote_input
        if g is not None and "Keyboard" in g and not isinstance(g["Keyboard"], _KeyboardProxy):
            g["Keyboard"] = _KeyboardProxy(g["Keyboard"], self)
        self._quiet_other_keyboards()

    def expect_at_terminal(self, pattern: str, answer: str, within_s: float = 120.0) -> None:
        """Answer one question the terminal is about to ask (Stop on the page, observation started there)."""
        self._terminal = (re.compile(pattern, re.I), str(answer), time.monotonic() + within_s)

    def _terminal_answer(self, prompt) -> str | None:
        t = self._terminal
        if t is None:
            return None
        if time.monotonic() > t[2]:
            self._terminal = None
            return None
        if not t[0].search(clean(prompt)):
            return None
        self._terminal = None
        print(f"{prompt}{t[1]}   (Stop pressed on the web page)")
        return t[1]

    def _quiet_other_keyboards(self) -> None:
        """Other Pi-lomar code makes its own textcolor.keyboardscanner (eg Take auto frames). Its curses
        calls must not run from a web job's thread either: there they report 'no key' (and wait quietly)."""
        try:
            import textcolor
        except ImportError:
            return
        cls = getattr(textcolor, "keyboardscanner", None)
        if cls is None or getattr(cls, "_remote_io", None) is not None:
            return
        real_check, real_wait = cls.Check, getattr(cls, "WaitForKeypress", None)
        remote = self

        def check(scanner, *a, **k):
            return "" if remote.current() is not None else real_check(scanner, *a, **k)
        cls.Check = check
        if real_wait is not None:
            def wait(scanner, timeout, *a, **k):
                if remote.current() is None:
                    return real_wait(scanner, timeout, *a, **k)
                import time as _t
                _t.sleep(float(timeout))
                return ""
            cls.WaitForKeypress = wait
        cls._remote_io = self

    def current(self) -> Console | None:
        return self._consoles.get(threading.get_ident())

    def run(self, job, func, *args, scripted=None, **kwargs):
        """Run func in this (job) thread with input() answered by the page."""
        console = Console(job, scripted)
        job.console = console
        job.quiet_log = True  # See JobRunner._log.
        with self._lock:
            self._consoles[threading.get_ident()] = console
        try:
            return func(*args, **kwargs)
        finally:
            with self._lock:
                self._consoles.pop(threading.get_ident(), None)
            job.prompt = None
