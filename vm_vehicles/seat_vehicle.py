"""Read redesigned MySEAT cards, preserving existing sensor identities.

No coordinate fallback for values. Vehicle refresh is explicitly opt-in. A successful
screen capture cannot turn an explicitly old vehicle snapshot into fresh data.
"""
import asyncio
import json
import re
import time
from pathlib import Path
from datetime import datetime, timezone, timedelta

from .seat_climate import APP, label, one
from .capture import record_capture_error


def data_age_range(elements):
    stamp = one([e['text'].strip() for e in elements
                 if e.get('text', '').strip().startswith('Letzte Aktualisierung:')
                 or e.get('text', '').strip() == 'Soeben aktualisiert'],
                'vehicle data timestamp')
    if stamp == 'Soeben aktualisiert':
        return 0, 60, stamp
    value = stamp.split(':', 1)[1].strip().lower()
    if value in {'jetzt', 'gerade eben', 'soeben', 'vor wenigen sekunden'}:
        return 0, 60, stamp
    if value == 'vor einer minute':
        return 60, 120, stamp
    match = re.fullmatch(r'vor (\d+) (sekunde[n]?|minute[n]?|stunde[n]?|tag(?:en)?)', value)
    if not match:
        raise ValueError(f'Unbekannter MySEAT-Datenstand: {stamp}')
    unit = match[2]
    factor = 1 if unit.startswith('sek') else 60 if unit.startswith('min') else 3600 if unit.startswith('stund') else 86400
    return int(match[1]) * factor, (int(match[1]) + 1) * factor, stamp


def data_age_seconds(elements):
    # Compatibility: conservative age for existing refresh/expiry guards.
    _, oldest, stamp = data_age_range(elements)
    return oldest, stamp


def snapshot_time(earliest, latest, previous, changed):
    """Reject provably older snapshots, not overlapping rounded time buckets.

    The retained timestamp is a lower bound, never a new capture timestamp.
    Taking the maximum of overlapping lower bounds cannot move it backwards.
    """
    if previous and previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    if changed and previous and latest < previous:
        raise ValueError('MySEAT-Snapshot älter als letzter bestätigter Sensorwert')
    return max(earliest, previous) if previous else earliest


def adjacent(elements, anchor, offset):
    node = label(elements, anchor)
    if not node.get('parent_path') or not isinstance(node.get('sibling_index'), int):
        raise ValueError(f'Missing hierarchy for {anchor}')
    return one([e for e in elements if e.get('parent_path') == node['parent_path']
                and e.get('sibling_index') == node['sibling_index'] + offset],
               f'value next to {anchor}')['text'].strip()


def parse_cards(elements):
    """Scope percent/range to Laden, never to weekly distance or climate."""
    title = label(elements, 'Laden')
    parent = title.get('parent_path')
    if not parent:
        raise ValueError('Missing charging card identity')
    card = [e for e in elements if e.get('parent_path') == parent]
    soc = adjacent(card, '%', -1)
    distance = adjacent(card, 'km', -1)
    if not re.fullmatch(r'\d{1,3}', soc) or not 0 <= int(soc) <= 100:
        raise ValueError('Invalid battery percentage')
    if not re.fullmatch(r'\d{1,4}', distance):
        raise ValueError('Invalid remaining distance')
    status = adjacent(card, 'Laden', 1)
    if status == soc:
        status = 'Status nur in Detailansicht'
    odometer = adjacent(elements, 'Gesamtfahrstrecke', 1)
    if not re.fullmatch(r'\d[\d\s\u00a0\u202f]*\s*km', odometer):
        raise ValueError('Invalid odometer')
    mileage = re.sub(r'\D', '', odometer)
    # Only explicit states count. Missing/unknown/error is never assumed OFF.
    charging = {'Lädt': 'ON', 'Ladevorgang läuft': 'ON',
                'Nicht verbunden': 'OFF', 'Nicht angeschlossen': 'OFF',
                'Laden abgeschlossen': 'OFF', 'Ladevorgang abgeschlossen': 'OFF',
                'Ladevorgang beendet': 'OFF', 'Laden beendet': 'OFF',
                'Ladeziel erreicht': 'OFF'}.get(status)
    return {'soc': soc, 'range': distance, 'odometer': mileage,
            'charging': charging, 'charging_status': status}


