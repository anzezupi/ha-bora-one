"""Config flow for BORA One: Bluetooth discovery, pairing and demo mode."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

from bleak.exc import BleakError
import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_ADDRESS

from .adapter import create_connection
from .agent import pairing_agent
from .ble.transport import BoraError, PairingRequired
from .ble.wire import ProtocolError
from .const import CONF_MODE, DATA_PAIRING, DOMAIN, MODE_BLUETOOTH, MODE_DEMO, SERVICE_UUID
from .coordinator import (
    CONF_EXTRACTOR,
    CONF_KIND,
    CONF_MODEL,
    CONF_ZONES,
    KIND_COOKTOP,
    KIND_OVEN,
)
from .device import create_device
from .mapper import PRODUCT_MODELS, zone_positions

_LOGGER = logging.getLogger(__name__)

PAIRING_TIMEOUT = 240
"""Pairing waits for the Connect button and may need a second tap."""


class PairingInProgress(Exception):
    """Another pairing with this cooktop is already running."""


BORA_MANUFACTURER_ID = 0x0B56
"""Company ID in the manufacturer data of BORA ovens (X BO)."""
OVEN_PRODUCTS = (b"XBO", b"ZBO")
"""Product codes at the start of an oven's manufacturer data."""


def is_oven(info: bluetooth.BluetoothServiceInfoBleak) -> bool:
    """Return True for a BORA oven advertisement (X BO).

    An X BO advertises "BORA X BO" and manufacturer data starting with its
    product code, but not the BORA service UUID.
    """
    data = (getattr(info, "manufacturer_data", None) or {}).get(BORA_MANUFACTURER_ID, b"")
    name = getattr(info, "name", None) or ""
    return bytes(data).startswith(OVEN_PRODUCTS) or name.upper() == "BORA X BO"


def is_bora(info: bluetooth.BluetoothServiceInfoBleak) -> bool:
    """Return True for a BORA appliance advertisement."""
    return (
        SERVICE_UUID in {uuid.lower() for uuid in info.service_uuids}
        or (info.name or "").upper() in {"X PURE", "PURE", "S PURE", "M PURE"}
        or is_oven(info)
    )


def _detect_kind(hass, address: str) -> str:
    """Tell an oven from a cooktop by its last advertisement."""
    info = bluetooth.async_last_service_info(hass, address, connectable=True)
    return KIND_OVEN if info is not None and is_oven(info) else KIND_COOKTOP


async def async_pair_and_probe(
    hass, address: str, kind: str | None = None
) -> dict[str, Any]:
    """Pair (if needed), read the appliance description and disconnect again."""
    pairing: set[str] = hass.data.setdefault(DOMAIN, {}).setdefault(DATA_PAIRING, set())
    if address in pairing:
        raise PairingInProgress
    pairing.add(address)
    # Free the cooktop: the running integration must not connect at the same time.
    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = getattr(entry, "runtime_data", None)
        if entry.data.get(CONF_ADDRESS) == address and getattr(coordinator, "device", None):
            await coordinator.device.disconnect()
    kind = kind or _detect_kind(hass, address)
    device = create_device(kind, create_connection(hass, address))
    try:
        async with pairing_agent(address), asyncio.timeout(PAIRING_TIMEOUT):
            await device.connect(pair=True, subscribe=False, read_status=False)
        product = device.information.get("product_name")
        if kind == KIND_OVEN:
            return {
                CONF_KIND: KIND_OVEN,
                CONF_ZONES: [],
                CONF_EXTRACTOR: False,
                CONF_MODEL: PRODUCT_MODELS.get(product, product) if product else None,
            }
        return {
            CONF_ZONES: [p.value for p in zone_positions(device.descriptor).values()],
            CONF_EXTRACTOR: bool(device.descriptor.get("extractor_descriptor")),
            CONF_MODEL: PRODUCT_MODELS.get(product, product) if product else None,
        }
    finally:
        await device.disconnect()
        pairing.discard(address)


class BoraOneConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for BORA One."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._address: str | None = None
        self._name = "BORA"

    async def async_step_bluetooth(
        self, discovery_info: bluetooth.BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a discovered cooktop; pairing still needs confirmation."""
        if not is_bora(discovery_info):
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address.upper())
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address.upper()
        self._name = discovery_info.name or "BORA"
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_pair()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose a discovered cooktop or the demo."""
        return self.async_show_menu(step_id="user", menu_options=["bluetooth_pick", MODE_DEMO])

    async def async_step_demo(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create a demo entry."""
        await self.async_set_unique_id(MODE_DEMO)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="BORA X Pure (demo)", data={CONF_MODE: MODE_DEMO})

    async def async_step_bluetooth_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick a cooktop seen by Home Assistant's Bluetooth."""
        if user_input is not None:
            self._address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(self._address)
            self._abort_if_unique_id_configured()
            return await self.async_step_pair()

        current = self._async_current_ids(include_ignore=False)
        devices = {
            info.address.upper(): f"{info.name or 'BORA'} ({info.address})"
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
            if is_bora(info) and info.address.upper() not in current
        }
        if not devices:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(
            step_id="bluetooth_pick",
            data_schema=vol.Schema({vol.Required(CONF_ADDRESS): vol.In(devices)}),
        )

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain pairing, then pair and read the cooktop description."""
        errors: dict[str, str] = {}
        detail = ""
        if user_input is not None:
            assert self._address is not None
            if self.source != SOURCE_REAUTH:
                # Set up by another flow while this form was open: do not take
                # the link from it, nor add the appliance a second time.
                self._abort_if_unique_id_configured()
            try:
                kind = (
                    self._get_reauth_entry().data.get(CONF_KIND)
                    if self.source == SOURCE_REAUTH
                    else None
                )
                details = await async_pair_and_probe(self.hass, self._address, kind)
            except PairingInProgress:
                errors["base"] = "pairing_in_progress"
            except PairingRequired as err:
                _LOGGER.warning("Pairing with BORA %s not completed: %s", self._address, err)
                errors["base"] = "pairing_failed"
                detail = str(err)
            except (BoraError, BleakError, ProtocolError, TimeoutError) as err:
                _LOGGER.warning("Connecting to BORA %s failed: %r", self._address, err)
                errors["base"] = "cannot_connect"
                detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
            except Exception as err:
                _LOGGER.exception("Unexpected error while pairing with BORA")
                errors["base"] = "unknown"
                detail = f"{type(err).__name__}: {err}"
            else:
                data = {CONF_MODE: MODE_BLUETOOTH, CONF_ADDRESS: self._address, **details}
                if self.source == SOURCE_REAUTH:
                    return self.async_update_reload_and_abort(
                        self._get_reauth_entry(), data=data
                    )
                self._abort_if_unique_id_configured()
                title = f"BORA {details[CONF_MODEL]}" if details[CONF_MODEL] else self._name
                return self.async_create_entry(title=title, data=data)
        return self.async_show_form(
            step_id="pair",
            errors=errors,
            description_placeholders={"name": self._name, "error": detail},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Pair again after the cooktop forgot Home Assistant."""
        self._address = entry_data[CONF_ADDRESS]
        self._name = self._get_reauth_entry().title
        return await self.async_step_pair()
