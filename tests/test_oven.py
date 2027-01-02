"""BORA X BO (oven) support: codecs, discovery and entities against a simulated oven.

Message layouts follow the pbandk descriptors of the BORA One Android app. The
advertisement matches a real X BO (name "BORA X BO", manufacturer data 0x0B56
"XBO" + FD number). Status bodies are built here; no recording exists yet.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import pytest

from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.bora_one.ble import oven, wire
from custom_components.bora_one.config_flow import async_pair_and_probe, is_bora, is_oven
from custom_components.bora_one.const import CONF_MODE, DOMAIN, MODE_BLUETOOTH
from custom_components.bora_one.coordinator import STREAM_FRESH_SECONDS
from custom_components.bora_one.mapper import map_oven
from custom_components.bora_one.models import Cooktop, Oven, OvenOperatingState, OvenProgram
from custom_components.bora_one.sensor import COOKTOP_SENSORS

from custom_components.bora_one.ble.transport import BOND_UUID

from .bora_peer import FakeBoraPeer
from .conftest import ADDRESS, FakeBluetooth

P = "bora_x_bo"
STATUS = oven.STATUS_SERVICE + "GetDeviceStatus"
FULL = oven.OVEN_STATUS_SERVICE + "GetFullOvenStatus"
IDENTIFY = oven.IDENTIFY_SERVICE + "GetSystemInformation"

ADVERTISEMENT = SimpleNamespace(
    address=ADDRESS,
    name="BORA X BO",
    service_uuids=[],
    manufacturer_data={0x0B56: b"XBO    2501HX00AC"},
)


def _float(number: int, value: float) -> bytes:
    return wire.varint(number << 3 | 5) + struct.pack("<f", value)


def information() -> bytes:
    bs_sys = (
        wire.string(2, "2439H40818")
        + wire.string(3, "2439H40819")
        + wire.string(4, "01.08.009.d63bc51")
        + wire.blob(7, wire.string(2, "de"))
    )
    return (
        wire.string(1, "2501HX00AC")
        + wire.string(2, "E123")
        + wire.blob(3, wire.uint(1, 1))  # bs_product = PRODUCT_XBO
        + wire.blob(4, bs_sys)
    )


def overview(
    *,
    program: int = 0,
    temperature: int = 35,
    target: int = 0,
    humidity: int = 0,
    target_humidity: int = 0,
    step_remaining: int = 0,
    program_remaining: int = 0,
    door_closed: bool = True,
    core: tuple[float, float] | None = None,
    name: str | None = None,
) -> bytes:
    if name is None:
        name = "Brot" if program else ""
    xbo = wire.uint(1, 120) + wire.string(5, name)
    if core is not None:
        xbo += wire.blob(4, wire.uint(1, 1) + _float(2, core[0]) + _float(3, core[1]))
    body = wire.uint(3, program) + wire.uint(5, target) + wire.uint(6, temperature)
    body += wire.uint(7, target_humidity) + wire.uint(8, humidity)
    body += wire.uint(9, step_remaining) + wire.blob(10, xbo) + wire.uint(12, program_remaining)
    if door_closed:
        body += wire.uint(13, 1)
    return body


def device_status(*, turned_on: bool = True, state: int = 1, **kwargs) -> bytes:
    body = wire.uint(1, int(turned_on)) + wire.uint(2, state)
    body += wire.blob(3, wire.uint(1, 42) + wire.uint(2, 5))
    body += wire.blob(4, wire.blob(1, overview(**kwargs)))
    return body


RUNNING = dict(
    state=2,
    program=1,
    temperature=98,
    target=100,
    humidity=95,
    target_humidity=100,
    step_remaining=600,
    program_remaining=1500,
    core=(65.0, 41.5),
)


@pytest.fixture
def entity_registry_enabled_by_default() -> Iterator[None]:
    """Enable entities that are disabled by default (the countdowns)."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        new_callable=PropertyMock,
        return_value=True,
    ):
        yield


def oven_peer(peer: FakeBoraPeer, **kwargs) -> FakeBoraPeer:
    peer.status = {IDENTIFY: information(), STATUS: device_status(**kwargs)}
    peer.zones = {}
    return peer


