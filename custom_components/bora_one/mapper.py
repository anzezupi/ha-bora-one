"""Map decoded BORA Bluetooth status onto the integration models."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .ble import cooktop as cooktop_codec, zone as zone_codec
from .models import (
    AssistPhase,
    AssistProgram,
    Cooktop,
    CookingZone,
    Extractor,
    ExtractorMode,
    KeepWarmMode,
    Oven,
    OvenOperatingState,
    OvenProgram,
    ZonePosition,
    ZoneState,
)

# Descriptor field -> physical position.
ZONE_UID_FIELDS = {
    "left_down_zone_uid": ZonePosition.FRONT_LEFT,
    "left_upper_zone_uid": ZonePosition.BACK_LEFT,
    "right_upper_zone_uid": ZonePosition.BACK_RIGHT,
    "right_down_zone_uid": ZonePosition.FRONT_RIGHT,
    "mid_back_zone_uid": ZonePosition.MID_BACK,
    "mid_front_zone_uid": ZonePosition.MID_FRONT,
}
KEEP_WARM_MODES = {1: KeepWarmMode.MELTING, 2: KeepWarmMode.KEEP_WARM, 3: KeepWarmMode.SIMMERING}
PRODUCT_MODELS = {
    "pure": "Pure",
    "x_pure": "X Pure",
    "s_pure": "S Pure",
    "s_pure_plus": "S Pure Plus",
    "m_pure": "M Pure",
    "x_pure_max": "X Pure Max",
    "m_pure_max": "M Pure Max",
    "xbo": "X BO",
}


def zone_positions(descriptor: dict[str, Any]) -> dict[str, ZonePosition]:
    """Return zone UID -> position for the zones the appliance advertises."""
    uids = descriptor.get("zone_uids") or {}
    return {uids[key]: position for key, position in ZONE_UID_FIELDS.items() if uids.get(key)}


def _level(levels: list[dict[str, Any]], index: int | None) -> tuple[int | None, bool]:
    """Translate a power index into (numeric level, is_boost) using descriptor labels."""
    if index is None:
        return None, False
    numeric = [int(item["level_name"]) for item in levels if item["level_name"].isdigit()]
    for item in levels:
        if item["index"] == index:
            label = item["level_name"]
            if label.isdigit():
                return int(label), False
            return (max(numeric) if numeric else index), True
    return index, False


def map_zone(
    position: ZonePosition, status: dict[str, Any], levels: list[dict[str, Any]]
) -> CookingZone:
    """Build a CookingZone from a decoded ZoneStatus."""
    zone = CookingZone(position=position, residual_heat=bool(status.get("residual_heat")))
    timer = status.get("timer")
    if timer and timer.get("running") and timer.get("remaining"):
        zone.timer_remaining = round(timer["remaining"] / 1000)

    match status.get("mode"):
        case "power_level":
            level, boost = _level(levels, status.get("power_level"))
            zone.power_level = level
            if boost:
                zone.state = ZoneState.POWER_BOOST
            elif level:
                zone.state = ZoneState.ON
        case "heat_retention":
            zone.state = ZoneState.KEEP_WARM
            zone.power_level = None
            zone.keep_warm_mode = KEEP_WARM_MODES.get(status.get("keep_warm"))
        case "heat_up":
            zone.state = ZoneState.HEAT_UP
            zone.power_level, _ = _level(levels, status.get("heat_up_power"))
        case "csf":
            csf = status.get("csf") or {}
            parameters = csf.get("parameters") or {}
            program = zone_codec.CSF_TYPES.get(parameters.get("csf_type", 0), "other")
            zone.state = ZoneState.ASSIST
            zone.power_level = None
            zone.assist_program = (
                AssistProgram(program) if program in set(AssistProgram) else AssistProgram.OTHER
            )
            phase = zone_codec.CSF_PHASES.get(csf.get("phase", 0), "unspecified")
            zone.assist_phase = AssistPhase(phase) if phase != "unspecified" else AssistPhase.NONE
            if zone.assist_program is AssistProgram.FRYING:
                zone.assist_target_temperature = parameters.get("csf_type_target_value") or None
        case _:
            zone.power_level = None

    if zone.state is ZoneState.OFF and zone.residual_heat:
        zone.state = ZoneState.RESIDUAL_HEAT
    return zone


def map_extractor(
    status: dict[str, Any], levels: list[dict[str, Any]], pure_settings: dict[str, Any] | None
) -> Extractor:
    """Build an Extractor from a decoded ExtractorStatus and cooktop settings."""
    extractor = Extractor()
    settings = status.get("extractor_settings") or {}
    mode = settings.get("extractor_mode") or {}
    remaining_ms = status.get("remaining_after_run_ms") or 0

    if mode.get("mode") == "auto":
        extractor.mode = ExtractorMode.AUTOMATIC
        extractor.fan_level = None
    else:
        level, boost = _level(levels, mode.get("power_level"))
        extractor.fan_level = level
        if remaining_ms:
            extractor.mode = ExtractorMode.AFTER_RUN
        elif boost:
            extractor.mode = ExtractorMode.POWER_BOOST
        elif level:
            extractor.mode = ExtractorMode.MANUAL
    if remaining_ms:
        extractor.after_run_remaining = round(remaining_ms / 1000)
    if pure := settings.get("pure"):
        extractor.after_run_duration = pure.get("after_run_minutes")
    if pure_settings:
        extractor.filter_service_required = cooktop_codec.filter_change_required(pure_settings)
        if extractor.filter_service_required is not None:
            extractor.filter_lifetime_raw = pure_settings.get("remaining_filter_lifetime_raw")
    return extractor


def offline_cooktop(
    base: Cooktop,
    positions: Iterable[ZonePosition],
    has_extractor: bool,
    is_oven: bool = False,
) -> Cooktop:
    """Return the state shown while Bluetooth is unreachable.

    X Pure only drops Bluetooth after it has been switched off and the
    extractor has stopped, so zones and fan are reported as off.
    """
    return Cooktop(
        appliance_id=base.appliance_id,
        name=base.name,
        model=base.model,
        serial_number=base.serial_number,
        software_version=base.software_version,
        hardware_version=base.hardware_version,
        online=False,
        zones={position: CookingZone(position=position) for position in positions},
        extractor=Extractor() if has_extractor else None,
        oven=Oven() if is_oven else None,
    )


def map_cooktop(
    appliance_id: str,
    name: str,
    information: dict[str, Any],
    descriptor: dict[str, Any],
    state: dict[str, Any],
) -> Cooktop:
    """Build a Cooktop from the connected appliance's decoded data."""
    cooktop_status = state.get("cooktop") or {}
    settings = cooktop_status.get("cooktop_settings") or {}
    pure_settings = settings.get("pure") or None

    product = information.get("product_name")
    cooktop = Cooktop(
        appliance_id=appliance_id,
        name=name,
        model=PRODUCT_MODELS.get(product, product) if product else None,
        serial_number=information.get("cm_serial_number") or None,
        software_version=information.get("cm_sw_version_no") or None,
        hardware_version=information.get("cm_hw_version_no") or None,
        paused=bool(settings.get("pause")),
        child_lock=settings.get("childlock_setting") == 1,
        cleaning_lock=bool(pure_settings and pure_settings.get("clean_lock")),
        errors=[
            cooktop_codec.ERROR_CODE_NAMES.get(code, f"unknown_{code}")
            for code in cooktop_status.get("current_primary_device_errors") or []
        ],
        raw={"information": information, "descriptor": descriptor, "state": state},
    )

    zone_levels = (descriptor.get("zone_descriptor") or {}).get("power_levels", [])
    statuses = state.get("zones") or {}
    positions = zone_positions(descriptor)
    for uid, position in positions.items():
        if (status := statuses.get(uid)) is None:
            continue
        if status.get("unavailable"):
            cooktop.zones[position] = CookingZone(position=position)
        else:
            cooktop.zones[position] = map_zone(position, status, zone_levels)
    cooktop.switched_off = bool(positions) and all(
        (statuses.get(uid) or {}).get("unavailable") for uid in positions
    )

    if (extractor_descriptor := descriptor.get("extractor_descriptor")) and (
        extractor_status := state.get("extractor")
    ) is not None:
        cooktop.extractor = map_extractor(
            extractor_status, extractor_descriptor.get("power_levels", []), pure_settings
        )
    return cooktop


