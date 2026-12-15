"""Optional Jinja tests emulate only the HA helpers used by the macro."""
import json
import math
import unittest
from pathlib import Path

try:
    import jinja2
except ImportError:
    jinja2 = None


def is_number(value):
    try:
        return math.isfinite(float(value))
    except (ValueError, TypeError):
        return False


@unittest.skipIf(jinja2 is None, "Install Jinja2 for optional HA template tests")
class Selection(unittest.TestCase):
    def setUp(self):
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.globals.update(is_number=is_number)
        env.filters["to_json"] = json.dumps
        path = Path(__file__).resolve().parents[1] / "examples/select_soc.jinja"
        self.choose = env.from_string(path.read_text(encoding="utf-8")).module.select_soc
        self.empty = dict(value=None, ts=0, source="")
        self.evcc = dict(value=82, ts=9950)
        self.app = dict(value=69, ts=9500, checked=9970, ok=True)

    def read(self, previous, charging):
        return json.loads(self.choose(previous, self.evcc, self.app, self.empty, charging, "on", 10000))

    def test_handover(self):
        charged = self.read(self.empty, "on")
        self.assertEqual(charged["value"], 82)
        held = self.read(charged, "off")
        self.assertEqual((held["ts"], held["value"], held["stale"]), (9950, 82, False))
        self.app.update(ts=9980, checked=9990, value=81)
        self.assertEqual(self.read(held, "off")["value"], 81)

    def test_failed_or_overdue_check(self):
        previous = self.read(self.empty, "off")
        self.assertEqual(previous["value"], 69)
        for ok, checked in ((False, 9999), (True, 5000)):
            self.app.update(ok=ok, checked=checked, value=54)
            result = self.read(previous, "off")
            self.assertEqual((result["stale"], result["value"], result["ts"]), (True, 69, 9500))