def test_codecs() -> None:
    """Identity, overview, core temperature and progress decode as expected."""
    info = oven.decode_information(information())
    assert info["product_name"] == "xbo"
    assert info["fd"] == "2501HX00AC"
    assert info["bundle_sw_version"] == "01.08.009.d63bc51"

    status = oven.decode_status(device_status(**RUNNING))
    assert status["turned_on"] is True
    assert status["operating_state"] == "running"
    assert status["operating_hours"] == 42
    view = status["overview"]
    assert view["program"] == "manual_cooking"
    assert view["current_temperature"] == 98
    assert view["door_open"] is False
    assert view["xbo"]["core_temperature"]["current"] == 41.5

    full = oven.decode_full_status(
        wire.uint(1, 7) + wire.uint(4, 30) + wire.blob(7, overview(**{"program": 2}))
    )
    assert full["program_progress"] == 30
    assert full["overview"]["program"] == "automatic_cooking"

    # proto3 drops the default (0 = OPEN): an absent door state is unknown
    assert oven.decode_overview(overview(door_closed=False))["door_open"] is None
    assert oven.decode_overview(overview() + wire.uint(13, 0))["door_open"] is True


def test_negative_placeholders_are_unknown() -> None:
    """During HotAir an X BO sends humidity -50 ... -1, seen as 2**64 - 50 before."""
    for value in (-50, -1):
        negative = value + 2**64
        view = overview(program=2, humidity=negative, target_humidity=negative)
        assert oven.decode_overview(view)["current_humidity"] == value
        body = wire.uint(1, 1) + wire.uint(2, 2) + wire.blob(4, wire.blob(1, view))
        state = {
            "oven": oven.decode_status(body),
            "full": oven.decode_full_status(wire.uint(4, negative)),
            "egg_timer": oven.decode_egg_timer(wire.uint(1, negative)),
        }
        model = map_oven("id", "x", {}, state).oven
        assert model.is_running
        assert model.current_humidity is None
        assert model.target_humidity is None
        assert model.program_progress is None
        assert model.egg_timer_remaining is None


def test_cleaning_without_progress() -> None:
    """Messages of an X BO (01.08.009) half-way through an intensive cleaning."""
    status = oven.decode_status(
        bytes.fromhex(
            "080110021a0608fb0210f201223e0a3c18043040523608ceae08180122191d00008042"
            "25666680422d9a998042359a9980423d00c080422a134d41494e54454e414e43455f50"
            "524f4752414d"
        )
    )
    full = oven.decode_full_status(
        bytes.fromhex(
            "08ffffffffffffffffff0110feffffffffffffffff013a3c18043040523608ceae0818"
            "0122191d0000804225666680422d9a998042359a9980423d9a9980422a134d41494e54"
            "454e414e43455f50524f4752414d"
        )
    )
    model = map_oven("id", "x", {}, {"oven": status, "full": full}).oven
    assert model.is_running
    assert model.program is OvenProgram.CLEANING
    assert model.current_temperature == 64
    assert model.program_progress is None


def test_mapping() -> None:
    """The oven model takes temperatures, times and states from the status."""
    state = {"oven": oven.decode_status(device_status(**RUNNING)), "full": {"program_progress": 25}}
    model = map_oven("id", "BORA X BO", oven.decode_information(information()), state)
    assert model.model == "X BO"
    assert model.is_cooking
    assert model.oven.operating_state is OvenOperatingState.RUNNING
    assert model.oven.program is OvenProgram.MANUAL_COOKING
    assert model.oven.target_temperature == 100
    assert model.oven.core_temperature == 41.5
    assert model.oven.target_core_temperature == 65.0
    assert model.oven.program_remaining == 1500
    assert model.oven.program_progress == 25

    idle = map_oven("id", "x", {}, {"oven": oven.decode_status(device_status(turned_on=False))})
    assert not idle.is_cooking
    assert idle.switched_off
    assert idle.oven.target_temperature is None
    assert idle.oven.program_progress is None


