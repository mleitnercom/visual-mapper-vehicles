"""Synthetic myAudi summaries, charge details and per-field MQTT results."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from vm_vehicles import audi_vehicle as audi
from vm_vehicles.__main__ import load_screens, replay


def home(*labels):
    elements = load_screens()["audi_home"]
    elements.remove({"text": "Batterie ausreichend"})
    return elements + [{"text": label} for label in labels]


class ChargeSummary(unittest.TestCase):
    def test_summaries_do_not_imply_target_or_charging_status(self):
        for label in ("Batterie ausreichend", "Ladekabel angeschlossen"):
            with self.subTest(label=label):
                state = audi.parse_home(home(label))
                self.assertEqual((state["soc"], state["range"]), (64, 310))
                self.assertNotIn("charge_target", state)
                self.assertNotIn("charge_status", state)

    def test_explicit_and_active_goals(self):
        self.assertEqual(audi.parse_read_home(home("Ladeziel auf 75 % eingestellt"))["charge_target"], 75)
        charging = home("Noch 1 Std. 12 Min. bis 90 %, 11,0 kW")
        audi.charge_card(charging)["content_desc"] = (
            "Laden - Ladevorgang ist aktiv. Aktueller Ladestand 64 %. Ladezeit noch 1 Std. 12 Min.")
        self.assertEqual(audi.parse_read_home(charging)["charge_target"], 90)
        detail = load_screens()["audi_charge"]
        detail[2]["text"] = "Lädt"
        detail[3]["text"] = "noch 1 Std. 12 Min. bis 90 %"
        self.assertEqual(audi.parse_charge(detail), {"charge_status": "Lädt", "charge_target": 90})

    def test_read_only_recovery_from_detail(self):
        for labels in [(), ("Neue Ansicht",), ("Ladeziel auf 101 % eingestellt",),
                       ("Ladeziel auf 60 % eingestellt", "Ladeziel auf 90 % eingestellt")]:
            with self.subTest(labels=labels):
                screens = load_screens()
                elements = screens["audi_home"] = home(*labels)
                with self.assertRaises(ValueError):
                    audi.parse_home(elements)  # strict path used before commands
                self.assertNotIn("charge_target", audi.parse_read_home(elements))
                state = replay(screens)["Audi Q6"]
                self.assertEqual((state["soc"], state["range"], state["charge_target"]), (64, 310, 80))

    def test_unavailable_detail(self):
        screens = load_screens()
        del screens["audi_charge"]
        state = replay(screens)["Audi Q6"]
        self.assertTrue(state["charge_detail_error"])
        self.assertEqual((state["soc"], state["range"]), (64, 310))
        self.assertNotIn("charge_target", state)
        self.assertNotIn("charge_status", state)

    def test_unsafe_frames_still_fail(self):
        ui = home("Neue Ansicht")
        card = audi.charge_card(ui)
        for invalid in [ui[1:], ui + [ui[1]], ui + [card], [e for e in ui if e is not card],
                        ui + [{"text": "Daten werden aktualisiert"}],
                        [ui[0], {"content_desc": "Aktueller Ladestand: 110 %"}, *ui[2:]]]:
            with self.assertRaises(ValueError):
                audi.parse_read_home(invalid)


class PartialRead(unittest.IsolatedAsyncioTestCase):
    async def test_unreadable_detail_preserves_only_valid_results(self):
        config = {"stable_device_id": "android_example", "alias": "test"}
        bridge = audi.AudiVehicle(config, AsyncMock(), None, None, None, None)
        bridge.publish = AsyncMock()
        bridge.tap = AsyncMock()
        elements = home("Neue Ansicht")
        audi.charge_card(elements)["bounds"] = dict(x=1, y=2, width=100, height=180)
        bridge.ui = AsyncMock(return_value=elements)  # detail never opens
        bridge.last_state.update(last_success="previous run", charge_target=75)
        bridge.field_last_success["charge_target"] = "earlier target read"
        result = SimpleNamespace(captured_sensors={})
        with patch.object(audi.asyncio, "sleep", AsyncMock()):
            self.assertFalse(await bridge.read_step("device", None, result))
        bridge.tap.assert_awaited_once()
        bridge.adb.swipe.assert_not_awaited()
        sent = dict(call.args for call in bridge.publish.await_args_list)
        self.assertEqual(sent["values/soc"], 64)
        self.assertEqual(sent["values/range"], 310)
        self.assertEqual(sent["attributes/soc"]["capture_status"], "ok")
        self.assertEqual(sent["attributes/range"]["capture_status"], "ok")
        self.assertEqual(sent["refresh_result"]["status"], "error")
        self.assertNotIn("values/charge_target", sent)
        self.assertNotIn("values/charge_status", sent)
        self.assertEqual(bridge.last_state["charge_target"], 75)
        self.assertEqual(sent["attributes/charge_target"]["capture_status"], "error")
        self.assertEqual(sent["attributes/charge_target"]["last_success"], "earlier target read")
        self.assertIsNone(sent["attributes/charge_status"]["last_success"])
