"""Optional, durable upstream power switch for one managed output.

The switch is an independently selected physical switch.* in the SAME room,
not the controlled output, a Manager-created entity, or another device's
switch. No existing installation changes behavior unless an owner selects it.

An unavailable downstream device is NEVER an idle observation and NEVER
authorizes cutting power. Power-up can be requested from qualified fresh
room measurements and last-known *verified* device capabilities. The native
controller remains logically armed while the external supply is off.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import time
from typing import Any

from .const import DOMAIN
from .discovery import entity_area
from .pid_math import finite
from . import equipment_model as model

# Legacy fallback for an unverified/offline device; verified per-device
# minimums take precedence, including any stricter physical room/device rule.
UPSTREAM_MIN_OFF_SECONDS = 600
UPSTREAM_ACK_SECONDS = 120
UPSTREAM_COMMAND_MAX_ATTEMPTS = 4  # first request and three safe repeats
UPSTREAM_COMMAND_RETRY_SECONDS = 30
# External power is never cycled to diagnose or clear a failed device.
_SWITCH_STATES = ("off", "on")
# A physical device must be continuously verified idle, not just outside the
# supervisor's demand band, before disconnecting its upstream power.
MIN_UPSTREAM_IDLE_SECONDS = 60.0
_IDLE_HVAC_ACTIONS = frozenset(("off", "idle"))


def observed_output_off(state: Any) -> bool:
    """Native OFF, with no contradictory running/defrosting HVAC feedback.

    Climate mode "off" alone is insufficient: an appliance can still report
    cooling, drying, heating, fan, defrost or preheat while stopping. Unknown
    feedback is never authorization to remove upstream power.
    """
    if state is None or state.state in ("unknown", "unavailable"):
        return False
    attributes = getattr(state, "attributes", {})
    if not isinstance(attributes, Mapping):
        return False
    action = attributes.get("hvac_action")
    if action is not None and action not in _IDLE_HVAC_ACTIONS:
        return False
    if getattr(state, "domain", "") in ("number", "input_number"):
        return finite(state.state, 0, 100) == 0
    return state.state == "off"


def native_outputs_idle(runtime: Any, spec: Any, cap: Any) -> bool:
    """All native endpoints, including the primary, must report safe idle."""
    entities = set(spec.source_entities)
    entities.add(cap.primary)
    return all(
        observed_output_off(runtime.hass.states.get(entity))
        for entity in entities
    )


def idle_cooldown_ready(cfg: dict, relay: dict, now: float,
                        controller_started: float) -> bool:
    """Enforce >=60s continuous verified idle, also after a controller restart.

    Invalid/shorter settings fail closed. Persisted idle history is retained
    across restarts, but never grants immediate OFF on boot without another
    full minute of native-state observation.
    """
    idle_since = finite(relay.get("idle_since"), 0, now)
    configured = finite(cfg.get("power_switch_cooldown_seconds"), 60, 86400)
    started = finite(controller_started, 0, now)
    return bool(
        idle_since is not None and configured is not None
        and started is not None
        and now - idle_since >= max(MIN_UPSTREAM_IDLE_SECONDS, configured)
        and now - started >= MIN_UPSTREAM_IDLE_SECONDS
    )


def device_supply_dwell(
    runtime: Any, spec: Any, cfg: dict, cap: Any = None,
) -> tuple[float, float] | None:
    """Minimum ON/OFF for this device's *physical upstream supply*.

    An explicit native operating-time edit freezes the previous independent
    supply minimums. Lowering a valve's operating minimum cannot shorten its
    external relay's protection. Unmigrated settings retain the legacy native
    and room constraints, including conservative unavailable-device fallbacks.
    Invalid settings HOLD, they do not become permissive timing.
    """
    if cap is None:
        cap = verified_capabilities(runtime, spec)
    if "_native_timing_version" in cfg:
        if type(cfg["_native_timing_version"]) is not int or cfg["_native_timing_version"] != 1:
            return None
        fan_only = (cap.domain == "fan" if cap is not None else
                    bool(spec.source_entities) and all(
                        entity.startswith("fan.") for entity in spec.source_entities
                    ))
        baseline = 120.0 if fan_only else float(UPSTREAM_MIN_OFF_SECONDS)
        on = finite(cfg.get("_power_switch_min_on_seconds"), baseline, 86400)
        off = finite(cfg.get("_power_switch_min_off_seconds"), baseline, 86400)
        return (on, off) if on is not None and off is not None else None
    if cap is not None:
        try:
            on, off, _ = model.timing(runtime.manager, spec, cap, config=cfg)
        except (ValueError, TypeError, KeyError, AttributeError):
            return None
        return (on, off) if on > 0 and off > 0 else None
    # Only a native fan-only controller has the shorter fan baseline.
    fan_only = bool(spec.source_entities) and all(
        entity.startswith("fan.") for entity in spec.source_entities
    )
    baseline = 120.0 if fan_only else float(UPSTREAM_MIN_OFF_SECONDS)
    on = finite(cfg.get("min_on_seconds"), 120, 7200)
    off = finite(cfg.get("min_off_seconds"), 120, 14400)
    if on is None or off is None:
        return None
    return max(baseline, on), max(baseline, off)


def supply_off_since(relay: dict, state: Any, now: float) -> float:
    """Use persisted confirmed OFF time, not a synthetic HA startup stamp."""
    saved = finite(relay.get("off_at"), 0, now)
    return saved if saved is not None else _observed_off_since(state, now)


def supply_minimum_off(runtime: Any, spec: Any, cfg: dict, cap: Any,
                       relay: dict, state: Any, now: float) -> bool:
    limits = device_supply_dwell(runtime, spec, cfg, cap)
    since = supply_off_since(relay, state, now)
    retained = finite(relay.get("off_min_seconds"), 0, 86400) or 0
    return bool(limits and now - since >= max(limits[1], retained))


def supply_minimum_on(runtime: Any, spec: Any, cfg: dict, cap: Any,
                      relay: dict, now: float) -> bool:
    limits = device_supply_dwell(runtime, spec, cfg, cap)
    since = finite(relay.get("on_at"), 0, now)
    retained = finite(relay.get("on_min_seconds"), 0, 86400) or 0
    return bool(limits and since is not None
                and now - since >= max(limits[0], retained))


async def observe_supply_state(
    runtime: Any, spec: Any, record: dict, observed: Any, cfg: dict,
    now: float,
) -> None:
    """Persist one real supply transition; never reset it on HA restart.

    Memory-local observations distinguish OFF->ON or ON->OFF seen while
    running from a restored HA State with a fresh last_changed timestamp.
    Missing legacy ON/OFF history uses conservative evidence ONCE; an
    identical state read later must not write Store again.
    """
    relay = record["upstream"]
    memory = getattr(runtime, "_supply_state_seen", None)
    if memory is None:
        memory = runtime._supply_state_seen = {}
    key = (spec.identifier, relay.get("entity"))
    try:
        stamp = finite(observed.last_changed.timestamp(), 0, now)
    except (AttributeError, TypeError, ValueError, OverflowError):
        stamp = None
    previous = memory.get(key)
    memory[key] = (observed.state, stamp)
    limits = device_supply_dwell(runtime, spec, cfg)
    if limits is None:
        return
    changed = False
    if observed.state == "off":
        prior_off = finite(relay.get("off_at"), 0, now)
        transitioned = previous is not None and (
            previous[0] == "on" or
            previous[0] == "off" and previous[1] != stamp
        )
        if prior_off is None or transitioned:
            # A first-ever observation may use the known State age, but on
            # every in-session real change the conservative OFF moment is
            # when the controller observed it, not an HA-retained timestamp.
            relay["off_at"] = (
                now if transitioned else stamp if stamp is not None else now
            )
            relay["off_min_seconds"] = max(
                limits[1], finite(relay.get("off_min_seconds"), 0, 86400) or 0
            )
            changed = True
    elif observed.state == "on" and relay.get("owned"):
        prior_on = finite(relay.get("on_at"), 0, now)
        transitioned = previous is not None and previous[0] == "off"
        if prior_on is None or transitioned:
            # Legacy releases recorded owned=True but did not persist the
            # supply's own ON start. A downstream appliance's older ON history
            # cannot prove this independent plug was never switched off.
            # Use the conservative observed supply state age, ONCE. Every
            # subsequent confirmed HEM relay ACK stores the true on_at.
            since = now if transitioned else (
                stamp if stamp is not None else now
            )
            relay["on_at"] = since
            relay["on_min_seconds"] = max(
                limits[0], finite(relay.get("on_min_seconds"), 0, 86400) or 0
            )
            changed = True
    if changed:
        await runtime._save()


def relay_identity(hass: Any, spec: Any, entity: str) -> dict | None:
    """Verify a native physical same-room switch and its immutable registry ID."""
    if not isinstance(entity, str) or not entity.startswith("switch."):
        return None
    if entity in spec.source_entities or entity_area(hass, entity) != spec.area_id:
        return None
    from homeassistant.helpers import entity_registry as er
    entry = er.async_get(hass).async_get(entity)
    if entry is None or getattr(entry, "platform", None) == DOMAIN:
        return None
    if (spec.source_device_id is not None
            and getattr(entry, "device_id", None) == spec.source_device_id):
        return None
    stable = getattr(entry, "id", None)
    if not isinstance(stable, str) or not stable:
        return None
    return {"entity": entity, "registry_id": stable,
            "device_id": getattr(entry, "device_id", None),
            "area": spec.area_id}


def _configured_manager_entries(manager: Any) -> tuple[tuple[str, dict], ...]:
    """Inspect unloaded HA config entries as well as loaded controller owners."""
    # This function runs on Home Assistant's main thread. Beta55 made a
    # recursive deepcopy of every config entry for *each* switch candidate
    # whenever a SelectEntity state was evaluated. That is unacceptable on
    # large installations, and it was unnecessary: the claims are read-only.
    loader = getattr(getattr(manager.hass, "config_entries", None), "async_entries", None)
    if not callable(loader):
        return ((manager.entry.entry_id, manager.settings),)
    return tuple(
        (entry.entry_id, {**entry.data, **entry.options})
        for entry in loader(DOMAIN)
    )


def _switch_claims(manager: Any, spec: Any) -> tuple[set[str], set[str]]:
    """Read all configured output/supply claims ONCE per request.

    No deep copying, no repeated scans per candidate switch, no mutation.
    Include unloaded config entries so a shared supply is never authorized.
    This is for filtering choices only; every actual service command still
    revalidates identity, ownership and live configuration.
    """
    from .device_hierarchy import configured_area_ids, configured_sources
    reserved: set[str] = set()
    assigned: set[str] = set()
    for entry_id, settings in _configured_manager_entries(manager):
        for area in configured_area_ids(settings):
            reserved.update(configured_sources(settings, area))
        controllers = settings.get(model.SETTINGS, {})
        if not isinstance(controllers, dict):
            continue
        for key, values in controllers.items():
            if entry_id == manager.entry.entry_id and key == spec.identifier:
                continue
            if not isinstance(values, dict):
                continue
            switch = values.get("power_switch_entity")
            if isinstance(switch, str) and switch:
                assigned.add(switch)
    return reserved, assigned


def permitted_supply(manager: Any, spec: Any, entity: str,
                     expected: Mapping | None = None) -> dict | None:
    """Exact-device supply permission, independently rechecked at dispatch."""
    identity = relay_identity(manager.hass, spec, entity)
    if identity is None:
        return None
    if expected is not None and dict(expected) != identity:
        return None
    outputs, used_supplies = _switch_claims(manager, spec)
    if entity in outputs or entity in used_supplies:
        return None
    return identity


def supply_options(manager: Any, spec: Any) -> tuple[str, ...]:
    """Discover registered same-room switches even when temporarily offline.

    One lazy registry pass per selector, never on every state serialization.
    Runtime actuation rechecks immutable registry identity, room and ownership.
    """
    from homeassistant.helpers import entity_registry as er

    outputs, used_supplies = _switch_claims(manager, spec)
    candidates: list[str] = []
    registry = er.async_get(manager.hass)
    for entry in registry.entities.values():
        entity = entry.entity_id
        if not entity.startswith("switch."):
            continue
        if entity in outputs or entity in used_supplies:
            continue
        if entity_area(manager.hass, entity) != spec.area_id:
            continue
        if relay_identity(manager.hass, spec, entity) is not None:
            candidates.append(entity)
    saved = model.settings(manager, spec).get("power_switch_entity")
    if isinstance(saved, str) and saved and saved not in candidates:
        # Keep a previously selected identity visible, even if unavailable
        # or now outside the area. It does not gain dispatch permission.
        candidates.append(saved)
    return tuple(sorted(set(candidates)))


def supply_option_labels(hass: Any, entities: tuple[str, ...]) -> dict[str, str]:
    """Render Friendly Device - Friendly Entity (state), without losing IDs.

    Standalone entities have no registered HA device name; use their friendly
    entity name rather than inventing a device. Disambiguate duplicate labels.
    This runs only against cached candidate IDs, never a global switch scan.
    """
    from collections import Counter
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    registry, devices = er.async_get(hass), dr.async_get(hass)
    display: dict[str, str] = {}
    for entity in entities:
        registered = registry.async_get(entity)
        state = hass.states.get(entity)
        device = devices.async_get(registered.device_id) if (
            registered is not None and registered.device_id) else None
        device_name = (getattr(device, "name_by_user", None)
                       or getattr(device, "name", None))
        entity_name = (getattr(state, "name", None)
                       or getattr(registered, "name", None)
                       or getattr(registered, "original_name", None)
                       or entity)
        actual_state = state.state if state is not None else "unavailable"
        display[entity] = (
            f"{device_name} - {entity_name} ({actual_state})"
            if device_name else f"{entity_name} ({actual_state})"
        )
    repetitions = Counter(display.values())
    return {
        entity: (f"{label} [{entity}]" if repetitions[label] > 1 else label)
        for entity, label in display.items()
    }


def output_required(cap: Any, targets: Mapping, measurements: Mapping,
                    *, method: str, requested_mode: str | None,
                    fan_purpose: str | None, plan: Mapping) -> bool | None:
    """Return TRUE only for verified actual demand, FALSE for verified idle.

    None means insufficient evidence or unsupported intent. No outlet ON/OFF
    can be inferred from a disconnected appliance alone. PID PWM gaps still
    count as demand while the measured value needs the selected direction.
    PID temperature/humidity demand ends exactly at the selected target;
    ordinary automatic control retains its separate hysteresis policy.
    """
    if method == "off":
        return False
    if method == "existing":
        return None
    if method == "manual":
        if requested_mode == "off":
            return False
        return True if requested_mode in cap.modes and requested_mode != "off" else None
    if method not in ("automatic", "pid"):
        return None
    if requested_mode == "off":
        return False
    modes = set(cap.modes)
    if requested_mode and requested_mode not in modes:
        return None

    def reading(metric: str, low: float, high: float) -> float | None:
        return finite(measurements.get(metric), low, high)

    if cap.domain == "fan" or requested_mode == "fan_only" or modes == {"off", "fan_only"}:
        purpose = fan_purpose
        if purpose == "extraction":
            if plan.get("air_actions", {}).get("outdoor_air_verified") is not True:
                return None
            value = reading("co2", 0, 20000)
            target = finite(plan.get("air_actions", {}).get("thresholds", {}).get(
                "co2_operational_ppm"), 0, 20000)
            margin = 50.
        elif purpose == "filtration":
            value = reading("pm25", 0, 2000)
            target = finite(plan.get("air_actions", {}).get("thresholds", {}).get(
                "pm25_short_term_action_ug_m3"), 0, 2000)
            margin = 2.
        else:
            return None
        if value is None or target is None:
            return None
        if method == "pid":
            return value > target
        return value > target + margin if value > target + margin else (
            False if value <= target - margin else None
        )

    if cap.domain == "humidifier" or (
        "dry" in modes and requested_mode == "dry"
    ) or (modes <= {"off", "dry"} and "dry" in modes):
        current = reading("humidity", 0, 100)
        target = finite(targets.get("humidity"), 0, 100)
        if current is None or target is None:
            return None
        humidifying = bool(getattr(cap, "humidifying", False))
        gap = target-current if humidifying else current-target
        if method == "pid":
            return gap > 0
        return True if gap > 2 else False if gap < -2 else None

    if "heat" in modes or "cool" in modes or "heat_cool" in modes or "auto" in modes:
        value = reading("temperature", -40, 80)
        heat = finite(targets.get("heat"), -30, 60)
        cool = finite(targets.get("cool"), -30, 60)
        allowed = {requested_mode} if requested_mode else modes
        heat_allowed = bool(allowed & {"heat", "heat_cool", "auto"})
        cool_allowed = bool(allowed & {"cool", "heat_cool", "auto"})
        if method == "pid":
            if value is None or not (heat_allowed or cool_allowed):
                return None
            if heat_allowed and cool_allowed:
                # A supply may serve either native thermal direction, but
                # no thermal need exists inside the validated comfort band.
                # The native dispatch path separately verifies its exact
                # action mode before it can send HEAT or COOL.
                if heat is None or cool is None or cool-heat < 1:
                    return None
                return value < heat or value > cool
            if heat_allowed:
                # A HEAT-only/selected controller cannot inherit a COOL
                # boundary: it is idle at every value >= its heat target.
                return value < heat if heat is not None else None
            return value > cool if cool is not None else None
        if value is None:
            return None
        if heat_allowed and not cool_allowed:
            if heat is None:
                return None
            return True if value < heat - .3 else False if value > heat + .3 else None
        if cool_allowed and not heat_allowed:
            if cool is None:
                return None
            return True if value > cool + .3 else False if value < cool - .3 else None
        if heat is None or cool is None or cool-heat < 1:
            return None
        if heat_allowed and value < heat - .3:
            return True
        if cool_allowed and value > cool + .3:
            return True
        if not heat_allowed and not cool_allowed:
            return None
        # Hysteresis deadband is an indeterminate transition, not a license
        # to power down an appliance whose physical state was not checked.
        if heat + .3 <= value <= cool - .3:
            return False
        return None

    if "dry" in modes:
        current = reading("humidity", 0, 100)
        target = finite(targets.get("humidity"), 0, 100)
        if current is None or target is None:
            return None
        if method == "pid":
            return current > target
        return True if current > target + 2 else False if current < target - 2 else None
    return None


def _observed_off_since(state: Any, now: float) -> float:
    try:
        stamp = state.last_changed.timestamp()
    except (AttributeError, ValueError, OverflowError):
        return now
    parsed = finite(stamp, 0, 1e13)
    return parsed if parsed is not None and parsed <= now else now


def verified_capabilities(runtime: Any, spec: Any) -> Any:
    """Previously observed capabilities may guide power-up, never native I/O."""
    cap = model.capabilities(runtime.manager, spec)
    # A stale 'unavailable' native HA state can retain attributes. Never
    # promote those attributes into a newly verified capability source.
    if cap is not None and model.sources_available(runtime.manager, spec):
        return cap
    record = runtime.records.get(spec.identifier, {})
    if record.get("sources") != list(spec.source_entities) or record.get("area") != spec.area_id:
        return None
    saved = record.get("capabilities")
    if not isinstance(saved, dict):
        return None
    try:
        cached = model.Capabilities(**saved)
    except (TypeError, ValueError):
        return None
    if (cached.primary not in spec.source_entities
            or cached.domain not in ("climate", "humidifier", "fan",
                                     "switch", "input_boolean", "number", "input_number")):
        return None
    return cached


def cold_start_direction_demand(runtime: Any, spec: Any, cfg: dict) -> bool | None:
    """Use explicit saved direction or uniquely identified native purpose.

    The trusted source ID, current exact-device authorization, active PID
    selection and independent room measurements are required. HA sometimes
    has only a DRY-capable native state that is marked unavailable, or an
    explicit room "dry_climate_entity" mapping. Those hints are valid ONLY
    for restoring the separate power relay - never native HVAC commands,
    physical mode advertisements, or persistent verified capabilities.
    """
    if cfg.get("control_mode") not in ("automatic", "pid"):
        return None
    if len(spec.source_entities) != 1:
        return None
    source = spec.source_entities[0]
    domain = source.partition(".")[0]
    if domain not in ("climate", "humidifier"):
        return None
    direction = cfg.get("requested_mode")
    if direction is None:
        native = model.capabilities(runtime.manager, spec)
        # An unavailable state with real HA-advertised HVAC modes may still
        # identify a SINGLE physical purpose. It cannot authenticate a
        # running appliance or qualify for native service dispatch.
        if native is not None and native.primary == source:
            modes = set(native.modes) - {"off"}
            if len(modes) == 1 and next(iter(modes)) in (
                    "heat", "cool", "dry"):
                direction = next(iter(modes))
        if direction is None:
            room = model.room_config(runtime.manager, spec)
            possible = []
            for key, option in (
                ("heat_climate_entity", "heat"),
                ("cool_climate_entity", "cool"),
                ("dry_climate_entity", "dry"),
                ("dehumidifier_entity", "dry"),
            ):
                if room.get(key) == source:
                    possible.append(option)
            if len(set(possible)) == 1 and possible:
                direction = possible[0]
    if direction not in ("heat", "cool", "dry"):
        return None
    # A humidity-only HA endpoint cannot be assigned a temperature role.
    if domain == "humidifier" and direction != "dry":
        return None
    provisional = model.Capabilities(
        primary=source, domain=domain, modes=("off", direction),
        temperature=direction in ("heat", "cool"),
        humidity=direction == "dry",
    )
    return approved_demand(runtime, spec, cfg, provisional)


def cold_start_dispatch_safe(runtime: Any, spec: Any, record: dict,
                             cfg: dict, entity: str) -> bool:
    """Verify a single OFF->ON supply wake after every asynchronous yield.

    The disconnected native source must never be considered OFF by itself.
    A physically OFF upstream relay, exact area/identity, independent fresh
    room demand and the hard OFF dwell are required. This path is not used
    for supply OFF or ANY native climate control command.
    """
    if not runtime._active or not runtime._ready or not runtime._current_spec(spec):
        return False
    if cfg.get("power_switch_entity") != entity:
        return False
    relay = record.get("upstream", {})
    if relay.get("paused") or relay.get("owned"):
        return False
    if record.get("power") or record.get("pending"):
        return False
    observed = runtime.hass.states.get(entity)
    if observed is None or observed.state != "off":
        return False
    if verified_capabilities(runtime, spec) is not None:
        return False  # The established capability-driven path owns this case.
    now = runtime.clock()
    if now - runtime._started < 300:
        return False
    if not supply_minimum_off(
        runtime, spec, cfg, None, relay, observed, now
    ):
        return False
    for source in spec.source_entities:
        native = runtime.hass.states.get(source)
        if (native is not None
                and native.state not in ("unknown", "unavailable")
                and not observed_output_off(native)):
            return False
    return cold_start_direction_demand(runtime, spec, cfg) is True


def approved_demand(runtime: Any, spec: Any, cfg: dict,
                    cap: Any) -> bool | None:
    """Live policies and feedback must authorize EACH upstream decision."""
    from .device_activation import authorized, effective_device
    from .occupancy_policy import live_device_permission
    if not authorized(runtime.manager, spec):
        return None
    method = cfg.get("control_mode")
    if method not in ("automatic", "pid", "manual", "off"):
        return None
    if cfg.get("pause_on_window_open", False):
        from .equipment_window import evaluate as window_policy
        window = window_policy(runtime, spec, cfg)
        if window["blocked"]:
            return None if window["status"] == "window_state_unknown" else False
    plan = model.plan_for(runtime.manager, spec)
    if model.automatic_profile_reason(cfg, plan):
        # Startup/restored presence is not a verified Home target. Unknown
        # demand may neither energize the supply nor prove safe idle for OFF.
        return None
    live = effective_device(runtime.manager, spec, cap.primary, cap=cap)
    room = model.room_config(runtime.manager, spec)
    if method != "off":
        approved, reason = live_device_permission(
            runtime.hass, spec.area_id, room, plan, live
        )
        if reason == "sleep_room_control_paused":
            # Sleep Pause is a verified shutdown request, not missing demand.
            # The native output must turn OFF first; only a subsequently
            # confirmed idle and controller-owned relay may turn OFF after
            # its configured power_switch_cooldown_seconds.
            return False
        if approved != "eligible":
            # Unknown sleep/presence still blocks ON but is NEVER proof that
            # cutting the supply to a running device is safe.
            return None
    # The exact-room live contact policy checked above is the sole window
    # source for CONFIGURED managed controllers. A stale whole-room plan
    # must not starve their supply after the local window actually closes.
    # But a legacy/incomplete settings record with NO per-device window
    # policy is not evidence that window protection was turned off. Preserve
    # its older fail-closed cold-start guard rather than powering an offline
    # device from a plan that explicitly says window-safe is unverified.
    if "pause_on_window_open" not in cfg and plan.get("window_safe") is not True:
        return None
    if (method in ("automatic", "pid") and getattr(cap, "humidifying", False)
            and runtime.manager.settings.get("use_mold_indicator") is True
            and model.humidity_demand(runtime.manager, spec, cap, cfg, plan).get(
                "mold_protection_required") is True):
        # A fresh calibrated surface-RH excess is verified absence of a
        # humidification demand, never permission to wake the opposing load.
        # Existing native-OFF, dwell and supply ownership checks still own
        # every subsequent relay decision.
        return False
    targets = model.targets(runtime.manager, spec, cap, cfg, plan)
    observed = runtime.measurements(spec, cap)
    direction = cfg.get("operating_mode") or cfg.get("requested_mode")
    unresolved_thermal = None
    # An explicit native Off is independently verified absence of demand;
    # missing mold inputs must not keep an already-idle owned relay powered.
    # The existing physical OFF, ownership and cooldown checks still apply.
    if (cfg.get("requested_mode") != "off"
            and model.uses_mold_target(runtime.manager, spec, cap, cfg)):
        humidity_cfg = cfg
        scoped = direction is None and model.has_mode_settings(model.raw_settings(runtime.manager, spec))
        if scoped:
            # Scope inspection is read-only. The unresolved device still has
            # one physical owner and its original policy; an inactive Dry
            # profile cannot inherit a flat Automatic/PID humidity demand.
            if "dry" not in model.operating_modes(runtime.manager, spec):
                humidity_cfg = None
            else:
                candidate = model.settings_for_mode(runtime.manager, spec, "dry")
                humidity_cfg = (candidate if candidate.get("control_mode") in ("automatic", "pid")
                                else None)
        humidity_info = (model.humidity_demand(runtime.manager, spec, cap, humidity_cfg, plan)
                         if humidity_cfg is not None else {"target_ready": False})
        if direction is None:
            # A shared supply serves every eligible direction. A satisfied
            # temperature band is not proof that calibrated Dry is idle.
            # Resolve each scoped method/target without activating that mode.
            unresolved_thermal = {}
            for native_mode in ("heat", "cool", "heat_cool", "auto"):
                if native_mode not in cap.modes:
                    continue
                local = (model.settings_for_mode(runtime.manager, spec, native_mode)
                         if scoped else cfg)
                if local.get("control_mode") in ("automatic", "pid"):
                    unresolved_thermal[native_mode] = (local, model.targets(
                        runtime.manager, spec, cap, local, plan))
            observed = {**observed, "humidity": humidity_info.get("indoor_humidity")}
        if cap.domain == "humidifier" or direction == "dry":
            if humidity_info.get("target_ready") is not True:
                return None
            if (humidity_info.get("mold_control_demand_required") is False
                    or humidity_info.get("target_blocked_by_limits") is True):
                return False
        elif direction is None and humidity_info.get("target_ready") is True:
            # An unresolved multi-mode appliance may still need heating or
            # cooling. Keep those demands intact, but never infer a drying
            # start solely from clipping an already-satisfied surface target.
            targets = {**targets, "humidity": max(
                humidity_info["effective_humidity_target"],
                humidity_info["converted_room_rh_target"])}
        elif direction is None:
            targets = {**targets, "humidity": None}
    if getattr(runtime.manager, "window_open_wait", None) is not None:
        from .window_open_wait import managed_start_hold
        if managed_start_hold(runtime, spec, cap, cfg, supply=True):
            # A pending/user-response wait may delay a new supply ON. It is
            # never evidence that an already running appliance is idle/OFF.
            return None
    if unresolved_thermal is not None:
        if {"heat", "cool"} <= unresolved_thermal.keys():
            heat = unresolved_thermal["heat"][1]["heat"]
            cool = unresolved_thermal["cool"][1]["cool"]
            if cool - heat < 1:
                return None  # Native mode selection cannot resolve this band.
        thermal_demand = [output_required(
            cap, local_targets, observed, method=local["control_mode"],
            requested_mode=native_mode, fan_purpose=live.get("fan_purpose"), plan=plan,
        ) for native_mode, (local, local_targets) in unresolved_thermal.items()]
        if any(value is True for value in thermal_demand):
            return True  # Independent thermal need retains priority.
        if humidity_cfg is None:
            drying = False  # Scoped Off/Manual/Existing cannot infer a start.
        elif humidity_info.get("target_ready") is not True:
            drying = None
        elif (humidity_info.get("mold_control_demand_required") is False
                or humidity_info.get("target_blocked_by_limits") is True):
            drying = False
        else:
            drying = output_required(
                cap, targets, observed, method=humidity_cfg["control_mode"],
                requested_mode="dry", fan_purpose=live.get("fan_purpose"), plan=plan,
            )
        # Missing calibration or live feedback is unknown demand, never
        # evidence authorizing a relay OFF after the thermal band is met.
        return True if drying is True else (
            None if drying is None or any(value is None for value in thermal_demand) else False)
    return output_required(
        cap, targets, observed, method=method,
        requested_mode=cfg.get("requested_mode"),
        fan_purpose=live.get("fan_purpose"), plan=plan,
    )


def _dispatch_safe(runtime: Any, spec: Any, record: dict, cfg: dict,
                   entity: str, desired: str) -> bool:
    """Re-evaluate physical and sensor truth AFTER every awaited Store write."""
    cap = verified_capabilities(runtime, spec)
    if cap is None or not runtime._current_spec(spec):
        return False
    now = runtime.clock()
    relay = record.get("upstream", {})
    state = runtime.hass.states.get(entity)
    if state is None or state.state != ("off" if desired == "on" else "on"):
        return False
    if desired == "on":
        # Pairing while the native appliance is running is configuration
        # only. Never energize an external supply during an unresolved native
        # power command or while the manager still owns a native ON output.
        if record.get("power") or record.get("pending"):
            return False
        if now-runtime._started < 300:
            return False
        if not supply_minimum_off(
            runtime, spec, cfg, cap, relay, state, now
        ):
            return False
        native = runtime.hass.states.get(cap.primary)
        if (native is not None and native.state not in ("unknown", "unavailable")
                and not observed_output_off(native)):
            return False
        return approved_demand(runtime, spec, cfg, cap) is True
    if not relay.get("owned"):
        return False
    # Safe owned OFF is allowed once true native evidence, idle cooldown and
    # the device's complete ON dwell have passed. Startup settling remains
    # required for physical ON, not for a confirmed-demand-free OFF.
    if not supply_minimum_on(runtime, spec, cfg, cap, relay, now):
        return False
    if not idle_cooldown_ready(cfg, relay, now, runtime._started):
        return False
    if approved_demand(runtime, spec, cfg, cap) is not False:
        return False
    if record.get("power") or record.get("pending"):
        return False
    return native_outputs_idle(runtime, spec, cap)


async def _send(runtime: Any, spec: Any, record: dict, identity: dict,
                desired: str, *, cold_start: bool = False) -> bool:
    """Save exact-switch intent before switching, then await real HA ACK."""
    relay = record.setdefault("upstream", {})
    if (desired not in _SWITCH_STATES or relay.get("pending")
            or relay.get("paused") or not runtime._active or not runtime._ready
            or cold_start and desired != "on"):
        return False
    entity = identity["entity"]

    def safe_to_dispatch(cfg: dict) -> bool:
        return (cold_start_dispatch_safe(runtime, spec, record, cfg, entity)
                if cold_start else
                _dispatch_safe(runtime, spec, record, cfg, entity, desired))
    observed = runtime.hass.states.get(entity)
    if (observed is None or observed.state not in _SWITCH_STATES
            or not runtime.hass.services.has_service("switch", "turn_" + desired)):
        return False
    if observed.state == desired:
        return False
    before_settings = runtime.manager.settings
    when = runtime.clock()
    cfg = model.settings(runtime.manager, spec)
    dwell = device_supply_dwell(runtime, spec, cfg)
    if dwell is None:
        return False
    relay["pending"] = {
        "desired": desired, "when": when,
        "identity": identity, "phase": "intent", "attempts": 1,
        "cold_start": cold_start,
        "min_on_seconds": dwell[0],
        "min_off_seconds": dwell[1],
    }
    await runtime._save()
    # All power work is serialized by the per-output lock in EquipmentRuntime.
    # Once persistence has yielded, reject any changed consent or source ID.
    cfg = model.settings(runtime.manager, spec)
    if (not runtime._active or not runtime._ready
            or cfg.get("power_switch_entity") != entity
            or not runtime._current_spec(spec)
            or permitted_supply(runtime.manager, spec, entity, identity) is None
            or runtime.hass.states.get(entity) is not observed
            or runtime.manager.settings != before_settings
            or not safe_to_dispatch(cfg)):
        relay["pending"] = None
        await runtime._save()
        return False
    try:
        async with runtime._commands:
            cfg = model.settings(runtime.manager, spec)
            if (not runtime._active or not runtime._ready
                    or cfg.get("power_switch_entity") != entity
                    or runtime.manager.settings != before_settings
                    or permitted_supply(runtime.manager, spec, entity, identity) is None
                    or runtime.hass.states.get(entity) is not observed
                    or not safe_to_dispatch(cfg)):
                relay["pending"] = None
                await runtime._save()
                return False
            await runtime.hass.services.async_call(
                "switch", "turn_" + desired, {},
                target={"entity_id": entity}, blocking=True,
            )
        relay["pending"]["phase"] = "commanded"
        relay["pending"]["last_attempt_at"] = runtime.clock()
        await runtime._save()
        return True
    except Exception:
        # The physical switch may have changed even if HA raised. Do not
        # reverse/guess: persist uncertainty until manual reconciliation.
        relay["paused"] = "switch_command_failed_or_uncertain"
        await runtime._save()
        return False


def prepare_offline_pid(runtime: Any, spec: Any, cap: Any, cfg: dict,
                        demand_verified: bool | None) -> dict:
    """Prepare the *supervisor* from independent sensors while supply is OFF.

    No native device command and no physical startup inferred here. Proportional
    demand is estimated with live sensor readings; I and D are explicitly zero
    because the disconnected plant cannot respond (anti-windup and bumpless
    derivative restart). Re-seed the latest observed measurement on every
    valid OFF evaluation so a disconnected interval is never integrated on
    reconnect. Output PWM timing starts afresh when the outlet is energized.
    """
    if cfg.get("control_mode") != "pid" or demand_verified is None:
        runtime._memory.pop(spec.identifier, None)
        return {"status": "not_prepared", "reason": "not_pid_or_unverified_demand"}
    now = runtime.clock()
    plan = model.plan_for(runtime.manager, spec)
    target = model.targets(runtime.manager, spec, cap, cfg, plan)
    measured = runtime.measurements(spec, cap)
    mode = cfg.get("requested_mode")
    if mode not in cap.modes or mode == "off":
        from .dry_mode import automatic_mode
        mode = automatic_mode(
            cap, None, measured, target,
            dedicated_dry=model.room_config(runtime.manager, spec).get(
                "dry_climate_entity") == cap.primary,
            pid=True,
        )
    if mode not in cap.modes or mode in ("off", "auto", "heat_cool", None):
        runtime._memory.pop(spec.identifier, None)
        return {"status": "not_prepared", "reason": "explicit_single_direction_required"}
    if cap.domain == "fan" or set(cap.modes) == {"off", "fan_only"}:
        from .device_activation import effective_device
        device = effective_device(runtime.manager, spec, cap.primary)
        metric = ("co2" if device.get("fan_purpose") == "extraction" else
                  "pm25" if device.get("fan_purpose") == "filtration" else None)
        threshold = ("co2_operational_ppm" if metric == "co2" else
                     "pm25_short_term_action_ug_m3")
        goal = plan.get("air_actions", {}).get("thresholds", {}).get(threshold)
        increasing = False
    elif cap.domain == "humidifier" or mode == "dry":
        metric = "humidity"
        goal = target.get("humidity")
        increasing = bool(cap.humidifying)
    elif mode in ("heat", "cool"):
        metric = "temperature"
        goal = target.get(mode)
        increasing = mode == "heat"
    else:
        metric, goal, increasing = None, None, False
    bounds = {
        "temperature": (-50., 85.),
        "humidity": (0., 100.),
        "co2": (0., 20000.),
        "pm25": (0., 2000.),
    }.get(metric)
    value = finite(measured.get(metric), *bounds) if bounds else None
    goal = finite(goal, *bounds) if bounds else None
    if value is None or goal is None:
        runtime._memory.pop(spec.identifier, None)
        return {"status": "not_prepared", "reason": "fresh_independent_sensor_required"}
    kp = finite(cfg.get("kp"), 0, 100)
    if kp is None:
        runtime._memory.pop(spec.identifier, None)
        return {"status": "not_prepared", "reason": "invalid_pid_gain"}
    error = (goal-value) if increasing else (value-goal)
    proportional = round(max(0., min(100., kp*error)), 3)
    signature = (
        metric, goal, increasing, cfg.get("preset"),
        cfg.get("kp"), cfg.get("ki"), cfg.get("kd"),
    )
    # Imported here to avoid coupling the independent supply module to a
    # physical thermostat driver or the HA/PID scheduling implementation.
    memory = model.PIDMemory(
        integral=0., measured=value, stamp=now, derivative=0.,
        demand=proportional,
    )
    runtime._memory[spec.identifier] = (signature, memory, now)
    return {
        "status": "prepared_proportional_only", "metric": metric,
        "direction": mode, "sample_value": value, "target": goal,
        "proportional_demand_percent": proportional,
        "integral_frozen": True, "derivative_reseeded": True,
        "native_output_active": False,
    }


async def retry_pending_supply(
    runtime: Any, spec: Any, record: dict, identity: dict,
    observed: Any, now: float,
) -> None:
    """Repeat the same switch ON/OFF up to 3 times, never toggle to diagnose.

    Every repeated physical command uses fresh policy, dedicated switch
    identity, live demand, minimum dwell and native-idle safety gates.
    An interrupted or failing service call retains its uncertain intent.
    """
    relay = record["upstream"]
    pending = relay.get("pending")
    if not isinstance(pending, dict):
        return
    attempts = pending.get("attempts")
    last = finite(pending.get("last_attempt_at"), 0, now)
    first = finite(pending.get("when"), 0, now)
    if (pending.get("phase") != "commanded"
            or type(attempts) is not int
            or not 1 <= attempts <= UPSTREAM_COMMAND_MAX_ATTEMPTS
            or last is None or first is None or last < first):
        relay["paused"] = "upstream_retry_intent_uncertain"
        await runtime._save()
        runtime._status(spec, "paused", reason=relay["paused"])
        return
    if now - last < UPSTREAM_COMMAND_RETRY_SECONDS:
        runtime._status(
            spec, "awaiting_physical_acknowledgement",
            reason="upstream_switch_waiting_for_ack",
            command_attempts=attempts, command_retries_completed=attempts - 1,
        )
        return
    if attempts == UPSTREAM_COMMAND_MAX_ATTEMPTS:
        relay["paused"] = "upstream_switch_ack_missing"
        await runtime._save()
        runtime._status(
            spec, "paused", reason=relay["paused"],
            command_attempts=attempts,
            command_retries_completed=UPSTREAM_COMMAND_MAX_ATTEMPTS - 1,
        )
        return

    cfg = model.settings(runtime.manager, spec)
    before_cfg = dict(cfg)
    entity, desired = identity["entity"], pending["desired"]
    cold_start = pending.get("cold_start") is True

    def safe() -> bool:
        live = runtime.hass.states.get(entity)
        current_cfg = model.settings(runtime.manager, spec)
        if (not runtime._active or not runtime._ready
                or relay.get("paused") or relay.get("pending") is not pending
                or pending.get("identity") != identity
                or current_cfg != before_cfg
                or current_cfg.get("power_switch_entity") != entity
                or live is not observed
                or permitted_supply(runtime.manager, spec, entity, identity) is None
                or not runtime._current_spec(spec)):
            return False
        if cold_start:
            return cold_start_dispatch_safe(
                runtime, spec, record, current_cfg, entity
            )
        return _dispatch_safe(
            runtime, spec, record, current_cfg, entity, desired
        )

    if (not safe()
            or not runtime.hass.services.has_service("switch", "turn_" + desired)):
        relay["paused"] = "upstream_retry_policy_or_feedback_changed"
        await runtime._save()
        runtime._status(spec, "paused", reason=relay["paused"])
        return

    previous_last = pending["last_attempt_at"]
    pending["attempts"] += 1
    pending["last_attempt_at"] = now
    pending["phase"] = "retry_intent"
    await runtime._save()
    try:
        async with runtime._commands:
            if not safe():
                # No repeat was sent. If HA updated to the requested state,
                # the ordinary ACK handler can still accept it next tick.
                pending["attempts"] -= 1
                pending["last_attempt_at"] = previous_last
                pending["phase"] = "commanded"
                await runtime._save()
                if runtime.hass.states.get(entity) is not observed:
                    live = runtime.hass.states.get(entity)
                    if live is not None and live.state == desired:
                        return
                relay["paused"] = "upstream_retry_policy_or_feedback_changed"
                await runtime._save()
                runtime._status(spec, "paused", reason=relay["paused"])
                return
            await runtime.hass.services.async_call(
                "switch", "turn_" + desired, {},
                target={"entity_id": entity}, blocking=True,
            )
        pending["phase"] = "commanded"
        await runtime._save()
        runtime._status(
            spec, "awaiting_physical_acknowledgement",
            reason="upstream_switch_waiting_for_ack",
            command_attempts=pending["attempts"],
            command_retries_completed=pending["attempts"] - 1,
        )
    except asyncio.CancelledError:
        # A cancelled retry remains durably uncertain for restart handling.
        raise
    except Exception:
        relay["paused"] = "upstream_retry_service_failed_or_uncertain"
        await runtime._save()
        runtime._status(spec, "paused", reason=relay["paused"])


async def before_tick(runtime: Any, spec: Any) -> bool:
    """Return True when outlet control handled/held the native control tick.

    This precedes sources_available() deliberately: a source loses its HA state
    when its own power plug turns off. The logical controller remains armed.
    """
    cfg = model.settings(runtime.manager, spec)
    selected = cfg.get("power_switch_entity")
    if not selected:
        return False
    record = runtime._record(spec)
    relay = record.setdefault("upstream", {})
    if relay.get("entity") != selected:
        if relay.get("owned") or relay.get("pending"):
            runtime._status(spec, "paused", reason="owned_switch_configuration_changed")
            return True
        relay.clear()
        relay["entity"] = selected
        relay["identity"] = permitted_supply(runtime.manager, spec, selected)
        relay["owned"] = False
        await runtime._save()
    observed = runtime.hass.states.get(selected)
    identity = permitted_supply(runtime.manager, spec, selected, relay.get("identity"))
    def migrated_child_supply() -> dict | None:
        """Refresh a verified OFF outlet moved from its physical parent to a child."""
        saved = relay.get("identity")
        if (not isinstance(saved, dict) or relay.get("entity") != selected
                or any(relay.get(key) for key in ("owned", "pending", "paused", "native_wake"))
                or record.get("power") or record.get("pending")
                or observed is None or observed.state != "off"
                or observed.attributes.get("restored")):
            return None
        current = permitted_supply(runtime.manager, spec, selected)
        if current is None or not runtime._current_spec(spec):
            return None
        from homeassistant.helpers import device_registry as dr

        child_type = getattr(dr, "ChildDeviceEntry", None)
        if child_type is None or not current["device_id"]:
            return None
        registry = dr.async_get(runtime.hass)
        child = registry.async_get(current["device_id"])
        if not isinstance(child, child_type):
            return None
        # Compare every saved field. Only a proven same-strip parent -> child
        # move is migrated; no inferred topology, new registry ID or room.
        if dict(saved) != {**current, "device_id": child.parent_device_id}:
            return None
        return current

    if identity is None:
        migrated = migrated_child_supply()
        if migrated is not None:
            relay["identity"] = migrated
            # Re-establish conservative OFF dwell under the current identity.
            # Do not send a command in the migration tick.
            relay["off_at"] = runtime.clock()
            relay["idle_since"] = None
            await runtime._save()
            runtime._status(spec, "awaiting_evaluation")
            return True
    if identity is None or not runtime._current_spec(spec):
        runtime._status(spec, "paused", reason="upstream_switch_identity_or_room_invalid")
        return True
    if observed is None or observed.state not in _SWITCH_STATES:
        # A period without reliable supply feedback cannot count as verified
        # continuous idle for the next OFF decision.
        if relay.get("idle_since") is not None:
            relay["idle_since"] = None
            await runtime._save()
        runtime._status(spec, "waiting_for_physical_device", reason="upstream_switch_unavailable")
        return True
    now = runtime.clock()
    pending = relay.get("pending")
    if pending:
        if (pending.get("identity") != identity or pending.get("desired") not in _SWITCH_STATES):
            relay["paused"] = "upstream_switch_pending_identity_changed"
            await runtime._save()
            runtime._status(spec, "paused", reason=relay["paused"])
            return True
        if observed.state == pending["desired"]:
            relay["pending"] = None
            relay["owned"] = pending["desired"] == "on"
            # The switch's actual ACK, not its HA-restored last_changed,
            # establishes durable timestamps across HA restarts.
            limits = device_supply_dwell(runtime, spec, cfg)
            if observed.state == "on":
                # A successful, previously demand-authorized HEM supply ON is
                # the only origin of native boot recovery. A user-operated ON
                # relay never creates this record or grants native ownership.
                # This remembers the *already completed* physical OFF dwell,
                # so a recreated OFF native entity cannot force another full
                # minimum-OFF interval merely because it reconnected.
                acknowledged_off = finite(relay.get("off_at"), 0, now)
                relay["native_wake"] = {
                    "off_at": acknowledged_off, "on_at": now,
                    "identity": dict(identity), "reconciled": False,
                } if acknowledged_off is not None else None
                relay["on_at"] = now
                relay["on_min_seconds"] = (
                    finite(pending.get("min_on_seconds"), 120, 86400)
                    or (limits[0] if limits else UPSTREAM_MIN_OFF_SECONDS)
                )
            else:
                relay.pop("native_wake", None)
                relay["off_at"] = now
                relay["off_min_seconds"] = (
                    finite(pending.get("min_off_seconds"), 120, 86400)
                    or (limits[1] if limits else UPSTREAM_MIN_OFF_SECONDS)
                )
            relay["idle_since"] = None
            await runtime._save()
        elif "attempts" in pending:
            await retry_pending_supply(runtime, spec, record, identity, observed, now)
            return True
        elif now-pending["when"] > UPSTREAM_ACK_SECONDS:
            relay["paused"] = "upstream_switch_ack_missing"
            await runtime._save()
            runtime._status(spec, "paused", reason=relay["paused"])
            return True
        else:
            runtime._status(spec, "awaiting_physical_acknowledgement",
                            reason="upstream_switch_waiting_for_ack")
            return True
    if relay.get("paused"):
        if relay.get("idle_since") is not None:
            relay["idle_since"] = None
            await runtime._save()
        runtime._status(spec, "paused", reason=relay["paused"])
        return True
    # One-time identity-checked physical-state observation. ACK handling
    # above already persists commanded transitions. This detects *manual*
    # state changes between ticks without confusing HA reboot restamps.
    await observe_supply_state(runtime, spec, record, observed, cfg, now)
    if observed.state == "off" and relay.get("owned"):
        # A third party switched OFF a previously controller-owned outlet.
        # Never switch it on again without the user's intervention.
        relay["paused"] = "upstream_switch_manual_override"
        await runtime._save()
        runtime._status(spec, "paused", reason=relay["paused"])
        return True

    # An already HEM-owned, acknowledged ON supply can briefly lose its
    # native HA entity during a physical ESPHome/firmware reconnect. Remember
    # the *observed unavailability* in memory so a later restored DRY/OFF
    # baseline is not falsely interpreted as the user's manual command.
    # This marker is NEVER permission to turn a physical output ON.
    if observed.state == "on" and relay.get("owned") is True:
        missing_native = any(
            (native := runtime.hass.states.get(source)) is None
            or native.state in ("unknown", "unavailable")
            for source in spec.source_entities
        )
        offline = getattr(runtime, "_native_offline_under_owned_supply", None)
        if offline is None:
            offline = runtime._native_offline_under_owned_supply = set()
        if missing_native:
            offline.add(spec.identifier)

    # A HEM-acknowledged supply ON may take up to one minute to reconnect
    # the downstream HA entity. Reserve the authorized demand for the PID,
    # but do not credit physical output or integrate an unresponsive plant.
    # Never send a native command to an unavailable/unknown source.
    wake = relay.get("native_wake")
    if (observed.state == "on" and relay.get("owned") is True
            and isinstance(wake, dict) and wake.get("reconciled") is False
            and wake.get("identity") == identity
            and wake.get("on_at") == relay.get("on_at")
            and any(
                (native := runtime.hass.states.get(entity)) is None
                or native.state in ("unknown", "unavailable")
                for entity in spec.source_entities
            )):
        # Only HEM's freshly ACKed supply ON qualifies for boot grace.
        # A later unrelated native outage must still break idle cooldown
        # and follow the ordinary unavailability safety path.
        if relay.get("idle_since") is not None:
            relay["idle_since"] = None
            await runtime._save()
        boot_at = finite(wake.get("on_at"), 0, now)
        cap = verified_capabilities(runtime, spec)
        demand = approved_demand(runtime, spec, cfg, cap) if cap else None
        if cap is not None and cfg.get("control_mode") == "pid":
            runtime._pid_offline_previews[spec.identifier] = (
                prepare_offline_pid(runtime, spec, cap, cfg, demand)
            )
        remaining = max(0, 60 - (now - boot_at)) if boot_at is not None else None
        runtime._status(
            spec,
            "physical_device_startup_timeout" if remaining == 0
            else "waiting_for_physical_device",
            reason=("upstream_native_boot_timeout" if remaining == 0
                    else "upstream_native_boot_grace"),
            startup_remaining_seconds=round(remaining) if remaining is not None else None,
            pid_demand_reserved=(cfg.get("control_mode") == "pid" and demand is True),
            native_output_confirmed=False,
        )
        return True

    if cfg.get("pause_on_window_open", False):
        from .equipment_window import evaluate as window_policy
        window = window_policy(runtime, spec, cfg)
        if observed.state == "off" and window["blocked"]:
            runtime._pid_offline_previews.pop(spec.identifier, None)
            runtime._status(spec, window["status"],
                            window_resume_remaining_seconds=window["remaining_seconds"])
            return True  # No supply wake during OPEN/UNKNOWN/post-close hold.
    cap = verified_capabilities(runtime, spec)
    if (observed.state == "off" and cap is not None
            and getattr(runtime.manager, "window_open_wait", None) is not None):
        from .window_open_wait import managed_start_hold
        if waiting := managed_start_hold(runtime, spec, cap, cfg, supply=True):
            runtime._pid_offline_previews.pop(spec.identifier, None)
            getattr(runtime, "_memory", {}).pop(spec.identifier, None)
            if record.pop("pid_checkpoint", None) is not None:
                await runtime._save()
            runtime._status(spec, waiting["status"],
                            window_open_wait_remaining_seconds=waiting["remaining_seconds"],
                            window_open_wait_until=waiting["expires_at"])
            return True
    if cap is None:
        if observed.state != "off":
            if relay.get("idle_since") is not None:
                relay["idle_since"] = None
                await runtime._save()
            runtime._status(spec, "waiting_for_physical_device",
                            reason="upstream_on_native_device_not_reporting")
            return True
        # The selected OFF supply can itself explain native unavailability.
        # A previously authorized, explicit DRY/HEAT/COOL direction can be
        # awakened from FRESH INDEPENDENT demand without native I/O. Without
        # such evidence, hold and say why rather than waiting in a deadlock.
        if record.get("power") or record.get("pending"):
            runtime._status(spec, "owned_shutdown_identity_or_dwell_hold",
                            reason="native_output_ownership_unreconciled")
            return True
        cold_demand = cold_start_direction_demand(runtime, spec, cfg)
        if cold_demand is not True:
            runtime._status(spec, "waiting_for_physical_device",
                            reason="upstream_startup_needs_authorized_direction_and_fresh_demand")
            return True
        if now - runtime._started < 300:
            runtime._status(spec, "startup_warmup")
            return True
        since = max(finite(relay.get("off_at"), 0, 1e13) or 0,
                    _observed_off_since(observed, now))
        if now - since < UPSTREAM_MIN_OFF_SECONDS:
            runtime._status(spec, "minimum_off_hold",
                            reason="upstream_switch_minimum_off")
            return True
        if not cold_start_dispatch_safe(runtime, spec, record, cfg, selected):
            runtime._status(spec, "waiting_for_physical_device",
                            reason="upstream_startup_conditions_changed")
            return True
        await _send(runtime, spec, record, identity, "on", cold_start=True)
        return True
    demand = approved_demand(runtime, spec, cfg, cap)
    if observed.state == "off":
        # A supply may be selected even while a native appliance is running.
        # If that supply later becomes OFF, never re-energize it while the
        # physical appliance still has an owned or pending native output.
        if record.get("power") or record.get("pending"):
            runtime._status(spec, "owned_shutdown_identity_or_dwell_hold",
                            reason="native_output_ownership_unreconciled")
            return True
        # Keep independent room/PID preparation live before an unavailable
        # physical appliance could stop the ordinary native control path.
        preview = prepare_offline_pid(runtime, spec, cap, cfg, demand)
        runtime._pid_offline_previews[spec.identifier] = preview
        if relay.get("idle_since") is not None:
            relay["idle_since"] = None
            await runtime._save()
        if demand is not True:
            from .device_activation import effective_device
            from .occupancy_policy import live_device_permission
            current_plan = model.plan_for(runtime.manager, spec)
            current_room = model.room_config(runtime.manager, spec)
            live = effective_device(runtime.manager, spec, cap.primary)
            _, reason = live_device_permission(
                runtime.hass, spec.area_id, current_room, current_plan, live
            )
            runtime._status(
                spec,
                "sleep_room_control_paused" if reason == "sleep_room_control_paused"
                else "within_target_band" if demand is False
                else "waiting_for_physical_device",
                reason=(reason if reason == "sleep_room_control_paused"
                        else "upstream_switch_off_no_verified_demand"),
            )
            return True
        if now-runtime._started < 300:
            runtime._status(spec, "startup_warmup")
            return True
        if not supply_minimum_off(
            runtime, spec, cfg, cap, relay, observed, now
        ):
            runtime._status(spec, "minimum_off_hold",
                            reason="upstream_switch_device_minimum_off")
            return True
        # No physical output can be assumed harmless if it reports active
        # while an external supply claims OFF.
        native = runtime.hass.states.get(cap.primary)
        if (native is not None and native.state not in ("unknown", "unavailable")
                and not observed_output_off(native)):
            # A DRY/HEAT mode reported by an appliance behind an OFF relay
            # does not prove it is physically running. Never energize the
            # relay on that contradictory feedback, but do not present it as
            # a latched user-override either. Resume stays logically armed
            # and retries only after the native report becomes verifiable.
            runtime._status(spec, "waiting_for_physical_device",
                            reason="upstream_switch_off_but_native_reports_active")
            return True
        if not runtime.hass.services.has_service("switch", "turn_on"):
            runtime._status(spec, "native_service_unavailable")
            return True
        await _send(runtime, spec, record, identity, "on")
        return True

    runtime._pid_offline_previews.pop(spec.identifier, None)
    # Switch is ON. Do not assume it belongs to us just because it is ON.
    if not relay.get("owned"):
        return False
    # Loss of feedback, any active native output/HVAC action, or a pending
    # native command breaks the cooldown interval instead of ending it.
    no_native_write = not record.get("power") and not record.get("pending")
    safe_idle = (
        demand is False and no_native_write
        and native_outputs_idle(runtime, spec, cap)
    )
    if not safe_idle:
        if relay.get("idle_since") is not None:
            relay["idle_since"] = None
            await runtime._save()
        return False
    if relay.get("idle_since") is None:
        relay["idle_since"] = now
        await runtime._save()
        return False
    if not idle_cooldown_ready(cfg, relay, now, runtime._started):
        return False
    if not supply_minimum_on(runtime, spec, cfg, cap, relay, now):
        runtime._status(spec, "minimum_on_hold",
                        reason="upstream_switch_device_minimum_on")
        return True
    if not runtime.hass.services.has_service("switch", "turn_off"):
        runtime._status(spec, "native_service_unavailable")
        return True
    await _send(runtime, spec, record, identity, "off")
    return True