def test_discovery() -> None:
    """The X BO advertises no BORA service UUID; name and manufacturer data match."""
    assert is_oven(ADVERTISEMENT)
    assert is_bora(ADVERTISEMENT)
    by_data = SimpleNamespace(name=None, service_uuids=[], manufacturer_data={0x0B56: b"XBO"})
    assert is_oven(by_data) and is_bora(by_data)
    cooktop = SimpleNamespace(name="X PURE", service_uuids=[], manufacturer_data={})
    assert is_bora(cooktop) and not is_oven(cooktop)


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        title="BORA X BO",
        data={
            CONF_MODE: MODE_BLUETOOTH,
            CONF_ADDRESS: ADDRESS,
            "kind": "oven",
            "zones": [],
            "extractor": False,
            "model": "X BO",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _state(hass: HomeAssistant, entity_id: str) -> str:
    return hass.states.get(entity_id).state


async def test_oven_entities(
    hass: HomeAssistant,
    bluetooth: FakeBluetooth,
    peer: FakeBoraPeer,
    entity_registry_enabled_by_default: None,
) -> None:
    """A running X BO shows temperatures and programme; only reads are sent."""
    oven_peer(peer, **RUNNING)
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED

    assert _state(hass, f"sensor.{P}_status") == "cooking"
    assert _state(hass, f"sensor.{P}_programme") == "manual_cooking"
    assert _state(hass, f"sensor.{P}_cooking_chamber_temperature") == "98"
    assert _state(hass, f"sensor.{P}_target_temperature") == "100"
    assert _state(hass, f"sensor.{P}_cooking_chamber_humidity") == "95"
    assert _state(hass, f"sensor.{P}_core_temperature") == "41.5"
    assert _state(hass, f"sensor.{P}_programme_name") == "Brot"
    assert _state(hass, f"binary_sensor.{P}_door") == "off"
    assert _state(hass, f"binary_sensor.{P}_cooking") == "on"
    assert _state(hass, f"binary_sensor.{P}_bluetooth_connection") == "on"
    assert hass.states.get(f"sensor.{P}_programme_end").state not in ("unknown", "unavailable")

    # No cooktop-only entities on an oven.
    registry = er.async_get(hass)
    ids = {e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert f"sensor.{P}_active_zones" not in ids
    assert f"binary_sensor.{P}_residual_heat" not in ids
    assert not any("extractor" in entity_id for entity_id in ids)

    # Oven paths only; the programme progress read is optional (here: UNIMPLEMENTED).
    assert set(peer.requests) <= {IDENTIFY, STATUS, FULL, oven.STREAM_PATH, oven.EGG_TIMER_STREAM}

    # A status stream update is applied.
    peer.push(oven.STREAM_PATH, device_status(turned_on=True, state=1, door_closed=False))
    await hass.async_block_till_done()
    assert _state(hass, f"sensor.{P}_status") == "standby"
    assert _state(hass, f"binary_sensor.{P}_door") == "unknown"
    # Readings that do not apply stay unknown, so no zeros reach the statistics.
    assert _state(hass, f"sensor.{P}_target_temperature") == "unknown"
    assert _state(hass, f"sensor.{P}_target_core_temperature") == "unknown"
    assert _state(hass, f"sensor.{P}_programme_end") == "unknown"
    # Text and countdown sensors show a placeholder while the oven is online.
    assert _state(hass, f"sensor.{P}_programme_name") == "—"
    assert _state(hass, f"sensor.{P}_programme_remaining") == "--:--"


def test_offline_text_sensors_are_unknown() -> None:
    """Offline, the text and countdown sensors are unknown, not a placeholder."""
    keys = {"oven_program_name", "oven_cooking_step", "step_remaining", "program_remaining"}
    online = Cooktop(appliance_id="x", name="X BO", online=True, oven=Oven())
    offline = Cooktop(appliance_id="x", name="X BO", online=False, oven=Oven())
    for description in COOKTOP_SENSORS:
        if description.key in keys:
            assert description.value_fn(online) in ("—", "--:--")
            assert description.value_fn(offline) is None


def test_countdowns_disabled_by_default() -> None:
    """The mm:ss countdowns change every second, so they are opt-in."""
    by_key = {d.key: d for d in COOKTOP_SENSORS}
    for key in ("step_remaining", "program_remaining", "egg_timer_remaining"):
        assert by_key[key].entity_registry_enabled_default is False
    for key in ("step_end", "program_end", "egg_timer_end"):
        assert by_key[key].device_class is SensorDeviceClass.TIMESTAMP


async def test_stop_program_button(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """The stop button sends StopCurrentDeviceFunction with an empty request."""
    oven_peer(peer, **RUNNING)
    stop_path = oven.CONTROL_SERVICE + "StopCurrentDeviceFunction"
    peer.status[stop_path] = b""
    await _setup(hass)
    button = f"button.{P}_stop_programme"
    assert _state(hass, button) == "unknown"

    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert stop_path in peer.requests


async def test_egg_timer(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """An egg timer set on the oven shows as an end time."""
    oven_peer(peer, **RUNNING)
    peer.extra_streams.add(oven.EGG_TIMER_STREAM)
    await _setup(hass)
    sensor = f"sensor.{P}_egg_timer_end"
    assert _state(hass, sensor) == "unknown"

    peer.push(oven.EGG_TIMER_STREAM, wire.uint(1, 300))
    await hass.async_block_till_done()
    end = dt_util.parse_datetime(_state(hass, sensor))
    assert end is not None
    assert 295 <= (end - dt_util.utcnow()).total_seconds() <= 305

    peer.push(oven.EGG_TIMER_STREAM, b"")
    await hass.async_block_till_done()
    assert _state(hass, sensor) == "unknown"


async def test_countdown_and_stop_before_end(
    hass: HomeAssistant,
    bluetooth: FakeBluetooth,
    peer: FakeBoraPeer,
    entity_registry_enabled_by_default: None,
) -> None:
    """Remaining times show as mm:ss; the switch stops the programme just before its end."""
    oven_peer(peer, **RUNNING)
    stop_path = oven.CONTROL_SERVICE + "StopCurrentDeviceFunction"
    peer.status[stop_path] = b""
    await _setup(hass)
    assert _state(hass, f"sensor.{P}_cooking_step_remaining") == "10:00"
    assert _state(hass, f"sensor.{P}_programme_remaining") == "25:00"

    # Switch off: nothing is stopped at the end.
    peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, "program_remaining": 1}))
    await hass.async_block_till_done()
    assert _state(hass, f"sensor.{P}_programme_remaining") == "00:01"
    assert stop_path not in peer.requests

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": f"switch.{P}_stop_before_end_signal"}, blocking=True
    )
    peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, "program_remaining": 3}))
    await hass.async_block_till_done()
    assert stop_path not in peer.requests
    peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, "program_remaining": 2}))
    await hass.async_block_till_done()
    assert peer.requests.count(stop_path) == 1
    # Only once per programme.
    peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, "program_remaining": 1}))
    await hass.async_block_till_done()
    assert peer.requests.count(stop_path) == 1


