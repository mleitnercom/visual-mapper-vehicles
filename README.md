# Visual Mapper Vehicles

Read a SEAT Mii electric or Audi Q6 e-tron through the manufacturer's Android app and make the result available to Home Assistant over MQTT. The examples also show how to keep a newer evcc reading when an app still shows yesterday's charge level.

This is an independent companion project for [Visual Mapper](https://github.com/botts7/visual-mapper). Its vehicle readers were extracted from a customized backend based on 0.4.3. The offline demo runs on its own. Live use requires changes to a development copy of the backend. The standard add-on cannot import these files as flows.

## Try it without a phone

Run these commands from the repository root with Python 3.11 or newer.

```sh
python -m vm_vehicles
python -m unittest discover -s tests -v
```

Both commands run offline. The optional template tests use Jinja2 and skip when it is absent. To include them, install Jinja2 3.1 in a virtual environment and run the tests again.

The [screen fragments](examples/screens.json) are invented. Try changing the weekly mileage to see why the SEAT reader scopes its search to the charging card.

| Example | Battery | Range | Odometer | Other fields |
| --- | ---: | ---: | ---: | --- |
| SEAT Mii electric | 57% | 135 km | 12,345 km | Charging, cabin 12.5 °C, target 21.5 °C |
| Audi Q6 e-tron | 64% | 310 km | 45,678 km | Charge target 80%, inspection due May 2030 |

Why does the Audi example show an 80% target when the home screen says only
“Batterie ausreichend” (battery sufficient)? The reader gets 64% and 310 km
from the home screen and 80% from the charging details. Remove the
`audi_charge` entry in a copy of the demo to see a partial read. The battery
and range remain available and the target disappears.
See [how the reader handles changing summaries](docs/monitoring.md#when-the-audi-summary-changes).

## How it works

The manufacturer app runs on a dedicated Android phone. Visual Mapper obtains the Android UI tree over ADB. The readers match German labels, sibling relationships and accessibility descriptions. The backend publishes the results to MQTT for Home Assistant. App sign-in, the manufacturer's servers and what the app actually shows still determine which data is available.

- [Backend integration and safe test setup](docs/integration.md) covers the host changes, MQTT discovery and optional climate controls.
- [Choosing a battery reading in Home Assistant](docs/freshness.md) includes an evcc handover example and explains how to preserve the last valid measurement.
- [Monitoring partial reads](docs/monitoring.md) groups the Audi sensors by charge level, other vehicle data and climate. The example includes a Home Assistant package and reusable freshness checks.
- [Reader tests](tests/test_readers.py) exercise incomplete screens, wrong vehicles, busy apps, refresh limits and disabled controls.

### A small example for upstream

Start with `parse_cards()` in [seat_vehicle.py](vm_vehicles/seat_vehicle.py) and the `seat_cards` example. The charging card and odometer can appear at different times. `find_cards()` waits for rendering, corrects a scroll overshoot and requires both labels in a single frame. A missing charging status stays unknown. This example can be reviewed independently of climate control.

### Limits

The labels and geometry reflect specific German app layouts on a Pixel 8a. App updates, language, display scaling and account-specific prompts can break navigation. A successful screen read cannot establish that the car just reported new data. No claim is made about accuracy or latency compared with a direct integration.

All live readers, commands, active refresh gestures and parking address collection are disabled in the example configuration. The public example code has been tested offline. Live compatibility with an unmodified upstream release has not been verified.

Only contribute small, invented UI fragments. Keep real UI dumps, device identifiers, locations, broker settings, account data, keys and logs outside this tree.

## Project status

The Audi example adapts the charging summary fix from the custom 0.4.3-local.36
build. The [regression tests](tests/test_audi_summary.py) use invented screens
and a simulated MQTT publisher.

The SEAT example includes the passive retry and timestamp checks from the local 0.4.3-local.32 deployment. The public configuration uses placeholders, and the example inputs are synthetic. This repository does not include a production export, a prebuilt add-on or an official plugin. The [integration notes](docs/integration.md) list the backend changes a developer needs.

See [upstream notices](docs/upstream.md) for attribution.
