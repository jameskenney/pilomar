"""Pi-lomar's folderhandler must keep '-' (and spaces) in the install or USB folder.

Loads only the folderhandler methods from pilomar.py (the whole program needs
the telescope hardware) and runs them on a stand-in object.
"""

import ast
import sys
import tempfile
import types
import unittest
from pathlib import Path

PILOMAR = Path(__file__).resolve().parents[2] / "pilomar.py"
METHODS = ["AddProjectFolder", "CleanFilename", "ToPathType", "JoinPath", "PathExists",
           "NewSession", "GetPath"]


def load_methods():
    tree = ast.parse(PILOMAR.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "folderhandler")
    funcs = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in METHODS]
    module = ast.Module(body=funcs, type_ignores=[])
    ns = {"Path": Path, "ProjectRoot": None}
    exec(compile(module, str(PILOMAR), "exec"), ns)
    return ns


class FolderPathsTest(unittest.TestCase):
    def make(self, project_root: Path, image_root: Path | None = None):
        ns = load_methods()
        ns["ProjectRoot"] = str(project_root)  # NewSession() uses the module-level name for 'temp'.
        fh = types.SimpleNamespace()
        for name in METHODS:
            setattr(fh, name, types.MethodType(ns[name], fh))
        fh.Session = types.SimpleNamespace(Log=lambda *a, **k: None)
        fh.ProjectRoot = str(project_root)
        fh.ImageRoot = str(image_root) if image_root else fh.JoinPath(project_root, "data")
        fh.DataRoot = fh.JoinPath(project_root, "data")
        return fh

    def test_hyphen_in_install_folder_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "pilomar-dev"
            (root / "data").mkdir(parents=True)
            fh = self.make(root)
            fh.NewSession(campaign="m-57 (ring)", session="session_2026-11-28")
            self.assertEqual(fh.GetPath("dataroot"), str(root / "data"))
            self.assertEqual(fh.GetPath("log"), str(root / "log"))
            self.assertEqual(fh.GetPath("temp"), str(root / "temp"))
            # Names below the root are still cleaned exactly as before.
            self.assertEqual(fh.GetPath("campaign"), str(root / "data" / "m57ring"))
            self.assertEqual(fh.GetPath("preview"),
                             str(root / "data" / "m57ring" / "session_20261128" / "preview"))

    def test_usb_drive_with_hyphen(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "pilomar"
            usb = Path(tmp) / "media" / "USB-DRIVE"
            (root / "data").mkdir(parents=True)
            usb.mkdir(parents=True)
            fh = self.make(root, usb)
            fh.NewSession(campaign="campaign_m31", session="session_1")
            self.assertEqual(fh.GetPath("imageroot"), str(usb))
            self.assertEqual(fh.GetPath("light"), str(usb / "campaign_m31" / "session_1" / "light"))
            self.assertEqual(fh.GetPath("dataroot"), str(root / "data"))

    def test_standard_install_unchanged(self):
        root = Path("/home/pi/pilomar")
        fh = self.make(root)
        fh.PathExists = lambda p: False
        fh.NewSession(campaign="campaign_moon_e0.005s", session="session_20261120011116")
        self.assertEqual(fh.GetPath("dataroot"), "/home/pi/pilomar/data")
        self.assertEqual(fh.GetPath("light"),
                         "/home/pi/pilomar/data/campaign_moon_e0.005s/session_20261120011116/light")


if __name__ == "__main__":
    unittest.main()