async def test_stop_before_end_step_time(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """Without a programme time, only manual cooking ends early, at the end of its step."""
    stop_path = oven.CONTROL_SERVICE + "StopCurrentDeviceFunction"
    oven_peer(peer, **{**RUNNING, "program_remaining": 0})
    peer.status[stop_path] = b""
    await _setup(hass)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": f"switch.{P}_stop_before_end_signal"}, blocking=True
    )

    # Automatic programme: the end of the first step is not the end of the programme.
    automatic = {**RUNNING, "program": 2, "program_remaining": 0}
    peer.push(oven.STREAM_PATH, device_status(**{**automatic, "step_remaining": 2}))
    await hass.async_block_till_done()
    peer.push(oven.STREAM_PATH, device_status(**{**automatic, "step_remaining": 1}))
    await hass.async_block_till_done()
    assert stop_path not in peer.requests
    # The next step starts: still running, not stopped.
    peer.push(oven.STREAM_PATH, device_status(**{**automatic, "step_remaining": 900}))
    await hass.async_block_till_done()
    assert _state(hass, f"sensor.{P}_programme_result") == "running"

    # Manual cooking: the step is the whole programme.
    peer.push(oven.STREAM_PATH, device_status(state=1))
    await hass.async_block_till_done()
    manual = {**RUNNING, "program": 1, "program_remaining": 0}
    peer.push(oven.STREAM_PATH, device_status(**{**manual, "step_remaining": 2}))
    await hass.async_block_till_done()
    assert peer.requests.count(stop_path) == 1


