"""Offline replay of invented German screen fragments. No ADB or MQTT."""
import json
from pathlib import Path

from . import audi_vehicle, seat_climate, seat_vehicle


def load_screens():
    path = Path(__file__).resolve().parents[1] / "examples" / "screens.json"
    return json.loads(path.read_text(encoding="utf-8"))


def replay(screens):
    seat = seat_vehicle.parse_cards(screens["seat_cards"])
    seat.update(seat_climate.parse_ui(screens["seat_climate"]))
    audi = audi_vehicle.parse_read_home(screens["audi_home"])
    try:
        audi.update(audi_vehicle.parse_charge(screens.get("audi_charge", [])))
    except ValueError:
        # Independent offline fragments can still be replayed after a bad card.
        audi["charge_detail_error"] = True
    audi.update(audi_vehicle.parse_climate(screens["audi_climate"]))
    audi.update(audi_vehicle.parse_status(screens["audi_status"]))
    audi.update(audi_vehicle.parse_optional_status(screens["audi_status"]))
    return {name: {k: v for k, v in data.items() if not k.startswith("_") and k != "parking_address"}
            for name, data in [("SEAT Mii", seat), ("Audi Q6", audi)]}


if __name__ == "__main__":
    print(json.dumps(replay(load_screens()), indent=2, ensure_ascii=False))
