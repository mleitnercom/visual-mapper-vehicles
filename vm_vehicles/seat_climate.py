"""My SEAT climate controls. UI-confirmed state; no retained commands.

Opt-in via the host adapter. Shares scheduler locks, resolves the
current ADB connection by hardware identity and fails closed on unfamiliar UI.
"""
import asyncio
import json
import logging
import math
import re
import ssl
import time
from contextlib import AsyncExitStack
from datetime import datetime, timezone, timedelta

LOG = logging.getLogger(__name__)
APP = "com.seat.myseat.ola"
TITLE = "Klima aus der ferne"
STATES = {"Klima aus": "off", "Heizt": "heating", "Kühlt": "cooling",
          "Startet": "starting", "Stoppt": "stopping"}
OPTIONS = ["LO"] + [str(n / 2).replace(".0", "").replace(".", ",") + " °C" for n in range(32, 61)] + ["HI"]


class ConfirmationPending(RuntimeError):
    """A command may have worked; no confirmed terminal UI state yet."""


def confirmed(command, state):
    if command == "stop":
        return state["mode"] == "off"
    active = state["mode"] in {"heating", "cooling"}
    if command == "heat":
        return active and state["target"] in {"HI", "30 °C"}
    if command == "cool":
        return active and state["target"] in {"LO", "16 °C"}
    return active


def one(items, what):
    if len(items) != 1:
        raise ValueError(f"{what}: expected one UI element, found {len(items)}")
    return items[0]


def label(elements, text):
    return one([e for e in elements if e.get("text", "").strip() == text], text)


def center(e):
    b = e["bounds"]
    return round(b["x"] + b["width"] / 2), round(b["y"] + b["height"] / 2)


def option(raw):
    raw = raw.strip().replace(" °C", "")
    if raw in ("LO", "HI"):
        return raw
    value = float(raw.replace(",", "."))
    if not math.isfinite(value):
        raise ValueError("Invalid temperature")
    return f"{value:g}".replace(".", ",") + " °C"


def parse_ui(elements):
    label(elements, TITLE)
    status = one([e for e in elements if e.get("text", "").strip() in STATES], "climate state")
    parent = status.get("parent_path")
    if not parent:
        raise ValueError("Missing climate panel identity")
    panel = [e for e in elements if e.get("parent_path") == parent]
    lo = one([e for e in panel if e.get("text") == "LO" and e["bounds"]["height"] < 90], "slider LO")
    hi = one([e for e in panel if e.get("text") == "HI" and e["bounds"]["height"] < 90], "slider HI")
    target = one([e for e in panel if status["bounds"]["y"] < e["bounds"]["y"] < lo["bounds"]["y"]
                  and re.fullmatch(r"(?:LO|HI|\d+(?:[.,]\d+)?)", e.get("text", "").strip())], "target temperature")
    inside = one([e for e in elements if re.fullmatch(r"Innen\s+-?\d+(?:[.,]\d+)?\s*[º°]C", e.get("text", "").strip())], "interior temperature")
    number = re.search(r"-?\d+(?:[.,]\d+)?", inside["text"]).group()
    target_value = option(target["text"])
    if target_value not in OPTIONS:
        raise ValueError(f"Unsupported app target {target_value}")
    return {"temperature": float(number.replace(",", ".")), "target": target_value,
            "status": status["text"], "mode": STATES[status["text"]],
            "_panel": panel, "_lo": lo, "_hi": hi, "_status": status}


def power_button(elements, state):
    y0 = state["_status"]["bounds"]["y"]
    y1 = label(elements, "Max. kühlen")["bounds"]["y"]
    x0 = state["_hi"]["bounds"]["x"] + state["_hi"]["bounds"]["width"]
    return one([e for e in elements if e.get("class") == "android.widget.Button"
                and e["bounds"]["x"] > x0 and y0 < e["bounds"]["y"] < y1], "power button")


def preset_button(elements, text):
    e = label(elements, text)
    return one([v for v in elements if v.get("parent_path") == e.get("parent_path")
                and v.get("sibling_index") == e.get("sibling_index", -9) - 1
                and v.get("clickable")], "preset button")