async def test_no_refresh_while_stop_before_end_is_due(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """The periodic refresh must not hold the connection when the stop is due."""
    oven_peer(peer, **RUNNING)
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": f"switch.{P}_stop_before_end_signal"}, blocking=True
    )

    def status_reads() -> int:
        return peer.requests.count(oven.get_status()[0])

    # Far from the end: the refresh reads the statuses as usual.
    peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, "program_remaining": 300}))
    await hass.async_block_till_done()
    before = status_reads()
    await coordinator.async_refresh()
    assert status_reads() > before

    # Shortly before the end: the refresh is skipped, the stream keeps the values.
    peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, "program_remaining": 15}))
    await hass.async_block_till_done()
    before = status_reads()
    await coordinator.async_refresh()
    assert status_reads() == before
    assert _state(hass, f"binary_sensor.{P}_bluetooth_connection") == "on"

    # The stream went silent: refresh again, or the oven would seem to cook forever.
    coordinator._last_push -= STREAM_FRESH_SECONDS + 1
    peer.status[STATUS] = device_status(state=1)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert status_reads() > before
    assert _state(hass, f"sensor.{P}_status") == "standby"


async def test_programme_result(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """Programme result and event tell a finished programme from a cancelled one."""
    oven_peer(peer, **RUNNING)
    await _setup(hass)
    result = f"sensor.{P}_programme_result"
    assert _state(hass, result) == "running"
    fired = []
    hass.bus.async_listen("bora_one_event", callback(lambda e: fired.append(e.data)))
    idle = {"state": 1}

    # Cancelled with ten minutes left.
    peer.push(oven.STREAM_PATH, device_status(**idle))
    await hass.async_block_till_done()
    assert _state(hass, result) == "stopped"
    assert {"type": "programme_finished", "reason": "stopped"}.items() <= fired[-1].items()

    # Runs to its end.
    peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, "program_remaining": 1}))
    await hass.async_block_till_done()
    peer.push(oven.STREAM_PATH, device_status(**idle))
    await hass.async_block_till_done()
    assert fired[-1]["reason"] == "finished"
    assert _state(hass, result) == "finished"
    # Stays until the next programme starts.
    peer.push(oven.STREAM_PATH, device_status(**RUNNING))
    await hass.async_block_till_done()
    assert _state(hass, result) == "running"


