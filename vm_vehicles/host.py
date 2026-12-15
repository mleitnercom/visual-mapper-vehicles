"""Small integration boundary for a customized Visual Mapper backend."""
from pathlib import Path

from .audi_vehicle import AudiVehicle
from .seat_climate import SeatClimate
from .seat_vehicle import SeatVehicle


def _bound(bridge, read):
    async def verified_read(device, step, result):
        if await bridge.adb.get_device_serial(device) != bridge.serial:
            result.error_message = "Reader is bound to another Android device"
            return False
        return await read(device, step, result)
    return verified_read


def prepare(config, *, adb, mqtt, scheduler, executor, flow_manager, data_dir):
    """Return handlers and MQTT bridges without registering or starting them."""
    handlers, bridges = {}, []
    for brand, adapter in (("seat", SeatClimate), ("audi", AudiVehicle)):
        cfg = config.get(brand, {})
        if cfg.get("enabled") is not True:
            continue
        serial = cfg.get("stable_device_id")
        if not isinstance(serial, str) or not serial.strip():
            raise ValueError(f"Configure a stable device ID for {brand}")
        bridge = adapter(cfg, adb, mqtt, scheduler, executor, flow_manager)
        bridges.append(bridge)
        if brand == "seat":
            vehicle = SeatVehicle(
                bridge, cfg.get("sensor_ids", {}),
                refresh_enabled=cfg.get("refresh_enabled") is True,
                refresh_state_path=Path(data_dir) / f"{bridge.alias}_refresh.json",
            )
            handlers["seat_vehicle_read"] = _bound(bridge, vehicle.read_step)
            handlers["seat_climate_read"] = _bound(bridge, bridge.read_step)
        else:
            handlers["audi_vehicle_read"] = _bound(bridge, bridge.read_step)
    if handlers.keys() & executor.step_handlers.keys():
        raise ValueError("A vehicle step is already registered")
    return handlers, bridges
