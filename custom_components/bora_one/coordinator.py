"""Coordinator for BORA One: Bluetooth push updates, periodic reads and events."""

from __future__ import annotations

import asyncio
import logging
import time

from bleak.exc import BleakError

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .adapter import create_connection
from .ble.transport import BoraError, PairingRequired
from .ble.wire import ProtocolError
from .const import (
    CONF_MODE,
    CONNECT_TIMEOUT,
    DATA_PAIRING,
    DEMO_UPDATE_INTERVAL,
    DOMAIN,
    EVENT_BORA_ONE,
    MODE_DEMO,
    UPDATE_INTERVAL,
)
from .demo import DEMO_POSITIONS, demo_snapshot
from .device import BoraBleDevice, BoraOvenDevice, create_device
from .mapper import map_cooktop, map_oven, offline_cooktop
from .models import (
    AssistProgram,
    Cooktop,
    ExtractorMode,
    Oven,
    OvenProgram,
    ZonePosition,
    ZoneState,
)

# Seconds before the end at which "stop before end signal" stops the programme.
END_STOP_SECONDS = 2
# A programme that ends with at most this much time left ran to its end.
FINISHED_WITHIN_SECONDS = 5
# While a stop before the end signal is due within this time, the periodic
# refresh is skipped: it holds the connection for several seconds, and a stop
# command queued behind it can arrive after the programme has already ended.
# The status stream keeps the values current meanwhile, so this only applies
# while the stream delivered an update within the last STREAM_FRESH_SECONDS.
END_STOP_REFRESH_PAUSE_SECONDS = 20
STREAM_FRESH_SECONDS = 5


def programme_remaining(oven: Oven) -> int | None:
    """Seconds until the whole programme ends, None when not known.

    Only manual cooking has a single step, so only there the step time is the
    programme time. An automatic programme without a programme time is never
    ended early: stopping at the end of its first step would cut it short.
    """
    if oven.program_remaining is not None:
        return oven.program_remaining
    if oven.program is OvenProgram.MANUAL_COOKING:
        return oven.step_remaining
    return None


def _result_remaining(oven: Oven) -> int | None:
    """Seconds left, used to judge how a programme ended once it is over.

    A special programme (reheating on an X BO) only sends its step time. It is
    not known whether all of them have a single step, so that time is good
    enough to judge the end afterwards, but not to stop the programme early.
    """
    remaining = programme_remaining(oven)
    if remaining is None and oven.program is OvenProgram.SPECIAL_PROGRAM:
        return oven.step_remaining
    return remaining


_LOGGER = logging.getLogger(__name__)

CONF_ZONES = "zones"
CONF_EXTRACTOR = "extractor"
CONF_MODEL = "model"
CONF_KIND = "kind"
KIND_COOKTOP = "cooktop"
KIND_OVEN = "oven"

type BoraOneConfigEntry = ConfigEntry[BoraOneCoordinator]

CONNECTION_ERRORS = (BoraError, BleakError, ProtocolError, TimeoutError)

# A single failed bond check is not proof the cooktop forgot us: BlueZ may
# encrypt the link late or the phone may interfere. Ask to pair again only
# after repeated failures spread over some time.
PAIRING_FAILURES = 3
PAIRING_GRACE = 300.0

# While cooking, an X Pure was seen to drop the link every minute or two and
# accept a new connection right away. Keep the last state for this long and
# reconnect instead of flipping to offline. A cooktop that is switched off
# first reports its zones unavailable (switched_off), so no grace is needed
# then, unless the extractor still runs (after-run): the link drops about
# every nine minutes then too. Advertising is not checked: the cooktop does not advertise while
# connected, so after a long connection Home Assistant no longer lists it.
# The grace counts from the last sign of life: a successful read or a fresh
# advertisement (a switched-off cooktop stops advertising). Reconnects that
# keep failing while the cooktop still advertises keep the last state.
OFFLINE_GRACE = 120.0