def _program_name(name: str | None) -> str | None:
    """Return the running programme's name; the oven reports a placeholder when idle."""
    if not name or name.upper() == "NO_PROGRAM_IS_RUNNING":
        return None
    if name.isupper() and " " not in name:
        # Built-in kinds come as identifiers (CLASSIC_PROGRAM); user favourites as text.
        return name.replace("_", " ").capitalize()
    return name


def _is_shutting_down(overview: dict[str, Any]) -> bool:
    """Return True in the phase an X BO runs for minutes after being switched off.

    It reports "running" with programme "none" and the name "Shutdown program".
    """
    name = (overview.get("xbo") or {}).get("program_name") or ""
    return overview.get("program") == OvenProgram.NONE or name.upper().startswith("SHUTDOWN")


def _positive(value: int | None) -> int | None:
    return value if value is not None and value > 0 else None


def _percent(value: int | None) -> int | None:
    """Return a percentage, None for the out-of-range values sent when it does not apply."""
    return value if value is not None and 0 <= value <= 100 else None


def _humidity(value: int | None) -> int | None:
    """Return a humidity, negative when the oven draws moisture out of the chamber."""
    return value if value is not None and -100 <= value <= 100 else None


def map_oven_state(status: dict[str, Any], full: dict[str, Any] | None) -> Oven:
    """Build an Oven from a decoded DeviceStatus and the optional full status."""
    overview = status.get("overview") or {}
    xbo = overview.get("xbo") or {}
    core = xbo.get("core_temperature") or {}
    state = status.get("operating_state")
    program = overview.get("program")
    oven = Oven(
        turned_on=bool(status.get("turned_on")),
        operating_state=(
            OvenOperatingState(state)
            if state in set(OvenOperatingState)
            else OvenOperatingState.UNSPECIFIED
        ),
        program=OvenProgram(program) if program in set(OvenProgram) else OvenProgram.NONE,
        program_name=_program_name(xbo.get("program_name")),
        cooking_step=overview.get("cooking_step") or None,
        current_temperature=overview.get("current_temperature"),
        target_temperature=_positive(overview.get("target_temperature")),
        current_humidity=_humidity(overview.get("current_humidity")),
        target_humidity=_humidity(overview.get("target_humidity")) or None,
        core_temperature=core.get("current") or None,
        target_core_temperature=core.get("target") or None,
        step_remaining=_positive(overview.get("step_remaining")),
        program_remaining=_positive(overview.get("program_remaining")),
        door_open=overview.get("door_open") if overview else None,
        filter_warning=xbo.get("filter_time_limit_warning") if xbo else None,
        filter_lifetime_raw=xbo.get("remaining_filter_lifetime") if xbo else None,
        operating_hours=status.get("operating_hours"),
        shutting_down=state == OvenOperatingState.RUNNING and _is_shutting_down(overview),
    )
    if full and oven.is_running:
        oven.program_progress = _percent(full.get("program_progress"))
        if oven.program is OvenProgram.CLEANING and not oven.program_progress:
            # An X BO sends no progress while cleaning, which decodes as 0.
            oven.program_progress = None
    return oven


def map_oven(
    appliance_id: str, name: str, information: dict[str, Any], state: dict[str, Any]
) -> Cooktop:
    """Build the appliance model of a connected oven."""
    status = state.get("oven") or {}
    oven = map_oven_state(status, state.get("full"))
    oven.egg_timer_remaining = _positive((state.get("egg_timer") or {}).get("remaining"))
    product = information.get("product_name")
    return Cooktop(
        appliance_id=appliance_id,
        name=name,
        model=PRODUCT_MODELS.get(product, product) if product else None,
        serial_number=information.get("fd") or None,
        software_version=information.get("bundle_sw_version") or None,
        hardware_version=None,
        switched_off=not oven.turned_on,
        paused=oven.operating_state is OvenOperatingState.PAUSED,
        child_lock=bool((status.get("overview") or {}).get("child_lock")),
        oven=oven,
        raw={"information": information, "state": state},
    )
