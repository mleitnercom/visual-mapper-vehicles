"""Opt-in Q6 myAudi bridge. Semantic UI reads and explicit climate start/stop.

No lock, horn, charging or departure-time commands. Validated partial captures
survive failed later navigation; missing fields retain their previous values.
"""
import asyncio
import json
import re
import time
from datetime import datetime, timezone
from .seat_climate import SeatClimate, ConfirmationPending, one, label, option

APP = 'de.myaudi.mobile.assistant'
TITLE = 'Audi Q6 SUV e-tron'
# Numeric temperatures are the supported controls. LO/HI remain readable so
# external app changes and intermediate slider drafts do not break captures.
OPTIONS = [option(str(n / 2)) for n in range(32, 57)]
SLIDER_OPTIONS = ['LO'] + OPTIONS + ['HI']


class VehicleRejected(RuntimeError):
    result_status = 'rejected_by_vehicle'


class VehicleRefreshing(ValueError):
    """Transient app state: do not capture the previously displayed values yet."""


def check_rejection(elements):
    for element in elements:
        text = ' '.join([element.get('text', ''), element.get('content_desc', '')])
        code = re.search(r'\bE\.[A-Z0-9]+(?:\.[A-Z0-9]+)+\b', text)
        if code:
            raise VehicleRejected(code.group())


def temperature(raw):
    raw = raw.strip()
    if raw in {'LO', 'HI'}:
        return raw
    if not re.fullmatch(r'\d+(?:[.,]\d+)?\s*°C', raw):
        raise ValueError('Unfamiliar Q6 target temperature')
    value = number(raw)
    if option(str(value)) not in OPTIONS:
        raise ValueError('Q6 target outside verified range')
    return value


def match(elements, pattern, field='text'):
    return one([e for e in elements if re.fullmatch(pattern, e.get(field, '').strip())], pattern)


def number(text):
    text = re.sub(r'(?<=\d)[\s\u00a0\u202f]+(?=\d)', '', text)
    return float(re.search(r'\d+(?:[.,]\d+)?', text).group().replace(',', '.'))


def adjacent(elements, anchor, offset=1):
    if not anchor.get('parent_path'):
        raise ValueError('Missing semantic parent')
    return one([e for e in elements if e.get('parent_path') == anchor['parent_path']
                and e.get('sibling_index') == anchor['sibling_index'] + offset], 'adjacent value')


def charge_target(elements, allow_connected_without_target=False):
    # While charging, myAudi replaces the idle target label with remaining
    # time and power. Capture the percentage after "bis", not the duration.
    patterns = (r'Ladeziel auf (\d+)\s*% eingestellt',
                r'Noch .+? bis (\d+)\s*%, \d+(?:[.,]\d+)?\s*kW')
    targets = [m for e in elements for pattern in patterns
               if (m := re.fullmatch(pattern, e.get('text', '').strip()))]
    if not targets and allow_connected_without_target:
        # Neither summary specifies a percentage or an active charging state.
        one([e for e in elements if e.get('text', '').strip() in
             {'Ladekabel angeschlossen', 'Batterie ausreichend'}],
            'Q6 summary without an explicit charge target')
        return None
    target = float(one(targets, 'Q6 charge target').group(1))
    if not 0 <= target <= 100:
        raise ValueError('Invalid Q6 charge target')
    return target


def charge_card(elements):
    return match(elements,
                 r'Laden - (?:Aktueller Ladestand \d+\s*%\.|'
                 r'Ladevorgang ist aktiv\. Aktueller Ladestand \d+\s*%\. Ladezeit noch .+\.)',
                 'content_desc')


