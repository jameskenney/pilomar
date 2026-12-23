"""Web app: Pi-lomar's own menu options run from the page, their questions answered there (remote_io.py)."""
import builtins
import json
import sys
import threading
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve.jobs import Cancelled, Job  # noqa: E402
from platesolve.remote_io import RemoteIO  # noqa: E402
from platesolve.tests.test_web_and_gps import WebTest  # noqa: E402


def add_fake_menu(g: dict) -> None:
    """Pi-lomar-like menu options that ask their questions with input(), as the real ones do."""
    p = g["Parameters"]
    p.BatchSize, p.ControlBatchSize = 3, 20
    g["_darks"], g["_ended"], g["_observed"] = 0, False, 0

    def ask_yes_no(text, default=False):
        t = input(text)
        return default if not t else t.lower().startswith("y")

    def check_image_set():
        if g["_images"]:
            return ask_yes_no("Is this session complete? [y/N]", False)
        return True

    def set_exposure():
        if check_image_set():
            v = input("New exposure time in seconds (or RETURN) : ")
            if v:
                g["CameraInUse"].ExposureSeconds = float(v)

    def set_batch():
        v = input("Light images batch size (or RETURN) : ")
        if v:
            p.BatchSize = int(v)

    def set_control():
        v = input("Control batch size (or RETURN) : ")
        if v:
            p.ControlBatchSize = int(v)

    def darks():
        input("[RETURN] to begin: ")
        g["_darks"] += 1

    def begin_observation():
        if not ask_yes_no("OK to start observation? [y/N]", False):
            return
        flag = Path(g["ObservationRunningFile"])
        flag.write_text("running")
        adapter = g["_adapter"]
        try:
            while True:
                g["_observed"] += 1
                key = g["Keyboard"].Check()
                if not key and adapter.remote_keys:
                    key = adapter.remote_keys.popleft()
                if key == "x" and ask_yes_no("Do you want to stop this observation? [y/N]", False):
                    break
                time.sleep(0.02)
        finally:
            flag.unlink()

    def flag_end():
        g["_ended"] = True

    class proceduremenu:  # Like textcolor.proceduremenu: an object, not a function; Prompt() runs it.
        menu_stack = []

        def __init__(self, options, title):
            self.Dictionary, self.title = options, title

        def Prompt(self):
            proceduremenu.menu_stack.append(self)
            print(self.title)
            print(" 1 About system")
            while True:
                answer = input("Menu option : ")
                if answer == "1":
                    self.Dictionary["About"]["call"]()
                elif answer.lower() == "x":
                    break
            proceduremenu.menu_stack = proceduremenu.menu_stack[:-1]

    def about():
        g["_about"] = g.get("_about", 0) + 1
        print("Pi-lomar version 1.3.0")

    g["_menuclass"] = proceduremenu
    misc = proceduremenu({"About": {"label": "About system", "call": about}}, "Miscellaneous tools menu")

    class Keyboard:
        def Check(self):  # A real keyboard with a key "held down": must never reach a web job.
            return "k"

    g["Keyboard"] = Keyboard()
    g["MainMenuOptions"] = {
        "SelectTarget": {"label": "Select target", "call": lambda: None},
        "BeginObservation": {"label": "Begin observation", "call": begin_observation, "postcall": flag_end},
        "SetExposureTime": {"label": "Set exposure time", "call": set_exposure},
        "SetLightBatchSize": {"label": "Set light batch size", "call": set_batch},
        "SetControlBatchSize": {"label": "Set control batch size", "call": set_control},
        "TakeDarkFrameSet": {"label": "Take dark frame set", "call": darks},
        "AuroraForecast": {"label": "Aurora forecast", "call": lambda: None},
        "MiscMenu": {"label": "Miscellaneous tools", "call": misc},
        "PlateSolveMenu": {"label": "Plate solve tools", "call": lambda: None},
    }


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        self.remote = RemoteIO()
        self.remote.install()

    def run_in_thread(self, job, func, scripted=None):
        out = {}

        def go():
            try:
                out["result"] = self.remote.run(job, func, scripted=scripted)
            except Exception as e:
                out["error"] = e
        t = threading.Thread(target=go)
        t.start()
        return t, out

    def wait_prompt(self, job):
        for _ in range(200):
            if job.prompt:
                return job.prompt
            time.sleep(0.01)
        self.fail("no question appeared")

    def test_scripted_then_page_answers(self):
        job = Job(1, "test")
        t, out = self.run_in_thread(job, lambda: (input("Exposure (s): "), input("Anything else? ")),
                                    scripted=[("exposure", "20")])
        self.assertEqual(self.wait_prompt(job), "Anything else?")
        job.console.answer("no")
        t.join(5)
        self.assertEqual(out["result"], ("20", "no"))
        self.assertIsNone(job.prompt)

    def test_stop_ends_the_wait(self):
        job = Job(2, "test")
        t, out = self.run_in_thread(job, lambda: input("[RETURN] to begin: "))
        self.wait_prompt(job)
        job.cancel_requested.set()
        t.join(5)
        self.assertIsInstance(out.get("error"), Cancelled)

    def test_other_threads_keep_the_real_input(self):
        real = builtins.input._remote_io._real_input
        self.assertIsNot(builtins.input, real)
        self.assertIsNone(self.remote.current())  # This (non-job) thread would get the real input().


