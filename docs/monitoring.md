# Which part of the read failed?

If the climate page fails, a valid battery percentage can still be useful. The [example package](../examples/vehicle_health.yaml) checks three groups separately. A failure that affects every field can still trigger all three. Grouping cannot recover data the reader never published.

| Group | Required readings |
| --- | --- |
| Charge level | Battery percentage |
| Vehicle data | Range, odometer, charge target, charge status, app age label |
| Climate | Target temperature, status, active flag |

Optional inspection and parking fields do not affect these checks. A successful Audi capture confirms that the UI was readable. Check the app age label independently for the age of the vehicle report.

## Try it in a test instance

1. Copy [health.jinja](../examples/health.jinja) into the Home Assistant custom_templates directory. Load the custom templates.
2. Compare the entity IDs in the example with the ones in your instance. Verify that each entity exposes both capture_status and last_success. Adapt the example before enabling it.
3. Include the YAML file as a Home Assistant package in an instance with packages enabled. Check the configuration before loading it. If you already manage the template section separately, merge only the binary sensor list.
4. Use the charge problem sensor for a battery warning and the other two for diagnostics. A missing target temperature alone should only affect the climate indicator.

A problem must persist for three minutes. Recovery takes 30 seconds. A capture older than 45 minutes is overdue for the assumed 15-minute polling interval. The template checks time every minute. A missing value, missing timestamp or an implausibly future timestamp also fails the check. A zero charge level or an inactive climate flag is valid.

## SEAT uses a separate check time

In this adapter, last_success for SEAT represents the vehicle snapshot. Supply last_checked separately. The following synthetic template should return false. The app was checked a minute ago, while the car last reported two hours ago within a seven-hour limit.

~~~jinja
{% from 'health.jinja' import reading_problem %}
{% set t = as_timestamp(now()) %}
{{ reading_problem(true, 'ok', t - 7200, t - 60, 25200, t) | from_json }}
~~~

Use the reader's data_valid_for_seconds for the limit. The helper tolerates a short updating interval while MQTT state and attributes arrive. It does not turn a previous reading into a new one. See [battery selection](freshness.md) for what to display during a failure.