def climate_card(elements):
    # The same text also appears in the non-clickable vehicle header while
    # remote climate is active. Only the label inside an actionable card counts.
    paths = {e.get("path") for e in elements if e.get("clickable_self")}
    return one([e for e in elements if e.get("text") in {"Fernklimatisierung", "Klima aus der Ferne"}
                and e.get("parent_path") in paths], "climate navigation card")


class SeatClimate:
    command_timeout = 160
    queued_start_timeout = 60
    device_lock_timeout = 20

    def valid_command(self, command, payload):
        return (command == 'target' and payload in OPTIONS) or (
            command in {'start', 'stop', 'cool', 'heat', 'refresh'} and payload == 'EXECUTE')

    def __init__(self, config, adb, mqtt, scheduler, executor, flow_manager):
        self.serial = config["stable_device_id"]
        self.controls = config.get("allow_climate_commands") is True
        self.alias = config["alias"]
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", self.alias):
            raise ValueError("Use a short, non-identifying MQTT alias")
        self.adb, self.mqtt, self.scheduler = adb, mqtt, scheduler
        self.executor, self.flow_manager = executor, flow_manager
        self.base = f"visual_mapper/{self.alias}/seat_climate"
        self.client = None
        self.busy = False
        self.last_state = {}
        self.command_task = None
        self.active_command = None
        self.pending_start = None

    async def publish(self, suffix, value):
        if not self.client:
            raise RuntimeError("Climate MQTT connection unavailable")
        payload = json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value)
        await self.client.publish(self.base + "/" + suffix, payload, qos=1, retain=True)

    async def discovery(self):
        from utils.version import APP_VERSION
        device = {"identifiers": [f"visual_mapper_{self.alias}_com_seat_myseat_ola"],
                  "manufacturer": "Visual Mapper", "model": "MYSEAT", "sw_version": APP_VERSION}
        availability = [{"topic": self.base + "/availability"},
                        {"topic": self.mqtt._get_availability_topic(self.serial)}]
        entities = [
            ("sensor", "innentemperatur", "SEAT Mii Innentemperatur", {"state_topic": self.base + "/state", "value_template": "{{ value_json.temperature }}", "unit_of_measurement": "°C", "device_class": "temperature", "state_class": "measurement"}),
            ("sensor", "klimastatus", "SEAT Mii Klimastatus", {"state_topic": self.base + "/state", "value_template": "{{ value_json.status }}", "icon": "mdi:air-conditioner"}),
            ("select", "klimaziel", "SEAT Mii Zieltemperatur", {"state_topic": self.base + "/state", "value_template": "{{ value_json.target }}", "command_topic": self.base + "/set/target", "options": OPTIONS, "optimistic": False, "retain": False}),
            ("sensor", "klimabefehl", "SEAT Mii Klimabefehl", {"state_topic": self.base + "/result", "value_template": "{{ value_json.status }}", "json_attributes_topic": self.base + "/result", "entity_category": "diagnostic"}),
        ]
        for key, name in [("start", "Klima starten"), ("stop", "Klima stoppen"), ("cool", "Max. kuehlen"), ("heat", "Max. heizen"), ("refresh", "Klima aktualisieren")]:
            entities.append(("button", "klima_" + key, "SEAT Mii " + name,
                             {"command_topic": self.base + "/set/" + key, "payload_press": "EXECUTE", "retain": False}))
        for domain, key, name, extra in entities:
            if not self.controls and (domain == "button" or key == "klimabefehl"):
                continue
            if not self.controls and domain == "select":
                domain = "sensor"
                extra = {k: v for k, v in extra.items() if k in {"state_topic", "value_template"}}
            config = {"name": name, "unique_id": f"visual_mapper_{self.alias}_seat_{key}",
                      "default_entity_id": f"{domain}.seat_mii_{key}", "device": device,
                      "availability": availability, "availability_mode": "all",
                      "json_attributes_topic": self.base + "/attributes", **extra}
            await self.client.publish(f"{self.mqtt.discovery_prefix}/{domain}/{self.alias}_seat_{key}/config", json.dumps(config), qos=1, retain=True)

    async def run(self):
        import aiomqtt
        kwargs = dict(hostname=self.mqtt.broker, port=self.mqtt.port,
                      username=self.mqtt.username, password=self.mqtt.password,
                      identifier=getattr(self, 'client_identifier', f"vm-seat-climate-{self.alias}"),
                      will=aiomqtt.Will(self.base + "/availability", "offline", qos=1, retain=True))
        if self.mqtt.tls_config:
            cfg = self.mqtt.tls_config
            ctx = ssl.create_default_context(cafile=cfg.get("ca_cert"))
            kwargs["tls_context"] = ctx
        while True:
            try:
                async with aiomqtt.Client(**kwargs) as client:
                    self.client = client
                    await self.discovery()
                    await self.publish("availability", "online")
                    if not self.controls:
                        LOG.debug("Read-only bridge connected")
                    else:
                        await client.subscribe(self.base + "/set/+")
                    async for msg in client.messages:
                        # Retained commands must NEVER cause actuation after restart.
                        if not self.controls or msg.retain:
                            continue
                        command = str(msg.topic).rsplit("/", 1)[-1]
                        payload = bytes(msg.payload).decode("utf-8")
                        if not self.valid_command(command, payload):
                            continue
                        await self.submit(command, payload)
            except asyncio.CancelledError:
                if self.command_task:
                    self.command_task.cancel()
                    await asyncio.gather(self.command_task, return_exceptions=True)
                if self.client:
                    try:
                        await self.publish("availability", "offline")
                    except Exception:
                        pass
                raise
            except Exception as exc:
                LOG.warning("Seat climate MQTT: %s", exc)
                # An interrupted command is never automatically retried.
                if self.command_task and not self.command_task.done():
                    self.command_task.cancel()
                    await asyncio.gather(self.command_task, return_exceptions=True)
                self.client = None
                self.busy = False
                await asyncio.sleep(5)

    async def submit(self, command, payload):
        if not self.controls or not self.valid_command(command, payload):
            return
        if self.busy:
            if command == "stop":
                # A later Stop must at least revoke an earlier queued Start.
                self.pending_start = None
            if self.active_command == "target" and command == "start":
                # Natural HA interaction: choose temperature, then press Start.
                # Only run after that temperature was actually confirmed.
                if self.pending_start is None:
                    self.pending_start = time.monotonic() + self.queued_start_timeout
                await self.publish("result", {"status": "queued", "command": "start", "waiting_for": "target"})
            else:
                await self.publish("result", {"status": "busy", "command": command, "error": "Previous command still running; retry after completion"})
            return
        self.busy = True
        self.active_command = command
        self.command_task = asyncio.create_task(self.execute(command, payload))

    async def ui(self, device):
        await self.keep_awake(device)
        return await self.adb.get_ui_elements(device, bounds_only=False, force_refresh=True)

    async def tap(self, device, element):
        await self.adb.tap(device, *center(element))
        await asyncio.sleep(0.5)

    async def navigate(self, device):
        # Reopening normalizes navigation; it does NOT refresh vehicle data.
        await self.adb._run_shell_adaptive(device, f"am force-stop {APP}")
        await self.adb.launch_app(device, APP)
        # The vehicle heading can appear before the actionable cards finish
        # rendering. Wait for the card itself, with stable geometry, instead of
        # treating the first heading-only frame as a permanent navigation error.
        card = await self.wait_home_card(device)
        await self.tap(device, card)
        last_error = "Climate card not found"
        for _ in range(8):
            elements = await self.ui(device)
            try:
                return elements, parse_ui(elements)
            except ValueError as exc:
                last_error = str(exc)
                await asyncio.sleep(0.7)
        raise ValueError("Climate screen unavailable or unfamiliar: " + last_error)

    async def wait_home_card(self, device):
        deadline = time.monotonic() + 25
        previous = None
        last_error = "Climate navigation card not ready"
        for _ in range(8):
            elements = await self.ui(device)
            try:
                label(elements, "SEAT Mii")
                card = climate_card(elements)
                bounds = card["bounds"]
                if bounds["width"] <= 0 or bounds["height"] <= 0:
                    raise ValueError("Climate navigation card has empty bounds")
                signature = (card.get("text"), card.get("parent_path"),
                             bounds["x"], bounds["y"], bounds["width"], bounds["height"])
                if signature == previous:
                    self.home_elements = elements
                    return card
                previous = signature
                last_error = "Climate navigation card still settling"
            except ValueError as exc:
                previous = None
                last_error = str(exc)
            if time.monotonic() >= deadline:
                break
            # Only re-read the screen. No swipe, vehicle refresh, fallback tap,
            # or climate command is allowed while waiting for navigation.
            await asyncio.sleep(0.7)
        raise ValueError("Climate home screen not ready: " + last_error)

    async def publish_state(self, state):
        clean = {k: v for k, v in state.items() if not k.startswith("_")}
        clean["last_success"] = state.get('_data_time', datetime.now(timezone.utc).isoformat())
        self.last_state = clean
        await self.publish("state", clean)
        await self.publish("attributes", {"last_success": clean["last_success"], "last_checked": datetime.now(timezone.utc).isoformat(), "data_valid_for_seconds": state.get('_valid_for', 2700), "capture_status": "ok", "capture_error": None, "source": "My SEAT app display"})

    async def read_step(self, device, step, result):
        try:
            _, state = await self.navigate(device)
            from .seat_vehicle import data_age_range
            newest_age, age, stamp = data_age_range(self.home_elements)
            max_age = getattr(self, 'read_max_age', 2700)
            if age > max_age:
                raise ValueError(f"MySEAT-Fahrzeugdaten veraltet: {stamp}")
            observed = datetime.now(timezone.utc)
            source_time = observed - timedelta(seconds=age)
            evidence = getattr(self, 'vehicle_evidence', None)
            self.vehicle_evidence = None
            if evidence:
                serial, checked, known = evidence
                if (serial == device and 0 <= time.monotonic() - checked < 120
                        and source_time <= known <= observed - timedelta(seconds=newest_age)):
                    source_time = known
            state['_data_time'] = source_time.isoformat()
            state['_valid_for'] = max_age
            await self.publish_state(state)
            return True
        except Exception as exc:
            result.error_message = "Climate capture: " + str(exc)
            await self.publish("attributes", {"last_success": self.last_state.get("last_success"), "capture_status": "error", "capture_error": str(exc)})
            return False

    async def set_target(self, device, target, elements, state):
        # Current slider geometry comes from its LO/HI labels. Every write is
        # followed by an independent UI read; no fixed coordinate temperature map.
        wanted = OPTIONS.index(target)
        left = state["_lo"]["bounds"]["x"] + 4
        right = state["_hi"]["bounds"]["x"] + state["_hi"]["bounds"]["width"] - 4
        for _ in range(9):
            if state["target"] == target:
                return elements, state
            lo = state["_lo"]["bounds"]
            y = lo["y"] - lo["height"]
            x = round((left + right) / 2)
            await self.adb.tap(device, x, y)
            await asyncio.sleep(0.4)
            elements = await self.ui(device)
            state = parse_ui(elements)
            if OPTIONS.index(state["target"]) < wanted:
                left = x + 1
            else:
                right = x - 1
        if state["target"] != target:
            raise ValueError(f"Temperature not confirmed: requested {target}, displayed {state['target']}")
        return elements, state

    async def apply(self, device, command, payload, elements, state):
        self.operation = {"initial_status": state["status"], "actuation_sent": False}
        if command == "target":
            return (await self.set_target(device, payload, elements, state))[1]
        if command == "refresh":
            return state
        if command in {"cool", "heat"}:
            await self.tap(device, preset_button(elements, "Max. kühlen" if command == "cool" else "Max. heizen"))
            self.operation["actuation_sent"] = True
        # Preset buttons may start asynchronously themselves. Never follow them
        # with a second toggle, which could stop a just-started operation.
        toggle = ((command == "start" and state["mode"] == "off") or
                  (command == "stop" and state["mode"] in {"heating", "cooling", "starting"}))
        if toggle:
            await self.tap(device, power_button(elements, state))
            self.operation["actuation_sent"] = True
        # Exactly one toggle at most. No retry of a side effect on timeout.
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            await self.keep_awake(device)
            elements = await self.ui(device)
            try:
                state = parse_ui(elements)
            except ValueError:
                await asyncio.sleep(2)
                continue
            await self.publish_state(state)
            if confirmed(command, state):
                return state
            await self.publish("result", {"status": "waiting_for_vehicle", "command": command, "app_status": state["status"], "target": state["target"]})
            await asyncio.sleep(2)
        raise ConfirmationPending("Command sent; final vehicle state not confirmed yet. No command will be repeated automatically.")

    async def keep_awake(self, device):
        # Wake-only key, not a power toggle; preserves the user's display timeout.
        await self.adb._run_shell_adaptive(device, "input keyevent KEYCODE_WAKEUP")

    async def execute(self, command, payload):
        if not self.controls or not self.valid_command(command, payload):
            raise ValueError("Command not enabled")
        succeeded = False
        self.operation = {"actuation_sent": False}
        try:
            await self.publish("result", {"status": "running", "command": command, "requested": payload, "at": datetime.now(timezone.utc).isoformat()})
            from services.device_identity import get_device_identity_resolver
            device = get_device_identity_resolver().resolve_to_connection_id(self.serial)
            if not device or await self.adb.get_device_serial(device) != self.serial:
                raise ValueError("Configured Pixel is not connected")
            # The scheduler holds its per-device lock around entire sensor flows.
            keys = {device}
            for flow in self.flow_manager.get_all_flows():
                if flow.stable_device_id == self.serial:
                    keys.add(flow.device_id)
            async with asyncio.timeout(self.command_timeout):
                async with AsyncExitStack() as stack:
                    for key in sorted(keys):
                        lock = self.scheduler._device_locks.setdefault(key, asyncio.Lock())
                        try:
                            async with asyncio.timeout(self.device_lock_timeout):
                                await stack.enter_async_context(lock)
                        except TimeoutError as exc:
                            raise ValueError('Pixel durch anderen Ausleselauf belegt; kein Fahrzeugbefehl gesendet. Nach Abschluss erneut versuchen.') from exc
                    unlocked = await self.executor.auto_unlock_if_needed(device, wake_before=True, wake_timeout_ms=10000)
                    if not unlocked.get("success"):
                        raise ValueError(unlocked.get("error", "Pixel locked"))
                    elements, state = await self.navigate(device)
                    state = await self.apply(device, command, payload, elements, state)
                    await self.publish_state(state)
            succeeded = True
            await self.publish("result", {"status": "confirmed_in_app", "command": command, "requested": payload, **self.operation, "final_status": state["status"], "at": datetime.now(timezone.utc).isoformat()})
        except Exception as exc:
            LOG.warning("SEAT climate command %s: %s", command, exc)
            try:
                await self.publish("result", {"status": getattr(exc, 'result_status', 'unconfirmed' if isinstance(exc, ConfirmationPending) else 'error'), "command": command, **self.operation, "error": str(exc) or type(exc).__name__, "at": datetime.now(timezone.utc).isoformat()})
            except Exception:
                pass
        finally:
            await self.finish_command(succeeded)

    async def finish_command(self, succeeded):
        self.busy = False
        self.active_command = None
        pending = self.pending_start
        self.pending_start = None
        if pending is not None:
            if succeeded and time.monotonic() < pending:
                await self.submit("start", "EXECUTE")
            else:
                await self.publish("result", {"status": "cancelled", "command": "start", "error": "Temperature was not confirmed in time; no start command sent"})