class WebAppTest(WebTest):
    def setUp(self):
        super().setUp()
        add_fake_menu(self.g)
        self.g["_adapter"] = self.service.adapter
        self.service.remote.install(self.g)

    def status(self):
        return json.loads(self.get("/api/status")[2])

    def wait_prompt(self):
        for _ in range(200):
            j = self.status().get("job") or {}
            if j.get("prompt"):
                return j
            time.sleep(0.02)
        self.fail("no question appeared on the page")

    def test_menu_is_listed_without_our_own_option(self):
        st = self.status()
        keys = [o["key"] for o in st["menu"]]
        self.assertIn("TakeDarkFrameSet", keys)
        self.assertNotIn("PlateSolveMenu", keys)
        aurora = [o for o in st["menu"] if o["key"] == "AuroraForecast"][0]
        self.assertTrue(aurora["unavailable"])
        self.assertEqual(st["session"]["batch_size"], 3)

    def test_darks_ask_on_the_page_and_continue_after_the_answer(self):
        code, body = self.post("pilomar", {"key": "TakeDarkFrameSet"})
        self.assertEqual(code, 202, body)
        self.assertEqual(body["job"]["name"], "Take dark frame set")
        j = self.wait_prompt()
        self.assertEqual(j["prompt"], "[RETURN] to begin:")
        self.assertEqual(self.post("answer", {"job": j["id"], "text": ""})[0], 200)
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.g["_darks"], 1)
        self.assertEqual(self.post("answer", {"job": j["id"], "text": ""})[0], 409)  # Nothing waiting now.

    def test_stop_while_a_question_waits(self):
        self.post("pilomar", {"key": "TakeDarkFrameSet"})
        self.wait_prompt()
        self.post("stop")
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.service.jobs.current.state, "cancelled")
        self.assertEqual(self.g["_darks"], 0)

    def test_session_form_answers_pilomars_own_questions(self):
        code, body = self.post("session", {"exposure_s": "20", "batch_size": "120", "control_batch_size": "30"})
        self.assertEqual(code, 202, body)
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.service.jobs.current.state, "done", self.service.jobs.current.log)
        st = self.status()["session"]
        self.assertEqual((st["exposure_s"], st["batch_size"], st["control_batch_size"]), (20.0, 120, 30))
        # A session with pictures: Pi-lomar's 'Is this session complete?' is asked on the page, not assumed.
        self.g["_images"] = "light=3"
        self.post("session", {"exposure_s": "30"})
        j = self.wait_prompt()
        self.assertIn("session complete", j["prompt"])
        self.post("answer", {"job": j["id"], "text": "n"})
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.status()["session"]["exposure_s"], 20.0)
        self.assertEqual(self.post("session", {"exposure_s": "abc"})[0], 409)

    def test_gain_and_exposure_from_the_form(self):
        self.assertEqual(self.status()["session"]["gain"], 16.0)
        code, body = self.post("session", {"exposure_s": "10", "gain": "8"})
        self.assertEqual(code, 202, body)
        self.assertTrue(self.service.jobs.wait(5))
        j = self.service.jobs.current
        self.assertEqual(j.state, "done", j.log)
        self.assertIn("gain 8", j.message)
        st = self.status()["session"]
        self.assertEqual((st["gain"], st["exposure_s"]), (8.0, 10.0))
        self.assertIn("--analoggain 8 ", self.g["Parameters"]._CameraDarkCommand)  # Darks match the lights.

    def test_gain_asks_whether_the_session_is_complete_on_the_page(self):
        g = self.g

        def check_image_set():  # Pi-lomar's CheckImageSet(), asking with input() as the real one does.
            return input("Is this session complete? [y/N]").lower().startswith("y")
        g["CheckImageSet"] = check_image_set
        self.post("session", {"gain": "1"})
        j = self.wait_prompt()
        self.assertIn("session complete", j["prompt"])
        self.post("answer", {"job": j["id"], "text": "n"})
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.service.jobs.current.state, "failed")
        self.assertEqual(self.status()["session"]["gain"], 16.0)
        self.post("session", {"gain": "1", "session_complete": True})  # Ticked on the page: answered for you.
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.status()["session"]["gain"], 1.0)
        self.assertEqual(self.post("session", {"gain": "40"})[0], 202)  # Refused inside the job, plainly.
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.service.jobs.current.state, "failed")
        self.assertIn("between 1 and 22", self.service.jobs.current.message)

    def test_observation_from_the_page_and_stop_the_pilomar_way(self):
        code, body = self.post("observe")
        self.assertEqual(code, 202, body)
        for _ in range(200):
            if self.status()["observation_running"]:
                break
            time.sleep(0.02)
        self.assertTrue(self.status()["observation_running"])
        self.assertEqual(self.post("key", {"key": "p"})[0], 200)
        time.sleep(0.1)
        self.assertGreater(self.g["_observed"], 2)   # The held-down terminal key never reached it.
        code, body = self.post("stop")
        self.assertEqual(code, 200)
        self.assertTrue(self.service.jobs.wait(5))
        job = self.service.jobs.current
        self.assertEqual(job.state, "done", list(job.log))
        self.assertTrue(self.g["_ended"])             # Pi-lomar's postcall ran.
        self.assertFalse(self.status()["observation_running"])
        self.assertTrue(any("stop this observation" in line for line in job.log))

    def test_submenu_runs_like_the_terminal(self):
        # Pi-lomar's submenus are proceduremenu objects; calling one like a function crashed (18 Dec).
        code, body = self.post("pilomar", {"key": "MiscMenu"})
        self.assertEqual(code, 202, body)
        j = self.wait_prompt()
        self.assertEqual(j["prompt"], "Menu option :")
        self.assertTrue(any("Miscellaneous tools menu" in line for line in j["log"]))
        self.post("answer", {"job": j["id"], "text": "1"})
        for _ in range(200):
            j = self.status()["job"]
            if j.get("prompt") and any("version 1.3.0" in line for line in j["log"]):
                break
            time.sleep(0.02)
        self.assertEqual(self.g.get("_about"), 1)
        self.post("answer", {"job": j["id"], "text": "x"})
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.service.jobs.current.state, "done", self.service.jobs.current.message)
        self.assertEqual(self.g["_menuclass"].menu_stack, [])

    def test_stop_inside_a_submenu_leaves_the_menu_list_tidy(self):
        self.g["_menuclass"].menu_stack = ["main menu"]  # The terminal's main menu is open.
        self.post("pilomar", {"key": "MiscMenu"})
        self.wait_prompt()
        self.post("stop")
        self.assertTrue(self.service.jobs.wait(5))
        self.assertEqual(self.service.jobs.current.state, "cancelled")
        self.assertEqual(self.g["_menuclass"].menu_stack, ["main menu"])

    def test_window_only_option_is_refused_plainly(self):
        self.post("pilomar", {"key": "AuroraForecast"})
        self.assertTrue(self.service.jobs.wait(5))
        self.assertIn("window", self.service.jobs.current.message)
        self.assertEqual(self.post("pilomar", {"key": "NoSuchThing"})[0], 400)

    def test_page_has_the_new_views(self):
        page = self.get("/")[2]
        for part in (b'id="view-observe"', b'id="view-tools"', b'id="ask"'):
            self.assertIn(part, page)


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for cls in (ConsoleTest, WebAppTest):
        for name in loader.getTestCaseNames(cls):
            if name in cls.__dict__:
                suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
