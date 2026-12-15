from datetime import datetime, timezone


async def record_capture_error(sensor, error, manager, mqtt):
    """Keep last good value/time; publish explicit error metadata separately."""
    sensor.error_message = str(error)
    manager.update_sensor(sensor)
    last_good = sensor.last_updated.isoformat() if sensor.last_updated else None
    await mqtt.publish_attributes(sensor, {
        "capture_status": "error", "capture_error": str(error),
        "last_attempt": datetime.now(timezone.utc).isoformat(),
        "last_success": last_good, "last_updated": last_good,
        "device_id": sensor.device_id,
    })
