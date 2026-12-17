# Choosing a charge level in Home Assistant

An app can open successfully and show an old value. Track three times separately where available.

| Time | Meaning |
| --- | --- |
| Last checked | When the UI was read |
| Vehicle snapshot | When the app says the car reported |
| Last good value | The evidence time retained with the selected reading |

SEAT reports relative times. “Vor 4 Minuten” is treated as an interval from four to five minutes ago. A changed value provably older than the previous reading is rejected. A planned refresh pause does not move the vehicle timestamp forward. For Audi, `last_success` is the capture time and `app_data_age` is the app's display text. A reliable vehicle timestamp would have to be derived separately before using Audi with the macro below.

## Try the SEAT handover

Copy [select_soc.jinja](../examples/select_soc.jinja) into Home Assistant's `custom_templates` directory in a test instance. Load the template and try the following in the template editor. The inputs simulate a charge ending at 82% while the app still displays 69%.

```jinja
{% from 'select_soc.jinja' import select_soc %}
{% set t = as_timestamp(now()) | int %}
{% set empty = dict(value=none, ts=0, source='') %}
{% set evcc = dict(value=82, ts=t-50) %}
{% set app = dict(value=69, ts=t-500, checked=t-30, ok=true) %}
{% set previous = select_soc(empty, evcc, app, empty, 'on', 'on', t) | from_json %}
{{ select_soc(previous, evcc, app, empty, 'off', 'on', t) | from_json }}
```

The result keeps 82% and the original timestamp. Change the app to 81% with `ts=t-20` and `checked=t-10` in the second call to see the handover. The status and reason strings are German.

## Wire your own entities

Supply UTC epoch seconds. Use zero for absent evidence and a null value for an absent measurement. Maintain one previous result per vehicle. Never substitute the time of a restart for a measurement.

- `previous` is the last result, including value, source, timestamp and stale flag. Persist it in a helper or use the previous state of a trigger-based template sensor.
- `evcc` needs the vehicle's percentage and the timestamp of a real update. A charging signal for the same vehicle gives a valid evcc reading priority for five minutes. A home wallbox power reading cannot establish external charging.
- `app` needs the value, `ts` from SEAT's last successful measurement, `ok` from capture status and `checked` from the last successful UI check. Map `status`, `upper` and `max_age` to capture status, the upper timestamp bound and the data validity period when available.
- `manual` represents an explicit manual value or saved evcc reading with its original evidence time. Pass the empty input when unused.
- `charging` and `connected` use the strings `on`, `off` or `unknown`. Reevaluate on source changes and on a time trigger so a silent failure eventually becomes visible.

A successful UI check remains valid for 45 minutes. The app snapshot budget is bounded between 45 minutes and seven hours. A newer held charge reading can bridge a healthy but older app snapshot within this budget. A failed or overdue check can return the last valid value with `stale=true`. Display its source and age and avoid using stale data for automatic charge decisions.

## If the active refresh times out

With active refresh enabled, the SEAT reader reserves the request before tapping. If confirmation times out, it reopens the app once for a passive read. The existing snapshot still has to pass the age and layout checks. An open refresh dialog, a request lock or expired data prevents that fallback. A successful passive read preserves the original evidence time and reports the unconfirmed request separately in `active_refresh_warning`.

The climate reader can reuse the battery evidence time only on the same device, within two minutes and within the age interval displayed by the app. The check uses elapsed time within the running process. Persistent snapshot timestamps use UTC. See [recovery tests](../tests/test_recovery.py) for the boundary cases.