async def test_programme_result_of_cleaning_is_unknown(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """Without any time sent, a cleaning that ended may have finished or been stopped."""
    cleaning = {"state": 2, "program": 4, "name": "MAINTENANCE_PROGRAM"}
    oven_peer(peer, **cleaning)
    await _setup(hass)
    result = f"sensor.{P}_programme_result"
    assert _state(hass, result) == "running"
    fired = []
    hass.bus.async_listen("bora_one_event", callback(lambda e: fired.append(e.data)))

    peer.push(oven.STREAM_PATH, device_status(state=1))
    await hass.async_block_till_done()
    assert _state(hass, result) == "unknown"
    assert {"type": "programme_finished", "reason": "unknown"}.items() <= fired[-1].items()

    # The next programme is judged by its own time again.
    peer.push(oven.STREAM_PATH, device_status(**RUNNING))
    await hass.async_block_till_done()
    assert _state(hass, result) == "running"
    peer.push(oven.STREAM_PATH, device_status(state=1))
    await hass.async_block_till_done()
    assert _state(hass, result) == "stopped"


# The end of a dry reheating on an X BO (01.08.009): 3 s, 2 s, no time left.
REHEATING_END = [
    bytes.fromhex(
        "080110021a0508fe02100922600a5e1803220a436f6d6269537465616d286e307238ecffffffff"
        "ffffffff0140ecffffffffffffffff014803523208ceae08180122191d0000ea42253373eb422d"
        "33b3eb42356766ec423dcc8cea422a0f5350454349414c5f50524f4752414d"
    ),
    bytes.fromhex(
        "080110021a0508fe02100922600a5e1803220a436f6d6269537465616d286e307238ecffffffff"
        "ffffffff0140ecffffffffffffffff014802523208ceae08180122191d0000ea42259a19eb422d"
        "6766eb42356726ec423d0040ea422a0f5350454349414c5f50524f4752414d"
    ),
    bytes.fromhex(
        "080110021a0508fe021009225e0a5c1803220a436f6d6269537465616d286e307238ecffffffff"
        "ffffffff0140ecffffffffffffffff01523208ceae08180122191d0000e84225cdccea422d9a19"
        "eb42359ad9eb423d34f3e9422a0f5350454349414c5f50524f4752414d"
    ),
]


async def test_programme_result_of_special_programme(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """A special programme only sends its step time; it is judged by it, never stopped early."""
    reheating = {"state": 2, "program": 3, "name": "SPECIAL_PROGRAM"}
    oven_peer(peer, **reheating, step_remaining=600)
    stop_path = oven.CONTROL_SERVICE + "StopCurrentDeviceFunction"
    peer.status[stop_path] = b""
    await _setup(hass)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": f"switch.{P}_stop_before_end_signal"}, blocking=True
    )
    result = f"sensor.{P}_programme_result"

    for message in REHEATING_END:
        peer.push(oven.STREAM_PATH, message)
        await hass.async_block_till_done()
    assert _state(hass, result) == "running"
    assert stop_path not in peer.requests
    peer.push(oven.STREAM_PATH, device_status(state=1))
    await hass.async_block_till_done()
    assert _state(hass, result) == "finished"

    # Cancelled with five minutes left.
    peer.push(oven.STREAM_PATH, device_status(**reheating, step_remaining=300))
    await hass.async_block_till_done()
    peer.push(oven.STREAM_PATH, device_status(state=1))
    await hass.async_block_till_done()
    assert _state(hass, result) == "stopped"


async def test_programme_result_after_countdown_ran_out(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """An oven that still reports running with no time left has finished."""
    oven_peer(peer, **RUNNING)
    await _setup(hass)
    result = f"sensor.{P}_programme_result"

    # The countdown reaches 0 while the oven rings, then the screen is touched.
    for remaining in (2, 1, 0, 0):
        left = {"step_remaining": remaining, "program_remaining": remaining}
        peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, **left}))
        await hass.async_block_till_done()
    assert _state(hass, result) == "running"
    peer.push(oven.STREAM_PATH, device_status(state=1))
    await hass.async_block_till_done()
    assert _state(hass, result) == "finished"

    # A time that disappears early was removed: ending that programme is a stop.
    for remaining in (600, 0):
        left = {"step_remaining": remaining, "program_remaining": remaining}
        peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, **left}))
        await hass.async_block_till_done()
    peer.push(oven.STREAM_PATH, device_status(state=1))
    await hass.async_block_till_done()
    assert _state(hass, result) == "stopped"


