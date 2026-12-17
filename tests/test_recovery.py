"""Exercise recovery without launching a real app or publishing to a broker."""
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as Record
from unittest.mock import AsyncMock, Mock

from vm_vehicles.__main__ import load_screens
from vm_vehicles.seat_climate import SeatClimate
from vm_vehicles.seat_vehicle import SeatVehicle


def home(hours):
    return [{"text": "SEAT Mii"}, {"text": f"Letzte Aktualisierung: vor {hours} Stunden"}]


DIALOG = [{"text": "Fahrzeugdaten aktualisieren"}, {"text": "Daten aktualisieren"}]


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ids = {key: key for key in ("soc", "range", "charging", "odometer")}
        self.sensors = {k: Record(sensor_id=k, enabled=True, device_id="example",
                                  current_value=None, last_updated=None) for k in ids}
        manager = Record(get_sensor=lambda device, key: self.sensors[key], update_sensor=Mock())
        self.c = Record(adb=AsyncMock(), mqtt=AsyncMock(), executor=Record(sensor_manager=manager),
                        ui=AsyncMock(), tap=AsyncMock())
        self.reader = SeatVehicle(self.c, ids)
        self.reader.refresh_budget = Record(interval=21600, remaining=lambda: 0,
                                            blocked_reason=None, reserve=Mock(), block=Mock())
        self.reader.refresh_timeout = 0
        self.result = Record(captured_sensors={}, error_message=None)

    async def test_passive_recovery_only(self):
        self.c.ui.side_effect = [home(6), DIALOG, home(6), load_screens()["seat_cards"]]
        self.assertTrue(await self.reader.read_step("demo", None, self.result), self.result.error_message)
        self.reader.refresh_budget.reserve.assert_called_once()
        self.assertEqual(self.c.tap.await_count, 2)
        self.assertEqual(self.c.adb.launch_app.await_count, 2)
        self.assertEqual(len(self.result.captured_sensors), 4)
        attrs = self.c.mqtt.publish_attributes.await_args.args[1]
        self.assertTrue(attrs["active_refresh_warning"])
        self.assertEqual(attrs["capture_status"], "ok")
        self.assertNotEqual(attrs["last_success"], attrs["last_checked"])

    async def test_old_snapshot_or_open_dialog_cannot_replace_previous_value(self):
        for frame in [home(8), home(6) + DIALOG]:
            self.c.ui.side_effect = [home(6), DIALOG, frame]
            self.sensors["soc"].current_value = "50"
            self.assertFalse(await self.reader.read_step("demo", None, self.result))
            self.assertEqual(self.sensors["soc"].current_value, "50")
            self.c.mqtt.publish_state.assert_not_awaited()

    async def test_request_lock_stops_before_tap(self):
        self.c.ui.return_value = home(6) + [{"text": "Remote-Funktionen pausiert"}]
        self.assertFalse(await self.reader.read_step("demo", None, self.result))
        self.reader.refresh_budget.block.assert_called_once()
        self.c.tap.assert_not_awaited()

    async def test_climate_only_reuses_same_device_and_interval_once(self):
        c = SeatClimate({"stable_device_id": "example", "alias": "demo"}, None, None, None, None, None)
        c.navigate = AsyncMock(return_value=([], {"mode": "off"}))
        c.home_elements = home(6)
        c.read_max_age = 25200
        c.publish = AsyncMock()
        now = datetime.now(timezone.utc)
        for device, age, minutes, reuse in [("demo", 10, 380, True), ("other", 10, 380, False),
                                            ("demo", 125, 380, False), ("demo", 10, 20, False)]:
            known = now - timedelta(minutes=minutes)
            c.vehicle_evidence = (device, time.monotonic() - age, known)
            self.assertTrue(await c.read_step("demo", None, self.result), self.result.error_message)
            self.assertEqual(c.last_state["last_success"] == known.isoformat(), reuse)
            self.assertIsNone(c.vehicle_evidence)
