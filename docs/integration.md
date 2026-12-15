# Integrating the examples

Use a development checkout and an isolated MQTT broker. Keep your working add-on, its keys, sensor registry and flows separate. Back them up before experimenting. These examples depend on internal host interfaces and require a backend rebuild. There is no independent add-on manifest.

## 1. Check the host

Start from [Visual Mapper](https://github.com/botts7/visual-mapper). Locate the backend directory containing `main.py`, `core/flows` and `services`. Copy the entire `vm_vehicles/` directory beside `main.py`. Use Python 3.11+ and the backend's MQTT client dependency `aiomqtt`.

Check that the host provides the following interfaces before enabling any reader.

| Host component | Required behavior |
| --- | --- |
| ADB bridge | Resolve the device serial, launch apps, return UI attributes with parent paths, sibling indexes and bounds, run taps, swipes and shell operations |
| Flow executor | Dispatch async handlers by step name, expose the sensor manager, stable sensor lookup and the unlock helper |
| MQTT manager | Provide the broker connection settings, discovery prefix, availability topic and sensor state and attribute publishers |
| Scheduler | Serialize flows using the same per-device locks as the command handler |
| Device identity service | Resolve a stable device ID to the current connection for commands |

Check the exact calls in [host.py](../vm_vehicles/host.py) and [seat_climate.py](../vm_vehicles/seat_climate.py). If an interface differs, adapt it in the test backend first. Avoid running two schedulers against the same phone.

## 2. Register read steps

Add the following members to the existing step type enum in `core/flows/flow_models.py`.

```python
SEAT_VEHICLE_READ = "seat_vehicle_read"
SEAT_CLIMATE_READ = "seat_climate_read"
AUDI_VEHICLE_READ = "audi_vehicle_read"
```

Extend the existing `STEP_SCHEMAS` mapping in `services/flow_service.py` after its definition.

```python
for key, title in (
    ("seat_vehicle_read", "Read My SEAT charging and distance"),
    ("seat_climate_read", "Read My SEAT climate"),
    ("audi_vehicle_read", "Read myAudi vehicle and climate"),
):
    STEP_SCHEMAS[key] = {
        "name": title, "description": title, "required": [],
        "optional": ["description"],
        "fields": {"description": {"type": "string", "description": "Step description"}},
    }
```

In the host's async startup, after the services exist and before starting scheduled work, register once. Map variable names to the host version in use.

```python
import asyncio
import json
from vm_vehicles.host import prepare

path = DATA_DIR / "vehicles.json"
if path.is_file():
    handlers, bridges = prepare(
        json.loads(path.read_text(encoding="utf-8")),
        adb=adb_bridge, mqtt=mqtt_manager, scheduler=flow_scheduler,
        executor=flow_executor, flow_manager=flow_manager, data_dir=DATA_DIR,
    )
    flow_executor.step_handlers.update(handlers)
    for bridge in bridges:
        _background_tasks.append(asyncio.create_task(bridge.run()))
```

Have the host cancel and await these tasks on shutdown. The adapter refuses to replace existing handlers. Do not register any step twice.

## 3. Configure one test vehicle

Copy [config.example.json](../examples/config.example.json) to `vehicles.json` in the host's private, persistent data directory outside this repository. Leave the original example untouched.

1. Sign in to the intended manufacturer app on the test phone. Confirm that the German labels match the sample. Use an account with just the intended vehicle selected. The model label alone cannot distinguish two cars of the same model.
2. Pair through the host's normal Android setup. Enter its stable device identifier in the private file. A changing wireless debugging port is unsuitable for this field. Choose a neutral topic alias unique to the deployment.
3. For SEAT, create four enabled sensors under that device in the test registry. Map their Visual Mapper sensor IDs to `soc` (%), `range` (km), `charging` (binary ON/OFF) and `odometer` (km). Home Assistant entity names are different from these IDs. Audi uses discovery directly.
4. Set `enabled` to true for that brand and restart the test backend. Wait for MQTT discovery and availability. Use a manual test flow with a single matching read step on that device. The host should wake and unlock the phone and hold the device lock. The step reopens the app and navigates its UI. This can interrupt someone using the phone.
5. Compare the app, flow result, broker and HA entity attributes. Test a missing card before enabling a schedule. Add the separate SEAT climate read only after the charging reader works. Stagger flows that share one device.

## 4. MQTT and optional actions

The base topics are `visual_mapper/<alias>/seat_climate` and `visual_mapper/<alias>/audi_q6`. The host publishes the four SEAT vehicle readings through its regular sensor registry. The SEAT climate bridge publishes JSON under `state` and `attributes`. Audi publishes `values/<field>` and `attributes/<field>`. Both bridges use retained discovery and availability. Host availability topics and sensor attributes may contain real device IDs even with neutral aliases. Restrict broker access and use verified TLS.

- `refresh_enabled` allows a SEAT pull gesture at most once per six hours per persistent budget file. Do not rotate aliases or remove this file to bypass a pause. A vehicle-side lock is persisted until reviewed. `pull_to_refresh` independently enables Audi refresh gestures on navigation.
- `include_parking_address` allows the last displayed Audi parking address to be published and retained. It is not a GPS tracker. Disabling it later does not erase retained broker data, HA history or backups.
- `allow_climate_commands` enables discovery of controls and subscriptions to `set/+`. Leave this off until the screen geometry, account, device locks and broker permissions are verified. Restrict publishing to trusted controllers. Use non-retained commands only. An incoming live publication may be delivered without a retained flag even if the publisher requested retention.

| Action | SEAT | Audi |
| --- | --- | --- |
| Start, stop, refresh | Yes | Yes |
| Set target | 16–30 °C in half steps, LO and HI | 16–28 °C in half steps |
| Max heat and cool presets | Yes | No |

Use the discovered HA controls. A target selection and a start request are separate actions. Check `result` for confirmation and check the manufacturer app before retrying an unconfirmed action. Audi reports reads under `refresh_result`. A timeout can occur after a command reached the car. Never automate a retry based on a timeout alone.

To roll back, stop the test backend, restore the original checkout and remove the private test configuration. Retire only the test broker's discovery and state records. Switching flags does not automatically clear previous discovery records.
