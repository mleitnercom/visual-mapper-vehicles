"""Replay the three monitoring templates with synthetic entity states."""
import json
import unittest
from pathlib import Path

try:
    import jinja2
except ImportError:
    jinja2 = None


@unittest.skipIf(jinja2 is None, "Install Jinja2 for template tests")
class Health(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "examples"
        self.bad = set()
        env = jinja2.Environment(loader=jinja2.FileSystemLoader(path), undefined=jinja2.StrictUndefined)
        env.filters.update(to_json=json.dumps, from_json=json.loads)
        env.globals.update(as_timestamp=lambda value, default=None: value, now=lambda: 30000,
                           has_value=lambda entity: True,
                           state_attr=lambda entity, key: 29940 if key == "last_success"
                           else "error" if entity in self.bad else "ok")
        self.problem = env.get_template("health.jinja").module.reading_problem
        package = (path / "vehicle_health.yaml").read_text(encoding="utf-8")
        self.templates = [env.from_string(section.split("state: >-")[1])
                          for section in package.split("- name:")[1:]]

    def test_partial_failure(self):
        def results():
            return [t.render().strip() == "True" for t in self.templates]
        self.assertEqual(results(), [False, False, False])
        self.bad.add("sensor.audi_q6_vm_target")
        self.assertEqual(results(), [False, False, True])
        self.bad.add("sensor.audi_q6_vm_odometer")
        self.assertEqual(results(), [False, True, True])
        self.bad.add("sensor.audi_q6_vm_soc")
        self.assertEqual(results(), [True, True, True])

    def test_independent_expiry(self):
        for last, check, status, expected in [(22000, 29940, "ok", False), (22000, 26000, "ok", True),
                                              (4000, 29940, "ok", True), (31000, 29940, "ok", True),
                                              (22000, 29995, "updating", False),
                                              (22000, 29940, "updating", True)]:
            self.assertEqual(json.loads(self.problem(True, status, last, check, 25200, 30000)), expected)