async def test_shutdown_phase_is_not_cooking(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """Switched off by hand, the oven reports running for minutes without a programme."""
    oven_peer(peer, **RUNNING)
    await _setup(hass)
    fired = []
    hass.bus.async_listen("bora_one_event", callback(lambda e: fired.append(e.data["type"])))
    left = {"step_remaining": 1, "program_remaining": 1}
    peer.push(oven.STREAM_PATH, device_status(**{**RUNNING, **left}))
    await hass.async_block_till_done()
    peer.push(oven.STREAM_PATH, device_status(state=1))
    await hass.async_block_till_done()
    assert fired == ["cooking_finished", "programme_finished"]

    for program in (0, 3):
        shutdown = {"program": program, "name": "SHUTDOWN_PROGRAM", "step_remaining": 943}
        peer.push(oven.STREAM_PATH, device_status(state=2, **shutdown))
        await hass.async_block_till_done()
        assert _state(hass, f"sensor.{P}_status") == "standby"
        assert _state(hass, f"binary_sensor.{P}_cooking") == "off"
        assert _state(hass, f"sensor.{P}_programme_name") == "Shutdown program"
        assert _state(hass, f"sensor.{P}_programme_result") == "finished"
    assert fired == ["cooking_finished", "programme_finished"]

    # A real programme afterwards counts again.
    peer.push(oven.STREAM_PATH, device_status(**RUNNING))
    await hass.async_block_till_done()
    assert _state(hass, f"sensor.{P}_status") == "cooking"
    assert _state(hass, f"sensor.{P}_programme_result") == "running"


async def test_oven_switched_off(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer
) -> None:
    """A connected but switched-off oven reports Off."""
    oven_peer(peer, turned_on=False)
    await _setup(hass)
    assert _state(hass, f"sensor.{P}_status") == "off"
    assert _state(hass, f"binary_sensor.{P}_cooking") == "off"


async def test_probe_detects_oven(
    hass: HomeAssistant, bluetooth: FakeBluetooth, peer: FakeBoraPeer, monkeypatch
) -> None:
    """Pairing an X BO stores it as an oven without zones or extractor."""
    oven_peer(peer)
    monkeypatch.setattr(
        "homeassistant.components.bluetooth.async_last_service_info",
        lambda hass, address, connectable=True: ADVERTISEMENT,
    )
    details = await async_pair_and_probe(hass, ADDRESS)
    assert details == {"kind": "oven", "zones": [], "extractor": False, "model": "X BO"}
    assert peer.requests == [IDENTIFY]


class ESPHomeClient:
    """Stands in for the ESPHome backend type of a Home Assistant client."""


class StaleCachePeer(FakeBoraPeer):
    """A proxy whose cached GATT table is stale until the cache is cleared."""

    def __init__(self) -> None:
        super().__init__()
        self._backend = ESPHomeClient()
        self.stale = True
        self.cleared = 0

    async def start_notify(self, uuid, callback) -> None:
        if self.stale:
            raise RuntimeError("Bluetooth GATT Error handle=21 error=1 description=Invalid handle")
        await super().start_notify(uuid, callback)

    async def clear_cache(self) -> bool:
        self.cleared += 1
        self.stale = False
        return True


async def test_stale_proxy_gatt_cache_is_cleared() -> None:
    """'Invalid handle' from an ESPHome proxy clears its GATT cache and reconnects."""
    peer = StaleCachePeer()
    oven_peer(peer)
    connection = peer.connection()
    await connection.connect()
    assert peer.cleared >= 1  # once for the stale table, again on every disconnect
    assert connection.connected
    assert oven.decode_information(await connection.rpc(*oven.get_information()))["fd"]
    await connection.disconnect()


class UnencryptedProxyPeer(FakeBoraPeer):
    """An ESPHome proxy link: bonded, but not encrypted until pair() is called."""

    def __init__(self) -> None:
        super().__init__()
        self._backend = ESPHomeClient()
        self.pair_calls = 0

    async def read_gatt_char(self, uuid: str) -> bytearray:
        if uuid == BOND_UUID:
            return bytearray([1])  # the X BO reports the bond before encryption
        return bytearray()

    async def start_notify(self, uuid, callback) -> None:
        encrypted = self.encrypted
        await super().start_notify(uuid, callback)
        self.encrypted = encrypted  # an ESPHome proxy does not encrypt on its own

    async def pair(self) -> None:
        self.pair_calls += 1
        self.encrypted = True

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool) -> None:
        if not self.encrypted:
            raise RuntimeError("Bluetooth GATT Error error=15 description=Insufficient encryption")
        await super().write_gatt_char(uuid, data, response)


async def test_esphome_link_is_encrypted() -> None:
    """Through an ESPHome proxy, a bonded link is encrypted before the first request."""
    peer = UnencryptedProxyPeer()
    oven_peer(peer)
    connection = peer.connection()
    await connection.connect()
    assert peer.pair_calls == 1
    assert oven.decode_information(await connection.rpc(*oven.get_information()))["fd"]
    await connection.disconnect()
