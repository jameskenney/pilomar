import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from platesolve.engine.annotate import _label  # noqa: E402


class LabelTest(unittest.TestCase):
    def test_name_only_when_it_adds_something(self):
        self.assertEqual(_label("ngc6791", "Ngc6791"), "NGC6791")
        self.assertEqual(_label("m57", "m57"), "M57")
        self.assertEqual(_label("ngc7000", "NGC 7000"), "NGC7000")
        self.assertEqual(_label("m57", "The Ring Nebula"), "M57 The Ring Nebula")
        self.assertEqual(_label("m31", None), "M31")
        self.assertEqual(_label("m31", ""), "M31")


if __name__ == "__main__":
    unittest.main()