def parse_home(elements, *, allow_missing_target=False):
    label(elements, TITLE)  # Fail closed if another car is selected.
    if any('Daten werden aktualisiert' in e.get('text', '') for e in elements):
        raise VehicleRefreshing('Vehicle refresh still running')
    soc = number(match(elements, r'Aktueller Ladestand: \d+\s*%', 'content_desc')['content_desc'])
    distance = number(match(elements, r'Aktuelle Reichweite: \d+\s*km verbleibend\.', 'content_desc')['content_desc'])
    try:
        target = charge_target(elements, allow_connected_without_target=True)
    except ValueError:
        # Only a read may continue past an unfamiliar or ambiguous goal.
        # Require a unique charging card before looking up the detail page.
        if not allow_missing_target:
            raise
        charge_card(elements)
        target = None
    age = match(elements, r'Fahrzeuginformationen wurden .+ aktualisiert', 'content_desc')['content_desc']
    control = match(elements, r'Klimatisierung (?:starten|stoppen|– Die Funktion ist aktiv\. Zum Stoppen drücken\.)', 'content_desc')
    if not 0 <= soc <= 100 or (target is not None and not 0 <= target <= 100):
        raise ValueError('Invalid Q6 battery percentage')
    active = control['content_desc'] != 'Klimatisierung starten'
    result = {'soc': soc, 'range': distance,
            'data_age': age, 'status': 'Läuft' if active else 'Aus',
            'climate_active': 'ON' if active else 'OFF', '_control': control}
    if target is not None:
        result['charge_target'] = target
    if active:
        card = match(elements, r'Klimatisierung – Die Funktion ist aktiv\. Die Zieltemperatur beträgt .+', 'content_desc')
        raw = re.search(r'Zieltemperatur beträgt (LO|HI|\d+(?:[.,]\d+)?\s*°C)', card['content_desc'])
        if raw is None:
            raise ValueError('Unfamiliar active Q6 target temperature')
        result['target'] = temperature(raw.group(1))
    return result


def parse_read_home(elements):
    return parse_home(elements, allow_missing_target=True)


def parse_charge(elements):
    label(elements, 'Laden')
    label(elements, 'Ladezustand')
    if any(e.get('text') == 'Lädt' for e in elements):
        status = label(elements, 'Lädt')
        progress = adjacent(elements, status).get('text', '').strip()
        if not re.fullmatch(r'noch .+? bis \d+\s*%', progress):
            raise ValueError('Unfamiliar Q6 charging progress')
        target = float(re.fullmatch(r'noch .+? bis (\d+)\s*%', progress).group(1))
        if not 0 <= target <= 100:
            raise ValueError('Invalid Q6 charge target')
        return {'charge_status': 'Lädt', 'charge_target': target}
    goal = match(elements, r'Zielladung auf \d+\s*% eingestellt')
    status = adjacent(elements, goal, -1).get('text', '').strip()
    if not status:
        raise ValueError('Empty Q6 charge status')
    target = number(goal['text'])
    if not 0 <= target <= 100:
        raise ValueError('Invalid Q6 charge target')
    return {'charge_status': status, 'charge_target': target}


def parse_climate(elements):
    label(elements, 'Klimatisierung')
    anchor = label(elements, 'Zieltemperatur')
    raw = adjacent(elements, anchor).get('text', '')
    return {'target': temperature(raw)}


def parse_status(elements):
    label(elements, 'Fahrzeugstatus')
    raw = adjacent(elements, label(elements, 'Kilometerstand')).get('text', '')
    if not re.fullmatch(r'\d+(?:[\s\u00a0\u202f]\d+)*\s*km', raw):
        raise ValueError('Unfamiliar Q6 odometer')
    return {'odometer': int(number(raw))}


def parse_optional_status(elements, *, include_parking_address=False):
    """Read extra status fields independently; never weaken the odometer check.

    The app exposes a month (not an exact service date) and a parking address
    (not live GPS coordinates). Preserve that precision in the MQTT values.
    """
    label(elements, 'Fahrzeugstatus')
    values, errors = {}, {}
    try:
        raw = adjacent(elements, label(elements, 'Inspektion fällig')).get('text', '').strip()
        if not re.fullmatch(r'(?:Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember) 20\d{2}', raw):
            raise ValueError('Inspektionsmonat nicht eindeutig lesbar')
        values['inspection_due'] = raw
    except ValueError as exc:
        errors['inspection_due'] = str(exc)
    if include_parking_address:
        try:
            matches = [m for e in elements if (m := re.fullmatch(
                r'Fahrzeug ist sicher abgestellt\s*–\s*Aktueller Standort:\s*(.+)',
                e.get('content_desc', '').strip()))]
            address = one(matches, 'Q6 parking address').group(1).strip()
            if not 5 <= len(address) <= 255 or ',' not in address or re.search(
                    r'unbekannt|nicht verfügbar|wird ermittelt', address, re.I):
                raise ValueError('Parkadresse nicht eindeutig lesbar')
            values['parking_address'] = address
        except ValueError as exc:
            errors['parking_address'] = str(exc)
    ages = [e.get('text', '').strip() for e in elements
            if e.get('text', '').startswith('Aktualisiert ')]
    values['_status_data_age'] = ages[0] if len(ages) == 1 else None
    values['_optional_errors'] = errors
    return values