# A switched-off X Pure was seen to stay listed in Home Assistant for hours
# (a stale advertisement) while every connection attempt timed out, each one
# tying up the Bluetooth adapter for about 40 seconds. After repeated failures
# try less often; a fresh advertisement (cooktop switched on) retries at once.
# No back-off within the grace: while cooking, reconnects must not wait. An
# attempt that reached the cooktop (it answered, then failed later, e.g. GATT
# error 14) or an advertisement received after the last failure also means it
# is on: Home Assistant does not report repeated identical advertisements, so
# the callback alone was seen to miss a switch-on for 20 minutes.
CONNECT_BACKOFF = (0.0, 60.0, 120.0, 300.0)


class BoraOneCoordinator(DataUpdateCoordinator[Cooktop]):
    """Keeps the cooktop state; offline is a normal state, not an error."""

    config_entry: BoraOneConfigEntry

    def __init__(self, hass: HomeAssistant, entry: BoraOneConfigEntry) -> None:
        """Initialize the coordinator."""
        self.demo = entry.data[CONF_MODE] == MODE_DEMO
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=DEMO_UPDATE_INTERVAL if self.demo else UPDATE_INTERVAL,
        )
        self.connection_enabled = True
        self.kind: str = entry.data.get(CONF_KIND, KIND_COOKTOP)
        if self.demo:
            self.positions: tuple[ZonePosition, ...] = DEMO_POSITIONS
            self.has_extractor = True
        else:
            self.positions = tuple(ZonePosition(p) for p in entry.data.get(CONF_ZONES, []))
            self.has_extractor = entry.data.get(CONF_EXTRACTOR, True)
        self._identity = Cooktop(
            appliance_id=entry.unique_id or entry.entry_id,
            name=entry.title,
            model=entry.data.get(CONF_MODEL),
        )
        self._demo_start = time.monotonic()
        self._closed = False
        self.programme_result = "idle"
        """idle, finished, stopped or unknown: how the last oven programme ended."""
        self.stop_before_end_signal = False
        """Stop an oven programme just before it ends, so the end signal does not ring."""
        self._end_stop_sent = False
        self._last_push = float("-inf")
        self._last_remaining: int | None = None
        """Last known seconds to the end of the running oven programme."""
        self._pairing_lost = False
        self._pairing_failures = 0
        self._first_pairing_failure = 0.0
        self._last_alive: float | None = None
        self._connect_failures = 0
        self._next_connect = 0.0
        self._failed_at = 0.0
        self._advertised = False
        self.address: str | None = entry.data.get(CONF_ADDRESS)
        self.device: BoraBleDevice | None = None
        if not self.demo:
            self.device = create_device(
                self.kind,
                create_connection(hass, self.address, disconnected=self._on_disconnect),
                updated=self._on_push,
            )

    # Data sources

    def _offline(self) -> Cooktop:
        return offline_cooktop(
            self._identity, self.positions, self.has_extractor, self.is_oven
        )

    @property
    def is_oven(self) -> bool:
        """Return True for an oven (X BO) entry."""
        return self.kind == KIND_OVEN

    def _advertising(self) -> bool:
        return (
            bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
            is not None
        )

    def _last_advertisement(self) -> float:
        """Return when Home Assistant last received an advertisement (0 if never)."""
        info = bluetooth.async_last_service_info(self.hass, self.address, connectable=True)
        return info.time if info is not None else 0.0

    def _extractor_running(self) -> bool:
        extractor = self.data.extractor if self.data is not None else None
        return extractor is not None and extractor.mode is not ExtractorMode.OFF

    def _within_grace(self) -> bool:
        """Return True if a short drop should keep the last known state."""
        if (
            self.data is None
            or not self.data.online
            or (self.data.switched_off and not self._extractor_running())
            or self._last_alive is None
        ):
            return False
        if time.monotonic() - self._last_alive < OFFLINE_GRACE:
            return True
        self._last_alive = max(self._last_alive, self._last_advertisement())
        return time.monotonic() - self._last_alive < OFFLINE_GRACE

    def _offline_or_last(self) -> Cooktop:
        if self._within_grace():
            assert self.data is not None
            return self.data
        self._last_alive = None
        return self._offline()

    def _current(self) -> Cooktop:
        assert self.device is not None
        self._last_alive = time.monotonic()
        if self.is_oven:
            cooktop = map_oven(
                self._identity.appliance_id,
                self._identity.name,
                self.device.information,
                self.device.state,
            )
        else:
            cooktop = map_cooktop(
                self._identity.appliance_id,
                self._identity.name,
                self.device.information,
                self.device.descriptor,
                self.device.state,
            )
        for attr in ("model", "serial_number", "software_version", "hardware_version"):
            if value := getattr(cooktop, attr):
                setattr(self._identity, attr, value)
            else:
                setattr(cooktop, attr, getattr(self._identity, attr))
        return cooktop

    async def _async_update_data(self) -> Cooktop:
        if self.demo:
            new = demo_snapshot(time.monotonic() - self._demo_start)
        else:
            new = await self._async_update_ble()
        self._fire_events(new)
        return new

    async def _async_update_ble(self) -> Cooktop:
        assert self.device is not None and self.address is not None
        pairing = self.hass.data.get(DOMAIN, {}).get(DATA_PAIRING, set())
        if (
            self._closed
            or not self.connection_enabled
            or self._pairing_lost
            or self.address in pairing
        ):
            # Pairing flow running or pairing lost: leave the cooktop alone.
            if self.device.connected:
                await self.device.disconnect()
            return self._offline()

        if self.device.connected and self._end_stop_due():
            return self._current()

        if self.device.connected:
            try:
                await self.device.refresh()
            except CONNECTION_ERRORS as err:
                _LOGGER.info("Reading BORA status failed, reconnecting: %r", err)
                await self.device.disconnect()
            except Exception:
                # Never turn every entity unavailable over an unexpected
                # error; log it so it can be fixed, and reconnect.
                _LOGGER.warning("Unexpected error reading BORA status", exc_info=True)
                await self.device.disconnect()
            else:
                return self._current()

        # Only try to connect while the cooktop is advertising (switched on).
        if not self._advertising():
            return self._offline_or_last()
        if (
            not self._advertised
            and not self._within_grace()
            and time.monotonic() < self._next_connect
            and self._last_advertisement() <= self._failed_at
        ):
            return self._offline_or_last()
        self._advertised = False
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await self.device.connect()
        except PairingRequired as err:
            await self.device.disconnect()
            now = time.monotonic()
            if self._pairing_failures == 0:
                self._first_pairing_failure = now
            self._pairing_failures += 1
            if (
                self._pairing_failures < PAIRING_FAILURES
                or now - self._first_pairing_failure < PAIRING_GRACE
            ):
                _LOGGER.warning(
                    "BORA did not confirm the pairing (%d time(s)), retrying later: %r",
                    self._pairing_failures,
                    err,
                )
                return self._offline_or_last()
            self._pairing_lost = True
            raise ConfigEntryAuthFailed("Pair Home Assistant with the cooktop again") from err
        except CONNECTION_ERRORS as err:
            _LOGGER.log(
                logging.DEBUG if self._connect_failures else logging.INFO,
                "Could not connect to BORA: %r",
                err,
            )
            await self.device.disconnect()
            self._back_off()
            return self._offline_or_last()
        except Exception:
            _LOGGER.warning("Unexpected error connecting to BORA", exc_info=True)
            await self.device.disconnect()
            self._back_off()
            return self._offline_or_last()
        self._pairing_failures = 0
        self._connect_failures = 0
        self._next_connect = 0.0
        cooktop = self._current()
        _LOGGER.info(
            "Connected to BORA %s: %d active zone(s), extractor %s",
            cooktop.model or "",
            cooktop.active_zone_count,
            cooktop.extractor.mode.value if cooktop.extractor else "n/a",
        )
        self._update_device_registry(cooktop)
        return cooktop

    def _back_off(self) -> None:
        """Delay the next connection attempt after a failed one."""
        assert self.device is not None
        self._failed_at = time.monotonic()
        if self._within_grace() or self.device.connection.linked:
            self._connect_failures = 0
            self._next_connect = 0.0
            return
        delay = CONNECT_BACKOFF[min(self._connect_failures, len(CONNECT_BACKOFF) - 1)]
        self._connect_failures += 1
        self._next_connect = time.monotonic() + delay

    @callback
    def _on_push(self) -> None:
        """A status stream delivered an update."""
        if self._closed or self.device is None or not self.device.connected:
            return
        self._last_push = time.monotonic()
        new = self._current()
        _LOGGER.debug(
            "BORA update: %s",
            {p.value: (z.state.value, z.power_level) for p, z in new.zones.items()},
        )
        self._fire_events(new)
        self._maybe_stop_before_end(new)
        # Not async_set_updated_data(): that reschedules the periodic refresh,
        # and with pushes every second the refresh (pause, locks, oven
        # programme progress) would never run.
        self.data = new
        self.last_update_success = True
        self.async_update_listeners()

    @callback
    def _on_disconnect(self) -> None:
        """The connection dropped (normally: cooktop switched off) or failed."""
        if self._closed or self.device is None:
            return
        self.device.connection_lost()
        if self.device.connecting:
            # Connection setup handles this and may already be reconnecting.
            return
        connection = self.device.connection
        keep = self._within_grace()
        _LOGGER.info(
            "BORA connection ended%s (protocol error: %s, last RPC error: %s)",
            ", keeping the last state and reconnecting" if keep else "",
            connection.last_protocol_error,
            connection.last_rpc_error,
        )
        # A failed stream leaves the Bluetooth link open; close it so the
        # cooktop is free and we can reconnect.
        self.config_entry.async_create_task(
            self.hass, self._reconnect(keep), "bora_one_disconnect"
        )
        if keep:
            return
        self._last_alive = None
        new = self._offline()
        self._fire_events(new)
        self.async_set_updated_data(new)

    async def _reconnect(self, now: bool) -> None:
        assert self.device is not None
        if not self.device.connecting:
            await self.device.disconnect()
        if now and not self._closed:
            await self.async_request_refresh()

    @callback
    def async_on_advertisement(self) -> None:
        """The cooktop is advertising; connect right away if we are not connected."""
        self._advertised = True
        if self._last_alive is not None:
            self._last_alive = time.monotonic()
        if (
            not self._closed
            and self.connection_enabled
            and self.device is not None
            and not self.device.connected
            and not self.device.connecting
            and self.data is not None
        ):
            self.config_entry.async_create_task(
                self.hass, self.async_request_refresh(), "bora_one_connect"
            )

    def _programme_end_reason(self, oven: Oven) -> str:
        """Tell a programme that ran to its end from one that was cancelled."""
        if self._end_stop_sent:
            return "finished"
        remaining = _result_remaining(oven)
        if remaining is None:
            remaining = self._last_remaining
        if remaining is not None and remaining <= FINISHED_WITHIN_SECONDS:
            return "finished"
        if (
            remaining is None
            and oven.target_core_temperature
            and oven.core_temperature is not None
            and oven.core_temperature >= oven.target_core_temperature - 1
        ):
            return "finished"
        if remaining is None and oven.program is OvenProgram.CLEANING:
            # An X BO sends no time while cleaning or drying, so a cleaning
            # that ran to its end looks the same as a cancelled one.
            return "unknown"
        return "stopped"

    def _track_programme(self, oven: Oven | None) -> None:
        """Remember a countdown that ran out while the oven still reports running.

        0 seconds left is decoded as no time at all. A time that disappears
        with more than a few seconds left was removed, so it is forgotten.
        """
        if oven is None or not oven.is_running:
            self._last_remaining = None
            self._end_stop_sent = False
            return
        remaining = _result_remaining(oven)
        if (
            remaining is not None
            or self._last_remaining is None
            or self._last_remaining > FINISHED_WITHIN_SECONDS
        ):
            self._last_remaining = remaining

    def _end_stop_due(self) -> bool:
        """True while a stop before the end signal is due shortly."""
        if not self.stop_before_end_signal or self._end_stop_sent or self.data is None:
            return False
        if time.monotonic() - self._last_push > STREAM_FRESH_SECONDS:
            # Without a running stream the values would never change again.
            return False
        oven = self.data.oven
        if oven is None or not oven.is_running:
            return False
        remaining = programme_remaining(oven)
        return remaining is not None and remaining <= END_STOP_REFRESH_PAUSE_SECONDS

    @callback
    def _maybe_stop_before_end(self, cooktop: Cooktop) -> None:
        oven = cooktop.oven
        if oven is None or not oven.is_running:
            self._end_stop_sent = False
            return
        remaining = programme_remaining(oven)
        if (
            not self.stop_before_end_signal
            or self._end_stop_sent
            or remaining is None
            or remaining > END_STOP_SECONDS
        ):
            return
        self._end_stop_sent = True
        _LOGGER.info("Stopping the oven programme %s s before its end", remaining)
        self.config_entry.async_create_task(
            self.hass, self._stop_quietly(), "bora_one_stop_before_end"
        )

    async def _stop_quietly(self) -> None:
        try:
            await self.async_stop_oven_program()
        except HomeAssistantError as err:
            _LOGGER.warning("Stopping the oven before its end signal failed: %s", err)

    async def async_stop_oven_program(self) -> None:
        """Stop the programme the oven is running."""
        device = self.device
        if not isinstance(device, BoraOvenDevice) or not device.connected:
            raise HomeAssistantError("The oven is not connected")
        try:
            await device.stop_program()
        except BoraError as err:
            raise HomeAssistantError(f"The oven did not accept the stop command: {err}") from err
        await self.async_request_refresh()

    async def async_set_connection_enabled(self, enabled: bool) -> None:
        """Hold or release the Bluetooth connection (lets the BORA One app connect)."""
        self.connection_enabled = enabled
        self._next_connect = 0.0
        await self.async_refresh()

    async def async_shutdown(self) -> None:
        """Close the Bluetooth connection."""
        self._closed = True
        if self.device is not None:
            await self.device.disconnect()
        await super().async_shutdown()

    def _update_device_registry(self, cooktop: Cooktop) -> None:
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id):
            registry.async_update_device(
                device.id,
                model=cooktop.model,
                serial_number=cooktop.serial_number,
                sw_version=cooktop.software_version,
                hw_version=cooktop.hardware_version,
            )

    # Events

    def _fire(self, cooktop: Cooktop, event_type: str, **data: object) -> None:
        self.hass.bus.async_fire(
            EVENT_BORA_ONE,
            {"device_id": cooktop.appliance_id, "name": cooktop.name, "type": event_type, **data},
        )

    def _fire_events(self, new: Cooktop) -> None:
        """Fire bus events on meaningful state transitions."""
        if (old := self.data) is None:
            return
        if not old.online and new.online:
            self._fire(new, "switched_on")
        elif old.online and not new.online:
            self._fire(new, "switched_off")
            self.programme_result = "idle"
        if not old.is_cooking and new.is_cooking:
            self._fire(new, "cooking_started")
        elif old.is_cooking and not new.is_cooking:
            self._fire(new, "cooking_finished")
        if (
            old.oven is not None
            and old.oven.is_running
            and new.online
            and new.oven is not None
            and not new.oven.is_running
        ):
            reason = self._programme_end_reason(old.oven)
            self.programme_result = reason
            self._fire(new, "programme_finished", reason=reason)
        self._track_programme(new.oven)

        for position, zone in new.zones.items():
            if (prev := old.zones.get(position)) is None:
                continue
            if prev.timer_remaining and zone.timer_remaining is None and not zone.is_active:
                self._fire(new, "zone_timer_finished", zone=position.value)
            if (
                zone.assist_program is AssistProgram.FRYING
                and zone.assist_target_reached
                and not prev.assist_target_reached
            ):
                self._fire(
                    new,
                    "assist_target_reached",
                    zone=position.value,
                    temperature=zone.assist_target_temperature,
                )
            if prev.state is ZoneState.ASSIST and zone.state is not ZoneState.ASSIST:
                self._fire(
                    new, "assist_finished", zone=position.value, program=prev.assist_program.value
                )

        if old.extractor and new.extractor:
            if (
                old.extractor.mode is ExtractorMode.AFTER_RUN
                and new.extractor.mode is ExtractorMode.OFF
            ):
                self._fire(new, "after_run_finished")
            if new.extractor.filter_service_required and not old.extractor.filter_service_required:
                self._fire(new, "filter_service_required")