def confirm_no_power(elements, expected_soc):
    """A generic error is ambiguous; this observed detail explicitly means no power."""
    label(elements, 'Batterie und ladestand')
    label(elements, 'Keine Stromversorgung')
    label(elements, 'Prüfen Sie die Stromversorgung des Ladegeräts')
    if adjacent(elements, '%', -1) != expected_soc:
        raise ValueError('Lade-Detailansicht gehört nicht zum aktuellen Snapshot')
    return 'OFF'


def parse_charge_detail(elements, expected_soc):
    label(elements, 'Batterie und ladestand')
    if adjacent(elements, '%', -1) != expected_soc:
        raise ValueError('Lade-Detailansicht gehört nicht zum aktuellen Snapshot')
    texts = [e.get('text', '').strip() for e in elements]
    if 'Keine Stromversorgung' in texts:
        return confirm_no_power(elements, expected_soc), 'Stromfehler – Keine Stromversorgung'
    if 'Nicht verbunden' in texts:
        label(elements, 'Nicht verbunden')
        label(elements, 'Schließen Sie das Kabel an, um zu starten')
        if 'Lädt' in texts or 'Ladevorgang läuft' in texts:
            raise ValueError('Widersprüchlicher Ladestatus')
        return 'OFF', 'Nicht verbunden'
    raise ValueError('Unbekannter Status in MySEAT-Ladedetailansicht')


class RefreshBudget:
    """Rate limit and durable vehicle-side lock, shared by SEAT flow attempts.

    Persist UTC, then translate once to a bounded monotonic deadline on startup.
    Clock corrections during the process cannot spend or extend the budget.
    """
    interval = 21600

    def __init__(self, path, interval_seconds=21600):
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int) or not 3600 <= interval_seconds <= 86400:
            raise ValueError('SEAT refresh interval must be 3600..86400 seconds')
        self.interval = interval_seconds
        self.path = Path(path)
        self.state = {}
        self.blocked_reason = None
        delay = 0
        if self.path.exists():
            try:
                self.state = json.loads(self.path.read_text())
                if not isinstance(self.state, dict):
                    self.state = {}
                    raise ValueError('Invalid refresh state')
                self.blocked_reason = self.state.get('blocked_reason')
                last = datetime.fromisoformat(self.state['last_attempt'])
                if last.tzinfo is None:
                    raise ValueError('UTC timestamp required')
                elapsed = (datetime.now(timezone.utc) - last).total_seconds()
                delay = min(self.interval, max(0, self.interval - elapsed))
            except (ValueError, KeyError, OSError, TypeError):
                delay = self.interval
                self.blocked_reason = self.blocked_reason or 'SEAT-Abrufschutz: gespeicherter Status muss geprüft werden'
        self.deadline = time.monotonic() + delay

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    def reserve(self):
        if self.blocked_reason:
            raise ValueError(self.blocked_reason)
        if self.remaining() > 0:
            raise ValueError(f'MySEAT-Abrufpause: noch {int(self.remaining()) + 1} Sekunden')
        self.state['last_attempt'] = datetime.now(timezone.utc).isoformat()
        self._save()
        self.deadline = time.monotonic() + self.interval

    def block(self, reason):
        self.blocked_reason = reason
        self.state['blocked_reason'] = reason
        self.state['blocked_at'] = datetime.now(timezone.utc).isoformat()
        self.state.setdefault('last_attempt', self.state['blocked_at'])
        self._save()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.state), encoding='utf-8')
        temporary.replace(self.path)


class RefreshUnconfirmed(ValueError):
    """The one active request has spent its budget. Only passive reads may follow."""