class AudiVehicle(SeatClimate):
    command_timeout = 240
    queued_start_timeout = 180
    device_lock_timeout = 90
    refresh_wait_seconds = 60

    def valid_command(self, command, payload):
        return (command == 'target' and payload in OPTIONS) or (
            command in {'start', 'stop', 'refresh'} and payload == 'EXECUTE')

    async def publish(self, suffix, value):
        # Read failures must not masquerade as failed vehicle commands.
        if suffix == 'result' and isinstance(value, dict) and value.get('command') == 'refresh':
            suffix = 'refresh_result'
        await super().publish(suffix, value)

    def __init__(self, config, *args):
        super().__init__(config, *args)
        self.parking = config.get("include_parking_address") is True
        self.pull_to_refresh = config.get("pull_to_refresh") is True
        self.field_last_success = {}
        self.base = f'visual_mapper/{self.alias}/audi_q6'
        self.client_identifier = f'vm-audi-q6-{self.alias}'

    async def discovery(self):
        from utils.version import APP_VERSION
        device = {'identifiers': [f'visual_mapper_{self.alias}_de_myaudi_mobile_assistant'],
                  'name': 'AUDI Q6 (Visual Mapper)', 'manufacturer': 'Visual Mapper',
                  'model': TITLE, 'sw_version': APP_VERSION}
        availability = [{'topic': self.base + '/availability'},
                        {'topic': self.mqtt._get_availability_topic(self.serial)}]
        entities = [
            ('sensor', 'soc', 'Ladestand', {'unit_of_measurement': '%', 'device_class': 'battery', 'state_class': 'measurement'}),
            ('sensor', 'range', 'Restreichweite', {'unit_of_measurement': 'km', 'device_class': 'distance', 'state_class': 'measurement'}),
            ('sensor', 'odometer', 'Gesamtkilometer', {'unit_of_measurement': 'km', 'device_class': 'distance', 'state_class': 'total_increasing'}),
            ('sensor', 'charge_target', 'Ladeziel', {'unit_of_measurement': '%', 'icon': 'mdi:battery-arrow-up'}),
            ('sensor', 'charge_status', 'Ladestatus', {'icon': 'mdi:ev-station'}),
            ('sensor', 'data_age', 'Datenstand laut App', {'entity_category': 'diagnostic'}),
            ('sensor', 'inspection_due', 'Inspektion fällig', {'icon': 'mdi:car-wrench'}),
            ('sensor', 'parking_address', 'Letzter Fahrzeugstandort', {'icon': 'mdi:map-marker'}),
            ('sensor', 'target', 'Zieltemperatur laut App', {'icon': 'mdi:thermometer'}),
            ('sensor', 'status', 'Klimastatus', {'icon': 'mdi:air-conditioner'}),
            ('binary_sensor', 'climate_active', 'Klimatisierung aktiv', {'icon': 'mdi:air-conditioner'}),
        ]
        for domain, key, name, extra in entities:
            if key == 'parking_address' and not self.parking:
                continue
            cfg = {'name': name, 'unique_id': f'visual_mapper_{self.alias}_audi_{key}',
                   'default_entity_id': f'{domain}.audi_q6_vm_{key}', 'device': device,
                   'state_topic': f'{self.base}/values/{key}',
                   'json_attributes_topic': f'{self.base}/attributes/{key}',
                   'availability': availability, 'availability_mode': 'all', **extra}
            await self.client.publish(f'{self.mqtt.discovery_prefix}/{domain}/{self.alias}_audi_{key}/config', json.dumps(cfg), qos=1, retain=True)
        if not self.controls:
            return
        for key, name in [('start', 'Klima starten'), ('stop', 'Klima stoppen'), ('refresh', 'Werte aktualisieren')]:
            cfg = {'name': name, 'unique_id': f'visual_mapper_{self.alias}_audi_{key}',
                   'default_entity_id': f'button.audi_q6_vm_{key}', 'device': device,
                   'command_topic': self.base + '/set/' + key, 'payload_press': 'EXECUTE',
                   'retain': False, 'availability': availability, 'availability_mode': 'all'}
            await self.client.publish(f'{self.mqtt.discovery_prefix}/button/{self.alias}_audi_{key}/config', json.dumps(cfg), qos=1, retain=True)
        cfg = {'name': 'Klimabefehl', 'unique_id': f'visual_mapper_{self.alias}_audi_result',
               'default_entity_id': 'sensor.audi_q6_vm_result', 'device': device,
               'state_topic': self.base + '/result', 'json_attributes_topic': self.base + '/result',
               'value_template': '{{ value_json.status }}', 'entity_category': 'diagnostic',
               'availability': availability, 'availability_mode': 'all'}
        await self.client.publish(f'{self.mqtt.discovery_prefix}/sensor/{self.alias}_audi_result/config', json.dumps(cfg), qos=1, retain=True)
        cfg = {**cfg, 'name': 'Werteabruf', 'unique_id': f'visual_mapper_{self.alias}_audi_refresh_result',
               'default_entity_id': 'sensor.audi_q6_vm_refresh_result',
               'state_topic': self.base + '/refresh_result', 'json_attributes_topic': self.base + '/refresh_result'}
        await self.client.publish(f'{self.mqtt.discovery_prefix}/sensor/{self.alias}_audi_refresh_result/config', json.dumps(cfg), qos=1, retain=True)
        cfg = {'name': 'Zieltemperatur', 'unique_id': f'visual_mapper_{self.alias}_audi_target_control',
               'default_entity_id': 'select.audi_q6_vm_target', 'device': device,
               'state_topic': self.base + '/target_option', 'command_topic': self.base + '/set/target',
               'options': OPTIONS, 'optimistic': False, 'retain': False,
               'availability': availability, 'availability_mode': 'all'}
        await self.client.publish(f'{self.mqtt.discovery_prefix}/select/{self.alias}_audi_target_control/config', json.dumps(cfg), qos=1, retain=True)

    async def submit(self, command, payload):
        if self.valid_command(command, payload):
            await super().submit(command, payload)

    async def wait_screen(self, device, parser):
        last = 'No UI'
        deadline = time.monotonic() + self.refresh_wait_seconds
        ordinary_attempts = 0
        while ordinary_attempts < 10:
            elements = await self.ui(device)
            check_rejection(elements)
            if any(e.get('text') == 'Gefällt Ihnen die myAudi App?' for e in elements):
                await self.tap(device, label(elements, 'Später'))
                ordinary_attempts += 1
                continue
            try:
                return elements, parser(elements)
            except VehicleRefreshing as exc:
                # Re-read only. Restarting the app or pulling to refresh again
                # could restart the operation we are waiting for. Never resend
                # a vehicle command as part of this retry.
                last = str(exc)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VehicleRefreshing(
                        'myAudi screen unavailable: Vehicle refresh still running '
                        f'after {self.refresh_wait_seconds} seconds'
                    ) from exc
                await asyncio.sleep(min(2, remaining))
            except ValueError as exc:
                last = str(exc)
                ordinary_attempts += 1
                await asyncio.sleep(0.7)
        raise ValueError('myAudi screen unavailable: ' + last)

    async def navigate(self, device, *, home_parser=parse_home):
        await self.adb._run_shell_adaptive(device, f'am force-stop {APP}')
        await self.adb.launch_app(device, APP)
        await self.wait_screen(device, home_parser)
        # Pull-to-refresh asks myAudi for fresh vehicle data. A successful UI
        # capture alone never implies that the vehicle has recently reported.
        if self.pull_to_refresh:
            await self.adb.swipe(device, 520, 600, 520, 1700, 600)
            await asyncio.sleep(2)
        return await self.wait_home_settled(device, home_parser)

    async def wait_home_settled(self, device, home_parser=parse_home):
        # Refresh can remove its progress label before the pulled-down cards
        # return to their resting position. The old charge-card center then
        # hits "Alle Funktionen". Require two fresh, valid, matching layouts.
        previous = None
        for _ in range(6):
            elements, state = await self.wait_screen(device, home_parser)
            bounds = charge_card(elements)['bounds']
            signature = tuple(bounds[key] for key in ('x', 'y', 'width', 'height'))
            if signature == previous:
                return elements, state
            previous = signature
            await asyncio.sleep(0.7)
        raise ValueError('myAudi home layout did not settle after refresh')

    async def back_home(self, device):
        await self.adb.keyevent(device, 'KEYCODE_BACK')
        return await self.wait_screen(device, parse_read_home)

    async def read_remaining(self, device, elements, state):
        # Navigate by current accessibility labels; never press quick-action icons.
        await self.tap(device, charge_card(elements))
        _, values = await self.wait_screen(device, parse_charge)
        state.update(values)
        elements, _ = await self.back_home(device)
        if state['climate_active'] == 'OFF':
            await self.tap(device, match(elements, r'Klimatisierung', 'content_desc'))
            _, values = await self.wait_screen(device, parse_climate)
            state.update(values)
            elements, _ = await self.back_home(device)
        for _ in range(5):
            cards = [e for e in elements if e.get('content_desc', '').startswith('Fahrzeugstatus –')
                     and e.get('bounds', {}).get('height', 0) >= 150]
            if len(cards) == 1:
                await self.tap(device, cards[0])
                break
            await self.adb.swipe(device, 520, 1900, 520, 600, 500)
            elements = await self.ui(device)
        elements, values = await self.wait_screen(device, parse_status)
        state.update(values)
        state.update(parse_optional_status(elements, include_parking_address=self.parking))
        return state

    async def publish_state(self, state):
        if not self.parking:
            state = {k: v for k, v in state.items() if k != 'parking_address'}
            state['_optional_errors'] = {k: v for k, v in state.get('_optional_errors', {}).items()
                                         if k != 'parking_address'}
        now = datetime.now(timezone.utc).isoformat()
        for key, value in state.items():
            if key.startswith('_'):
                continue
            await self.publish('values/' + key, value)
            attrs = {'last_success': now, 'capture_status': 'ok',
                               'capture_error': None, 'source': 'myAudi app display',
                               'app_data_age': state.get('data_age', self.last_state.get('data_age'))}
            if key in ('inspection_due', 'parking_address'):
                attrs.update({'optional': True, 'last_checked': now,
                              'app_status_updated': state.get('_status_data_age'),
                              'value_precision': 'month' if key == 'inspection_due' else 'parking_address',
                              'live_position': False if key == 'parking_address' else None})
            await self.publish('attributes/' + key, attrs)
            self.field_last_success[key] = now
        for key, error in state.get('_optional_errors', {}).items():
            # Keep the last value, but explicitly mark this optional capture as
            # unavailable. It is not a failure of the existing core read flow.
            await self.publish('attributes/' + key, {
                'last_success': self.field_last_success.get(key), 'last_checked': now,
                'capture_status': 'unavailable', 'capture_error': error, 'optional': True,
                'source': 'myAudi app display'})
        self.last_state.update({k: v for k, v in state.items() if not k.startswith('_')})
        self.last_state['last_success'] = now
        if 'target' in state:
            target = option(str(state['target']))
            # MQTT Select uses literal None to reset an unsupported selection;
            # the separate read-only target sensor still reports actual LO/HI.
            await self.publish('target_option', target if target in OPTIONS else 'None')

    async def read_step(self, device, step, result):
        state = {}
        try:
            elements, state = await self.navigate(device, home_parser=parse_read_home)
            state = await self.read_remaining(device, elements, state)
            await self.publish_state(state)
            await self.publish('refresh_result', {'status': 'ok', 'command': 'refresh', 'at': datetime.now(timezone.utc).isoformat()})
            result.captured_sensors.update({'audi_q6_' + k: v for k, v in state.items() if not k.startswith('_')})
            return True
        except Exception as exc:
            # read_remaining adds a group only after its parser validates it.
            # Preserve those groups even if navigation to a later page failed.
            if state:
                await self.publish_state(state)
                result.captured_sensors.update({'audi_q6_' + k: v for k, v in state.items() if not k.startswith('_')})
            result.error_message = 'Q6 capture: ' + str(exc)
            await self.publish('refresh_result', {'status': 'error', 'command': 'refresh', 'error': str(exc), 'at': datetime.now(timezone.utc).isoformat()})
            for key in ('soc', 'range', 'odometer', 'charge_target', 'charge_status', 'data_age', 'target', 'status', 'climate_active'):
                if key in state:
                    continue
                await self.publish('attributes/' + key, {'capture_status': 'error', 'capture_error': str(exc),
                                   'last_success': self.field_last_success.get(key)})
            return False

    async def open_climate(self, device, elements):
        await self.tap(device, match(elements, r'Klimatisierung', 'content_desc'))
        return await self.wait_screen(device, parse_climate)

    async def form_button(self, device, elements, text):
        for _ in range(5):
            buttons = [e for e in elements if e.get('text') == text]
            if buttons:
                return one(buttons, text)
            await self.adb.swipe(device, 520, 1900, 520, 600, 500)
            elements = await self.ui(device)
            check_rejection(elements)
        raise ValueError(text + ' nicht gefunden; nichts gesendet.')

    async def start_from_form(self, device, elements):
        # The overview quick-start can reuse an earlier temperature.
        # Start from the form carrying the displayed settings instead.
        elements, form = await self.open_climate(device, elements)
        target = option(str(form['target']))
        if target not in OPTIONS:
            raise ValueError('Bitte zuerst eine numerische Zieltemperatur von 16 bis 28 °C wählen und bestätigen lassen; kein Start gesendet.')
        expected = self.operation.get('confirmed_target')
        if expected is not None and target != expected:
            raise ConfirmationPending('Sollwert vor Start verändert; kein Start gesendet.')
        self.operation['requested_target'] = target
        button = await self.form_button(device, elements, 'Starten')
        await self.tap(device, button)
        self.operation['actuation_sent'] = True
        await asyncio.sleep(2)
        current = await self.ui(device)
        check_rejection(current)
        # Starten can return to the overview itself. Back there exits myAudi.
        if not any(e.get('text') == TITLE for e in current):
            label(current, 'Klimatisierung')
            await self.adb.keyevent(device, 'KEYCODE_BACK')
        return target

    async def set_target(self, device, target, elements, state):
        if target not in OPTIONS:
            raise ValueError('Nicht unterstützte Audi-Zieltemperatur; nichts gesendet.')
        if state['climate_active'] != 'OFF':
            raise ValueError('Zum Ändern der Zieltemperatur die Klimatisierung zuerst stoppen; kein automatischer Stopp ausgeführt.')
        elements, form = await self.open_climate(device, elements)
        if option(str(form['target'])) == target:
            state.update(form)
            return state
        bar = one([e for e in elements if e.get('class') == 'android.widget.SeekBar'], 'temperature slider')['bounds']
        left, right = bar['x'] + 4, bar['x'] + bar['width'] - 4
        y = round(bar['y'] + bar['height'] / 2)
        wanted = SLIDER_OPTIONS.index(target)
        for _ in range(10):
            if option(str(form['target'])) == target:
                break
            x = round((left + right) / 2)
            # Drag reaches the end stops; tapping the padding does not.
            await self.adb.swipe(device, round(bar['x'] + bar['width'] / 2), y, x, y, 600)
            await asyncio.sleep(2)
            elements, form = await self.wait_screen(device, parse_climate)
            if SLIDER_OPTIONS.index(option(str(form['target']))) < wanted:
                left = x + 1
            else:
                right = x - 1
        if option(str(form['target'])) != target:
            raise ValueError('Zieltemperatur nicht eindeutig eingestellt; nichts gesendet.')
        await self.tap(device, await self.form_button(device, elements, 'Einstellungen senden'))
        self.operation['settings_sent'] = True
        self.operation['requested_target'] = target
        # Allow the pending request to finish, then independently reload the app.
        for _ in range(4):
            await asyncio.sleep(2)
            check_rejection(await self.ui(device))
        home, state = await self.navigate(device)
        if state['climate_active'] == 'OFF':
            _, form = await self.open_climate(device, home)
            state.update(form)
        if option(str(state.get('target'))) != target:
            raise ConfirmationPending('Temperatur einmal gesendet, aber nach erneutem Öffnen nicht bestätigt. Kein Start und keine automatische Wiederholung.')
        self.operation['confirmed_target'] = target
        return state

    async def apply(self, device, command, payload, elements, state):
        if not self.valid_command(command, payload):
            raise ValueError('Nicht unterstützter Audi-Befehl; nichts gesendet.')
        self.operation = {'initial_status': state['status'], 'actuation_sent': False}
        if command == 'refresh':
            return await self.read_remaining(device, elements, state)
        if command == 'target':
            return await self.set_target(device, payload, elements, state)
        wanted = 'OFF' if command == 'stop' else 'ON'
        if state['climate_active'] == wanted:
            return state
        if wanted == 'ON':
            target = await self.start_from_form(device, elements)
        else:
            await self.tap(device, state['_control'])
            self.operation['actuation_sent'] = True
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            elements = await self.ui(device)
            check_rejection(elements)
            try:
                state = parse_home(elements)
                await self.publish_state(state)
                if state['climate_active'] == wanted:
                    if wanted == 'ON' and option(str(state.get('target'))) != target:
                        raise ConfirmationPending(f'Klimatisierung aktiv, aber Sollwert abweichend: angefordert {target}, App zeigt {state.get("target")}. Keine automatische Wiederholung.')
                    return state
            except ValueError:
                pass
            await self.publish('result', {'status': 'waiting_for_vehicle', 'command': command, **self.operation, 'at': datetime.now(timezone.utc).isoformat()})
            await asyncio.sleep(2)
        raise ConfirmationPending('Q6 command sent once; app has not confirmed the final state. No automatic retry.')
