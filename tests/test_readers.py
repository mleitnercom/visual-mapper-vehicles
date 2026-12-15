import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from vm_vehicles import seat_vehicle as seat, audi_vehicle as audi
from vm_vehicles.__main__ import load_screens, replay
from vm_vehicles.host import prepare

ROOT = Path(__file__).resolve().parents[1]


class Readers(unittest.TestCase):
    def setUp(self):
        self.s = load_screens()

    def test_examples(self):
        data = replay(self.s)
        mii, q6 = data["SEAT Mii"], data["Audi Q6"]
        self.assertEqual((mii["soc"], mii["range"], mii["odometer"]), ("57", "135", "12345"))
        self.assertEqual((mii["temperature"], mii["mode"]), (12.5, "off"))
        self.assertEqual((q6["soc"], q6["odometer"], q6["target"]), (64, 45678, 21.5))
        self.assertEqual(q6["inspection_due"], "Mai 2030")
        self.assertNotIn("_control", q6)

    def test_missing_is_not_off(self):
        cards = self.s["seat_cards"]
        cards[2]["text"] = "Bitte warten"
        self.assertIsNone(seat.parse_cards(cards)["charging"])
        cards[3]["text"] = "101"
        with self.assertRaises(ValueError):
            seat.parse_cards(cards)

    def test_duplicate_label(self):
        cards = self.s["seat_cards"]
        with self.assertRaises(ValueError):
            seat.parse_cards(cards + [cards[1]])

    def test_age(self):
        self.assertEqual(seat.data_age_range(self.s["seat_cards"])[:2], (240, 300))
        now = datetime.now(timezone.utc)
        old = now - timedelta(minutes=5)
        self.assertEqual(seat.snapshot_time(old, now, now, False), now)
        with self.assertRaises(ValueError):
            seat.snapshot_time(old, old, now, True)

    def test_wrong_vehicle_and_pending_refresh(self):
        home = self.s["audi_home"]
        with self.assertRaises(audi.VehicleRefreshing):
            audi.parse_home(home + [{"text": "Daten werden aktualisiert"}])
        with self.assertRaises(ValueError):
            audi.parse_home(home[1:])

    def test_charge_target_during_charge(self):
        home = self.s["audi_home"]
        home[3]["text"] = "Noch 43 Minuten bis 85 %, 17,2 kW"
        self.assertEqual(audi.parse_home(home)["charge_target"], 85)

    def test_optional_location(self):
        frame = self.s["audi_status"] + [
            {"content_desc": "Fahrzeug ist sicher abgestellt – Aktueller Standort: EXAMPLE, TEST"}
        ]
        self.assertNotIn("parking_address", audi.parse_optional_status(frame))
        self.assertEqual(audi.parse_optional_status(frame, include_parking_address=True)["parking_address"],
                         "EXAMPLE, TEST")

    def test_budget_restart_and_clock_changes(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "budget.json"
            with patch.object(seat.time, "monotonic", return_value=100):
                budget = seat.RefreshBudget(path)
                budget.reserve()
                before = path.read_bytes()
                with patch.object(seat, "datetime") as wall:
                    for hours in (-12, 12):
                        wall.now.return_value = datetime.now(timezone.utc) + timedelta(hours=hours)
                        self.assertEqual(budget.remaining(), 21600)
                        with self.assertRaises(ValueError):
                            budget.reserve()
                self.assertEqual(before, path.read_bytes())
                again = seat.RefreshBudget(path)
                self.assertGreater(again.remaining(), 21590)
                again.block("paused")
                with self.assertRaisesRegex(ValueError, "paused"):
                    seat.RefreshBudget(path).reserve()


class Adapter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "examples/config.example.json").read_text())
        self.host = dict(adb=AsyncMock(), mqtt=SimpleNamespace(
            discovery_prefix="example", _get_availability_topic=lambda _: "test/available"),
            scheduler=None, executor=SimpleNamespace(step_handlers={}), flow_manager=None, data_dir=".")
        self.ids = {k: "example_" + k for k in ("soc", "range", "charging", "odometer")}

    def enable(self):
        for cfg in self.cfg.values():
            cfg.update(enabled=True, stable_device_id="android_example")
        self.cfg["seat"]["sensor_ids"] = self.ids
        return prepare(self.cfg, **self.host)

    async def test_disabled_and_incomplete(self):
        self.assertEqual(prepare(self.cfg, **self.host), ({}, []))
        self.cfg["seat"]["enabled"] = True
        with self.assertRaises(ValueError):
            prepare(self.cfg, **self.host)
        self.cfg["seat"]["stable_device_id"] = "example"
        with self.assertRaises(ValueError):
            prepare(self.cfg, **self.host)

    async def test_scoped_device(self):
        handlers, _ = self.enable()
        self.assertEqual(len(handlers), 3)
        self.host["adb"].get_device_serial.return_value = "other"
        for read in handlers.values():
            self.assertFalse(await read("device", None, SimpleNamespace()))
        self.host["adb"].launch_app.assert_not_called()
        self.host["executor"].step_handlers.update(handlers)
        with self.assertRaises(ValueError):
            self.enable()

    async def test_no_default_commands_or_parking(self):
        _, bridges = self.enable()
        for bridge in bridges:
            bridge.client = AsyncMock()
            with patch.dict("sys.modules", {"utils.version": SimpleNamespace(APP_VERSION="test")}):
                await bridge.discovery()
            await bridge.submit("start", "EXECUTE")
            self.assertIsNone(bridge.command_task)
            with self.assertRaises(ValueError):
                await bridge.execute("start", "EXECUTE")
            if isinstance(bridge, audi.AudiVehicle):
                await bridge.publish_state({"soc": 55, "parking_address": "EXAMPLE, TEST"})
                self.assertFalse(bridge.valid_command("heat", "EXECUTE"))
                self.assertNotIn("parking_address", bridge.last_state)
            messages = str(bridge.client.publish.await_args_list)
            self.assertNotIn("command_topic", messages)
            self.assertNotIn("parking_address", messages)
            self.assertNotIn("EXAMPLE, TEST", messages)

    async def test_scroll_back_only_after_passive_retry(self):
        _, bridges = self.enable()
        climate = bridges[0]
        vehicle = seat.SeatVehicle(climate, self.ids)
        cards = load_screens()["seat_cards"]
        partial = cards[-2:]
        climate.ui = AsyncMock(side_effect=[partial, partial, cards])
        with patch.object(seat.asyncio, "sleep", new_callable=AsyncMock):
            values, _ = await vehicle.find_cards("device", partial)
        self.assertEqual(values["soc"], "57")
        climate.adb.swipe.assert_awaited_once_with("device", 520, 900, 520, 1250, 500)