class SeatVehicle:
    refresh_timeout = 80
    def __init__(self, climate, sensor_ids, refresh_enabled=False, refresh_state_path=None, refresh_interval_seconds=21600):
        keys = {'soc', 'range', 'charging', 'odometer'}
        if set(sensor_ids) != keys or len(set(sensor_ids.values())) != 4 or not all(
                isinstance(v, str) and v.strip() for v in sensor_ids.values()):
            raise ValueError("Map four different existing SEAT sensor IDs")
        self.sensor_ids = dict(sensor_ids)
        self.climate = climate
        self.adb = climate.adb
        self.executor = climate.executor
        self.mqtt = climate.mqtt
        self.refresh_budget = RefreshBudget(refresh_state_path, refresh_interval_seconds) if refresh_enabled and refresh_state_path else None
        # The following passive climate read sees the same vehicle snapshot.
        # Keep its age policy aligned with the guarded vehicle request interval.
        self.climate.read_max_age = self.refresh_budget.interval + 3600 if self.refresh_budget else 2700

    def check_vehicle_lock(self, elements):
        texts = [e.get('text', '').strip() for e in elements]
        if 'Remote-Funktionen pausiert' in texts or any('nach 15 Anfragen' in t for t in texts):
            reason = ('MySEAT: Remote-Funktionen zum Schutz der 12-V-Batterie nach 15 Anfragen pausiert. '
                      'Laut App Fahrzeug starten; automatische Aktualisierung bleibt bis zur geprüften Freigabe gesperrt.')
            if self.refresh_budget:
                self.refresh_budget.block(reason)
            raise ValueError(reason)

    async def refresh_if_needed(self, device, elements):
        self.check_vehicle_lock(elements)
        age, _ = data_age_seconds(elements)
        if not self.refresh_budget or age < 1200:
            return elements
        if self.refresh_budget.blocked_reason:
            raise ValueError(self.refresh_budget.blocked_reason)
        remaining = self.refresh_budget.remaining()
        if remaining > 0:
            # A planned request pause is not an extraction error. The caller
            # validates the source age and publishes its ORIGINAL timestamp.
            return elements
        label(elements, 'SEAT Mii')
        timestamp = one([e for e in elements if e.get('text', '').startswith('Letzte Aktualisierung:')], 'refresh entry')
        await self.climate.tap(device, timestamp)
        dialog = await self.climate.ui(device)
        self.check_vehicle_lock(dialog)
        label(dialog, 'Fahrzeugdaten aktualisieren')
        button = label(dialog, 'Daten aktualisieren')
        # Reserve before the one press, including ambiguous/failed outcomes.
        self.refresh_budget.reserve()
        await self.climate.tap(device, button)
        deadline = time.monotonic() + self.refresh_timeout
        while time.monotonic() < deadline:
            dialog = await self.climate.ui(device)
            self.check_vehicle_lock(dialog)
            texts = {e.get('text', '').strip() for e in dialog}
            try:
                fresh_age, _ = data_age_seconds(dialog)
            except ValueError:
                fresh_age = None
            if fresh_age is not None and fresh_age < 1200 and 'Wird aktualisiert…' not in texts:
                if 'Fahrzeugdaten aktualisieren' in texts:
                    await self.adb.keyevent(device, 'KEYCODE_BACK')
                home = await self.climate.ui(device)
                label(home, 'SEAT Mii')
                if data_age_seconds(home)[0] < 1200:
                    return home
            await asyncio.sleep(2)
        raise RefreshUnconfirmed('MySEAT-Fahrzeugaktualisierung nicht bestätigt; keine erneute Anfrage in diesem Lauf')

    async def find_cards(self, device, elements):
        """Wait for a complete viewport and recover a small scroll overshoot.

        Re-reading the UI is passive: it does not refresh vehicle data. Never
        combine values from different frames or accept an ambiguous card.
        """
        for move in range(7):
            for attempt in range(3):
                self.check_vehicle_lock(elements)
                texts = {e.get('text', '').strip() for e in elements}
                if {'Laden', 'Gesamtfahrstrecke'} <= texts:
                    return parse_cards(elements), elements
                if attempt < 2 and texts & {'Laden', 'Gesamtfahrstrecke'}:
                    await asyncio.sleep(0.7)
                    elements = await self.climate.ui(device)
                else:
                    break
            if move == 6:
                break
            if 'Gesamtfahrstrecke' in texts:
                # The charging card sits above the odometer. Move back only
                # a little; a further upward swipe would hide more of it.
                await self.adb.swipe(device, 520, 900, 520, 1250, 500)
            elif 'Laden' in texts:
                await self.adb.swipe(device, 520, 1250, 520, 900, 500)
            else:
                await self.adb.swipe(device, 520, 1900, 520, 650, 500)
            elements = await self.climate.ui(device)
        raise ValueError('MySEAT-Ladekarte/Gesamtfahrstrecke nach begrenztem Nachlesen nicht gemeinsam sichtbar')

    async def open_home(self, device):
        await self.adb._run_shell_adaptive(device, f'am force-stop {APP}')
        await self.adb.launch_app(device, APP)
        for _ in range(10):
            elements = await self.climate.ui(device)
            self.check_vehicle_lock(elements)
            if any(e.get('text') == 'SEAT Mii' for e in elements):
                break
            await asyncio.sleep(0.7)
        label(elements, 'SEAT Mii')
        return elements

    async def read_step(self, device, step, result):
        manager = self.executor.sensor_manager
        sensors = {}
        errors = []
        try:
            for key, sensor_id in self.sensor_ids.items():
                sensor = manager.get_sensor(device, sensor_id) or self.executor._find_sensor_by_stable_id(device, sensor_id)
                if sensor is None or not sensor.enabled:
                    raise ValueError(f'Required enabled sensor missing: {sensor_id}')
                sensors[key] = sensor
            self.climate.vehicle_evidence = None
            elements = await self.open_home(device)
            refresh_note = None
            try:
                elements = await self.refresh_if_needed(device, elements)
            except RefreshUnconfirmed as exc:
                # The app may still show the previous vehicle snapshot. Never
                # repeat the request, accept an open dialog or skip age checks.
                refresh_note = str(exc)
                elements = await self.open_home(device)
                if any(e.get('text','').strip() in {'Fahrzeugdaten aktualisieren','Wird aktualisiert…'}
                       for e in elements):
                    raise
            newest_age, age, stamp = data_age_range(elements)
            observed = datetime.now(timezone.utc)
            earliest = observed - timedelta(seconds=age)
            latest = observed - timedelta(seconds=newest_age)
            max_age = self.refresh_budget.interval + 3600 if self.refresh_budget else 2700
            if age > max_age:
                raise ValueError(f'MySEAT-Fahrzeugdaten veraltet: {stamp}')
            values, elements = await self.find_cards(device, elements)
            if values['charging'] is None:
                await self.climate.tap(device, label(elements, 'Laden'))
                detail = await self.climate.ui(device)
                try:
                    values['charging'], values['charging_status'] = parse_charge_detail(detail, values['soc'])
                except ValueError:
                    # Preserve ambiguous charging state, while publishing other valid values.
                    pass
            for key, sensor in sensors.items():
                value = values[key]
                if value is None:
                    error = f'MySEAT-Ladestatus nicht eindeutig: {values["charging_status"]}'
                    errors.append(error)
                    await record_capture_error(sensor, error, manager, self.mqtt)
                    continue
                previous = sensor.last_updated
                if previous and previous.tzinfo is None:
                    previous = previous.replace(tzinfo=timezone.utc)
                try:
                    data_time = snapshot_time(earliest, latest, previous, str(value) != sensor.current_value)
                except ValueError as exc:
                    error = str(exc)
                    errors.append(error)
                    await record_capture_error(sensor, error, manager, self.mqtt)
                    continue
                await self.mqtt.publish_discovery(sensor)
                # Do not transiently stamp old data as "now" through batch publish.
                if not await self.mqtt.publish_attributes(sensor, {
                    'capture_status': 'updating', 'last_success': previous.isoformat() if previous else None,
                    'last_checked': datetime.now(timezone.utc).isoformat(),
                    'data_valid_for_seconds': max_age,
                }):
                    raise RuntimeError('MQTT attributes publish failed')
                if not await self.mqtt.publish_state(sensor, value):
                    raise RuntimeError('MQTT state publish failed')
                attributes = {
                    'capture_status': 'ok', 'capture_error': None,
                    'last_success': data_time.isoformat(), 'last_updated': data_time.isoformat(),
                    'last_attempt': datetime.now(timezone.utc).isoformat(),
                    'last_checked': datetime.now(timezone.utc).isoformat(),
                    'data_valid_for_seconds': max_age,
                    'active_refresh_warning': refresh_note,
                    'app_data_age_seconds': age, 'app_data_timestamp': stamp,
                    'app_data_time_earliest': earliest.isoformat(),
                    'app_data_time_latest': latest.isoformat(),
                    'app_charging_status': values['charging_status'],
                    'source': 'MySEAT: beschriftete Karten', 'device_id': sensor.device_id,
                }
                if not await self.mqtt.publish_attributes(sensor, attributes):
                    raise RuntimeError('MQTT final attributes publish failed')
                sensor.current_value = value
                sensor.last_updated = data_time
                sensor.error_message = None
                manager.update_sensor(sensor)
                result.captured_sensors[sensor.sensor_id] = value
            if errors:
                result.error_message = '; '.join(errors)
            else:
                # Share only evidence from a completely validated pass and the
                # same vehicle-age interval. Never use the UI check as car time.
                verified = sensors['soc'].last_updated
                if earliest <= verified <= latest:
                    self.climate.vehicle_evidence = (device, time.monotonic(), verified)
            return not errors
        except Exception as exc:
            result.error_message = str(exc)
            for sensor in sensors.values():
                await record_capture_error(sensor, exc, manager, self.mqtt)
            return False
